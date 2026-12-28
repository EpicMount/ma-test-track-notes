"""Tests of reading articles. The pages are made up; only their layout is that of the real ones."""

from typing import Any, Self

import pytest
from music_assistant_models.errors import InvalidDataError

from test_track_notes.article import (
    ArticleBlockedError,
    check_url,
    fetch_article,
    parse_html,
    parse_text,
    split_article,
)

FILLER = "This paragraph describes the low end of the song in a few plain words. " * 12
PAGE = f"""<!doctype html><html><head><title>3 Songs | Headphonesty</title>
<meta property="og:title" content="3 Songs to Test Bass &amp; Treble | Headphonesty">
<style>.x{{}}</style></head><body>
<nav><ul><li>Reviews</li></ul></nav>
<article><h1>3 Songs</h1><p>Intro text.</p>
<h2>1. Sub-Bass</h2>
<h3>&#8220;Deep <em>River</em>&#8221; &#8211; The Examples</h3>
<figure><img src="a.jpg"><figcaption>Deep River (From: YouTube)</figcaption></figure>
<p>{FILLER}</p><p><strong>What to listen for:</strong></p>
<ul><li>The drop at 2:45<li>No rattle</ul>
<h3>"Glass" - Sample Band</h3><p>{FILLER}
<h3>"Night Air" - Third Act</h3><p>{FILLER}</p>
<script>var tracks = "script text";</script>
<div id="comments"><div><p>A comment about cables</p></div><p>Another comment</p></div>
</article>
<article><h3>Related article card</h3></article>
<footer><p>Footer text</p></footer></body></html>"""


def test_page_text() -> None:
    """The text of the article is kept, and everything around it is not."""
    article = parse_html(PAGE)
    assert article.title == "3 Songs to Test Bass & Treble"
    texts = [block.text for block in article.blocks]
    headings = [block.text for block in article.blocks if block.heading]
    assert "\u201cDeep River\u201d \u2013 The Examples" in headings
    assert '"Glass" - Sample Band' in headings
    assert "The drop at 2:45" in texts
    assert "No rattle" in texts
    joined = " ".join(texts)
    for noise in ("Reviews", "YouTube", "script text", "comment", "Related", "Footer"):
        assert noise not in joined


def test_page_without_article_element() -> None:
    """A page without an <article>, and one that is cut off, still give their text."""
    article = parse_html('<title>Songs</title><div><h2>"Glass" - Sample Band</h2><p>Listen')
    assert article.title == "Songs"
    assert [block.text for block in article.blocks] == ['"Glass" - Sample Band', "Listen"]


def test_parts_start_at_a_heading() -> None:
    """A long article is cut before a heading, and no text is lost."""
    body = "".join(f'<h3>"Song {i}" - Artist {i}</h3><p>{FILLER}</p>' for i in range(30))
    article = parse_html(f"<article>{body}</article>")
    parts = split_article(article)
    assert len(parts) > 2
    assert all(len(part) < 8000 for part in parts)
    for part in parts[1:]:
        assert part.splitlines()[0].startswith("(continued from: ")
        assert part.splitlines()[2].startswith("## ")
    for i in range(30):
        assert sum(f'## "Song {i}" -' in part for part in parts) == 1


def test_pasted_text() -> None:
    """Pasted text gets the title of the user, and its short lines are headings."""
    text = 'My tracks\n\n"Glass" - Sample Band\nListen to the cymbals.\n'
    article = parse_text(text, " Bass ")
    assert article.title == "Bass"
    assert [block.heading for block in article.blocks] == [True, True, False]
    with pytest.raises(InvalidDataError):
        parse_text(" \n ", "Bass")


def test_addresses() -> None:
    """Only articles on Headphonesty are fetched."""
    wanted = "https://www.headphonesty.com/2025/06/songs/"
    assert check_url("www.headphonesty.com/2025/06/songs/?utm=x#top") == wanted
    assert check_url("http://www.headphonesty.com/2025/06/songs/") == wanted
    for url in (
        "https://www.headphonesty.com/",
        "https://headphonesty.com.example.org/a",
        "https://headphonesty.com@example.org/a",
        "https://user@headphonesty.com/a",
        "https://www.headphonesty.com:8095/a",
        "https://www.headphonesty.com:x/a",
        "http://192.168.1.1/a",
        "file:///etc/passwd",
        "",
    ):
        with pytest.raises(InvalidDataError):
            check_url(url)


class _Response:
    """An HTTP response, and the content it streams."""

    charset = "utf-8"

    def __init__(self, status: int, body: str = "", location: str = "") -> None:
        self.status = status
        self.headers = {"Location": location}
        self.content = self
        self._body = body.encode()

    async def iter_chunked(self, _size: int) -> Any:
        """Stream the body."""
        yield self._body

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None


class _Session:
    """An HTTP session that gives the responses in turn."""

    def __init__(self, *responses: _Response) -> None:
        self.responses = list(responses)
        self.urls: list[str] = []

    def get(self, url: str, **_: Any) -> _Response:
        """Give the next response."""
        self.urls.append(url)
        return self.responses.pop(0)


async def _fetch(*responses: _Response) -> tuple[Any, list[str]]:
    session: Any = _Session(*responses)
    article = await fetch_article(session, "https://www.headphonesty.com/songs/")
    return article, session.urls


async def test_fetch_follows_redirects_on_the_site_only() -> None:
    """A redirect on the site is followed, one that leads elsewhere is refused."""
    article, urls = await _fetch(_Response(301, location="/new/"), _Response(200, PAGE))
    assert urls[-1] == "https://www.headphonesty.com/new/"
    assert article.url == "https://www.headphonesty.com/new/"
    with pytest.raises(InvalidDataError):
        await _fetch(_Response(302, location="http://192.168.1.1/admin"))


async def test_refused_page_is_told_apart() -> None:
    """A site that refuses the server gives an error of its own, so the page can offer to paste."""
    with pytest.raises(ArticleBlockedError):
        await _fetch(_Response(403, "Your request was blocked."))
    with pytest.raises(InvalidDataError):
        await _fetch(_Response(404))
