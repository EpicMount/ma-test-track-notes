"""Controls the player the user picked on the page, and tells what it plays."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.enums import PlaybackState, PlayerFeature, QueueOption, RepeatMode
from music_assistant_models.errors import InvalidDataError
from music_assistant_models.media_items import Track

from music_assistant.constants import (
    CONF_VALUE_DISABLED,
    CONF_VALUE_ENABLED,
    CONF_VOLUME_NORMALIZATION,
)

from .chain import describe_chain
from .matching import is_lossless, quality_label

if TYPE_CHECKING:
    from collections.abc import Sequence

    from music_assistant_models.player import Player as PlayerState
    from music_assistant_models.player_queue import PlayerQueue
    from music_assistant_models.streamdetails import StreamDetails

    from music_assistant.mass import MusicAssistant

    from .store import NotedTrack

QUEUE_ACTIONS: Final = frozenset({"play_pause", "next", "previous", "seek", "repeat"})
# who measures peaks, best first
PEAK_SOURCES: Final = ("loudness_analysis", "sonic_analysis")
VOLUME_ACTIONS: Final = frozenset({"volume", "mute"})


class Playback:
    """Plays songs on the players the current user may see."""

    def __init__(self, mass: MusicAssistant) -> None:
        """
        Initialize.

        :param mass: The Music Assistant instance.
        """
        self.mass = mass
        # of the song that was asked for last
        self._peak: tuple[tuple[str, str], float] | None = None

    def get_players(self) -> list[PlayerState]:
        """Return the players the current user may play on, by name."""
        players = [
            player.state
            for player in self.mass.players.all_players(return_unavailable=False)
            if self.mass.player_queues.get(player.player_id) is not None
        ]
        return sorted(players, key=lambda player: player.name.casefold())

    def get_player(self, player_id: str) -> PlayerState:
        """
        Return a player the current user may play on.

        :param player_id: The player.
        :raises InvalidDataError: There is no such player for this user.
        """
        for player in self.get_players():
            if player.player_id == player_id:
                return player
        raise InvalidDataError("Choose a player first.")

    def get_track(self, player_id: str) -> Track | None:
        """
        Return the track that plays or is paused on a player.

        :param player_id: The player.
        """
        queue = self._get_queue(player_id)
        if queue.current_item is None or queue.state == PlaybackState.IDLE:
            return None
        item = queue.current_item.media_item
        return item if isinstance(item, Track) else None

    async def describe(self, player_id: str) -> dict[str, Any]:
        """
        Return the state of a player, as the page shows it.

        :param player_id: The player.
        """
        player = self.get_player(player_id)
        queue = self._get_queue(player_id)
        item = queue.current_item
        audio = item.streamdetails.audio_format if item and item.streamdetails else None
        grouped = len(player.group_members) > 1
        features = player.supported_features
        return {
            "playing": queue.state == PlaybackState.PLAYING,
            "active": item is not None and queue.state != PlaybackState.IDLE,
            "name": item.name if item else "",
            "elapsed": max(0, round(queue.corrected_elapsed_time, 1)) if item else 0,
            "duration": (item.duration if item else None) or 0,
            "repeat": queue.repeat_mode == RepeatMode.ONE,
            "volume": (player.group_volume if grouped else player.volume_level),
            "muted": bool(player.group_volume_muted if grouped else player.volume_muted),
            "can_volume": grouped or PlayerFeature.VOLUME_SET in features,
            "can_mute": grouped or PlayerFeature.VOLUME_MUTE in features,
            # what the music source really delivers, which can be less than it promised
            "quality": quality_label(audio) if audio else "",
            "lossless": is_lossless(audio) if audio and quality_label(audio) else None,
            "chain": await self._describe_chain(player_id, item.streamdetails if item else None),
        }

    async def _describe_chain(
        self, player_id: str, details: StreamDetails | None
    ) -> dict[str, Any] | None:
        """Return what happens to the audio on its way to a player, None when nothing plays."""
        if details is None:
            return None
        provider = self.mass.get_provider(details.provider)

        def get_name(output_id: str) -> str:
            player = self.mass.players.get_player(output_id)
            return player.state.name if player else output_id

        return describe_chain(
            details,
            player_id,
            source=provider.name if provider else details.provider,
            levelling=self.mass.config.get_effective_player_queue_config_value(
                details.queue_id or player_id, CONF_VOLUME_NORMALIZATION, CONF_VALUE_ENABLED
            )
            != CONF_VALUE_DISABLED,
            peak=await self._get_peak(details),
            presets={
                preset.preset_id: preset.name
                for preset in await self.mass.config.get_dsp_presets()
                if preset.preset_id
            },
            get_name=get_name,
        )

    async def _get_peak(self, details: StreamDetails) -> float | None:
        """Return the true peak of a song in dB, None when the server has not measured it."""
        key = (details.provider, details.item_id)
        if self._peak is None or self._peak[0] != key:
            analysis = await self.mass.streams.audio_analysis.get_audio_analysis(
                details.item_id, details.provider, details.media_type, PEAK_SOURCES
            )
            if analysis is None or analysis.true_peak is None:
                return None
            # the page asks every few seconds
            self._peak = (key, analysis.true_peak)
        return self._peak[1]

    async def control(self, player_id: str, action: str, value: object) -> None:
        """
        Carry out a transport or volume command.

        :param player_id: The player.
        :param action: One of the actions above.
        :param value: The position in seconds, the volume in percent, or on or off.
        """
        player = self.get_player(player_id)
        queues, queue_id = self.mass.player_queues, self._get_queue(player_id).queue_id
        grouped = len(player.group_members) > 1
        match action:
            case "play_pause":
                await queues.play_pause(queue_id)
            case "next":
                await queues.next(queue_id)
            case "previous":
                await queues.previous(queue_id)
            case "seek":
                await queues.seek(queue_id, max(0, _number(value)))
            case "repeat":
                await queues.set_repeat(queue_id, RepeatMode.ONE if value else RepeatMode.OFF)
            case "volume" if grouped:
                await self.mass.players.cmd_group_volume(
                    player_id, min(100, max(0, _number(value)))
                )
            case "volume":
                await self.mass.players.cmd_volume_set(player_id, min(100, max(0, _number(value))))
            case "mute" if grouped:
                await self.mass.players.cmd_group_volume_mute(player_id, bool(value))
            case "mute":
                await self.mass.players.cmd_volume_mute(player_id, bool(value))
            case _:
                raise InvalidDataError("There is no such command.")

    async def play(
        self, player_id: str, songs: Sequence[NotedTrack], start: int, position: int = 0
    ) -> None:
        """
        Play songs from one of them on, with the others before and after it in the queue.

        :param player_id: The player.
        :param songs: The songs, each with an address.
        :param start: Which of the songs to start with.
        :param position: The second to start it at.
        """
        self.get_player(player_id)
        queues, queue_id = self.mass.player_queues, self._get_queue(player_id).queue_id
        if not self._holds(queue_id, songs):
            uris = [song.uri for song in songs if song.uri]
            if start == 0 and position == 0:
                await queues.play_media(
                    queue_id, list(uris), option=QueueOption.REPLACE, shuffle=False
                )
                return
            # loaded without a start, or the first song would be heard for a moment
            queues.clear(queue_id)
            await queues.play_media(queue_id, list(uris), option=QueueOption.ADD, shuffle=False)
        # the queue leaves out songs it can not play, so the place in it can differ
        for index, item in enumerate(queues.items(queue_id)):
            if isinstance(item.media_item, Track) and is_same(songs[start], item.media_item):
                await queues.play_index(queue_id, index, position)
                return
        raise InvalidDataError("Music Assistant can not play this song right now.")

    def _holds(self, queue_id: str, songs: Sequence[NotedTrack]) -> bool:
        """Return whether a queue holds exactly these songs already, in this order."""
        items = self.mass.player_queues.items(queue_id)
        return len(items) == len(songs) and all(
            isinstance(item.media_item, Track) and is_same(song, item.media_item)
            for song, item in zip(songs, items, strict=True)
        )

    def _get_queue(self, player_id: str) -> PlayerQueue:
        """Return the queue that a player plays from, which is another one in a group."""
        queues = self.mass.player_queues
        if queue := queues.get_active_queue(player_id) or queues.get(player_id):
            return queue
        raise InvalidDataError("This player is not available.")


def track_ids(track: Track) -> set[str]:
    """Return the ids of a track at its music sources and in the library."""
    ids = {f"{mapping.provider_instance}:{mapping.item_id}" for mapping in track.provider_mappings}
    return ids | {f"{track.provider}:{track.item_id}"}


def is_same(song: NotedTrack, track: Track) -> bool:
    """Return whether a song of a guide was found as this very track."""
    return not track_ids(track).isdisjoint(song.ids)


def _number(value: object) -> int:
    """Return a number of a request."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise InvalidDataError("That is not a number.")
    return round(value)
