"""Crawl the mock site: list pages -> detail pages -> .m3u8 links -> an M3U for Jellyfin.

Run the site first (``uv run python -m practice.mocksite``), then::

    uv run python -m practice.scraper --base-url http://127.0.0.1:8765 --out practice/out/mock.m3u

The scraper reads robots.txt first, skips what it disallows, and waits the crawl delay
between requests. Only point it at the mock site or another site you own.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from pydantic import HttpUrl

from practice.scraper import parse
from sunday_service.core.models import Channel
from sunday_service.output.m3u import build_playlist

USER_AGENT = "sunday-service-practice-scraper/0.1 (+local mock site)"


@dataclass(frozen=True, slots=True)
class StreamLink:
    url: str
    #: Which technique found it: "direct", "js-api" or "base64".
    found_by: str


@dataclass(slots=True)
class ScrapedGame:
    slug: str
    url: str
    title: str
    league: str
    start: datetime | None
    streams: list[StreamLink] = field(default_factory=list)


@dataclass(slots=True)
class CrawlReport:
    games: list[ScrapedGame] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    requests: int = 0


def is_hls(url: str) -> bool:
    return urlsplit(url).path.endswith(".m3u8")


class Scraper:
    def __init__(
        self,
        client: httpx.Client,
        base_url: str,
        *,
        sleep: Callable[[float], None] = time.sleep,
        max_pages: int = 50,
    ) -> None:
        self.client = client
        self.base_url = base_url.rstrip("/") + "/"
        self.sleep = sleep
        self.max_pages = max_pages
        self.robots = RobotFileParser()
        self.delay = 0.0
        self.report = CrawlReport()
        self._last_request: float | None = None

    # -- HTTP ---------------------------------------------------------------------

    def _get(self, url: str) -> httpx.Response:
        if self._last_request is not None and self.delay:
            wait = self.delay - (time.monotonic() - self._last_request)
            if wait > 0:
                self.sleep(wait)
        self._last_request = time.monotonic()
        self.report.requests += 1
        response = self.client.get(url, headers={"User-Agent": USER_AGENT})
        response.raise_for_status()
        return response

    def _allowed(self, url: str) -> bool:
        if urlsplit(url).netloc != urlsplit(self.base_url).netloc:
            return False  # stay on the site we were pointed at
        if not self.robots.can_fetch(USER_AGENT, url):
            self.report.skipped.append(url)
            return False
        return True

    def load_robots(self) -> None:
        url = urljoin(self.base_url, "/robots.txt")
        try:
            text = self._get(url).text
        except httpx.HTTPStatusError:
            text = ""  # no robots.txt means everything is allowed
        self.robots.parse(text.splitlines())
        self.delay = float(self.robots.crawl_delay(USER_AGENT) or 0)

    # -- Crawl --------------------------------------------------------------------

    def discover_games(self) -> list[str]:
        """Follow the list pages' "next" links and collect every detail page URL."""
        urls: dict[str, None] = {}
        page_url: str | None = self.base_url
        pages = 0
        while page_url and pages < self.max_pages and self._allowed(page_url):
            page = parse.parse(self._get(page_url).text)
            pages += 1
            for href in parse.game_links(page):
                urls.setdefault(urljoin(page_url, href), None)
            nxt = parse.next_page(page)
            page_url = urljoin(page_url, nxt) if nxt else None
        return [u for u in urls if self._allowed(u)]

    def scrape_game(self, url: str) -> ScrapedGame:
        page = parse.parse(self._get(url).text)
        candidates = [StreamLink(u, "direct") for u in parse.direct_stream_links(page)]
        candidates += [StreamLink(u, "base64") for u in parse.decoded_data_srcs(page)]
        api = parse.api_base(page)
        if api and page.player_game:
            api_url = urljoin(url, api + page.player_game)
            if self._allowed(api_url):
                data = self._get(api_url).json()
                candidates += [StreamLink(s["url"], "js-api") for s in data.get("streams", [])]
        seen: set[str] = set()
        streams = []
        for link in candidates:
            absolute = urljoin(url, link.url)
            if is_hls(absolute) and absolute not in seen:
                seen.add(absolute)
                streams.append(StreamLink(absolute, link.found_by))
        start = datetime.fromisoformat(page.start) if page.start else None
        slug = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
        return ScrapedGame(
            slug=slug,
            url=url,
            title=page.title or slug,
            league=page.league or "Unknown",
            start=start,
            streams=streams,
        )

    def run(self) -> CrawlReport:
        self.load_robots()
        for url in self.discover_games():
            self.report.games.append(self.scrape_game(url))
        return self.report


def to_playlist(games: list[ScrapedGame], *, all_streams: bool = False) -> str:
    """Build an M3U with Sunday Service's own writer: one channel per game (or per stream)."""
    channels = []
    for game in games:
        chosen = game.streams if all_streams else game.streams[:1]
        for n, stream in enumerate(chosen, start=1):
            suffix = f".{n}" if all_streams else ""
            name = f"{game.title} ({n})" if all_streams else game.title
            channels.append(
                Channel(
                    id=f"mock.{game.slug}{suffix}",
                    name=name,
                    group=f"Mock {game.league}",
                    stream_url=HttpUrl(stream.url),
                )
            )
    return build_playlist(channels)
