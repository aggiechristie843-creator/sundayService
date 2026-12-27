import json
import logging
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from sunday_service.core.models import League
from sunday_service.providers.base import ProviderError, ScheduleProvider
from sunday_service.providers.espn import (
    BASE_URL,
    ESPNProvider,
    parse_event,
    parse_scoreboard,
)
from sunday_service.providers.http import make_client

FIXTURES = Path(__file__).parent / "fixtures" / "espn"
NBA_URL = f"{BASE_URL}/basketball/nba/scoreboard"


def load(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / name).read_text())
    return data


@pytest.fixture
def scheduled() -> dict[str, Any]:
    return load("nba-20261207.json")


@pytest.fixture
def final() -> dict[str, Any]:
    return load("nba-20261205.json")


@pytest.fixture
def provider() -> ESPNProvider:
    # No delay between requests in tests.
    return ESPNProvider(make_client(), min_interval=0, backoff=0)


# --- parsing -----------------------------------------------------------------------------


def test_parses_real_scoreboard(scheduled: dict[str, Any]) -> None:
    events = parse_scoreboard(League.NBA, scheduled)
    assert [e.title for e in events] == [
        "Miami Heat at Indiana Pacers",
        "Charlotte Hornets at Toronto Raptors",
        "Brooklyn Nets at Chicago Bulls",
        "Golden State Warriors at New Orleans Pelicans",
    ]
    first = events[0]
    assert first.id == "espn.nba.401937103"
    assert first.league is League.NBA
    assert first.start == datetime(2026, 12, 8, 0, 0, tzinfo=UTC)
    assert first.home.id == "nba.ind"
    assert first.away.abbreviation == "MIA"
    assert (
        str(first.home.logo_url) == "https://a.espncdn.com/i/teamlogos/nba/500/scoreboard/ind.png"
    )
    assert first.venue == "Gainbridge Fieldhouse"
    assert first.broadcasts == ("NBCSN", "DAZN IND")


def test_game_without_broadcasts(scheduled: dict[str, Any]) -> None:
    events = parse_scoreboard(League.NBA, scheduled)
    assert events[1].broadcasts == ()


def test_broadcasts_ordered_national_first_and_deduplicated(scheduled: dict[str, Any]) -> None:
    raw = scheduled["events"][0]
    raw["competitions"][0]["broadcasts"] = [
        {"market": "away", "names": ["Away TV"]},
        {"market": "home", "names": ["Home TV", "Away TV"]},
        {"market": "national", "names": ["ESPN"]},
        {"market": "other", "names": ["", "League Pass"]},
    ]
    event = parse_event(League.NBA, raw)
    assert event is not None
    assert event.broadcasts == ("ESPN", "Home TV", "Away TV", "League Pass")


def test_completed_games_are_kept(final: dict[str, Any]) -> None:
    # Finished games still belong in the guide's past window.
    assert len(parse_scoreboard(League.NBA, final)) == 2


@pytest.mark.parametrize("status", ["STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_SUSPENDED"])
def test_skips_games_that_will_not_be_played(scheduled: dict[str, Any], status: str) -> None:
    raw = scheduled["events"][0]
    raw["status"]["type"]["name"] = status
    assert parse_event(League.NBA, raw) is None


def test_skips_games_without_a_confirmed_time(scheduled: dict[str, Any]) -> None:
    raw = scheduled["events"][0]
    raw["competitions"][0]["timeValid"] = False
    assert parse_event(League.NBA, raw) is None


def test_falls_back_to_event_date(scheduled: dict[str, Any]) -> None:
    raw = scheduled["events"][0]
    del raw["competitions"][0]["startDate"]
    event = parse_event(League.NBA, raw)
    assert event is not None
    assert event.start == datetime(2026, 12, 8, tzinfo=UTC)


def test_malformed_events_are_skipped_not_fatal(
    scheduled: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    del scheduled["events"][0]["competitions"][0]["competitors"]
    scheduled["events"][1]["competitions"][0]["startDate"] = "2026-12-08T00:30"  # no timezone
    scheduled["events"].append("not an object")
    with caplog.at_level(logging.WARNING):
        events = parse_scoreboard(League.NBA, scheduled)
    assert [e.id for e in events] == ["espn.nba.401937105", "espn.nba.401937106"]
    assert caplog.text.count("skipping malformed") == 3


def test_missing_events_list_is_an_error() -> None:
    with pytest.raises(ProviderError, match="no 'events' list"):
        parse_scoreboard(League.NBA, {"code": 400, "message": "Failed to get events endpoint."})


# --- fetching ----------------------------------------------------------------------------


def test_provider_satisfies_protocol(provider: ESPNProvider) -> None:
    assert isinstance(provider, ScheduleProvider)
    assert provider.leagues == frozenset(League)


@respx.mock
async def test_fetch_requests_one_scoreboard_per_day(
    provider: ESPNProvider, scheduled: dict[str, Any], final: dict[str, Any]
) -> None:
    route = respx.get(NBA_URL)
    route.side_effect = lambda request: httpx.Response(
        200,
        json={
            "20261205": final,
            "20261206": {"events": []},
            "20261207": scheduled,
        }[request.url.params["dates"]],
    )
    async with provider:
        events = await provider.fetch(League.NBA, date(2026, 12, 5), days=3)

    assert route.call_count == 3
    assert [r.request.url.params["dates"] for r in route.calls] == [
        "20261205",
        "20261206",
        "20261207",
    ]
    assert len(events) == 6
    assert events == sorted(events, key=lambda e: e.start)
    assert route.calls[0].request.headers["user-agent"].startswith("sunday-service/")


@respx.mock
async def test_fetch_deduplicates_events(provider: ESPNProvider, scheduled: dict[str, Any]) -> None:
    respx.get(NBA_URL).respond(200, json=scheduled)
    events = await provider.fetch(League.NBA, date(2026, 12, 7), days=2)
    assert len(events) == 4


@respx.mock
async def test_fetch_retries_server_errors(
    provider: ESPNProvider, scheduled: dict[str, Any]
) -> None:
    route = respx.get(NBA_URL)
    route.side_effect = [
        httpx.Response(503),
        httpx.ConnectTimeout("slow"),
        httpx.Response(200, json=scheduled),
    ]
    events = await provider.fetch(League.NBA, date(2026, 12, 7), days=1)
    assert route.call_count == 3
    assert len(events) == 4


@respx.mock
async def test_fetch_gives_up_after_three_attempts(provider: ESPNProvider) -> None:
    route = respx.get(NBA_URL).respond(503)
    with pytest.raises(ProviderError, match="HTTP 503"):
        await provider.fetch(League.NBA, date(2026, 12, 7), days=1)
    assert route.call_count == 3


@respx.mock
async def test_fetch_does_not_retry_client_errors(provider: ESPNProvider) -> None:
    route = respx.get(NBA_URL).respond(404)
    with pytest.raises(ProviderError, match="HTTP 404"):
        await provider.fetch(League.NBA, date(2026, 12, 7), days=1)
    assert route.call_count == 1


@respx.mock
async def test_fetch_reports_network_failure(provider: ESPNProvider) -> None:
    respx.get(NBA_URL).mock(side_effect=httpx.ConnectError("no route"))
    with pytest.raises(ProviderError, match="failed"):
        await provider.fetch(League.NBA, date(2026, 12, 7), days=1)


@respx.mock
async def test_fetch_reports_invalid_json(provider: ESPNProvider) -> None:
    respx.get(NBA_URL).respond(200, text="<html>maintenance</html>")
    with pytest.raises(ProviderError, match="valid JSON"):
        await provider.fetch(League.NBA, date(2026, 12, 7), days=1)


async def test_fetch_rejects_bad_days(provider: ESPNProvider) -> None:
    with pytest.raises(ValueError, match="at least 1"):
        await provider.fetch(League.NBA, date(2026, 12, 7), days=0)


async def test_fetch_rejects_unsupported_league(
    provider: ESPNProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(
        __import__("sunday_service.providers.espn").providers.espn.LEAGUE_PATHS, League.NBA
    )
    with pytest.raises(ProviderError, match="does not support NBA"):
        await provider.fetch(League.NBA, date(2026, 12, 7), days=1)


def test_scoreboard_urls() -> None:
    provider = ESPNProvider(base_url="https://example.com/sports/")
    assert (
        provider.scoreboard_url(League.NFL) == "https://example.com/sports/football/nfl/scoreboard"
    )
    assert (
        provider.scoreboard_url(League.MLB) == "https://example.com/sports/baseball/mlb/scoreboard"
    )


async def test_closes_only_its_own_client() -> None:
    shared = httpx.AsyncClient()
    async with ESPNProvider(shared):
        pass
    assert not shared.is_closed
    await shared.aclose()

    owned = ESPNProvider()
    await owned.aclose()
    assert owned._client.is_closed
