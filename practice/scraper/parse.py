"""Pull what the scraper needs out of the mock site's HTML, using only the standard library.

:class:`PageParser` walks a page once and records links, ``data-*`` attributes, script
text and a few detail fields. The functions below turn that into answers.
"""

from __future__ import annotations

import base64
import binascii
import re
from dataclasses import dataclass
from html.parser import HTMLParser

#: Matches the API base URL in the detail page script: ``const API = "/api/streams/";``
API_PATTERN = re.compile(r"""const\s+API\s*=\s*["']([^"']+)["']""")


@dataclass
class Link:
    href: str
    classes: frozenset[str]
    rel: str | None


class PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[Link] = []
        self.data_srcs: list[str] = []
        self.scripts: list[str] = []
        self.player_game: str | None = None
        self.title: str | None = None
        self.league: str | None = None
        self.start: str | None = None
        self._capture: str | None = None
        self._buffer: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k: v or "" for k, v in attrs}
        classes = frozenset(a.get("class", "").split())
        if tag == "a" and "href" in a:
            self.links.append(Link(a["href"], classes, a.get("rel")))
        if "data-src" in a:
            self.data_srcs.append(a["data-src"])
        if a.get("id") == "player" and "data-game" in a:
            self.player_game = a["data-game"]
        if tag == "time" and self.start is None and "datetime" in a:
            self.start = a["datetime"]
        if tag == "script":
            self._begin("script")
        elif tag == "h1" and self.title is None:
            self._begin("title")
        elif tag == "span" and "league" in classes and self.league is None:
            self._begin("league")

    def handle_data(self, data: str) -> None:
        if self._capture is not None:
            self._buffer.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._capture is None:
            return
        text = "".join(self._buffer)
        match (self._capture, tag):
            case ("script", "script"):
                self.scripts.append(text)
            case ("title", "h1"):
                self.title = text.strip()
            case ("league", "span"):
                self.league = text.strip()
            case _:
                return
        self._capture = None

    def _begin(self, what: str) -> None:
        self._capture = what
        self._buffer = []


def parse(html: str) -> PageParser:
    parser = PageParser()
    parser.feed(html)
    parser.close()
    return parser


def game_links(page: PageParser) -> list[str]:
    """Detail page links on a list page, in page order, without duplicates."""
    seen: dict[str, None] = {}
    for link in page.links:
        if "game-link" in link.classes:
            seen.setdefault(link.href, None)
    return list(seen)


def next_page(page: PageParser) -> str | None:
    return next((link.href for link in page.links if link.rel == "next"), None)


def direct_stream_links(page: PageParser) -> list[str]:
    return [link.href for link in page.links if "stream" in link.classes]


def decoded_data_srcs(page: PageParser) -> list[str]:
    """``data-src`` values, base64-decoded when they decode to text, else as they are."""
    out = []
    for value in page.data_srcs:
        try:
            out.append(base64.b64decode(value, validate=True).decode())
        except (binascii.Error, UnicodeDecodeError):
            out.append(value)
    return out


def api_base(page: PageParser) -> str | None:
    """The stream API base URL, if a script on the page defines one."""
    for script in page.scripts:
        if match := API_PATTERN.search(script):
            return match.group(1)
    return None
