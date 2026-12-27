"""Discover NFL game pages without visiting or starting their video players."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, HttpUrl

from sunday_service.capture import GameParser
from sunday_service.core.models import AwareDatetime
from sunday_service.providers.base import ProviderError
from sunday_service.providers.http import DEFAULT_TIMEOUT, USER_AGENT

if TYPE_CHECKING:
    from sunday_service.store import Store


class DiscoveredGame(BaseModel):
    id: str
    title: str
    page_url: HttpUrl
    league: str = "nfl"
    teams: tuple[str, ...] = ()
    start: AwareDatetime | None = None


class ListingParser(GameParser):
    def __init__(self, base_url: str) -> None:
        super().__init__(base_url)
        self.metadata: dict[str, tuple[tuple[str, ...], datetime | None]] = {}
        self._start: datetime | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        super().handle_starttag(tag, attrs)
        if tag == "a":
            self._start = None
        if tag == "time" and self._url:
            value = dict(attrs).get("datetime")
            if value:
                try:
                    parsed = datetime.fromisoformat(value)
                    if parsed.tzinfo is not None:
                        self._start = parsed
                except ValueError:
                    pass

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._url:
            self.metadata.setdefault(self._url, (tuple(self._teams), self._start))
        super().handle_endtag(tag)


def parse_listing(html: str, base_url: str) -> list[DiscoveredGame]:
    from sunday_service.providers.card_listing import parse_games

    card_games = parse_games(html, base_url)
    if card_games:
        return card_games
    parser = ListingParser(base_url)
    parser.feed(html)
    parser.close()
    embedded = embedded_kickoffs(html)
    return [
        DiscoveredGame(
            id="source.nfl." + hashlib.sha256(game.url.encode()).hexdigest()[:20],
            title=game.title,
            page_url=HttpUrl(game.url),
            teams=parser.metadata[game.url][0],
            start=select_kickoff(
                parser.metadata[game.url][1],
                embedded.get(urlsplit(game.url).path.rstrip("/").rsplit("/", 1)[-1], set()),
            ),
        )
        for game in parser.games.values()
    ]


def select_kickoff(explicit: datetime | None, embedded: set[datetime]) -> datetime | None:
    values = set(embedded)
    if explicit is not None:
        values.add(explicit)
    return next(iter(values)) if len(values) == 1 else None


def embedded_kickoffs(html: str) -> dict[str, set[datetime]]:
    """Read server-rendered Next.js Flight JSON; never execute page scripts.

    Timestamps are tied to the exact game _id, not dates found elsewhere on the page.
    Joining transport chunks supports JSON split across multiple script blocks.
    """
    decoder = json.JSONDecoder()
    chunks = []
    for match in re.finditer(r"self\.__next_f\.push\(", html):
        try:
            payload, _ = decoder.raw_decode(html[match.end() :])
        except ValueError:
            continue
        if (
            isinstance(payload, list)
            and len(payload) == 2
            and payload[0] == 1
            and isinstance(payload[1], str)
        ):
            chunks.append(payload[1])
    found: dict[str, set[datetime]] = {}

    def visit(value: Any, depth: int = 0) -> None:
        if depth > 20:
            return
        if isinstance(value, dict):
            identifier = value.get("_id")
            if isinstance(identifier, str) and str(value.get("category", "")).casefold() == "nfl":
                raw = value.get("matchStartTime")
                if isinstance(raw, str):
                    try:
                        stamp = datetime.fromisoformat(raw)
                        if stamp.tzinfo is not None:
                            found.setdefault(identifier, set()).add(stamp)
                    except ValueError:
                        pass
            for item in value.values():
                visit(item, depth + 1)
        elif isinstance(value, list):
            for item in value:
                visit(item, depth + 1)
        elif isinstance(value, str) and value.startswith(("{", "[")):
            with suppress(ValueError):
                visit(json.loads(value), depth + 1)

    for line in "".join(chunks).splitlines():
        _, separator, value = line.partition(":")
        if separator:
            try:
                visit(json.loads(value))
            except ValueError:
                continue
    return found


class SourceProvider(Protocol):
    async def discover(self) -> list[DiscoveredGame]: ...


@dataclass
class NFLListingProvider:
    url: str
    transport: httpx.AsyncBaseTransport | None = None

    async def discover(self) -> list[DiscoveredGame]:
        try:
            async with httpx.AsyncClient(
                timeout=DEFAULT_TIMEOUT,
                follow_redirects=True,
                headers={"User-Agent": USER_AGENT, "Accept": "text/html"},
                transport=self.transport,
            ) as client:
                response = await client.get(self.url)
                response.raise_for_status()
            games = parse_listing(response.text, str(response.url))
        except httpx.HTTPError as exc:
            raise ProviderError("Source listing request failed") from exc
        if not games:
            # An empty/changed page is not proof that the last known games disappeared.
            raise ProviderError("Source listing contains no recognized NFL game links")
        return games


@dataclass
class SourceDiscovery:
    provider: SourceProvider
    interval_seconds: float
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    store: Store | None = None
    listing_key: str = "nfl-listing"
    on_discovered: Callable[[list[DiscoveredGame]], None] | None = None
    preparation_error: str | None = field(default=None, init=False)
    games: list[DiscoveredGame] = field(default_factory=list, init=False)
    succeeded_at: datetime | None = field(default=None, init=False)
    attempted_at: datetime | None = field(default=None, init=False)
    error: str | None = field(default=None, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    async def refresh(self) -> None:
        async with self._lock:
            self.attempted_at = self.clock()
            try:
                games = await self.provider.discover()
            except ProviderError as exc:
                self.error = str(exc)
                if self.store is not None:
                    self.store.record_source_failure(
                        self.listing_key, self.error, self.attempted_at
                    )
                return
            if self.store is not None:
                self.store.replace_sources(self.listing_key, games, self.clock())
            self.games = games
            self.succeeded_at = self.clock()
            self.error = None
            self.prepare()

    def prepare(self) -> None:
        if self.on_discovered is None:
            return
        try:
            self.on_discovered(self.games)
            self.preparation_error = None
        except (OSError, ValueError):
            self.preparation_error = "Automatic player recipes could not be prepared"

    def restore(self) -> None:
        if self.store is None:
            return
        self.games = self.store.discovered_games(self.listing_key)
        status = self.store.source_refresh_status(self.listing_key)
        if status and status["attempted_at"]:
            self.attempted_at = datetime.fromisoformat(status["attempted_at"])
            self.succeeded_at = (
                datetime.fromisoformat(status["succeeded_at"]) if status["succeeded_at"] else None
            )
            self.error = status["error"]

    async def run_forever(self) -> None:
        while True:
            try:
                await self.refresh()
            except Exception:
                # Keep discovery independent of provider bugs and schedule refreshes.
                self.error = "Unexpected source discovery failure"
            await asyncio.sleep(self.interval_seconds)
