"""Reads an article: fetches the page, takes its text out and cuts it into parts for the AI."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Final, override
from urllib.parse import urljoin, urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout
from music_assistant_models.errors import InvalidDataError, ResourceTemporarilyUnavailable

if TYPE_CHECKING:
    from collections.abc import Iterable

ALLOWED_HOSTS: Final = frozenset({"headphonesty.com", "www.headphonesty.com"})
MAX_PAGE_BYTES: Final = 5 * 1024 * 1024
MAX_ARTICLE_CHARS: Final = 200_000
MAX_REDIRECTS: Final = 3
FETCH_TIMEOUT: Final = ClientTimeout(total=30)

# characters of one part: small enough that the reply for it fits the output limit of most engines
PART_CHARS: Final = 7000
HEADINGS: Final = ("h1", "h2", "h3", "h4", "h5", "h6")
_BLOCK_TAGS: Final = frozenset(
    {*HEADINGS, "p", "li", "ul", "ol", "div", "section", "article", "blockquote", "br", "tr"}
)
_SKIPPED_TAGS: Final = frozenset(
    {
        "script",
        "style",
        "noscript",
        "template",
        "svg",
        "nav",
        "footer",
        "aside",
        "form",
        "button",
        "iframe",
        "figcaption",
    }
)
_COMMENT_IDS: Final = frozenset({"comments", "respond", "disqus_thread"})
# an <article> with less text than this is a card that links to another article
_MIN_ARTICLE_CHARS: Final = 1500


class ArticleBlockedError(ResourceTemporarilyUnavailable):
    """The website did not give the page to the server; the user can paste its text instead."""


@dataclass(frozen=True)
class Block:
    """A heading or a paragraph of the article."""

    text: str
    heading: bool = False


@dataclass(frozen=True)
class Article:
    """The readable text of an article."""

    title: str
    blocks: tuple[Block, ...]
    url: str | None = None


def check_url(url: str) -> str:
    """
    Return the address of an article, without its query and fragment.

    :param url: The address as the user gave it.
    :raises InvalidDataError: When it is no https address on Headphonesty.
    """
    url = url.strip()
    if "://" not in url:
        url = f"https://{url}"
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as err:
        raise InvalidDataError("That is not a web address.") from err
    if (
        parts.scheme not in {"http", "https"}
        or (parts.hostname or "").lower() not in ALLOWED_HOSTS
        or port not in {None, 443}
        or parts.username is not None
        or not parts.path.strip("/")
    ):
        raise InvalidDataError(
            "Give the address of an article on headphonesty.com, "
            "or paste the text of an article from another site."
        )
    return f"https://{(parts.hostname or '').lower()}{parts.path}"


async def fetch_article(session: ClientSession, url: str) -> Article:
    """
    Fetch an article from Headphonesty and return its text.

    :param session: The HTTP session of the server.
    :param url: The address of the article.
    :raises ArticleBlockedError: When the site refuses to give the page.
    """
    target = check_url(url)
    for _ in range(MAX_REDIRECTS + 1):
        try:
            async with session.get(
                target, timeout=FETCH_TIMEOUT, allow_redirects=False
            ) as response:
                if response.status in {301, 302, 303, 307, 308}:
                    # each hop is checked, so a redirect never leads the server elsewhere
                    target = check_url(urljoin(target, response.headers.get("Location", "")))
                    continue
                if response.status in {404, 410}:
                    raise InvalidDataError("Headphonesty has no article at that address.")
                if response.status != 200:
                    raise ArticleBlockedError(
                        f"Headphonesty did not give the page (HTTP {response.status})."
                    )
                body = bytearray()
                async for data in response.content.iter_chunked(64 * 1024):
                    body += data
                    if len(body) > MAX_PAGE_BYTES:
                        raise InvalidDataError("That page is too large to read.")
                charset = response.charset or "utf-8"
        except (ClientError, TimeoutError) as err:
            raise ArticleBlockedError("Headphonesty could not be reached.") from err
        try:
            html = body.decode(charset, errors="replace")
        except LookupError:
            html = body.decode("utf-8", errors="replace")
        # a long page takes a while to parse, which may not hold up playback
        return await asyncio.to_thread(parse_html, html, target)
    raise ArticleBlockedError("Headphonesty redirected the page too often.")


def parse_html(html: str, url: str | None = None) -> Article:
    """
    Return the title and the text of an article page.

    :param html: The page.
    :param url: The address it came from.
    """
    parser = _ArticleParser()
    parser.feed(html)
    parser.close()
    parser.flush()
    longest = max(parser.articles, key=_length, default=[])
    blocks = longest if _length(longest) >= _MIN_ARTICLE_CHARS else parser.blocks
    title = parser.meta_title or parser.first_h1 or parser.page_title or "Test tracks"
    # the name of the site after the title
    title = re.sub(r"\s+[|\u2013-]\s+Headphonesty\s*$", "", title, flags=re.IGNORECASE)
    return Article(title=title, blocks=_limit(blocks), url=url)


def parse_text(text: str, title: str) -> Article:
    """
    Return the article in a text the user pasted.

    :param text: The text of the article.
    :param title: The title the user gave; the first line of a copied page is often its menu.
    """
    lines = [line for raw in text.splitlines() if (line := _clean(raw))]
    if not lines:
        raise InvalidDataError("Paste the text of the article.")
    # pasted text lost its markup: a short line that is no sentence is most likely a heading
    blocks = [Block(line, heading=len(line) <= 100 and line[-1] not in ".:;,") for line in lines]
    return Article(title=_clean(title), blocks=_limit(blocks))


def split_article(article: Article, part_chars: int = PART_CHARS) -> list[str]:
    """
    Cut the text of an article into parts, before a heading wherever possible.

    :param article: The article.
    :param part_chars: The characters a part has at most, but for a single longer paragraph.
    """
    parts: list[str] = []
    lines: list[str] = []
    size = 0
    last_heading = ""
    for block in article.blocks:
        # look for a heading to cut at once a part is mostly full, and cut anywhere when full
        full = size + len(block.text) > part_chars
        if lines and (full or (block.heading and size > part_chars * 0.7)):
            parts.append("\n".join(lines))
            lines = [f"(continued from: {last_heading})"] if last_heading else []
            size = sum(map(len, lines))
        lines.append(f"\n## {block.text}" if block.heading else block.text)
        size += len(block.text)
        if block.heading:
            last_heading = block.text
    if lines:
        parts.append("\n".join(lines))
    return parts


class _ArticleParser(HTMLParser):
    """Collects the headings and paragraphs of a page, per <article> and for the whole page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[Block] = []
        self.articles: list[list[Block]] = []
        self.meta_title = ""
        self.page_title = ""
        self.first_h1 = ""
        self._open_articles: list[list[Block]] = []
        self._text: list[str] = []
        self._heading = False
        self._in_h1 = False
        self._in_title = False
        # the element being skipped, and how many of the same name are open inside it
        self._skipped = ""
        self._skip_depth = 0

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._skipped:
            self._skip_depth += tag == self._skipped
            return
        attributes = dict(attrs)
        if tag == "meta":
            if attributes.get("property") == "og:title":
                self.meta_title = _clean(attributes.get("content") or "")
            return
        if tag in _SKIPPED_TAGS or attributes.get("id") in _COMMENT_IDS:
            self.flush()
            self._skipped, self._skip_depth = tag, 1
            return
        if tag == "title":
            self._in_title = True
        if tag in _BLOCK_TAGS:
            self.flush()
            self._heading = tag in HEADINGS or (self._heading and tag == "br")
            self._in_h1 = tag == "h1"
        if tag == "article":
            blocks: list[Block] = []
            self.articles.append(blocks)
            self._open_articles.append(blocks)

    @override
    def handle_endtag(self, tag: str) -> None:
        if self._skipped:
            self._skip_depth -= tag == self._skipped
            if self._skip_depth <= 0:
                self._skipped = ""
            return
        if tag == "title":
            self._in_title = False
        if tag in _BLOCK_TAGS:
            self.flush()
            self._heading = self._in_h1 = False
        if tag == "article" and self._open_articles:
            self._open_articles.pop()

    @override
    def handle_data(self, data: str) -> None:
        if self._skipped:
            return
        if self._in_title:
            self.page_title += data
        else:
            self._text.append(data)

    def flush(self) -> None:
        """End the current paragraph."""
        text = _clean("".join(self._text))
        self._text.clear()
        if not text:
            return
        if self._in_h1 and not self.first_h1:
            self.first_h1 = text
        block = Block(text, self._heading)
        self.blocks.append(block)
        for blocks in self._open_articles:
            blocks.append(block)


def _limit(blocks: Iterable[Block]) -> tuple[Block, ...]:
    """Return the blocks that fit the most text the plugin reads."""
    kept: list[Block] = []
    size = 0
    for block in blocks:
        size += len(block.text)
        if size > MAX_ARTICLE_CHARS:
            break
        kept.append(block)
    return tuple(kept)


def _length(blocks: Iterable[Block]) -> int:
    """Return the number of characters in the blocks."""
    return sum(len(block.text) for block in blocks)


def _clean(text: str) -> str:
    """Return a text on one line, without invisible characters."""
    return " ".join(re.sub(r"[\u200b-\u200f\u2060\ufeff\u00ad]", "", text).split())
