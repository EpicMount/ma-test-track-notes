"""Tests of the estimate of how close a song comes to clipping."""

from typing import Any

import pytest
from music_assistant_models.audio_processing import AudioDSPDetails, AudioNormalizationDetails
from music_assistant_models.dsp import (
    AudioChannel,
    CompressorFilter,
    DSPState,
    GainFilter,
    ParametricEQBand,
    ParametricEQBandType,
    ParametricEQFilter,
    SafetyLimiterFilter,
    ToneControlFilter,
)
from music_assistant_models.enums import VolumeNormalizationMode

from test_track_notes.headroom import Headroom, estimate

NARROW = ParametricEQBand(frequency=60, q=5, gain=4)


def _estimate(*filters: Any, gain: float | None = None, **dsp: Any) -> Headroom:
    """Return the estimate for a song with peaks of -1 dB that goes through filters."""
    levels = AudioNormalizationDetails(
        mode=VolumeNormalizationMode.MEASUREMENT_ONLY, applied_gain_db=gain
    )
    state = DSPState.ENABLED if filters or dsp else DSPState.DISABLED
    return estimate(-1, levels, AudioDSPDetails(state=state, filters=list(filters), **dsp))


def _equalize(*bands: ParametricEQBand, **values: Any) -> float:
    """Return the estimate for the song after an equalizer."""
    return _estimate(ParametricEQFilter(enabled=True, bands=list(bands), **values)).level


def test_gains() -> None:
    """All gains count, and a cut of some frequencies gives no room."""
    assert _estimate().level == -1
    assert _estimate(GainFilter(enabled=True, gain=2), input_gain=-3, output_gain=1).level == -1
    cut = ParametricEQBand(frequency=50, q=5, gain=-6)
    assert _equalize(cut, preamp=-3) == pytest.approx(-4, abs=0.1)


@pytest.mark.parametrize("kind", ["peak", "low_shelf", "high_shelf"])
def test_boost(kind: str) -> None:
    """A boost counts in full, and overlapping ones add up."""
    band = ParametricEQBand(frequency=60, q=0.7, gain=4, type=ParametricEQBandType(kind))
    assert _equalize(band) == pytest.approx(3, abs=0.1)
    assert _equalize(band, band, preamp=-5) == pytest.approx(2, abs=0.1)


def test_separate_boosts() -> None:
    """Boosts far apart, or on another channel, do not add up."""
    far = ParametricEQBand(frequency=8000, q=5, gain=4)
    assert _equalize(NARROW, far) == pytest.approx(3, abs=0.1)
    left = ParametricEQBand(frequency=60, gain=4, channel=AudioChannel.FL)
    right = ParametricEQBand(frequency=60, gain=4, channel=AudioChannel.FR)
    assert _equalize(left, right) == pytest.approx(3, abs=0.1)
    preamp = {AudioChannel.FL: 2}
    assert _equalize(left, per_channel_preamp=preamp) == pytest.approx(5, abs=0.1)


def test_other_bands() -> None:
    """A band that only takes away adds nothing, and one that resonates does."""
    for kind in (ParametricEQBandType.NOTCH, ParametricEQBandType.HIGH_PASS):
        band = ParametricEQBand(frequency=60, q=0.7, gain=9, type=kind)
        assert _equalize(band) == pytest.approx(-1, abs=0.1)
    band = ParametricEQBand(frequency=60, q=4, type=ParametricEQBandType.LOW_PASS)
    assert _equalize(band) == pytest.approx(11, abs=0.2)
    tone = ToneControlFilter(enabled=True, bass_level=5)
    assert _estimate(tone).level == pytest.approx(4, abs=0.1)


def test_limiters() -> None:
    """The server limits a song it makes louder, unless the player has a DSP to do so."""
    room = _estimate(gain=6)
    assert (room.level, room.limited_to) == (-2, -2)
    room = _estimate(GainFilter(enabled=True, gain=1), gain=6)
    assert (room.level, room.limited_to) == (6, None)
    room = _estimate(SafetyLimiterFilter(enabled=True, ceiling=-1.5), gain=6)
    assert (room.level, room.limited_to) == (-1.5, -1.5)
    assert _estimate(gain=-6).limited_to is None


def test_unknown() -> None:
    """What can not be foreseen is named."""
    assert _estimate(CompressorFilter(enabled=True)).unknown == ["compressor"]
