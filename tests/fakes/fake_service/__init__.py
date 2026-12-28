"""A streaming service in memory, with lossless and lossy songs and playlists of the user."""

import wave
from collections.abc import AsyncGenerator
from dataclasses import replace
from pathlib import Path
from typing import Any, override

from music_assistant_models.enums import (
    ContentType,
    ImageType,
    MediaType,
    ProviderFeature,
    StreamType,
)
from music_assistant_models.errors import MediaNotFoundError
from music_assistant_models.media_items import (
    Artist,
    AudioFormat,
    ItemMapping,
    MediaItemImage,
    Playlist,
    ProviderMapping,
    SearchResults,
    Track,
)
from music_assistant_models.streamdetails import StreamDetails

from music_assistant.models.music_provider import MusicProvider

COVER = Path(__file__).with_name("cover.png")
FEATURES = {
    ProviderFeature.SEARCH,
    ProviderFeature.LIBRARY_PLAYLISTS,
    ProviderFeature.PLAYLIST_CREATE,
    ProviderFeature.PLAYLIST_TRACKS_EDIT,
}
DURATION = 240
FLAC = AudioFormat(content_type=ContentType.FLAC, bit_depth=24, sample_rate=96000)
M4A = AudioFormat(content_type=ContentType.M4A, bit_rate=128)
# the songs: id, artist, title, version, format
SONGS = {
    "1": ("The Examples", "Deep River", "", FLAC),
    "2": ("Sample Band", "Glass", "", FLAC),
    "3": ("Mono Mice", "Muddy Water", "", M4A),
    "4": ("Third Act", "Night Air", "Live", FLAC),
}


async def setup(mass: Any, manifest: Any, config: Any) -> FakeService:
    """Initialize the service."""
    return FakeService(mass, manifest, config, FEATURES)


class FakeService(MusicProvider):
    """The service."""

    @override
    async def handle_async_init(self) -> None:
        """Start without playlists."""
        self.playlists: dict[str, tuple[str, list[str]]] = {}
        self.searches: list[str] = []
        # silence, as the server really reads what it plays
        self.audio = Path(self.mass.storage_path) / "silence.wav"
        with wave.open(str(self.audio), "wb") as audio:
            audio.setparams((1, 2, 8000, 0, "NONE", ""))
            audio.writeframes(bytes(2 * 8000 * DURATION))

    @property
    @override
    def is_streaming_provider(self) -> bool:
        """Return that this is a service rather than files of the user."""
        return True

    def _mapping(self, item_id: str, **values: Any) -> set[ProviderMapping]:
        return {
            ProviderMapping(
                item_id=item_id,
                provider_domain=self.domain,
                provider_instance=self.instance_id,
                **values,
            )
        }

    @override
    async def search(
        self, search_query: str, media_types: list[MediaType], limit: int = 5
    ) -> SearchResults:
        """Find songs by artist and title."""
        self.searches.append(search_query)
        found = [
            await self.get_track(item_id)
            for item_id, (artist, title, *_) in SONGS.items()
            if search_query.casefold() == f"{artist} - {title}".casefold()
        ]
        return SearchResults(tracks=found)

    @override
    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Return an artist."""
        return Artist(
            item_id=prov_artist_id,
            provider=self.instance_id,
            name=prov_artist_id,
            provider_mappings=self._mapping(prov_artist_id),
        )

    @override
    async def get_track(self, prov_track_id: str) -> Track:
        """Return a song."""
        if prov_track_id not in SONGS:
            raise MediaNotFoundError(prov_track_id)
        artist, title, version, audio = SONGS[prov_track_id]
        track = Track(
            item_id=prov_track_id,
            provider=self.instance_id,
            name=title,
            version=version,
            duration=DURATION,
            provider_mappings=self._mapping(prov_track_id, audio_format=replace(audio)),
        )
        track.artists.append(
            ItemMapping(
                media_type=MediaType.ARTIST,
                item_id=artist,
                provider=self.instance_id,
                name=artist,
            )
        )
        track.metadata.add_image(
            MediaItemImage(
                type=ImageType.THUMB,
                path=f"cover-{prov_track_id}.png",
                provider=self.instance_id,
                remotely_accessible=False,
            )
        )
        return track

    @override
    async def resolve_image(self, path: str) -> str | bytes:
        """Return a cover."""
        return COVER.read_bytes()

    @override
    async def get_stream_details(self, item_id: str, media_type: MediaType) -> StreamDetails:
        """Return how a song is streamed."""
        return StreamDetails(
            provider=self.instance_id,
            item_id=item_id,
            audio_format=replace(SONGS[item_id][3]),
            media_type=media_type,
            stream_type=StreamType.LOCAL_FILE,
            path=str(self.audio),
            can_seek=True,
            allow_seek=True,
            duration=DURATION,
        )

    @override
    async def create_playlist(self, name: str, media_types: set[MediaType]) -> Playlist:
        """Create a playlist."""
        item_id = f"list{len(self.playlists) + 1}"
        self.playlists[item_id] = (name, [])
        return await self.get_playlist(item_id)

    @override
    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Return a playlist."""
        if prov_playlist_id not in self.playlists:
            raise MediaNotFoundError(prov_playlist_id)
        return Playlist(
            item_id=prov_playlist_id,
            provider=self.instance_id,
            name=self.playlists[prov_playlist_id][0],
            owner="me",
            is_editable=True,
            provider_mappings=self._mapping(
                prov_playlist_id, url=f"https://service.example/playlist/{prov_playlist_id}"
            ),
        )

    @override
    async def get_library_playlists(self) -> AsyncGenerator[Playlist]:
        """Return the playlists of the user."""
        for item_id in list(self.playlists):
            yield await self.get_playlist(item_id)

    @override
    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Return the songs of a playlist."""
        if page:
            return []
        return [await self.get_track(song) for song in self.playlists[prov_playlist_id][1]]

    @override
    async def add_playlist_tracks(self, prov_playlist_id: str, prov_track_ids: list[str]) -> None:
        """Add songs to a playlist."""
        self.playlists[prov_playlist_id][1].extend(prov_track_ids)
