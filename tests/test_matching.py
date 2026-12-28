"""Tests of finding the songs of an article among search results."""

from dataclasses import replace

import pytest
from music_assistant_models.enums import ContentType
from music_assistant_models.media_items import Artist, AudioFormat, ProviderMapping, Track

from test_track_notes.matching import (
    best_mapping,
    pick_track,
    primary_artist,
    quality_label,
    title_matches,
)


def _track(
    name: str, artist: str = "Massive Attack", version: str = "", bits: int = 16, rate: int = 44100
) -> Track:
    mapping = ProviderMapping(
        item_id=f"{name}{version}{bits}",
        provider_domain="qobuz",
        provider_instance="qobuz--1",
        audio_format=AudioFormat(content_type=ContentType.FLAC, bit_depth=bits, sample_rate=rate),
    )
    artists = [
        Artist(item_id=one, provider="qobuz--1", name=one, provider_mappings={mapping})
        for one in artist.split(", ")
    ]
    track = Track(
        item_id=mapping.item_id,
        provider="qobuz--1",
        name=name,
        version=version,
        provider_mappings={mapping},
    )
    track.artists.extend(artists)
    return track


def test_the_recording_goes_before_quality() -> None:
    """The studio version is picked over a live one in better quality, in its best quality."""
    live = _track("Angel", version="Live at the Hall", bits=24, rate=192000)
    studio, better = _track("Angel"), _track("Angel", version="Remastered", bits=24, rate=96000)
    assert pick_track("Angel", "Massive Attack", [live, studio, better]) == (better, True)
    assert pick_track("Angel", "Massive Attack", [live]) == (live, False)
    assert pick_track("Angel (Live)", "Massive Attack", [live]) == (live, True)
    mapping = best_mapping(better.provider_mappings)
    assert mapping is not None
    assert quality_label(mapping.audio_format) == "FLAC 24/96"


def test_lossy_copies_are_refused() -> None:
    """A copy in a lossy or unknown format never counts, unless the user allows it."""
    track = _track("Angel")
    lossless = next(iter(track.provider_mappings))
    formats = (ContentType.M4A, ContentType.MP3, ContentType.OGG, ContentType.UNKNOWN)
    lossy = [
        replace(lossless, item_id=kind.value, audio_format=AudioFormat(content_type=kind))
        for kind in formats
    ]
    track.provider_mappings = set(lossy)
    assert pick_track("Angel", "Massive Attack", [track]) is None
    assert pick_track("Angel", "Massive Attack", [track], lossless=False) == (track, True)
    # a track that is there in both is played from the lossless copy
    track.provider_mappings = {*lossy, lossless}
    assert pick_track("Angel", "Massive Attack", [track]) == (track, True)
    assert best_mapping(track.provider_mappings) == lossless


def test_wrong_songs_are_refused() -> None:
    """Another artist, another song, and a karaoke version are no match."""
    candidates = [
        _track("Angel", "Sarah McLachlan"),
        _track("Angels"),
        _track("Angel (Karaoke Version)"),
        _track("Teardrop"),
    ]
    assert pick_track("Angel", "Massive Attack", candidates) is None


@pytest.mark.parametrize(
    ("wanted", "found"),
    [
        ("Doin' It Right", "Doin\u2019 It Right (feat. Panda Bear)"),
        ("Wanna Be Startin' Somethin'", "Wanna Be Startin' Somethin' - Remastered"),
        ("m.A.A.d city", "m.A.A.d city (feat. MC Eiht)"),
        ("SAOKO", "Saoko"),
        ("(Sittin' On) The Dock of the Bay", "(Sittin' On) the Dock of the Bay"),
        ("When the Levee Breaks", "When The Levee Brakes"),
    ],
)
def test_spellings_of_a_title(wanted: str, found: str) -> None:
    """The ways services write the same title match."""
    assert title_matches(wanted, found)


def test_several_artists() -> None:
    """A song by two artists is found when a service lists either of them."""
    track = _track("Unholy", "Sam Smith, Kim Petras")
    assert pick_track("Unholy", "Sam Smith & Kim Petras", [track]) == (track, True)
    assert primary_artist("Sam Smith & Kim Petras") == "Sam Smith"
    band = _track("Little Lion Man", "Mumford & Sons")
    assert pick_track("Little Lion Man", "Mumford and Sons", [band]) == (band, True)
