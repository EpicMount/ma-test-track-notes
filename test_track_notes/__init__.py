"""
Test Track Notes: a playlist and listening notes out of an article about test tracks.

The user gives the address of an article on Headphonesty, or pastes the text of any article. The
AI engine of the server lists the songs in it and what to listen for in each, the plugin finds
them in the music sources of the user and puts them in a playlist. Its page shows the notes next
to the songs and follows along with what plays.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, override

from aiohttp import web
from music_assistant_models.auth import Scope
from music_assistant_models.config_entries import ConfigActionResult
from music_assistant_models.enums import MediaType, PlaybackState, QueueOption, TaskStatus
from music_assistant_models.errors import (
    ActionUnavailable,
    InsufficientPermissions,
    InvalidDataError,
    MediaNotFoundError,
    MusicAssistantError,
    ResourceTemporarilyUnavailable,
)
from music_assistant_models.media_items import Playlist, Track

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
    parse_text,
    split_article,
)
from .extract import ArticleTrack, build_prompt, merge_tracks, parse_reply
from .matching import artist_matches, pick_track, primary_artist, quality_label, title_matches
from .store import Guide, GuideStore, NotedTrack

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ConfigEntry, ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType
    from music_assistant.models.plugin import AIEngine

CONF_AI_ENGINE: Final = "ai_engine"
# seconds the engine gets for one part of an article
ENGINE_TIMEOUT: Final = 180
# seconds between the attempts at one part, when the engine does not ask for a longer wait
RETRY_WAIT: Final = 5
SEARCH_LIMIT: Final = 15
PLAYLIST_TIMEOUT: Final = 600
MAX_BODY_CHARS: Final = 400_000
_ACTIVE_TASK: Final = frozenset({TaskStatus.IDLE, TaskStatus.PENDING, TaskStatus.RUNNING})
_FAILED_TASK: Final = frozenset({TaskStatus.FAILED, TaskStatus.CANCELLED})


@dataclass
class Job:
    """The article being worked on, as the page shows it."""

    title: str
    # reading, extracting, matching, playlist, done, failed or cancelled
    stage: str = "reading"
    done: int = 0
    total: int = 0
    error: str = ""
    # the site refused to give the page, so the page offers to paste the text
    blocked: bool = False
    guide_id: str | None = None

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
    _page: str
    _job: Job | None = None
    _task: asyncio.Task[None] | None = None

    @override
    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return the picker of the AI engine."""
        return await create_ai_engine_config_entries(self.mass, CONF_AI_ENGINE)

    @override
    async def handle_async_init(self) -> None:
        """Read the guides and the page."""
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
        notes = [
            track.listen_for
            for guide in self._store.guides.values()
            for track in guide.tracks
            if track.listen_for and isinstance(item, Track) and _is_track(track, item)
        ]
        if not notes:
            return ConfigActionResult(
                message="None of your articles has a note about this track.",
                translation_key="no_notes",
            )
        # the newest article last, which says it best
        return ConfigActionResult(message=notes[-1])

    @override
    async def handle_page_request(self, request: web.Request, path: str) -> web.StreamResponse:
        """
        Serve the page and what it asks for.

        :param request: The request.
        :param path: The path below the page.
        """
        if path == "" and request.method == "GET":
            return web.Response(text=self._page, content_type="text/html")
        handlers = {
            ("GET", "api/state"): self._answer_state,
            ("GET", "api/guide"): self._answer_guide,
            ("GET", "api/now"): self._answer_now,
            ("POST", "api/build"): self._answer_build,
            ("POST", "api/cancel"): self._answer_cancel,
            ("POST", "api/play"): self._answer_play,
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
            "engine": engine.uid if engine else None,
            # the user can only pick what the server lets this user see
            "engines": [
                {"id": info["uid"], "name": info["name"]}
                for info in await list_engines(self.mass, EngineKind.TEXT)
                if self._can_pick_engine() or (engine and info["uid"] == engine.uid)
            ],
            "job": asdict(self._job) if self._job else None,
            "players": [
                {"id": player.player_id, "name": player.state.name}
                for player in sorted(
                    self.mass.players.all_players(return_unavailable=False),
                    key=lambda player: player.state.name.casefold(),
                )
                if self.mass.player_queues.get(player.player_id) is not None
            ],
            "guides": [
                {
                    "id": guide.guide_id,
                    "title": guide.title,
                    "url": guide.url,
                    "created": guide.created,
                    "engine_name": guide.engine_name,
                    "total": len(guide.tracks),
                    "found": sum(track.uri is not None for track in guide.tracks),
                }
                for guide in reversed(self._store.guides.values())
            ],
        }

    async def _answer_guide(self, values: dict[str, Any]) -> dict[str, Any]:
        """Return a guide with its notes."""
        guide = self._get_guide(values)
        result = asdict(guide)
        for track in result["tracks"]:
            del track["ids"]
        playlist = await self._get_playlist(guide)
        result["playlist_uri"] = playlist.uri if playlist else ""
        return result

    async def _answer_now(self, values: dict[str, Any]) -> dict[str, Any]:
        """Return which song of which guide plays on a player the user may see."""
        player_id = values.get("player_id")
        visible = {player.player_id for player in self.mass.players.all_players()}
        nothing: dict[str, Any] = {"guide_id": None, "index": None, "playing": False}
        if player_id not in visible:
            return nothing
        queue = self.mass.player_queues.get_active_queue(str(player_id))
        if queue is None or queue.state == PlaybackState.IDLE or queue.current_item is None:
            return nothing
        item = queue.current_item.media_item
        if not isinstance(item, Track):
            return nothing
        guides = list(reversed(self._store.guides.values()))
        # the guide the user looks at comes first, as two articles can name the same song
        guides.sort(key=lambda guide: guide.guide_id != values.get("id"))
        for guide in guides:
            for index, track in enumerate(guide.tracks):
                if _is_track(track, item):
                    return {
                        "guide_id": guide.guide_id,
                        "index": index,
                        "playing": queue.state == PlaybackState.PLAYING,
                    }
        return nothing

    async def _answer_build(self, values: dict[str, Any]) -> dict[str, Any]:
        """Start to make a playlist of an article."""
        self._require(Scope.LIBRARY_WRITE)
        if self._job and self._job.active:
            raise ActionUnavailable("Another article is still being read.")
        text, title = str(values.get("text") or ""), str(values.get("title") or "")[:200]
        address = str(values.get("url") or "").strip()
        # the address of a pasted article is only kept as a link when it is on Headphonesty
        url = check_url(address) if address else None
        if not url and not text.strip():
            raise InvalidDataError("Give the address of an article, or paste its text.")
        if text.strip() and not title.strip():
            raise InvalidDataError("Give the playlist a name.")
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
        self._job = Job(title=title or url or "Pasted article")
        self._task = self.mass.create_task(
            self._run(
                self._job, _Request(engine.uid, engine_display_name(engine), url, text, title)
            ),
            task_name="test_track_notes_build",
            eager_start=False,
        )
        return {"started": True}

    async def _answer_cancel(self, _values: dict[str, Any]) -> dict[str, Any]:
        """Stop the work under way."""
        self._require(Scope.LIBRARY_WRITE)
        if self._job and self._job.stage == "playlist":
            raise ActionUnavailable("The playlist is almost done. You can delete it afterwards.")
        if self._task and not self._task.done():
            self._task.cancel()
        return {"cancelled": True}

    async def _answer_play(self, values: dict[str, Any]) -> dict[str, Any]:
        """Play a guide from one of its songs on."""
        self._require(Scope.QUEUES_CONTROL)
        guide = self._get_guide(values)
        index = values.get("index", 0)
        if not isinstance(index, int) or not 0 <= index < len(guide.tracks):
            raise InvalidDataError("There is no such song.")
        player_id = str(values.get("player_id") or "")
        if self.mass.player_queues.get(player_id) is None:
            raise InvalidDataError("Pick a player first.")
        uris = [track.uri for track in guide.tracks[index:] if track.uri]
        if not uris:
            raise InvalidDataError("None of these songs is in your music sources.")
        # the queue refuses a player this user may not use
        await self.mass.player_queues.play_media(
            player_id, list(uris), option=QueueOption.REPLACE, shuffle=False
        )
        return {"playing": len(uris)}

    async def _answer_delete(self, values: dict[str, Any]) -> dict[str, Any]:
        """Delete a guide and its playlist."""
        self._require(Scope.LIBRARY_WRITE)
        guide = self._get_guide(values)
        # the user may have deleted the playlist already
        if playlist := await self._get_playlist(guide):
            await self.mass.music.remove_item_from_library(MediaType.PLAYLIST, playlist.item_id)
        await asyncio.to_thread(self._store.delete, guide.guide_id)
        return {"deleted": True}

    # the work

    async def _run(self, job: Job, request: _Request) -> None:
        """Make a playlist of an article, and keep in the job how it goes."""
        try:
            guide = await self._build(job, request)
        except asyncio.CancelledError:
            job.stage = "cancelled"
            raise
        except MusicAssistantError as err:
            job.blocked = isinstance(err, ArticleBlockedError)
            job.error = str(err)
            job.stage = "failed"
            self.logger.warning("Could not make a playlist of %s: %s", job.title, err)
        except Exception:
            job.error = "Something went wrong. The log of Music Assistant has the details."
            job.stage = "failed"
            self.logger.exception("Could not make a playlist of %s", job.title)
        else:
            job.guide_id = guide.guide_id
            job.stage = "done"

    async def _build(self, job: Job, request: _Request) -> Guide:
        """Read the article, find its songs and make the playlist."""
        if request.text.strip():
            article = await asyncio.to_thread(parse_text, request.text, request.title)
        else:
            assert request.url is not None
            article = await fetch_article(self.mass.http_session, request.url)
        job.title = article.title
        warnings: list[str] = []
        listed = await self._extract(job, article, request.engine, warnings)
        if not listed:
            raise InvalidDataError(
                "No test tracks were found in this article. If the page looked different than "
                "usual, paste the text of the article instead."
            )
        job.stage, job.done, job.total = "matching", 0, len(listed)
        tracks: list[NotedTrack] = []
        # one by one, to go easy on the music services
        for song in listed:
            tracks.append(await self._find(song))
            job.done += 1
        guide = Guide(
            guide_id=uuid.uuid4().hex,
            title=article.title,
            url=request.url,
            created=datetime.now(UTC).isoformat(timespec="seconds"),
            tracks=tracks,
            warnings=warnings,
            engine=request.engine,
            engine_name=request.engine_name,
        )
        job.stage, job.done, job.total = "playlist", 0, 0
        if any(track.uri for track in tracks):
            guide.playlist_id = await self._create_playlist(guide)
        else:
            warnings.append("None of the songs is in your music sources, so there is no playlist.")
        await asyncio.to_thread(self._store.save, guide)
        return guide

    async def _extract(
        self, job: Job, article: Article, engine: str, warnings: list[str]
    ) -> list[ArticleTrack]:
        """Return the songs the AI engine finds in the article."""
        parts = split_article(article)
        job.stage, job.done, job.total = "extracting", 0, len(parts)
        found: list[list[ArticleTrack]] = []
        failed: MusicAssistantError | None = None
        failures = 0
        for number, text in enumerate(parts, start=1):
            prompt = build_prompt(article.title[:200], text, number, len(parts))
            try:
                found.append(await self._ask(engine, prompt, text))
            except ActionUnavailable:
                raise
            except MusicAssistantError as err:
                failed = err
                failures += 1
            job.done = number
        if failed and failures == len(parts):
            raise failed
        if failures:
            warnings.append(
                f"The AI engine could not read {failures} of the {len(parts)} parts of this "
                "article, so songs may be missing."
            )
        return merge_tracks(found)

    async def _ask(self, uid: str, prompt: str, text: str) -> list[ArticleTrack]:
        """Return the songs in one part of the article, trying a second time when that fails."""
        for attempt in range(2):
            engine = await resolve_ai_engine(self.mass, uid)
            if engine is None:
                raise ActionUnavailable("The AI engine is no longer available.")
            try:
                reply = await self._query(engine, prompt)
                return parse_reply(reply, text)
            except ActionUnavailable:
                raise
            except MusicAssistantError as err:
                if attempt:
                    raise
                wait = err.backoff_time if isinstance(err, ResourceTemporarilyUnavailable) else 0
                # a long wait is for the user to decide on
                if wait > ENGINE_TIMEOUT:
                    raise
                await asyncio.sleep(max(wait, RETRY_WAIT))
        raise AssertionError  # the second attempt returns or raises

    async def _query(self, engine: AIEngine, prompt: str) -> str:
        """Return the reply of the AI engine to a prompt."""
        # Music Assistant 2.12 and later share out the calls to an engine: a background call
        # waits for its turn where an article has more parts than fit in a minute
        if query := getattr(self.mass.ai, "query_text_engine", None):
            return str(await query(prompt, timeout=ENGINE_TIMEOUT, engine=engine, background=True))
        try:
            async with asyncio.timeout(ENGINE_TIMEOUT):
                return await engine.provider.ai_query(prompt, engine_id=engine.id)
        except MusicAssistantError:
            raise
        except TimeoutError as err:
            raise ResourceTemporarilyUnavailable("The AI engine did not reply in time.") from err
        # the engine is another plugin, which can fail in any way
        except Exception as err:
            self.logger.warning("The AI engine failed: %s", type(err).__name__)
            raise ResourceTemporarilyUnavailable("The AI engine could not answer.") from err

    async def _find(self, song: ArticleTrack) -> NotedTrack:
        """Return a song with the best track the music sources have for it."""
        noted = NotedTrack(song.title, song.artist, song.tests, song.listen_for)
        queries = [f"{song.artist} - {song.title}"]
        if (first := primary_artist(song.artist)) != song.artist:
            queries.append(f"{first} - {song.title}")
        for query in queries:
            try:
                results = await self.mass.music.search(query, [MediaType.TRACK], SEARCH_LIMIT)
            except MusicAssistantError as err:
                self.logger.warning("Could not search for a song: %s", type(err).__name__)
                continue
            candidates = [item for item in results.tracks if isinstance(item, Track)]
            if (picked := pick_track(song.title, song.artist, candidates)) is None:
                continue
            track, noted.same_recording = picked
            noted.uri = track.uri
            artists = ", ".join(artist.name for artist in track.artists)
            version = f" ({track.version})" if track.version else ""
            noted.found_as = f"{artists} \u2013 {track.name}{version}"
            noted.quality = quality_label(track.provider_mappings)
            noted.ids = sorted(_track_ids(track))
            break
        return noted

    async def _create_playlist(self, guide: Guide) -> str:
        """Create the playlist of a guide in Music Assistant and return the id it is kept under."""
        name = guide.title
        # a second playlist of an article tells whose notes it goes with
        if guide.url and any(other.url == guide.url for other in self._store.guides.values()):
            name = f"{name} ({guide.engine_name.rpartition(' | ')[2]})"
        playlist = await self.mass.music.playlists.create_playlist(name)
        uris = list(dict.fromkeys(track.uri for track in guide.tracks if track.uri))
        task_id = (await self.mass.music.playlists.add_playlist_tracks(playlist.item_id, uris)).id
        try:
            async with asyncio.timeout(PLAYLIST_TIMEOUT):
                # a task has no event to wait for
                while (task := self.mass.tasks.get_task(task_id)).status in _ACTIVE_TASK:  # noqa: ASYNC110
                    await asyncio.sleep(0.25)
        except TimeoutError:
            guide.warnings.append("Music Assistant is still adding songs to the playlist.")
        else:
            if task.status in _FAILED_TASK:
                guide.warnings.append(
                    "Music Assistant could not add the songs to the playlist. You can still "
                    "play them from this page."
                )
        return next(iter(playlist.provider_mappings)).item_id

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

    async def _get_playlist(self, guide: Guide) -> Playlist | None:
        """Return the playlist of a guide in the library, None when there is none (any more)."""
        if guide.playlist_id is None:
            return None
        return await self.mass.music.playlists.get_library_item_by_prov_id(
            guide.playlist_id, "builtin"
        )

    def _get_guide(self, values: dict[str, Any]) -> Guide:
        """Return the guide a request names."""
        if guide := self._store.guides.get(str(values.get("id"))):
            return guide
        raise MediaNotFoundError("These notes no longer exist.")

    def _require(self, scope: Scope) -> None:
        """Refuse a user who may not do this; the page itself only needs to read the library."""
        user = get_current_user()
        if user is None or not has_scope(user, scope):
            raise InsufficientPermissions("Your account may not do this.")


def _track_ids(track: Track) -> set[str]:
    """Return the ids of a track at its music sources and in the library."""
    ids = {f"{mapping.provider_instance}:{mapping.item_id}" for mapping in track.provider_mappings}
    return ids | {f"{track.provider}:{track.item_id}"}


def _is_track(noted: NotedTrack, track: Track) -> bool:
    """Return whether a song of a guide is this track."""
    if noted.uri is None:
        return False
    if _track_ids(track) & set(noted.ids):
        return True
    # the same song from another music source
    return title_matches(noted.title, track.name) and artist_matches(noted.artist, track.artists)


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
