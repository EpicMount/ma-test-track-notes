"""Estimates how close the peaks of a song come to clipping before it goes to the player."""

from __future__ import annotations

from dataclasses import dataclass, field
from math import log10
from typing import TYPE_CHECKING, Final

from music_assistant_models.dsp import (
    AudioChannel,
    BalanceFilter,
    DSPState,
    GainFilter,
    HighLowPassFilter,
    ParametricEQBand,
    ParametricEQBandType,
    ParametricEQFilter,
    SafetyLimiterFilter,
    ToneControlFilter,
)
from music_assistant_models.enums import VolumeNormalizationMode

from music_assistant.controllers.streams.constants import NORMALIZATION_LIMITER_CEILING_DB

if TYPE_CHECKING:
    from music_assistant_models.audio_processing import AudioDSPDetails, AudioNormalizationDetails
    from music_assistant_models.dsp import DSPFilter

# 10 Hz to 24 kHz, 24 to an octave
_FREQUENCIES: Final = [10 * 2 ** (step / 24) for step in range(270)]
# what the server makes of the tone controls
_TONE_Q: Final = 0.5
# filters that add no level, by type as later versions of the server have more of them
_NO_GAIN: Final = frozenset({"balance", "high_low_pass", "speaker_distance"})


@dataclass
class Headroom:
    """The highest level the peaks of a song can have, in dB of full scale."""

    level: float
    # the ceiling of a limiter that had to hold the peaks back
    limited_to: float | None = None
    # what can change the level by an unknown amount
    unknown: list[str] = field(default_factory=list)

    def add(self, gain: float) -> None:
        """
        Raise or lower the level.

        :param gain: The change in dB.
        """
        self.level += gain

    def limit(self, ceiling: float) -> None:
        """
        Hold the level at a ceiling.

        :param ceiling: The ceiling in dB.
        """
        if self.level > ceiling:
            self.level = self.limited_to = ceiling


def estimate(
    peak: float, levels: AudioNormalizationDetails | None, dsp: AudioDSPDetails
) -> Headroom:
    """
    Return the highest level the peaks of a song can have after all processing.

    A boost counts in full, although it only raises the peaks that have its frequency.

    :param peak: The true peak of the song in dB.
    :param levels: The volume levelling of the song.
    :param dsp: The DSP of the player.
    """
    room = Headroom(peak)
    has_dsp = dsp.state == DSPState.ENABLED
    if levels and levels.applied_gain_db is not None:
        room.add(levels.applied_gain_db)
        # the server leaves this to the DSP when there is one
        if not has_dsp and (
            levels.applied_gain_db > 0 or levels.mode == VolumeNormalizationMode.DYNAMIC
        ):
            room.limit(NORMALIZATION_LIMITER_CEILING_DB)
    if not has_dsp:
        return room
    room.add(dsp.input_gain or 0)
    for dsp_filter in dsp.filters:
        _apply(room, dsp_filter)
    room.add(dsp.output_gain or 0)
    # version 2.12 of the server has these beside the filters
    if getattr(dsp, "room_correction_name", None):
        room.unknown.append("room correction")
    if getattr(dsp, "loudness_bass_db", None):
        room.unknown.append("loudness")
    return room


def _apply(room: Headroom, dsp_filter: DSPFilter) -> None:
    """Do to the level what a DSP filter does to it at most."""
    match dsp_filter:
        case GainFilter():
            room.add(dsp_filter.gain)
        case ParametricEQFilter():
            room.add(_highest_gain(dsp_filter))
        case ToneControlFilter():
            room.add(_highest_gain(_as_equalizer(dsp_filter)))
        case SafetyLimiterFilter():
            room.limit(dsp_filter.ceiling)
        case BalanceFilter() | HighLowPassFilter():
            pass
        case _ if dsp_filter.type.value not in _NO_GAIN:
            room.unknown.append(dsp_filter.type.value.replace("_", " "))


def _highest_gain(equalizer: ParametricEQFilter) -> float:
    """Return the most an equalizer raises any frequency of a channel, in dB."""
    bands = [band for band in equalizer.bands if band.enabled]
    frequencies = [*_FREQUENCIES, *(band.frequency for band in bands)]
    return (equalizer.preamp or 0) + max(
        equalizer.per_channel_preamp.get(channel, 0)
        + max(
            sum(
                _band_gain(band, frequency)
                for band in bands
                if band.channel in (channel, AudioChannel.ALL)
            )
            for frequency in frequencies
        )
        for channel in (AudioChannel.FL, AudioChannel.FR)
    )


def _band_gain(band: ParametricEQBand, frequency: float) -> float:
    """Return what a band of an equalizer does at a frequency, in dB."""
    # the analog filters of the Audio EQ Cookbook, which the server uses as well
    s = 1j * frequency / band.frequency
    a = 10 ** (band.gain / 40)
    slope = a**0.5 / band.q * s
    poles = s * s + s / band.q + 1
    match band.type:
        case ParametricEQBandType.PEAK:
            value = (s * s + s * a / band.q + 1) / (s * s + s / (a * band.q) + 1)
        case ParametricEQBandType.LOW_SHELF:
            value = a * (s * s + slope + a) / (a * s * s + slope + 1)
        case ParametricEQBandType.HIGH_SHELF:
            value = a * (a * s * s + slope + 1) / (s * s + slope + a)
        case ParametricEQBandType.HIGH_PASS:
            value = s * s / poles
        case ParametricEQBandType.LOW_PASS:
            value = 1 / poles
        case ParametricEQBandType.NOTCH:
            value = (s * s + 1) / poles
        case _:
            return 0
    return 20 * log10(max(abs(value), 1e-6))


def _as_equalizer(tone: ToneControlFilter) -> ParametricEQFilter:
    """Return the equalizer the server makes of the tone controls."""
    levels = {100: tone.bass_level, 900: tone.mid_level, 9000: tone.treble_level}
    return ParametricEQFilter(
        enabled=True,
        bands=[
            ParametricEQBand(frequency=frequency, q=_TONE_Q, gain=gain)
            for frequency, gain in levels.items()
        ],
    )
