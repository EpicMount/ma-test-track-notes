"""Tells what happens to the audio between the music source and the player."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from music_assistant_models.dsp import (
    BalanceFilter,
    DSPState,
    GainFilter,
    HighLowPassFilter,
    ParametricEQFilter,
    StereoWidthFilter,
    ToneControlFilter,
)
from music_assistant_models.enums import CrossfadeMode, VolumeNormalizationMode

from .headroom import estimate
from .matching import is_lossless, quality_label

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from music_assistant_models.audio_processing import (
        AudioDSPDetails,
        AudioNormalizationDetails,
        AudioOutputDetails,
        AudioProcessingChain,
        AudioQueueProcessing,
    )
    from music_assistant_models.dsp import DSPFilter, ParametricEQBand
    from music_assistant_models.media_items import AudioFormat
    from music_assistant_models.streamdetails import StreamDetails

_CROSSFADES: Final = {
    CrossfadeMode.SMART_CROSSFADE: "Smart",
    CrossfadeMode.STANDARD_CROSSFADE: "Standard",
    CrossfadeMode.VOICE_OVER: "Voice-over",
}
_EQUALIZERS: Final = (ParametricEQFilter, ToneControlFilter)


def describe_chain(  # noqa: PLR0913
    details: StreamDetails,
    player_id: str,
    *,
    source: str,
    levelling: bool,
    peak: float | None,
    presets: Mapping[str, str],
    get_name: Callable[[str], str],
) -> dict[str, Any]:
    """
    Return the audio chain of a stream, as the page shows it.

    :param details: The stream.
    :param player_id: The player to follow the chain to.
    :param source: The name of the music source.
    :param levelling: Whether the player is set to level the volume of songs.
    :param peak: The true peak of the song in dB, None when it is not measured.
    :param presets: The names of the DSP presets, by id.
    :param get_name: Returns the name of a player.
    """
    steps = [_step("Source", source, [quality_label(details.audio_format) or "Unknown format"])]
    chain: AudioProcessingChain | None = details.audio_processing
    output = _find_output(chain, player_id)
    # the server fills these in one by one while a song starts
    if chain is None or output is None:
        return {"steps": steps, "bit_perfect": None, "summary": "", "may_clip": False}
    changes: list[str] = []
    if chain.queue_processing is not None:
        changes += _add_level_step(
            steps, chain.queue_processing.normalization, details, levelling=levelling
        )
        changes += _add_queue_steps(steps, chain.queue_processing)
    changes += _add_dsp_step(steps, output.dsp, presets)
    levels = chain.queue_processing.normalization if chain.queue_processing else None
    may_clip = _add_headroom_step(steps, peak, levels, output.dsp)
    changes += _add_output_step(steps, output, details.audio_format, get_name)
    perfect = output.fidelity.bit_perfect
    if perfect:
        summary = "Bit-perfect"
    elif changes:
        summary = f"Changed by {_join(changes)}"
    else:
        summary = "Not bit-perfect" if perfect is False else ""
    return {"steps": steps, "bit_perfect": perfect, "summary": summary, "may_clip": may_clip}


def _add_level_step(
    steps: list[dict[str, Any]],
    levels: AudioNormalizationDetails | None,
    details: StreamDetails,
    *,
    levelling: bool,
) -> list[str]:
    """Add the volume levelling, and return it when it changes the audio."""
    name = "Volume levelling"
    mode = levels.mode if levels else VolumeNormalizationMode.DISABLED
    if mode == VolumeNormalizationMode.SOURCE:
        steps.append(_step(name, "By the source", ["The music service did it already"]))
    elif levels and mode not in (VolumeNormalizationMode.DISABLED, VolumeNormalizationMode.UNKNOWN):
        steps.append(_step(name, "On", _describe_levels(levels), changes=True))
        return ["volume levelling"]
    elif levelling:
        # the setting of the player is not all: some methods leave a song as it is
        lines = ["Turned on for this player, but this song plays at its own level"]
        if details.loudness is None:
            lines.append("Its loudness is not measured yet")
        steps.append(_step(name, "Not applied", lines))
    else:
        steps.append(_step(name, "Off"))
    return []


def _add_queue_steps(steps: list[dict[str, Any]], processing: AudioQueueProcessing) -> list[str]:
    """Add what else the server does for all players, and return what changes the audio."""
    changes: list[str] = []
    if fade := _CROSSFADES.get(processing.crossfade_mode):
        steps.append(_step("Crossfade", fade, changes=True))
        changes.append("crossfade")
    else:
        steps.append(_step("Crossfade", "Off"))
    if processing.playback_speed != 1:
        steps.append(_step("Playback speed", f"{processing.playback_speed:g}x", changes=True))
        changes.append("playback speed")
    if processing.overlay_active:
        steps.append(_step("Other sound", "Mixed in", changes=True))
        changes.append("another sound")
    return changes


def _describe_levels(levels: AudioNormalizationDetails) -> list[str]:
    """Return how the volume of a song is levelled."""
    lines = []
    if levels.applied_gain_db is not None:
        lines.append(f"{levels.applied_gain_db:+.1f} dB on this song")
    if levels.measured_lufs is not None and levels.target_lufs is not None:
        lines.append(f"From {levels.measured_lufs:.1f} to {levels.target_lufs:.1f} LUFS")
    return lines


def _add_dsp_step(
    steps: list[dict[str, Any]], dsp: AudioDSPDetails, presets: Mapping[str, str]
) -> list[str]:
    """Add the DSP of the player, and return what changes the audio."""
    if dsp.state == DSPState.DISABLED_BY_UNSUPPORTED_GROUP:
        steps.append(_step("DSP", "Off", ["Not available for this group of players"]))
        return []
    lines: list[str] = []
    # version 2.12 of the server has these gains in the filters, and names what is not a filter
    if dsp.input_gain:
        lines.append(f"Input gain {dsp.input_gain:+g} dB")
    for dsp_filter in dsp.filters:
        lines += _describe_filter(dsp_filter)
    if dsp.output_gain:
        lines.append(f"Output gain {dsp.output_gain:+g} dB")
    if room := getattr(dsp, "room_correction_name", None):
        lines.append(f"Room correction {room}")
    if bass := getattr(dsp, "loudness_bass_db", None):
        lines.append(f"Loudness, bass {bass:+g} dB")
    if getattr(dsp, "speaker_delays_ms", None):
        lines.append("Speaker distances")
    if dsp.state != DSPState.ENABLED or not lines:
        known = dsp.state != DSPState.UNKNOWN
        steps.append(_step("DSP", "Off" if known else "Unknown"))
        return []
    steps.append(_step("DSP", presets.get(dsp.preset_id or "", "On"), lines, changes=True))
    only_eq = all(isinstance(dsp_filter, _EQUALIZERS) for dsp_filter in dsp.filters)
    return ["EQ" if dsp.filters and only_eq else "DSP"]


def _describe_filter(dsp_filter: DSPFilter) -> list[str]:
    """Return what a DSP filter does, a line for each band of an equalizer."""
    # also for the filters that later versions of the server add
    text = dsp_filter.type.value.replace("_", " ").capitalize()
    match dsp_filter:
        case ParametricEQFilter():
            lines = [f"Preamp {dsp_filter.preamp:+g} dB"] if dsp_filter.preamp else []
            lines += [_describe_band(band) for band in dsp_filter.bands if band.enabled]
            return lines or [text]
        case ToneControlFilter():
            levels = (dsp_filter.bass_level, dsp_filter.mid_level, dsp_filter.treble_level)
            text = "Bass {:+g}, mid {:+g}, treble {:+g} dB".format(*levels)
        case GainFilter():
            text = f"Gain {dsp_filter.gain:+g} dB"
        case HighLowPassFilter():
            kind = dsp_filter.mode.value.replace("_", " ").capitalize()
            text = f"{kind} {_frequency(dsp_filter.frequency)}, {int(dsp_filter.slope)} dB/octave"
        case StereoWidthFilter():
            text = f"Stereo width {dsp_filter.width:.0%}"
        case BalanceFilter():
            side = "right" if dsp_filter.balance > 0 else "left"
            text = f"Balance {abs(dsp_filter.balance):g}% to the {side}"
    return [text]


def _describe_band(band: ParametricEQBand) -> str:
    """Return a band of an equalizer as text."""
    kind = band.type.value.replace("_", " ").capitalize()
    gain = f", {band.gain:+g} dB" if band.gain else ""
    return f"{kind} {_frequency(band.frequency)}{gain}, Q {band.q:g}"


def _add_headroom_step(
    steps: list[dict[str, Any]],
    peak: float | None,
    levels: AudioNormalizationDetails | None,
    dsp: AudioDSPDetails,
) -> bool:
    """Add how close the song comes to clipping, and return whether it may clip."""
    name = "Headroom"
    if peak is None:
        steps.append(_step(name, "Not known yet", ["Music Assistant has not measured this song"]))
        return False
    room = estimate(peak, levels, dsp)
    level = round(room.level, 1)
    lines = [f"The song peaks at {peak:+.1f} dB"]
    if may_clip := level > 0:
        value = "May clip"
        if level == round(peak, 1):
            lines.append("The recording itself goes over full scale")
    elif room.unknown:
        value = "Not known"
    else:
        value = f"{abs(level):.1f} dB or more"
    if level != round(peak, 1):
        lines.append(f"Up to {level:+.1f} dB after levelling and DSP")
    if room.limited_to is not None:
        lines.append(f"A limiter holds the peaks at {room.limited_to:g} dB")
        value = value if may_clip else "Limited"
    if room.unknown:
        lines.append(f"Not counted: {_join(room.unknown)}")
    steps.append({**_step(name, value, lines), "warning": may_clip})
    return may_clip


def _add_output_step(
    steps: list[dict[str, Any]],
    output: AudioOutputDetails,
    source: AudioFormat,
    get_name: Callable[[str], str],
) -> list[str]:
    """Add what the player is sent, and return what changes the audio on the way out."""
    names = ", ".join(get_name(player_id) for player_id in output.player_ids) or "Player"
    audio = output.output_format
    if audio is None:
        steps.append(_step("Player", names, ["Unknown format"]))
        return []
    lines, changes = [quality_label(audio) or "Unknown format"], []
    if quality_label(audio) and not is_lossless(audio):
        lines.append("Sent in a lossy format")
        changes.append("a lossy output")
    elif is_lossless(source) and audio.bit_depth < source.bit_depth:
        lines.append(f"Reduced from {source.bit_depth} to {audio.bit_depth} bit")
        changes.append("bit depth reduction")
    if audio.sample_rate != source.sample_rate:
        lines.append(
            f"Converted from {source.sample_rate / 1000:g} to {audio.sample_rate / 1000:g} kHz"
        )
        changes.append("sample rate conversion")
    if output.source_channel is not None:
        lines.append("One channel or a mono mix")
        changes.append("the channel setting")
    steps.append(_step("Player", names, lines, changes=bool(changes)))
    return changes


def _find_output(chain: AudioProcessingChain | None, player_id: str) -> AudioOutputDetails | None:
    """Return the end of the chain at a player, or the only one there is."""
    if chain is None:
        return None
    for output in chain.outputs:
        if player_id in output.player_ids:
            return output
    return chain.outputs[0] if len(chain.outputs) == 1 else None


def _step(
    name: str, value: str, lines: list[str] | None = None, *, changes: bool = False
) -> dict[str, Any]:
    """Return a step of the chain."""
    return {"name": name, "value": value, "lines": lines or [], "changes": changes}


def _frequency(value: float) -> str:
    """Return a frequency as text."""
    return f"{value / 1000:g} kHz" if value >= 1000 else f"{value:g} Hz"


def _join(words: list[str]) -> str:
    """Return words as a list in a sentence."""
    return " and ".join(filter(None, [", ".join(words[:-1]), words[-1]]))
