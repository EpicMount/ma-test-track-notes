"""Finds the songs of an article in the music sources of the user."""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Final

from .extract import normalize

if TYPE_CHECKING:
    from collections.abc import Iterable

    from music_assistant_models.media_items import AudioFormat, ItemMapping, ProviderMapping, Track

# never what an article means, unless it says so
_REFUSED: Final = frozenset(
    {"karaoke", "tribute", "sped up", "slowed", "nightcore", "8d", "ringtone", "lullaby"}
)
# a real recording by the artist, but another one than the article describes
_OTHER_VERSION: Final = frozenset(
    {
        "live",
        "remix",
        "mix",
        "acoustic",
        "instrumental",
        "demo",
        "cover",
        "edit",
        "unplugged",
        "session",
        "sessions",
        "rehearsal",
        "a cappella",
        "acapella",
        "commentary",
        "orchestral",
        "reprise",
        "rework",
        "version",
        "taylors version",
    }
)
# versions that are the same recording
_SAME_RECORDING: Final = re.compile(
    r"\b(album|original|single|stereo|explicit|clean|main|lp)\s+(version|mix|edit)\b"
)
_CREDIT_SPLIT: Final = re.compile(
    r"\s*(?:,|;|/|&|\+|\bfeat\b\.?|\bft\b\.?|\bfeaturing\b|\bwith\b|\band\b|\bx\b)\s*",
    re.IGNORECASE,
)
_EXTRA: Final = re.compile(r"\s*[(\[][^)\]]*[)\]]|\s+[-\u2013]\s+.*$")
_FEATURING: Final = re.compile(
    r"\s*[(\[]?\b(?:feat|ft|featuring)\b\.?\s[^)\]]*[)\]]?", re.IGNORECASE
)


def primary_artist(artist: str) -> str:
    """Return the first artist of a credit such as "Sam Smith & Kim Petras"."""
    return next((part for part in _CREDIT_SPLIT.split(artist) if part), artist)


def pick_track(
    title: str, artist: str, candidates: Iterable[Track], *, lossless: bool = True
) -> tuple[Track, bool] | None:
    """
    Return the best candidate for a song, and whether it is the recording the article means.

    The recording comes first, then the audio quality.

    :param title: The title in the article.
    :param artist: The artist in the article.
    :param candidates: The tracks a search found, the most relevant first.
    :param lossless: Leave out tracks that no music source has in a lossless format.
    """
    wanted = f"{title} {artist}"
    best: tuple[tuple[bool, bool, int], Track] | None = None
    for track in candidates:
        if not track.available or not (artist_matches(artist, track.artists)):
            continue
        if not title_matches(title, track.name):
            continue
        if (mapping := best_mapping(track.provider_mappings, lossless=lossless)) is None:
            continue
        description = f"{track.name} {track.version}"
        if _words(description, _REFUSED) - _words(wanted, _REFUSED):
            continue
        same = not (_versions(description) - _versions(wanted))
        exact = normalize(title) == normalize(track.name)
        rank = (same, exact, mapping.quality)
        # a later candidate has to be better, as the search puts the most relevant first
        if best is None or rank > best[0]:
            best = (rank, track)
    return (best[1], best[0][0]) if best else None


def title_matches(wanted: str, found: str) -> bool:
    """
    Return whether two titles name the same song, apart from its version.

    :param wanted: The title in the article.
    :param found: The title of a track.
    """
    full = {normalize(_FEATURING.sub("", title)) for title in (wanted, found)}
    if len(full) == 1:
        return True
    base_wanted, base_found = _base_title(wanted), _base_title(found)
    if not base_wanted or not base_found:
        return False
    if base_wanted == base_found:
        return True
    # a typo in the article, which a short title has too little text to tell from another song
    return (
        min(len(base_wanted), len(base_found)) >= 8
        and SequenceMatcher(None, base_wanted, base_found).ratio() >= 0.9
    )


def artist_matches(wanted: str, found: Iterable[ItemMapping | object]) -> bool:
    """
    Return whether an artist of a track is credited in the article.

    :param wanted: The artist in the article, which can be several.
    :param found: The artists of the track.
    """
    credited = {_artist_key(wanted), *map(_artist_key, _CREDIT_SPLIT.split(wanted))} - {""}
    names = {_artist_key(getattr(artist, "name", "")) for artist in found} - {""}
    if credited & names:
        return True
    return any(
        min(len(one), len(other)) >= 6 and SequenceMatcher(None, one, other).ratio() >= 0.9
        for one in credited
        for other in names
    )


def is_lossless(audio: AudioFormat) -> bool:
    """Return whether a format is lossless; one that is not known does not count as such."""
    return audio.content_type.is_lossless() or audio.codec_type.is_lossless()


def best_mapping(
    mappings: Iterable[ProviderMapping], *, lossless: bool = True
) -> ProviderMapping | None:
    """
    Return the copy of a track in the best quality that can be played.

    :param mappings: The copies of the track at the music sources.
    :param lossless: Leave out copies in a lossy or unknown format.
    """
    return max(
        (
            mapping
            for mapping in mappings
            if mapping.available and (not lossless or is_lossless(mapping.audio_format))
        ),
        key=lambda mapping: mapping.quality,
        default=None,
    )


def quality_label(audio: AudioFormat) -> str:
    """Return an audio format as text, such as "FLAC 24/96", "" when it is not known."""
    if audio.content_type.value in {"", "?"}:
        return ""
    codec = audio.codec_type if audio.codec_type.value not in {"", "?"} else audio.content_type
    name = "PCM" if codec.is_pcm() else codec.value.upper()
    if is_lossless(audio):
        return f"{name} {audio.bit_depth}/{audio.sample_rate / 1000:g}"
    return f"{name} {audio.bit_rate} kbps" if audio.bit_rate else name


def _base_title(title: str) -> str:
    """Return a title without what is in brackets or after a dash, to compare it."""
    # a title that starts with a bracket, such as "(Sittin' On) The Dock of the Bay", keeps it
    head, rest = (title[:1], title[1:]) if title[:1] in "([" else ("", title)
    return normalize(head + _EXTRA.sub("", rest))


def _artist_key(name: str) -> str:
    """Return an artist name to compare, without a leading "The"."""
    return normalize(name).removeprefix("the ")


def _versions(text: str) -> set[str]:
    """Return the words that tell a recording apart from the usual one."""
    return _words(_SAME_RECORDING.sub(" ", normalize(text)), _OTHER_VERSION)


def _words(text: str, words: frozenset[str]) -> set[str]:
    """Return which of the words a text holds."""
    padded = f" {normalize(text)} "
    return {word for word in words if f" {word} " in padded}
