"""Tests of reading articles. The pages are made up; only their layout is that of the real ones."""

from typing import Any, Self
from unittest.mock import AsyncMock, patch

import pytest
from aiohttp import ThreadedResolver
from music_assistant_models.errors import InvalidDataError

from test_track_notes.article import (
    ArticleBlockedError,
    Link,
    PublicResolver,
    check_url,
    fetch_article,
    open_session,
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
    article = parse_html(PAGE, "https://www.headphonesty.com/songs/")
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
    menu = "Menu\nReviews\nThe best songs to test your speakers\nIntro text."
    assert parse_text(menu, "").title == "The best songs to test your speakers"
    assert parse_text("Listen to Glass.", "").title == "Pasted article"
    with pytest.raises(InvalidDataError):
        parse_text(" \n ", "Bass")


def test_site_name_is_left_out_of_the_title() -> None:
    """The name of the site goes, and a dash that is part of the title stays."""
    page = '<meta property="og:site_name" content="{}"><title>{}</title><p>Text</p>'
    url = "https://www.example.com/a"
    for site, title, wanted in (
        ("Sample Audio?", "Best songs - 2024 | Sample Audio?", "Best songs - 2024"),
        ("", "Best songs \u2013 Example", "Best songs"),
        ("Sample Audio", "Glass - Sample Band", "Glass - Sample Band"),
        ("Sample Audio", "Sample Audio", "Sample Audio"),
    ):
        assert parse_html(page.format(site, title), url).title == wanted


def test_credit() -> None:
    """The author and the site are found where pages tell them, and the site is no author."""
    page = '<meta property="og:site_name" content="Sample Audio">{}<p>Text</p>'
    data = '<script type="application/ld+json">{}</script>'
    graph = '{"@graph": [{"@type": "WebPage"}, {"@type": ["NewsArticle"], "author": %s}]}'
    for head, wanted in (
        ('<meta name="author" content="Ann Writer">', "Ann Writer"),
        (data.format(graph % '[{"name": "Ann"}, {"name": "Bo"}]'), "Ann, Bo"),
        (
            '<meta name="author" content="sample audio">'
            + data.format('[{"@type": "BlogPosting", "author": "Bo"}]'),
            "Bo",
        ),
        (data.format("{not json"), ""),
        (data.format(graph % '{"name": 5}'), ""),
        ('<meta name="author" content="https://example.com/ann">', ""),
    ):
        article = parse_html(page.format(head), "https://www.example.com/a")
        assert (article.site, article.author) == ("Sample Audio", wanted)
        assert [block.text for block in article.blocks] == ["Text"]


def test_links_to_other_lists() -> None:
    """Links to other lists on the site are kept once each, and other links are not."""
    page = """<article><p>Our lists:</p>
    <a href="/features/bass?utm_source=x"><b>Best tracks</b> for testing bass</a>
    <a href="https://www.example.com/features/bass">Read the best tracks for testing bass</a>
    <a href="/features/songs">The page itself, best songs</a>
    <a href="https://shop.example.org/songs">Buy these songs and albums here</a>
    <a href="/reviews/speaker">A review of a pair of speakers</a>
    <a href="/songs">Songs</a> <a href="javascript:play()">Play these songs in a player</a>
    </article>"""
    article = parse_html(page, "https://www.example.com/features/songs")
    assert article.links == (
        Link("Best tracks for testing bass", "https://www.example.com/features/bass"),
    )


def test_addresses() -> None:
    """Any page on the internet is read, over https and without what tracks the user."""
    wanted = "https://www.example.com/2025/06/songs/"
    assert check_url("www.example.com/2025/06/songs/?utm_source=x&fbclid=1#top") == wanted
    assert check_url(" http://www.Example.com:80/2025/06/songs/ ") == wanted
    assert check_url("https://example.com/?p=12&utm_medium=y") == "https://example.com/?p=12"
    for url in (
        "https://www.example.com/",
        "https://www.example.com/?utm_source=x",
        "https://user@example.com/a",
        "https://example.com:8095/a",
        "https://example.com:x/a",
        "http://192.168.1.1/a",
        "http://[::1]/a",
        "http://localhost/a",
        "http://server.local/a",
        "file:///etc/passwd",
        "two words.com/a",
        "",
    ):
        with pytest.raises(InvalidDataError):
            check_url(url)


async def test_names_that_lead_home_are_refused() -> None:
    """A public name that points to the network at home is not connected to."""
    resolver = PublicResolver()
    results: Any = [
        {"host": host}
        for host in (
            "10.0.0.5",
            "127.0.0.1",
            "169.254.169.254",
            "fd00::1",
            "fe80::1%eth0",
            "::ffff:192.168.1.1",
            "64:ff9b::a00:5",
            "2002:c0a8:101::1",
            "224.0.0.1",
        )
    ]
    public: Any = [{"host": "93.184.215.14"}, {"host": "2606:4700::1111"}]
    with patch.object(ThreadedResolver, "resolve", AsyncMock(return_value=results + public)):
        assert await resolver.resolve("example.com") == public
    with (
        patch.object(ThreadedResolver, "resolve", AsyncMock(return_value=results)),
        pytest.raises(OSError, match="not on the internet"),
    ):
        await resolver.resolve("example.com")
    with patch.object(ThreadedResolver, "resolve", AsyncMock(return_value=results)):
        async with open_session() as session:
            with pytest.raises(ArticleBlockedError):
                await fetch_article(session, "https://example.com/songs")


class _Response:
    """An HTTP response, and the content it streams."""

    charset: str | None = None

    def __init__(
        self, status: int, body: str | bytes = "", location: str = "", kind: str = "text/html"
    ) -> None:
        self.status = status
        self.content_type = kind
        self.headers = {"Location": location}
        self.content = self
        self._body = body.encode() if isinstance(body, str) else body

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


async def test_fetch_follows_redirects() -> None:
    """A redirect is followed on the internet, and never into the network at home."""
    article, urls = await _fetch(_Response(301, location="/new/"), _Response(200, PAGE))
    assert urls[-1] == "https://www.headphonesty.com/new/"
    assert article.url == "https://www.headphonesty.com/new/"
    moved = "https://www.example.com/new/"
    assert (await _fetch(_Response(301, location=moved), _Response(200, PAGE)))[0].url == moved
    with pytest.raises(InvalidDataError):
        await _fetch(_Response(302, location="http://192.168.1.1/admin"))


async def test_refused_page_is_told_apart() -> None:
    """A page the server can not read has an error of its own, so the page can offer to paste."""
    with pytest.raises(ArticleBlockedError, match=r"headphonesty\.com did not give"):
        await _fetch(_Response(403, "Your request was blocked."))
    with pytest.raises(ArticleBlockedError, match="in a browser"):
        await _fetch(_Response(200, "<div id='app'></div><p>Turn on JavaScript.</p>"))
    for response in (_Response(404), _Response(200, "%PDF", kind="application/pdf")):
        with pytest.raises(InvalidDataError):
            await _fetch(response)


async def test_old_page_tells_its_charset_itself() -> None:
    """The characters of a page are read the way the page says."""
    page = f'<meta charset="windows-1252"><p>Se\u00f1or \u201cGlass\u201d {FILLER}</p>'
    article, _ = await _fetch(_Response(200, page.encode("windows-1252")))
    assert article.blocks[0].text.startswith("Se\u00f1or \u201cGlass\u201d")
