"""Tests of what the plugin makes of the answers of an AI engine."""

import json

import pytest
from music_assistant_models.errors import InvalidDataError

from test_track_notes.extract import ArticleTrack, build_prompt, merge_tracks, parse_reply

TEXT = (
    "## \u201cDoin\u2019 It Again\u201d \u2013 The Examples\nBass at 0:45.\n## Glass by Sample Band"
)


def _entry(title: str, artist: str = "The Examples", listen_for: str = "") -> dict[str, str]:
    return {"title": title, "artist": artist, "tests": "Bass", "listen_for": listen_for}


def test_reply_in_a_code_block() -> None:
    """An answer with text or a code fence around the JSON is read."""
    answer = json.dumps({"tracks": [_entry("\u201cDoin' It Again\u201d", listen_for="Hear\nit.")]})
    tracks = parse_reply(f"Here you go [as asked]:\n```json\n{answer}\n```", TEXT)
    assert tracks == [ArticleTrack("Doin' It Again", "The Examples", "Bass", "Hear it.", "bass")]


def test_made_up_songs_are_left_out() -> None:
    """A title the article does not hold is dropped, and so is an entry without an artist."""
    entries = [_entry("Hotel Nowhere"), _entry("Glass", ""), "text", _entry("Glass", "Sample Band")]
    assert [track.title for track in parse_reply(json.dumps(entries), TEXT)] == ["Glass"]


def test_kind_of_recording_may_be_added() -> None:
    """A title is known without what the engine adds between brackets."""
    reply = json.dumps([_entry("Glass (Live)"), _entry("(Remastered)")])
    assert [track.title for track in parse_reply(reply, TEXT)] == ["Glass (Live)"]


@pytest.mark.parametrize("reply", ["", "I can't do that.", '{"tracks": [{"title": "Gl', '{"a": 1}'])
def test_unusable_reply(reply: str) -> None:
    """An answer that is cut off or no list of tracks is an error, so it is asked again."""
    with pytest.raises(InvalidDataError):
        parse_reply(reply, TEXT)


def test_no_songs() -> None:
    """A part without songs is no error."""
    assert parse_reply('{"tracks": []}', TEXT) == []


def test_song_in_two_parts_is_listed_once() -> None:
    """A song that two parts name keeps its place and its longest note."""
    first, other = ArticleTrack("Glass", "A", "", ""), ArticleTrack("Air", "B", "", "x")
    again = ArticleTrack("GLASS", "a", "Treble", "Listen to the cymbals.")
    assert merge_tracks([[first, other], [again]]) == [again, other]


def test_article_can_not_end_itself() -> None:
    """Each prompt has a marker of its own, and braces in the article do no harm."""
    one, two = (build_prompt("T", "{text} === ARTICLE ===", 1, 1) for _ in range(2))
    assert "{text} === ARTICLE ===" in one
    assert one != two
