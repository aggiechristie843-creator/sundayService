"""ESPN's public scoreboard JSON.

This API is undocumented: it has no published terms or stability promise. Sunday Service uses it
for personal, low-volume schedule lookups only (one request per league per day, cached),
keeps the parsing in one place, and fails soft so a change upstream doesn't take the guide down.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from typing import Any

import httpx
from pydantic import ValidationError

from sunday_service.core.models import Event, League, Team
from sunday_service.providers.base import ProviderError
from sunday_service.providers.http import RateLimiter, get_json, make_client

log = logging.getLogger(__name__)

BASE_URL = "https://site.api.espn.com/apis/site/v2/sports"

#: ESPN path segment for each league. The scoreboard shape is the same for all of them.
LEAGUE_PATHS: dict[League, str] = {
    League.NFL: "football/nfl",
    League.NBA: "basketball/nba",
    League.NHL: "hockey/nhl",
    League.MLB: "baseball/mlb",
}

#: Games in these states will not be played at the listed time, so they stay out of the guide.
SKIPPED_STATUSES = frozenset({"STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_SUSPENDED"})

# Broadcast markets in the order they should be listed.
_MARKET_ORDER = {"national": 0, "home": 1, "away": 2}


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"timestamp without timezone: {value!r}")
    return parsed


def _team(league: League, raw: Mapping[str, Any]) -> Team:
    abbreviation = str(raw["abbreviation"])
    return Team(
        id=f"{league.value}.{abbreviation.lower()}",
        name=str(raw.get("displayName") or raw["name"]),
        abbreviation=abbreviation,
        logo_url=raw.get("logo") or None,
    )


def _broadcasts(raw: Iterable[Mapping[str, Any]]) -> tuple[str, ...]:
    ordered = sorted(raw, key=lambda b: _MARKET_ORDER.get(str(b.get("market")), 99))
    names: list[str] = []
    for broadcast in ordered:
        for name in broadcast.get("names", []):
            if name and name not in names:
                names.append(str(name))
    return tuple(names)


def parse_event(league: League, raw: Mapping[str, Any]) -> Event | None:
    """Convert one ESPN scoreboard event, or return None if it doesn't belong in a guide."""
    competition = raw["competitions"][0]
    status = raw.get("status", {}).get("type", {}).get("name", "")
    if status in SKIPPED_STATUSES:
        log.info("skipping %s event %s: %s", league.display_name, raw.get("id"), status)
        return None
    if competition.get("timeValid") is False:
        log.info("skipping %s event %s: start time not set", league.display_name, raw.get("id"))
        return None

    sides = {c["homeAway"]: c["team"] for c in competition["competitors"]}
    venue = competition.get("venue", {}).get("fullName")
    return Event(
        id=f"espn.{league.value}.{raw['id']}",
        league=league,
        home=_team(league, sides["home"]),
        away=_team(league, sides["away"]),
        start=_parse_time(competition.get("startDate") or raw["date"]),
        venue=venue or None,
        broadcasts=_broadcasts(competition.get("broadcasts", [])),
    )


def parse_scoreboard(league: League, payload: Mapping[str, Any]) -> list[Event]:
    """Convert a scoreboard response. Malformed events are logged and skipped."""
    if not isinstance(payload.get("events"), list):
        raise ProviderError("ESPN scoreboard response has no 'events' list")
    events: list[Event] = []
    for raw in payload["events"]:
        try:
            event = parse_event(league, raw)
        except (KeyError, IndexError, TypeError, ValueError, ValidationError) as exc:
            log.warning(
                "skipping malformed %s event %s: %s",
                league.display_name,
                raw.get("id") if isinstance(raw, Mapping) else "?",
                exc,
            )
            continue
        if event is not None:
            events.append(event)
    return events


class ESPNProvider:
    """Fetches schedules from ESPN, one scoreboard request per league per day.

    ESPN's ``dates`` parameter is a US Eastern calendar day, so ``start`` should be too.
    """

    name = "espn"

    def __init__(
        self,
        client: httpx.AsyncClient | None = None,
        *,
        base_url: str = BASE_URL,
        min_interval: float = 0.5,
        backoff: float = 0.5,
    ) -> None:
        self._client = client or make_client()
        self._owns_client = client is None
        self._base_url = base_url.rstrip("/")
        self._limiter = RateLimiter(min_interval)
        self._backoff = backoff

    @property
    def leagues(self) -> frozenset[League]:
        return frozenset(LEAGUE_PATHS)

    def scoreboard_url(self, league: League) -> str:
        return f"{self._base_url}/{LEAGUE_PATHS[league]}/scoreboard"

    async def fetch(self, league: League, start: date, days: int) -> list[Event]:
        if league not in LEAGUE_PATHS:
            raise ProviderError(f"ESPN provider does not support {league.display_name}")
        if days < 1:
            raise ValueError("days must be at least 1")
        seen: dict[str, Event] = {}
        for offset in range(days):
            day = start + timedelta(days=offset)
            payload = await get_json(
                self._client,
                self.scoreboard_url(league),
                params={"dates": day.strftime("%Y%m%d")},
                limiter=self._limiter,
                backoff=self._backoff,
            )
            for event in parse_scoreboard(league, payload):
                seen.setdefault(event.id, event)
        return sorted(seen.values(), key=lambda e: (e.start, e.id))

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> ESPNProvider:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()
