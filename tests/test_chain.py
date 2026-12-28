"""Tests of how the audio chain of a stream is told."""

from typing import Any

import pytest
from music_assistant_models.audio_processing import (
    AudioDSPDetails,
    AudioFidelity,
    AudioNormalizationDetails,
    AudioOutputDetails,
    AudioProcessingChain,
    AudioQueueProcessing,
)
from music_assistant_models.dsp import (
    DSPState,
    GainFilter,
    ParametricEQBand,
    ParametricEQBandType,
    ParametricEQFilter,
)
from music_assistant_models.enums import ContentType, CrossfadeMode, VolumeNormalizationMode
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.streamdetails import StreamDetails

from test_track_notes.chain import describe_chain

FLAC = AudioFormat(content_type=ContentType.FLAC, bit_depth=24, sample_rate=96000)
EQ = ParametricEQFilter(
    enabled=True,
    bands=[
        ParametricEQBand(frequency=50, q=5, gain=-6),
        ParametricEQBand(frequency=1500, q=0.7, gain=1.5, type=ParametricEQBandType.LOW_SHELF),
        ParametricEQBand(frequency=90, enabled=False),
    ],
)


def _describe(
    chain: AudioProcessingChain | None = None,
    *,
    levelling: bool = False,
    peak: float = -3,
    **output: Any,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Return the chain and its steps by name, with the given end at the player."""
    if output:
        values = {"player_ids": ["speaker"], "output_format": FLAC, **output}
        chain = chain or AudioProcessingChain(queue_processing=AudioQueueProcessing())
        chain.outputs = [AudioOutputDetails(player_ids=["other"]), AudioOutputDetails(**values)]
    details = StreamDetails(
        provider="tidal--1", item_id="1", audio_format=FLAC, audio_processing=chain
    )
    result = describe_chain(
        details,
        "speaker",
        source="Tidal",
        levelling=levelling,
        peak=peak,
        presets={"p1": "Warm"},
        get_name=str.title,
    )
    return result, {step["name"]: step for step in result["steps"]}


def test_bit_perfect() -> None:
    """Audio that nothing touches is told to be bit-perfect."""
    dsp = AudioDSPDetails(state=DSPState.DISABLED)
    result, steps = _describe(dsp=dsp, fidelity=AudioFidelity(bit_perfect=True))
    assert (result["bit_perfect"], result["summary"]) == (True, "Bit-perfect")
    assert list(steps) == ["Source", "Volume levelling", "Crossfade", "DSP", "Headroom", "Player"]
    assert steps["Headroom"]["value"] == "3.0 dB or more"
    assert (steps["Source"]["value"], steps["Source"]["lines"]) == ("Tidal", ["FLAC 24/96"])
    assert (steps["Player"]["value"], steps["Player"]["lines"]) == ("Speaker", ["FLAC 24/96"])
    assert not any(step["changes"] for step in result["steps"])


def test_equalizer() -> None:
    """An equalizer is told by the name of its preset, with its bands and gains."""
    dsp = AudioDSPDetails(state=DSPState.ENABLED, input_gain=-3, filters=[EQ], preset_id="p1")
    result, steps = _describe(dsp=dsp, fidelity=AudioFidelity(bit_perfect=False))
    assert result["summary"] == "Changed by EQ"
    assert (steps["DSP"]["value"], steps["DSP"]["changes"]) == ("Warm", True)
    assert steps["DSP"]["lines"] == [
        "Input gain -3 dB",
        "Peak 50 Hz, -6 dB, Q 5",
        "Low shelf 1.5 kHz, +1.5 dB, Q 0.7",
    ]
    dsp.filters.append(GainFilter(enabled=True, gain=2))
    assert _describe(dsp=dsp)[0]["summary"] == "Changed by DSP"


def test_headroom() -> None:
    """A song that may clip is told, and where that comes from."""
    dsp = AudioDSPDetails(state=DSPState.ENABLED, output_gain=4)
    result, steps = _describe(dsp=dsp)
    assert result["may_clip"]
    assert (steps["Headroom"]["value"], steps["Headroom"]["warning"]) == ("May clip", True)
    assert steps["Headroom"]["lines"] == [
        "The song peaks at -3.0 dB",
        "Up to +1.0 dB after levelling and DSP",
    ]
    off = AudioDSPDetails(state=DSPState.DISABLED)
    steps = _describe(dsp=off, peak=0.4)[1]
    assert "The recording itself goes over full scale" in steps["Headroom"]["lines"]


def test_everything_else() -> None:
    """Volume levelling, crossfade, and what the player is sent are told as well."""
    chain = AudioProcessingChain(
        queue_processing=AudioQueueProcessing(
            normalization=AudioNormalizationDetails(
                mode=VolumeNormalizationMode.MEASUREMENT_ONLY,
                measured_lufs=-9.5,
                target_lufs=-17,
                applied_gain_db=-7.5,
            ),
            crossfade_mode=CrossfadeMode.SMART_CROSSFADE,
        )
    )
    sent = AudioFormat(content_type=ContentType.MP3, sample_rate=48000, bit_rate=320)
    result, steps = _describe(chain, output_format=sent, fidelity=AudioFidelity(bit_perfect=False))
    assert result["summary"] == (
        "Changed by volume levelling, crossfade, a lossy output and sample rate conversion"
    )
    assert steps["Volume levelling"]["lines"] == [
        "-7.5 dB on this song",
        "From -9.5 to -17.0 LUFS",
    ]
    assert steps["Crossfade"]["value"] == "Smart"
    assert steps["Player"]["lines"] == [
        "MP3 320 kbps",
        "Sent in a lossy format",
        "Converted from 96 to 48 kHz",
    ]


def test_levelling_without_effect() -> None:
    """Levelling that is turned on but leaves the song alone is not told to be off."""
    perfect = AudioFidelity(bit_perfect=True)
    result, steps = _describe(levelling=True, fidelity=perfect)
    assert result["summary"] == "Bit-perfect"
    assert steps["Volume levelling"]["value"] == "Not applied"
    assert "Its loudness is not measured yet" in steps["Volume levelling"]["lines"]
    levels = AudioNormalizationDetails(mode=VolumeNormalizationMode.SOURCE)
    chain = AudioProcessingChain(queue_processing=AudioQueueProcessing(normalization=levels))
    result, steps = _describe(chain, levelling=True, fidelity=perfect)
    assert result["summary"] == "Bit-perfect"
    assert steps["Volume levelling"]["value"] == "By the source"


def test_fewer_bits() -> None:
    """A player that gets fewer bits than the source has is told."""
    sent = AudioFormat(content_type=ContentType.FLAC, bit_depth=16, sample_rate=96000)
    result, steps = _describe(output_format=sent)
    assert result["summary"] == "Changed by bit depth reduction"
    assert steps["Player"]["lines"] == ["FLAC 16/96", "Reduced from 24 to 16 bit"]


@pytest.mark.parametrize("chain", [None, AudioProcessingChain()])
def test_not_known_yet(chain: AudioProcessingChain | None) -> None:
    """Nothing is claimed while the server has not told more than the source."""
    result, steps = _describe(chain)
    assert (list(steps), result["bit_perfect"], result["summary"]) == (["Source"], None, "")
