"""Reads an article: fetches the page, takes its text out and cuts it into parts for the AI."""

from __future__ import annotations

import asyncio
import json
import re
import socket
from dataclasses import dataclass, field
from html.parser import HTMLParser
from ipaddress import IPv6Address, IPv6Network, ip_address
from typing import TYPE_CHECKING, Any, Final, override
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, TCPConnector, ThreadedResolver
from aiohttp.abc import AbstractResolver, ResolveResult
from music_assistant_models.errors import InvalidDataError, ResourceTemporarilyUnavailable

from music_assistant.constants import MASS_USER_AGENT
from music_assistant.helpers.util import is_public_url

if TYPE_CHECKING:
    from collections.abc import Iterable

MAX_PAGE_BYTES: Final = 5 * 1024 * 1024
MAX_ARTICLE_CHARS: Final = 200_000
MAX_REDIRECTS: Final = 5
MAX_LINKS: Final = 100
MAX_CREDIT_CHARS: Final = 100
FETCH_TIMEOUT: Final = ClientTimeout(total=30)

# characters of one part: small enough that the reply for it fits the output limit of most engines
PART_CHARS: Final = 7000
# a shorter line of a copied page is rather a part of its menu than its title
MIN_TITLE_CHARS: Final = 20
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
        "button",
        "iframe",
        "figcaption",
    }
)
_COMMENT_IDS: Final = frozenset({"comments", "respond", "disqus_thread"})
# an <article> with less text than this is a card that links to another article
_MIN_ARTICLE_CHARS: Final = 1500
# a page with less text than this only shows its article in a browser
_MIN_PAGE_CHARS: Final = 200
_PAGE_TYPES: Final = frozenset({"text/html", "application/xhtml+xml", "text/plain"})
# parts of an address that tell where a visitor came from, not which article it is
_TRACKING: Final = re.compile(r"utm_\w+|fbclid|gclid|mc_[ce]id|igshid", re.IGNORECASE)
# what the link to another list of songs has in its text
_LIST_WORDS: Final = re.compile(
    r"\b(tracks?|songs?|playlists?|albums?|recordings?|soundtracks?|(test|demo) (records?|music))\b",
    re.IGNORECASE,
)
# IPv4 addresses inside IPv6 ones, for networks without IPv4
_NAT64: Final = IPv6Network("64:ff9b::/96")


class ArticleBlockedError(ResourceTemporarilyUnavailable):
    """The website did not give the page to the server; the user can paste its text instead."""


@dataclass(frozen=True)
class Block:
    """A heading or a paragraph of the article."""

    text: str
    heading: bool = False


@dataclass(frozen=True)
class Link:
    """A link to an article that may hold more songs."""

    title: str
    url: str


@dataclass(frozen=True)
class Article:
    """The readable text of an article."""

    title: str
    blocks: tuple[Block, ...]
    url: str | None = None
    # other lists of songs on the same site, as some pages hold little else
    links: tuple[Link, ...] = ()
    # who to credit, "" when the page does not tell
    site: str = ""
    author: str = ""


class PublicResolver(AbstractResolver):
    """Looks up the addresses of websites, and leaves out those of the network at home."""

    def __init__(self) -> None:
        """Initialize with the resolver of the system."""
        self._resolver = ThreadedResolver()

    @override
    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        """
        Return the public addresses of a host.

        :param host: The host.
        :param port: The port to connect to.
        :param family: The kind of address to look for.
        :raises OSError: When it has none.
        """
        found = await self._resolver.resolve(host, port, family)
        if public := [result for result in found if _is_public(result["host"])]:
            return public
        raise OSError(None, "The address is not on the internet")

    @override
    async def close(self) -> None:
        """Release the resolver of the system."""
        await self._resolver.close()


def open_session() -> ClientSession:
    """
    Return an HTTP session that only reaches the internet, to be closed after use.

    The addresses come from users and from redirects, which may not lead the server to a device
    on its own network, whatever the name of the host.
    """
    return ClientSession(
        connector=TCPConnector(resolver=PublicResolver()),
        headers={"User-Agent": MASS_USER_AGENT},
    )


def check_url(url: str) -> str:
    """
    Return the address of an article, without what only tracks the visitor.

    :param url: The address as the user gave it.
    :raises InvalidDataError: When it is no address of a page on the internet.
    """
    url = url.strip()
    if "://" not in url:
        url = f"https://{url}"
    try:
        parts = urlsplit(url)
        host, port = (parts.hostname or "").lower(), parts.port
    except ValueError as err:
        raise InvalidDataError("That is not a web address.") from err
    if (
        parts.scheme not in {"http", "https"}
        or re.search(r"\s", url)
        or port not in {None, 80, 443}
        or parts.username is not None
        or not is_public_url(f"https://{parts.netloc}")
    ):
        raise InvalidDataError("That is not the address of a page on the internet.")
    query = urlencode(
        [
            (name, value)
            for name, value in parse_qsl(parts.query, keep_blank_values=True)
            if not _TRACKING.fullmatch(name)
        ]
    )
    if not parts.path.strip("/") and not query:
        raise InvalidDataError("Give the address of an article, not of a whole site.")
    host = f"[{host}]" if ":" in host else host
    return f"https://{host}{parts.path or '/'}{'?' if query else ''}{query}"


async def fetch_article(session: ClientSession, url: str) -> Article:
    """
    Fetch an article and return its text.

    :param session: An HTTP session of open_session.
    :param url: The address of the article.
    :raises ArticleBlockedError: When the site does not give the text of the page.
    """
    target = check_url(url)
    for _ in range(MAX_REDIRECTS + 1):
        site = get_site(target)
        try:
            async with session.get(
                target, timeout=FETCH_TIMEOUT, allow_redirects=False
            ) as response:
                if response.status in {301, 302, 303, 307, 308}:
                    target = check_url(urljoin(target, response.headers.get("Location", "")))
                    continue
                if response.status in {404, 410}:
                    raise InvalidDataError(f"{site} has no page at that address.")
                if response.status != 200:
                    raise ArticleBlockedError(
                        f"{site} did not give the page (HTTP {response.status})."
                    )
                if response.content_type not in _PAGE_TYPES:
                    raise InvalidDataError("That address is not of a web page.")
                body = bytearray()
                async for data in response.content.iter_chunked(64 * 1024):
                    body += data
                    if len(body) > MAX_PAGE_BYTES:
                        raise InvalidDataError("That page is too large to read.")
                charset = response.charset
        except (ClientError, TimeoutError) as err:
            raise ArticleBlockedError(f"{site} could not be reached.") from err
        # a long page takes a while to parse, which may not hold up playback
        article = await asyncio.to_thread(_read_page, bytes(body), charset, target)
        if _length(article.blocks) < _MIN_PAGE_CHARS:
            raise ArticleBlockedError(f"{site} only shows this page in a browser.")
        return article
    raise ArticleBlockedError(f"{get_site(target)} redirected the page too often.")


def _read_page(body: bytes, charset: str | None, url: str) -> Article:
    """Return the article in a page as it was sent."""
    if charset is None:
        # older sites only tell it in the page itself
        declared = re.search(rb"""<meta[^>]+charset=["']?([\w-]+)""", body[:4096], re.IGNORECASE)
        charset = declared[1].decode("ascii", "ignore") if declared else "utf-8"
    try:
        html = body.decode(charset, errors="replace")
    except LookupError:
        html = body.decode("utf-8", errors="replace")
    return parse_html(html, url)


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
    longest = max(parser.articles, key=lambda found: _length(found.blocks), default=_Content())
    content = longest if _length(longest.blocks) >= _MIN_ARTICLE_CHARS else parser.page
    title = parser.meta_title or parser.first_h1 or _clean(parser.page_title) or "Test tracks"
    return Article(
        title=_strip_site(title, parser.site_name, url),
        blocks=_limit(content.blocks),
        url=url,
        links=_find_lists(content.links, url) if url else (),
        site=parser.site_name[:MAX_CREDIT_CHARS],
        author=_find_author(parser),
    )


def parse_text(text: str, title: str) -> Article:
    """
    Return the article in a text the user pasted.

    :param text: The text of the article.
    :param title: The title the user gave. Without one it is the first line that can be a title,
        as a copied page often starts with its menu.
    """
    lines = [line for raw in text.splitlines() if (line := _clean(raw))]
    if not lines:
        raise InvalidDataError("Paste the text of the article.")
    # pasted text lost its markup: a short line that is no sentence is most likely a heading
    blocks = [Block(line, heading=len(line) <= 100 and line[-1] not in ".:;,") for line in lines]
    title = _clean(title) or next(
        (block.text for block in blocks if block.heading and len(block.text) >= MIN_TITLE_CHARS),
        "Pasted article",
    )
    return Article(title=title, blocks=_limit(blocks))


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


@dataclass
class _Content:
    """What an element of a page holds."""

    blocks: list[Block] = field(default_factory=list)
    # the text and the address of each link
    links: list[tuple[str, str]] = field(default_factory=list)


class _ArticleParser(HTMLParser):
    """Collects the headings, paragraphs and links of a page, per <article> and for the whole page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.page = _Content()
        self.articles: list[_Content] = []
        self.meta_title = ""
        self.site_name = ""
        self.meta_author = ""
        # what the page tells search engines about itself, as JSON
        self.data: list[str] = []
        self._in_data = False
        self.page_title = ""
        self.first_h1 = ""
        self._open_articles: list[_Content] = []
        self._text: list[str] = []
        # the link being read
        self._link = ""
        self._link_text: list[str] = []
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
            self._read_meta(attributes)
            return
        if tag in _SKIPPED_TAGS or attributes.get("id") in _COMMENT_IDS:
            self.flush()
            self._skipped, self._skip_depth = tag, 1
            self._in_data = attributes.get("type") == "application/ld+json"
            return
        if tag == "title":
            self._in_title = True
        if tag == "a":
            self._link = attributes.get("href") or ""
            self._link_text.clear()
        if tag in _BLOCK_TAGS:
            self.flush()
            self._heading = tag in HEADINGS or (self._heading and tag == "br")
            self._in_h1 = tag == "h1"
        if tag == "article":
            content = _Content()
            self.articles.append(content)
            self._open_articles.append(content)

    def _read_meta(self, attributes: dict[str, str | None]) -> None:
        """Keep what a <meta> element tells about the page."""
        content = _clean(attributes.get("content") or "")
        if attributes.get("property") == "og:title":
            self.meta_title = content
        elif attributes.get("property") == "og:site_name":
            self.site_name = content
        elif (attributes.get("name") or "").lower() == "author":
            self.meta_author = content

    @override
    def handle_endtag(self, tag: str) -> None:
        if self._skipped:
            self._skip_depth -= tag == self._skipped
            if self._skip_depth <= 0:
                self._skipped = ""
                self._in_data = False
            return
        if tag == "title":
            self._in_title = False
        if tag == "a" and self._link:
            link = (_clean("".join(self._link_text)), self._link)
            for content in (self.page, *self._open_articles):
                content.links.append(link)
            self._link = ""
        if tag in _BLOCK_TAGS:
            self.flush()
            self._heading = self._in_h1 = False
        if tag == "article" and self._open_articles:
            self._open_articles.pop()

    @override
    def handle_data(self, data: str) -> None:
        if self._in_data:
            self.data.append(data)
        if self._skipped:
            return
        if self._in_title:
            self.page_title += data
        else:
            self._text.append(data)
            if self._link:
                self._link_text.append(data)

    def flush(self) -> None:
        """End the current paragraph."""
        text = _clean("".join(self._text))
        self._text.clear()
        if not text:
            return
        if self._in_h1 and not self.first_h1:
            self.first_h1 = text
        block = Block(text, self._heading)
        for content in (self.page, *self._open_articles):
            content.blocks.append(block)


def _find_lists(links: Iterable[tuple[str, str]], page: str) -> tuple[Link, ...]:
    """Return the links of a page that lead to other lists of songs on its site."""
    found: dict[str, Link] = {}
    for text, address in links:
        if not MIN_TITLE_CHARS <= len(text) <= 200 or not _LIST_WORDS.search(text):
            continue
        try:
            url = check_url(urljoin(page, address))
        except InvalidDataError, ValueError:
            continue
        if url != page and get_site(url) == get_site(page):
            found.setdefault(url, Link(text, url))
    return tuple(found.values())[:MAX_LINKS]


def _find_author(parser: _ArticleParser) -> str:
    """Return who wrote the article of a page, "" when it does not tell."""
    names = [parser.meta_author]
    for data in parser.data:
        try:
            names += _find_names(json.loads(data))
        except ValueError, RecursionError:
            continue
    for name in names:
        # some pages give an address, or name the site itself
        if name and "://" not in name and _squash(name) != _squash(parser.site_name):
            return name[:MAX_CREDIT_CHARS]
    return ""


def _find_names(data: Any) -> list[str]:
    """Return the authors of the articles in the data of a page, together per article."""
    if isinstance(data, list):
        return [name for entry in data for name in _find_names(entry)]
    if not isinstance(data, dict):
        return []
    if re.search(r"Article|BlogPosting|Review", str(data.get("@type"))) and "author" in data:
        authors = data["author"] if isinstance(data["author"], list) else [data["author"]]
        found = [author.get("name") if isinstance(author, dict) else author for author in authors]
        return [", ".join(_clean(name) for name in found if isinstance(name, str))]
    return _find_names(data.get("@graph"))


def _strip_site(title: str, site_name: str, url: str | None) -> str:
    """Return the title of a page without the name of the site after it."""
    head, separator, tail = re.sub(r"\s+[|\u2013\u2014-]\s+", "\n", title).rpartition("\n")
    names = {_squash(site_name), *map(_squash, get_site(url or "").split("."))}
    if separator and (name := _squash(tail)) and name in names:
        return title[: len(title) - len(tail)].rstrip(" |\u2013\u2014-") if head else title
    return title


def _squash(text: str) -> str:
    """Return only the letters and digits of a text, in lower case."""
    return re.sub(r"[\W_]+", "", text.casefold())


def get_site(url: str) -> str:
    """Return the name of the site of an address."""
    return (urlsplit(url).hostname or "").removeprefix("www.")


def _is_public(address: str) -> bool:
    """Return whether an IP address is on the internet."""
    ip = ip_address(address.partition("%")[0])
    if isinstance(ip, IPv6Address):
        if ip in _NAT64:
            ip = ip_address(int(ip) & 0xFFFFFFFF)
        elif ip.ipv4_mapped or ip.sixtofour:
            ip = ip.ipv4_mapped or ip.sixtofour or ip
    return ip.is_global and not ip.is_multicast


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
