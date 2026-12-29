"""
Test Track Notes: a playlist and listening notes out of an article about test tracks.

The user gives the address of an article, or pastes its text. The
AI engine of the server lists the songs in it and what to listen for in each, the plugin finds
them in the music sources of the user and puts them in a playlist. Its page shows the notes next
to the songs and follows along with what plays.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, override

from aiohttp import web
from music_assistant_models.auth import Scope
from music_assistant_models.config_entries import ConfigActionResult, ConfigEntry
from music_assistant_models.enums import ConfigEntryType
from music_assistant_models.errors import (
    ActionUnavailable,
    InsufficientPermissions,
    InvalidDataError,
    MediaNotFoundError,
    MusicAssistantError,
)
from music_assistant_models.media_items import Track

from music_assistant.controllers.webserver.helpers.auth_middleware import (
    get_current_user,
    has_scope,
)
from music_assistant.helpers.plugin_engines import (
    EngineKind,
    EngineSetting,
    create_ai_engine_config_entries,
    engine_display_name,
    list_engines,
    resolve_ai_engine,
    resolve_ai_engine_setting,
)
from music_assistant.models.plugin import PluginProvider

from .article import (
    Article,
    ArticleBlockedError,
    check_url,
    fetch_article,
    get_site,
    open_session,
    parse_text,
    split_article,
)
from .engine import EngineCaller, EngineOnHoldError
from .extract import AREAS, ArticleTrack, build_prompt, merge_tracks, parse_reply
from .library import MusicLibrary
from .matching import artist_matches, title_matches
from .playback import QUEUE_ACTIONS, VOLUME_ACTIONS, Playback, is_same
from .store import Guide, GuideStore, NotedTrack, SavedPlaylist

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType
    from music_assistant.models.music_provider import MusicProvider
    from music_assistant.models.plugin import AIEngine

CONF_AI_ENGINE: Final = "ai_engine"
CONF_ALLOW_LOSSY: Final = "allow_lossy"
# how many looked up tracks are kept
MAX_NOW: Final = 50
MAX_BODY_CHARS: Final = 400_000
MAX_IMPRESSION_CHARS: Final = 500
COVER_SIZE: Final = 320
# a job in these stages is almost done, and stopping it would leave half a playlist
FINAL_STAGES: Final = frozenset({"playlist", "saving"})


@dataclass
class Job:
    """The work under way, as the page shows it."""

    title: str
    # reading, extracting, matching, playlist, saving, done, failed or cancelled
    stage: str = "reading"
    done: int = 0
    total: int = 0
    error: str = ""
    # the site refused to give the page, so the page offers to paste the text
    blocked: bool = False
    # other lists of songs the page links to, when it holds no songs itself
    links: list[dict[str, str]] = field(default_factory=list)
    guide_id: str | None = None
    # what came of it, when there is more to tell than that it is done
    message: str = ""

    @property
    def active(self) -> bool:
        """Return whether the work goes on."""
        return self.stage not in {"done", "failed", "cancelled"}


@dataclass
class _Request:
    """What the user asked to make a playlist of."""

    # the AI engine that reads the article, which stays the same for all its parts
    engine: str
    engine_name: str
    url: str | None = None
    text: str = ""
    title: str = ""


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize the plugin with the given configuration."""
    return TestTrackNotesProvider(mass, manifest, config, set())


class TestTrackNotesProvider(PluginProvider):
    """Turns articles about test tracks into playlists with listening notes."""

    # not a test class, whatever pytest makes of the name
    __test__ = False

    engine_settings = (EngineSetting(EngineKind.TEXT, CONF_AI_ENGINE),)

    _store: GuideStore
    _engines: EngineCaller
    _library: MusicLibrary
    _playback: Playback
    _page: str
    _job: Job | None = None
    _task: asyncio.Task[None] | None = None
    # the guide and song found for each track that played, by the track and the guides there were
    _now: dict[object, tuple[Guide, int] | None]
    # the player each user picked last, as the page can not keep that itself
    _last_player: dict[str, str]
    # where each user saved songs last: the service and the playlist, "" for that of the guide
    _last_playlist: dict[str, tuple[str, str]]
    # held while a guide is changed and written
    _editing: asyncio.Lock

    @override
    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the picker of the AI engine, and whether lossy copies are fine."""
        return (
            *await create_ai_engine_config_entries(self.mass, CONF_AI_ENGINE),
            ConfigEntry(key=CONF_ALLOW_LOSSY, type=ConfigEntryType.BOOLEAN, default_value=False),
        )

    @override
    async def handle_async_init(self) -> None:
        """Read the guides and the page."""
        self._engines = EngineCaller(self.mass, self.logger)
        self._library = MusicLibrary(self.mass, self.logger)
        self._playback = Playback(self.mass)
        self._now = {}
        self._last_player = {}
        self._last_playlist = {}
        self._editing = asyncio.Lock()
        self._store = GuideStore(Path(self.mass.storage_path) / self.domain)
        await asyncio.to_thread(self._store.load)
        page = Path(__file__).with_name("page.html")
        self._page = await asyncio.to_thread(page.read_text, encoding="utf-8")

    @override
    async def unload(self, is_removed: bool = False) -> None:
        """
        Stop the work; a removed plugin deletes its notes and leaves the playlists.

        :param is_removed: Whether the plugin is removed rather than reloaded.
        """
        if self._task and not self._task.done():
            self._task.cancel()
        if is_removed:
            await asyncio.to_thread(self._store.delete_all)

    @override
    async def handle_menu_action(
        self, action_id: str, uri: str, player_id: str | None
    ) -> ConfigActionResult | None:
        """
        Tell what to listen for in a track.

        :param action_id: The action in the manifest.
        :param uri: The track.
        :param player_id: Not used by this action.
        """
        if action_id != "listening_notes":
            return await super().handle_menu_action(action_id, uri, player_id)
        item = await self.mass.music.get_item_by_uri(uri)
        # the newest article first, which says it best
        guides = list(reversed(self._store.guides.values()))
        found = (
            await asyncio.to_thread(_find_note, guides, item, noted_only=True)
            if isinstance(item, Track)
            else None
        )
        if found is None:
            return ConfigActionResult(
                message="None of your articles has a note about this track.",
                translation_key="no_notes",
            )
        guide, index = found
        return ConfigActionResult(message=guide.tracks[index].listen_for)

    @override
    async def handle_page_request(self, request: web.Request, path: str) -> web.StreamResponse:
        """
        Serve the page and what it asks for.

        :param request: The request.
        :param path: The path below the page.
        """
        if path == "" and request.method == "GET":
            return web.Response(text=self._page, content_type="text/html")
        if path == "api/cover" and request.method == "GET":
            return await self._answer_cover(dict(request.query))
        handlers = {
            ("GET", "api/state"): self._answer_state,
            ("GET", "api/guide"): self._answer_guide,
            ("GET", "api/player"): self._answer_player,
            ("GET", "api/playlists"): self._answer_playlists,
            ("POST", "api/build"): self._answer_build,
            ("POST", "api/cancel"): self._answer_cancel,
            ("POST", "api/play"): self._answer_play,
            ("POST", "api/control"): self._answer_control,
            ("POST", "api/save"): self._answer_save,
            ("POST", "api/update"): self._answer_update,
            ("POST", "api/impression"): self._answer_impression,
            ("POST", "api/delete"): self._answer_delete,
        }
        if (handler := handlers.get((request.method, path))) is None:
            return web.json_response({"error": "Not found"}, status=404)
        try:
            values = dict(request.query) if request.method == "GET" else await _read_body(request)
            return web.json_response(await handler(values))
        except InsufficientPermissions as err:
            return web.json_response({"error": str(err)}, status=403)
        except MusicAssistantError as err:
            return web.json_response({"error": str(err) or "That did not work."}, status=400)

    # what the page asks for

    async def _answer_state(self, _values: dict[str, Any]) -> dict[str, Any]:
        """Return the guides, the players and the work under way."""
        user = get_current_user()
        engine = await self._get_engine()
        return {
            "can_edit": user is not None and has_scope(user, Scope.LIBRARY_WRITE),
            "can_play": user is not None and has_scope(user, Scope.QUEUES_CONTROL),
            "can_volume": user is not None and has_scope(user, Scope.PLAYERS_CONTROL),
            "engine": engine.uid if engine else None,
            # the user can only pick what the server lets this user see
            "engines": [
                {"id": info["uid"], "name": info["name"]}
                for info in await list_engines(self.mass, EngineKind.TEXT)
                if self._can_pick_engine() or (engine and info["uid"] == engine.uid)
            ],
            "job": asdict(self._job) if self._job else None,
            "players": [
                {"id": player.player_id, "name": player.name}
                for player in self._playback.get_players()
            ],
            "player": self._last_player.get(user.user_id, "") if user else "",
            "services": [
                {
                    "id": service.instance_id,
                    "name": service.name,
                    "can_create": self._library.can_create(service),
                }
                for service in self._library.get_services()
            ],
            "save_to": self._last_playlist.get(user.user_id) if user else None,
            "guides": [
                {
                    "id": guide.guide_id,
                    "title": guide.title,
                    "url": guide.url,
                    "created": guide.created,
                    "engine_name": guide.engine_name,
                    "total": len(guide.tracks),
                    "found": sum(self._is_playable(song) for song in guide.tracks),
                    "areas": {
                        area: count
                        for area in AREAS
                        if (count := sum(song.area == area for song in guide.tracks))
                    },
                    "covers": [index for index, song in enumerate(guide.tracks) if song.image][:4],
                }
                for guide in reversed(self._store.guides.values())
            ],
        }

    async def _answer_guide(self, values: dict[str, Any]) -> dict[str, Any]:
        """Return a guide with its notes."""
        guide = self._get_guide(values)
        playlist = await self._library.get_playlist(guide.playlist_id, "builtin")
        return {
            "guide_id": guide.guide_id,
            "title": guide.title,
            "url": guide.url,
            "engine_name": guide.engine_name,
            "warnings": guide.warnings,
            "links": guide.links,
            "site": guide.site or get_site(guide.url or ""),
            "author": guide.author,
            "playlist_uri": playlist.uri if playlist else "",
            # made by an older version, or before the setting changed
            "outdated": any(
                song.uri and (not self._is_playable(song) or not song.duration)
                for song in guide.tracks
            ),
            "saved": {
                service: {"url": saved.url, "songs": saved.songs}
                for service, saved in guide.saved.items()
            },
            "tracks": [
                {
                    "title": song.title,
                    "artist": song.artist,
                    "tests": song.tests,
                    "area": song.area,
                    "listen_for": song.listen_for,
                    "impression": song.impression,
                    "playable": self._is_playable(song),
                    # a copy that is there, but not good enough to test with
                    "only_lossy": bool(song.uri) and not self._is_playable(song),
                    "found_as": song.found_as,
                    "same_recording": song.same_recording,
                    "quality": song.quality,
                    "duration": song.duration,
                    "cover": bool(song.image),
                }
                for song in guide.tracks
            ],
        }

    async def _answer_cover(self, values: dict[str, Any]) -> web.StreamResponse:
        """Return the cover of a song as an image."""
        guide = self._store.guides.get(str(values.get("id")))
        index = str(values.get("index"))
        if guide is None or not index.isdecimal() or int(index) >= len(guide.tracks):
            return web.Response(status=404)
        song = guide.tracks[int(index)]
        if not song.image:
            return web.Response(status=404)
        try:
            cover = await self.mass.metadata.get_thumbnail(
                song.image, song.image_provider, COVER_SIZE
            )
        except MusicAssistantError:
            return web.Response(status=404)
        assert isinstance(cover, bytes)
        kind = "image/png" if cover.startswith(b"\x89PNG") else "image/jpeg"
        return web.Response(body=cover, content_type=kind)

    async def _answer_player(self, values: dict[str, Any]) -> dict[str, Any]:
        """Return the state of a player, and which song of which guide it plays."""
        player_id = str(values.get("player_id") or "")
        result = await self._playback.describe(player_id)
        result |= {"guide_id": None, "index": None}
        if (track := self._playback.get_track(player_id)) is None:
            return result
        # the page asks this every few seconds, so a track is only looked up once while it plays
        key = (track.uri, str(values.get("id")), tuple(self._store.guides))
        if key not in self._now:
            guides = list(reversed(self._store.guides.values()))
            # the guide the user looks at comes first, as two articles can name the same song
            guides.sort(key=lambda guide: guide.guide_id != values.get("id"))
            found = await asyncio.to_thread(_find_note, guides, track)
            if len(self._now) >= MAX_NOW:
                self._now.clear()
            self._now[key] = found
        if found := self._now[key]:
            result["guide_id"], result["index"] = found[0].guide_id, found[1]
        return result

    async def _answer_control(self, values: dict[str, Any]) -> dict[str, Any]:
        """Carry out a transport or volume command."""
        action = str(values.get("action"))
        if action in QUEUE_ACTIONS:
            self._require(Scope.QUEUES_CONTROL)
        elif action in VOLUME_ACTIONS:
            self._require(Scope.PLAYERS_CONTROL)
        await self._playback.control(
            str(values.get("player_id") or ""), action, values.get("value")
        )
        return {"done": True}

    async def _answer_build(self, values: dict[str, Any]) -> dict[str, Any]:
        """Start to make a playlist of an article."""
        self._require(Scope.LIBRARY_WRITE)
        self._check_idle()
        text, title = str(values.get("text") or ""), str(values.get("title") or "")[:200]
        address = str(values.get("url") or "").strip()
        url = check_url(address) if address else None
        if not url and not text.strip():
            raise InvalidDataError("Give the address of an article, or paste its text.")
        picked = str(values.get("engine") or "")
        engine = await self._get_engine(picked)
        if engine is None and picked:
            raise ActionUnavailable("That AI is no longer available. Pick another one.")
        if engine is None:
            raise ActionUnavailable(
                "There is no AI engine yet. Pick one in Music Assistant under Settings > AI."
            )
        # the same article can be read by several engines, to compare their notes
        if url and any(
            guide.url == url and guide.engine in {"", engine.uid}
            for guide in self._store.guides.values()
        ):
            raise InvalidDataError(
                "You already have notes of this article by this AI. Pick another AI, or delete "
                "them to make them again."
            )
        self._engines.check_hold(engine.uid)
        job = Job(title=title or url or "Pasted article")
        request = _Request(engine.uid, engine_display_name(engine), url, text, title)
        return self._start(job, self._build(job, request))

    async def _answer_cancel(self, _values: dict[str, Any]) -> dict[str, Any]:
        """Stop the work under way."""
        self._require(Scope.LIBRARY_WRITE)
        if self._job and self._job.stage in FINAL_STAGES:
            raise ActionUnavailable("This is almost done.")
        if self._task and not self._task.done():
            self._task.cancel()
        return {"cancelled": True}

    async def _answer_play(self, values: dict[str, Any]) -> dict[str, Any]:
        """Play a guide from one of its songs on, and that song from a given second on."""
        self._require(Scope.QUEUES_CONTROL)
        guide = self._get_guide(values)
        index = self._get_index(guide, values)
        position = values.get("position", 0)
        if not isinstance(position, int) or position < 0:
            raise InvalidDataError("That is not a time in the song.")
        player_id = str(values.get("player_id") or "")
        self._playback.get_player(player_id)
        songs = [song for song in guide.tracks if self._is_playable(song)]
        # a song that can not be played is passed over for the next one
        start = sum(self._is_playable(song) for song in guide.tracks[:index])
        if start == len(songs):
            raise InvalidDataError("None of these songs is in your music sources.")
        if user := get_current_user():
            self._last_player[user.user_id] = player_id
        await self._playback.play(player_id, songs, start, position)
        return {"playing": len(songs)}

    async def _answer_playlists(self, values: dict[str, Any]) -> dict[str, Any]:
        """Return the playlists at a streaming service that songs can be saved to."""
        self._require(Scope.LIBRARY_WRITE)
        guide = self._get_guide(values)
        service = self._get_service(values).instance_id
        # the one made for the guide is offered by itself
        own = guide.saved[service].playlist_id if service in guide.saved else ""
        playlists = await self._library.get_own_playlists(service)
        return {
            "playlists": [
                {"id": item_id, "name": name}
                for item_id, name in playlists.items()
                if item_id != own
            ]
        }

    async def _answer_save(self, values: dict[str, Any]) -> dict[str, Any]:
        """Save one song, or all of them, to a playlist at a streaming service."""
        self._require(Scope.LIBRARY_WRITE)
        guide = self._get_guide(values)
        service = self._get_service(values)
        playlist_id = str(values.get("playlist") or "")
        if not playlist_id and not self._library.can_create(service):
            raise InvalidDataError(
                f"Music Assistant can not make playlists at {service.name}. Choose one of yours."
            )
        if user := get_current_user():
            self._last_playlist[user.user_id] = (service.instance_id, playlist_id)
        if values.get("index") is None:
            self._check_idle()
            job = Job(title=guide.title, guide_id=guide.guide_id)
            return self._start(job, self._save_all(job, guide, service, playlist_id))
        index = self._get_index(guide, values)
        async with self._editing:
            song = guide.tracks[index]
            uri = await self._library.find_at_service(song, service.instance_id)
            if uri is None:
                raise InvalidDataError(f"{service.name} does not have {song.title}.")
            saved = await self._save_songs(guide, service, playlist_id, {index: uri})
        return {"saved": saved.songs, "url": saved.url}

    async def _answer_update(self, values: dict[str, Any]) -> dict[str, Any]:
        """Look all songs of a guide up again, for a better copy or one that was missing."""
        self._require(Scope.LIBRARY_WRITE)
        guide = self._get_guide(values)
        self._check_idle()
        job = Job(title=guide.title, guide_id=guide.guide_id)
        return self._start(job, self._update(job, guide))

    async def _answer_impression(self, values: dict[str, Any]) -> dict[str, Any]:
        """Keep what the user wrote about a song."""
        self._require(Scope.LIBRARY_WRITE)
        guide = self._get_guide(values)
        index = self._get_index(guide, values)
        text = str(values.get("text") or "").strip()
        if len(text) > MAX_IMPRESSION_CHARS:
            raise InvalidDataError(f"Keep it under {MAX_IMPRESSION_CHARS} characters.")
        async with self._editing:
            guide.tracks[index].impression = text
            await asyncio.to_thread(self._store.save, guide)
        return {"impression": text}

    async def _answer_delete(self, values: dict[str, Any]) -> dict[str, Any]:
        """Delete a guide and its playlist, and leave those at streaming services."""
        self._require(Scope.LIBRARY_WRITE)
        guide = self._get_guide(values)
        if self._job and self._job.active and self._job.guide_id == guide.guide_id:
            raise ActionUnavailable("Wait until the work on these notes is done.")
        async with self._editing:
            await self._library.delete_playlist(guide.playlist_id)
            await asyncio.to_thread(self._store.delete, guide.guide_id)
        return {"deleted": True}

    # the work

    def _check_idle(self) -> None:
        """Refuse to start when other work goes on."""
        if self._job and self._job.active:
            raise ActionUnavailable("Wait until the work on the other article is done.")

    def _start(self, job: Job, work: Awaitable[Guide]) -> dict[str, Any]:
        """Start work that takes a while, which the page follows through the job."""
        self._job = job
        self._task = self.mass.create_task(
            self._run(job, work), task_name="test_track_notes_job", eager_start=False
        )
        return {"started": True}

    async def _run(self, job: Job, work: Awaitable[Guide]) -> None:
        """Do the work, and keep in the job how it goes."""
        try:
            guide = await work
        except asyncio.CancelledError:
            job.stage = "cancelled"
            raise
        except MusicAssistantError as err:
            job.blocked = isinstance(err, ArticleBlockedError)
            job.error = str(err)
            job.stage = "failed"
            self.logger.warning("Work on %s failed: %s", job.title, err)
        except Exception:
            job.error = "Something went wrong. The log of Music Assistant has the details."
            job.stage = "failed"
            self.logger.exception("Work on %s failed", job.title)
        else:
            job.guide_id = guide.guide_id
            job.stage = "done"

    async def _find_all(self, job: Job, songs: Sequence[ArticleTrack]) -> list[NotedTrack]:
        """Return the songs with the best copies the music sources have."""
        job.stage, job.done, job.total = "matching", 0, len(songs)
        lossless = not self.config.get_value(CONF_ALLOW_LOSSY)
        found: list[NotedTrack] = []
        # one by one, to go easy on the music services
        for song in songs:
            found.append(await self._library.find(song, lossless=lossless))
            job.done += 1
        return found

    async def _update(self, job: Job, guide: Guide) -> Guide:
        """Look all songs of a guide up again, and make its playlist of what was found."""
        found = await self._find_all(
            job,
            [
                ArticleTrack(song.title, song.artist, song.tests, song.listen_for, song.area)
                for song in guide.tracks
            ],
        )
        job.stage, job.done, job.total = "playlist", 0, 0
        async with self._editing:
            old = await self._library.get_playlist(guide.playlist_id, "builtin")
            name = old.name if old else guide.title
            playlist_id, warning = None, ""
            if any(song.uri for song in found):
                playlist_id, warning = await self._library.create_playlist(name, found)
            # only once the new one is there
            await self._library.delete_playlist(guide.playlist_id)
            for song, known in zip(found, guide.tracks, strict=True):
                song.impression = known.impression
            guide.tracks, guide.playlist_id = found, playlist_id
            if warning:
                guide.warnings.append(warning)
            self._now.clear()
            await asyncio.to_thread(self._store.save, guide)
        job.message = f"{sum(map(self._is_playable, found))} of {len(found)} songs found."
        return guide

    async def _save_songs(
        self, guide: Guide, service: MusicProvider, playlist_id: str, songs: dict[int, str]
    ) -> SavedPlaylist:
        """Save songs to a playlist of the user, or to that of the guide when none is given."""
        instance = service.instance_id
        if playlist_id:
            saved = await self._library.save_to_playlist(guide, instance, playlist_id, songs)
        else:
            saved = await self._library.save_to_service(guide, instance, songs)
        await asyncio.to_thread(self._store.save, guide)
        return saved

    async def _save_all(
        self, job: Job, guide: Guide, service: MusicProvider, playlist_id: str
    ) -> Guide:
        """Save all songs of a guide to a playlist at a streaming service."""
        job.stage, job.total = "matching", len(guide.tracks)
        async with self._editing:
            uris: dict[int, str] = {}
            missing: list[str] = []
            for index, song in enumerate(guide.tracks):
                if uri := await self._library.find_at_service(song, service.instance_id):
                    uris[index] = uri
                else:
                    missing.append(song.title)
                job.done += 1
            if not uris:
                raise InvalidDataError(f"{service.name} has none of these songs.")
            job.stage, job.done, job.total = "saving", 0, 0
            await self._save_songs(guide, service, playlist_id, uris)
        name = service.name
        job.message = f"{len(uris)} of {len(guide.tracks)} songs are in your {name} playlist."
        if missing:
            job.message += f" Not on {name}: {', '.join(missing)}."
        return guide

    async def _build(self, job: Job, request: _Request) -> Guide:
        """Read the article, find its songs and make the playlist."""
        if request.text.strip():
            article = await asyncio.to_thread(parse_text, request.text, request.title)
        else:
            assert request.url is not None
            async with open_session() as session:
                article = await fetch_article(session, request.url)
        links = [asdict(link) for link in article.links if link.url != request.url]
        job.title = article.title
        warnings: list[str] = []
        listed = await self._extract(job, article, request.engine, warnings)
        if not listed:
            job.links = links
            raise InvalidDataError(
                "This page names no songs, but it links to lists that may. Pick one below."
                if links
                else "The AI found no songs in this article. It may only name albums or "
                "equipment. If you do see songs in it, "
                + ("try another AI." if request.text.strip() else "paste its text instead.")
            )
        tracks = await self._find_all(job, listed)
        guide = Guide(
            guide_id=uuid.uuid4().hex,
            title=article.title,
            url=request.url,
            created=datetime.now(UTC).isoformat(timespec="seconds"),
            tracks=tracks,
            warnings=warnings,
            engine=request.engine,
            engine_name=request.engine_name,
            links=links,
            site=article.site,
            author=article.author,
        )
        job.stage, job.done, job.total = "playlist", 0, 0
        if any(track.uri for track in tracks):
            name = guide.title
            # a second playlist of an article tells whose notes it goes with
            if guide.url and any(other.url == guide.url for other in self._store.guides.values()):
                name = f"{name} ({guide.engine_name.rpartition(' | ')[2]})"
            guide.playlist_id, warning = await self._library.create_playlist(name, tracks)
            if warning:
                warnings.append(warning)
        else:
            warnings.append(
                "None of the songs is in your music sources in a quality you allow, so there is "
                "no playlist."
            )
        await asyncio.to_thread(self._store.save, guide)
        return guide

    async def _extract(
        self, job: Job, article: Article, engine: str, warnings: list[str]
    ) -> list[ArticleTrack]:
        """Return the songs the AI engine finds in the article."""
        parts = split_article(article)
        job.stage, job.done, job.total = "extracting", 0, len(parts)
        found: list[list[ArticleTrack]] = []
        unread = 0
        for number, text in enumerate(parts, start=1):
            prompt = build_prompt(article.title[:200], text, number, len(parts))
            try:
                found.append(
                    await self._engines.ask(engine, prompt, partial(parse_reply, text=text))
                )
            except EngineOnHoldError as err:
                # never on with the next part: the engine is to be left alone
                if not any(found):
                    raise
                warnings.append(
                    f"{err} Only the first {number - 1} of the {len(parts)} parts of this article "
                    "were read, so songs are missing. Delete these notes to make them again."
                )
                break
            except InvalidDataError:
                # the engine works and only this reply was no use
                unread += 1
            job.done = number
        if unread == len(parts):
            raise InvalidDataError("The AI engine did not answer in a way that can be used.")
        if unread:
            warnings.append(
                f"The AI engine could not read {unread} of the {len(parts)} parts of this "
                "article, so songs may be missing."
            )
        return merge_tracks(found)

    # helpers

    def _can_pick_engine(self) -> bool:
        """Return whether the user may see, and so pick, the AI engines of the server."""
        user = get_current_user()
        return user is not None and has_scope(user, Scope.CONFIG_CORE_READ)

    async def _get_engine(self, picked: str = "") -> AIEngine | None:
        """
        Return the AI engine to use.

        :param picked: The engine the user picked for this article, else the one of the settings,
            which can be the default engine of Music Assistant.
        """
        if picked and self._can_pick_engine():
            return await resolve_ai_engine(self.mass, picked)
        return await resolve_ai_engine_setting(self.mass, self.config.get_value(CONF_AI_ENGINE))

    def _is_playable(self, song: NotedTrack) -> bool:
        """Return whether a song was found in a quality the settings allow."""
        return song.uri is not None and (
            song.lossless or bool(self.config.get_value(CONF_ALLOW_LOSSY))
        )

    def _get_index(self, guide: Guide, values: dict[str, Any]) -> int:
        """Return which song of a guide a request names."""
        index = values.get("index", 0)
        if (
            isinstance(index, bool)
            or not isinstance(index, int)
            or not 0 <= index < len(guide.tracks)
        ):
            raise InvalidDataError("There is no such song.")
        return index

    def _get_guide(self, values: dict[str, Any]) -> Guide:
        """Return the guide a request names."""
        if guide := self._store.guides.get(str(values.get("id"))):
            return guide
        raise MediaNotFoundError("These notes no longer exist.")

    def _get_service(self, values: dict[str, Any]) -> MusicProvider:
        """Return the streaming service a request names."""
        for service in self._library.get_services():
            if service.instance_id == values.get("service"):
                return service
        raise InvalidDataError("Choose a streaming service.")

    def _require(self, scope: Scope) -> None:
        """Refuse a user who may not do this; the page itself only needs to read the library."""
        user = get_current_user()
        if user is None or not has_scope(user, scope):
            raise InsufficientPermissions("Your account may not do this.")


def _find_note(
    guides: Sequence[Guide], track: Track, *, noted_only: bool = False
) -> tuple[Guide, int] | None:
    """
    Return the first guide that holds a track, and which of its songs it is.

    Compares the names of all songs in the worst case, so it runs in a thread.

    :param guides: The guides, in the order to look in.
    :param track: The track.
    :param noted_only: Leave out songs without a note.
    """
    for guide in guides:
        songs = [
            (index, song)
            for index, song in enumerate(guide.tracks)
            if song.uri is not None and (song.listen_for or not noted_only)
        ]
        for index, song in songs:
            if is_same(song, track):
                return guide, index
        for index, song in songs:
            # the same song from another music source
            if title_matches(song.title, track.name) and artist_matches(song.artist, track.artists):
                return guide, index
    return None


async def _read_body(request: web.Request) -> dict[str, Any]:
    """Return the JSON object a request posts."""
    if (request.content_length or 0) > MAX_BODY_CHARS * 4:
        raise InvalidDataError("That text is too long.")
    try:
        body = await request.json()
    except ValueError as err:
        raise InvalidDataError("That request can not be read.") from err
    except web.HTTPRequestEntityTooLarge as err:
        raise InvalidDataError("That text is too long.") from err
    if not isinstance(body, dict) or len(str(body.get("text") or "")) > MAX_BODY_CHARS:
        raise InvalidDataError("That text is too long.")
    return body
