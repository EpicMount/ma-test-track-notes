"""Finds songs in the music sources of the user, and keeps playlists of them."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Final

from music_assistant_models.enums import MediaType, ProviderFeature, TaskStatus
from music_assistant_models.errors import (
    InvalidDataError,
    MediaNotFoundError,
    MusicAssistantError,
    ResourceTemporarilyUnavailable,
)
from music_assistant_models.helpers import create_uri
from music_assistant_models.media_items import Playlist, Track

from .extract import ArticleTrack
from .matching import best_mapping, is_lossless, pick_track, primary_artist, quality_label
from .playback import track_ids
from .store import NotedTrack, SavedPlaylist

if TYPE_CHECKING:
    import logging
    from collections.abc import Sequence

    from music_assistant_models.media_items import ProviderMapping

    from music_assistant.mass import MusicAssistant
    from music_assistant.models.music_provider import MusicProvider

    from .store import Guide

SEARCH_LIMIT: Final = 15
PLAYLIST_TIMEOUT: Final = 600
# services that never have a lossless copy, so they are not even asked
LOSSY_SERVICES: Final = frozenset({"ytmusic", "soundcloud", "apple_music"})
_ACTIVE_TASK: Final = frozenset({TaskStatus.IDLE, TaskStatus.PENDING, TaskStatus.RUNNING})
_FAILED_TASK: Final = frozenset({TaskStatus.FAILED, TaskStatus.CANCELLED})


class PlaylistTimeoutError(ResourceTemporarilyUnavailable):
    """Music Assistant is still at work on a playlist."""


class MusicLibrary:
    """The music sources and playlists of the user."""

    def __init__(self, mass: MusicAssistant, logger: logging.Logger) -> None:
        """
        Initialize.

        :param mass: The Music Assistant instance.
        :param logger: The logger to report failures on.
        """
        self.mass = mass
        self.logger = logger

    async def find(self, song: ArticleTrack, *, lossless: bool) -> NotedTrack:
        """
        Return a song with the best copy the music sources have of it.

        :param song: The song.
        :param lossless: Leave out copies in a lossy or unknown format.
        """
        noted = NotedTrack(song.title, song.artist, song.tests, song.listen_for, area=song.area)
        sources = ["library"] + [
            provider.instance_id
            for provider in self.mass.music.providers
            if provider.available
            and ProviderFeature.SEARCH in provider.supported_features
            and not (lossless and provider.domain in LOSSY_SERVICES)
        ]
        found = await self._search(song.title, song.artist, sources, lossless=lossless)
        if found is None:
            return noted
        track, mapping, noted.same_recording = found
        # this very copy, as the library can hold the track in a lossy format too
        noted.uri = create_uri(MediaType.TRACK, mapping.provider_instance, mapping.item_id)
        version = f" ({track.version})" if track.version else ""
        artists = ", ".join(artist.name for artist in track.artists)
        noted.found_as = f"{artists} \u2013 {track.name}{version}"
        noted.quality = quality_label(mapping.audio_format)
        noted.lossless = is_lossless(mapping.audio_format)
        noted.ids = sorted(track_ids(track))
        noted.album = track.album.name if track.album else ""
        noted.duration = round(track.duration or 0)
        if image := track.image:
            noted.image, noted.image_provider = image.path, image.provider
        return noted

    async def create_playlist(self, name: str, songs: Sequence[NotedTrack]) -> tuple[str, str]:
        """
        Create a playlist in Music Assistant.

        :param name: Its name.
        :param songs: Its songs.
        :return: The id it is kept under, and a warning when not all went well.
        """
        playlist = await self.mass.music.playlists.create_playlist(name)
        warning = ""
        try:
            await self._add(playlist, [song.uri for song in songs if song.uri])
        except PlaylistTimeoutError:
            warning = "Music Assistant is still adding songs to the playlist."
        except MusicAssistantError:
            warning = (
                "Music Assistant could not add the songs to the playlist. You can still play them "
                "from this page."
            )
        return next(iter(playlist.provider_mappings)).item_id, warning

    async def get_playlist(self, playlist_id: str | None, source: str) -> Playlist | None:
        """
        Return a playlist in the library, None when there is none (any more).

        :param playlist_id: The id at its source.
        :param source: The music source that keeps it.
        """
        if not playlist_id:
            return None
        return await self.mass.music.playlists.get_library_item_by_prov_id(playlist_id, source)

    async def delete_playlist(self, playlist_id: str | None) -> None:
        """
        Delete a playlist of Music Assistant, which the user may have done already.

        :param playlist_id: The id it is kept under.
        """
        if playlist := await self.get_playlist(playlist_id, "builtin"):
            await self.mass.music.remove_item_from_library(MediaType.PLAYLIST, playlist.item_id)

    def get_services(self) -> list[MusicProvider]:
        """Return the streaming services of the user that can add songs to a playlist."""
        return [
            provider
            for provider in self.mass.music.providers
            if provider.available
            and provider.is_streaming_provider
            and ProviderFeature.PLAYLIST_TRACKS_EDIT in provider.supported_features
        ]

    @staticmethod
    def can_create(service: MusicProvider) -> bool:
        """
        Return whether Music Assistant can make a new playlist at a streaming service.

        :param service: The service.
        """
        return not service.supported_features.isdisjoint(
            {ProviderFeature.PLAYLIST_CREATE, ProviderFeature.PLAYLIST_CREATE_TRACKS}
        )

    async def get_own_playlists(self, service: str) -> dict[str, str]:
        """
        Return the names of the playlists the user can add songs to, by their id at the service.

        :param service: The instance id of the service.
        """
        playlists = await self.mass.music.playlists.library_items(
            provider=service, order_by="sort_name", summary=False
        )
        return {
            mapping.item_id: playlist.name
            for playlist in playlists
            if playlist.is_editable
            and not playlist.is_dynamic
            and MediaType.TRACK in playlist.supported_mediatypes
            for mapping in playlist.provider_mappings
            if mapping.provider_instance == service
        }

    async def find_at_service(self, song: NotedTrack, service: str) -> str | None:
        """
        Return the address of a song at a streaming service, None when it is not there.

        :param song: The song.
        :param service: The instance id of the service.
        """
        for known in song.ids:
            source, _, item_id = known.partition(":")
            if source == service and item_id:
                return create_uri(MediaType.TRACK, service, item_id)
        # its best copy there, of the recording the article means only
        found = await self._search(song.title, song.artist, [service], lossless=False)
        if found is None or not found[2]:
            return None
        return create_uri(MediaType.TRACK, service, found[1].item_id)

    async def save_to_playlist(
        self, guide: Guide, service: str, playlist_id: str, songs: dict[int, str]
    ) -> SavedPlaylist:
        """
        Add songs to a playlist the user has at a streaming service.

        :param guide: The guide, which keeps what was saved.
        :param service: The instance id of the service.
        :param playlist_id: The id of the playlist at the service.
        :param songs: The address of each song at the service, by its place in the guide.
        :return: What is saved to the playlist now.
        """
        playlist = await self.get_playlist(playlist_id, service)
        if playlist is None or not await self._exists_at_service(playlist_id, service):
            raise InvalidDataError("That playlist is not there any more. Choose another one.")
        if not playlist.is_editable:
            raise InvalidDataError(f"Songs can not be added to {playlist.name}.")
        await self._add(playlist, list(songs.values()))
        saved = guide.saved.setdefault(f"{service}/{playlist_id}", SavedPlaylist(playlist_id))
        saved.url = next(
            (
                mapping.url or ""
                for mapping in playlist.provider_mappings
                if mapping.item_id == playlist_id
            ),
            "",
        )
        saved.songs = sorted({*saved.songs, *songs})
        return saved

    async def save_to_service(
        self, guide: Guide, service: str, songs: dict[int, str]
    ) -> SavedPlaylist:
        """
        Add songs to the playlist of a guide at a streaming service, which is made when needed.

        :param guide: The guide, which keeps what was saved.
        :param service: The instance id of the service.
        :param songs: The address of each song at the service, by its place in the guide.
        :return: What is saved to the playlist now.
        """
        saved = guide.saved.setdefault(service, SavedPlaylist(""))
        playlist = await self.get_playlist(saved.playlist_id, service)
        if playlist and not await self._exists_at_service(saved.playlist_id, service):
            playlist = None
        if playlist is None:
            playlist = await self.mass.music.playlists.create_playlist(
                guide.title,
                provider_instance_or_domain=service,
                strict_provider_instance=True,
            )
            mapping = next(
                mapping
                for mapping in playlist.provider_mappings
                if mapping.provider_instance == service
            )
            saved.playlist_id, saved.url, saved.songs = mapping.item_id, mapping.url or "", []
        await self._add(playlist, list(songs.values()))
        saved.songs = sorted({*saved.songs, *songs})
        return saved

    async def _exists_at_service(self, playlist_id: str, service: str) -> bool:
        """Return whether a playlist still exists, as the library is late to notice when not."""
        for provider in self.get_services():
            if provider.instance_id == service:
                try:
                    await provider.get_playlist(playlist_id)
                except MediaNotFoundError:
                    return False
        return True

    async def _search(
        self, title: str, artist: str, sources: list[str], *, lossless: bool
    ) -> tuple[Track, ProviderMapping, bool] | None:
        """Return the best copy of a song at the given sources, and if it is the right recording."""
        queries = [f"{artist} - {title}"]
        if (first := primary_artist(artist)) != artist:
            queries.append(f"{first} - {title}")
        for query in queries:
            try:
                results = await self.mass.music.search(
                    query, [MediaType.TRACK], SEARCH_LIMIT, providers=sources
                )
            except MusicAssistantError as err:
                self.logger.warning("Could not search for a song: %s", type(err).__name__)
                continue
            candidates = [item for item in results.tracks if isinstance(item, Track)]
            picked = await asyncio.to_thread(
                pick_track, title, artist, candidates, lossless=lossless
            )
            if picked and (mapping := best_mapping(picked[0].provider_mappings, lossless=lossless)):
                return picked[0], mapping, picked[1]
        return None

    async def _add(self, playlist: Playlist, uris: list[str]) -> None:
        """Add songs to a playlist and wait until that is done."""
        task_id = (
            await self.mass.music.playlists.add_playlist_tracks(
                playlist.item_id, list(dict.fromkeys(uris))
            )
        ).id
        try:
            async with asyncio.timeout(PLAYLIST_TIMEOUT):
                # a task has no event to wait for
                while (task := self.mass.tasks.get_task(task_id)).status in _ACTIVE_TASK:  # noqa: ASYNC110
                    await asyncio.sleep(0.25)
        except TimeoutError as err:
            raise PlaylistTimeoutError("The playlist is still being filled.") from err
        if task.status in _FAILED_TASK:
            raise InvalidDataError("The songs could not be added to the playlist.")
