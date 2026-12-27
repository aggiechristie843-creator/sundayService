import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from sunday_service.config import Settings
from sunday_service.providers.base import ProviderError
from sunday_service.providers.listing import NFLListingProvider, SourceDiscovery, parse_listing
from sunday_service.server.app import create_app
from sunday_service.service import Service
from sunday_service.store import Store
from tests.fakes import FakeProvider

HTML = """<a href="/live/nfl/match/a/1" aria-label="A vs B">
<h3>A</h3><h3>B</h3><time datetime="2026-12-06T18:00:00Z">Upcoming</time></a>
<a href="/live/nfl/match/b/2"><h3>C</h3><h3>D</h3>Not started</a>
<a href="/live/nfl/match/a/1">Duplicate</a>
<a href="https://ad.example/live/nfl/match/c/3">Offsite</a>
<a href="/live/cfb/match/c/3">College</a>"""


def test_listing_includes_pregame_and_preserves_metadata() -> None:
    games = parse_listing(HTML, "https://games.example/nfl")
    assert len(games) == 2
    assert games[0].teams == ("A", "B")
    assert games[0].start is not None
    assert games[0].start.utcoffset() is not None
    assert games[1].title == "C vs D"
    assert games[1].start is None
    assert games[0].id == parse_listing(HTML, "https://games.example/nfl")[0].id


@pytest.mark.parametrize("value", ["bad", "2026-12-06T18:00:00"])
def test_invalid_or_naive_time_is_unknown(value: str) -> None:
    html = HTML.replace("2026-12-06T18:00:00Z", value)
    assert parse_listing(html, "https://games.example")[0].start is None


async def test_provider_fetches_only_listing() -> None:
    requests: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        assert "sunday-service/" in request.headers["user-agent"]
        return httpx.Response(200, text=HTML)

    provider = NFLListingProvider("https://games.example/nfl", httpx.MockTransport(respond))
    assert len(await provider.discover()) == 2
    assert requests == ["https://games.example/nfl"]


@pytest.mark.parametrize(("status", "body"), [(503, ""), (200, "<h1>Changed page</h1>")])
async def test_failed_refresh_preserves_snapshot_and_recovers(status: int, body: str) -> None:
    replies = iter([(200, HTML), (status, body), (200, HTML)])

    def respond(_request: httpx.Request) -> httpx.Response:
        code, html = next(replies)
        return httpx.Response(code, text=html)

    provider = NFLListingProvider("https://games.example/nfl", httpx.MockTransport(respond))
    discovery = SourceDiscovery(provider, 60)
    await discovery.refresh()
    previous = discovery.games
    success = discovery.succeeded_at
    await discovery.refresh()
    assert discovery.error
    assert discovery.games is previous
    assert discovery.succeeded_at == success
    await discovery.refresh()
    assert discovery.error is None


async def test_transport_failure() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    provider = NFLListingProvider("https://games.example/nfl", httpx.MockTransport(respond))
    with pytest.raises(ProviderError):
        await provider.discover()


async def test_periodic_loop_recovers_from_unexpected_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = NFLListingProvider("https://games.example/nfl")
    discovery = SourceDiscovery(provider, 60)
    refresh = AsyncMock(side_effect=[RuntimeError("bug"), None])
    monkeypatch.setattr(discovery, "refresh", refresh)
    sleep = AsyncMock(side_effect=[None, asyncio.CancelledError()])
    monkeypatch.setattr("sunday_service.providers.listing.asyncio.sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await discovery.run_forever()
    assert refresh.await_count == 2
    assert discovery.error == "Unexpected source discovery failure"


def test_server_runs_discovery_and_exposes_status() -> None:
    provider = NFLListingProvider(
        "https://games.example/nfl", httpx.MockTransport(lambda _: httpx.Response(200, text=HTML))
    )
    discovery = SourceDiscovery(provider, 3600)
    service = Service(Settings(), Store(":memory:"), FakeProvider([]))
    with TestClient(create_app(service, discovery=discovery)) as client:
        for _ in range(30):
            data = client.get("/api/sources").json()
            if data["succeeded_at"]:
                break
        assert data["enabled"]
        assert len(data["games"]) == 2
        assert data["error"] is None


def test_discovery_disabled_by_default() -> None:
    service = Service(Settings(), Store(":memory:"), FakeProvider([]))
    with TestClient(create_app(service, background_refresh=False)) as client:
        assert client.get("/api/sources").json()["enabled"] is False


def test_config_enables_discovery_without_manual_provider() -> None:
    from pydantic import HttpUrl

    settings = Settings(source_listing_url=HttpUrl("https://games.example/nfl"))
    service = Service(settings, Store(":memory:"), FakeProvider([]))
    with TestClient(create_app(service, background_refresh=False)) as client:
        data = client.get("/api/sources").json()
        assert data["enabled"] is True
        assert data["attempted_at"] is None


def flight_html(records: list[dict[str, str]]) -> str:
    import json

    document = "5:" + json.dumps(["$", "GameList", None, {"games": json.dumps(records)}]) + "\n"
    middle = len(document) // 2
    scripts = "".join(
        "<script>self.__next_f.push(" + json.dumps([1, chunk]) + ")</script>"
        for chunk in [document[:middle], document[middle:]]
    )
    return '<a href="/live/nfl/match/example/1"><h3>A</h3><h3>B</h3></a>' + scripts


def test_embedded_kickoff_uses_exact_game_id_and_joins_transport_chunks() -> None:
    html = flight_html(
        [
            {
                "_id": "1",
                "category": "NFL",
                "matchStartTime": "2026-12-06T18:00:00Z",
                "createdAt": "2026-11-01T00:00:00Z",
            },
            {"_id": "other", "category": "NFL", "matchStartTime": "2026-12-07T18:00:00Z"},
        ]
    )
    game = parse_listing(html, "https://games.example")[0]
    assert game.start is not None
    assert game.start.isoformat() == "2026-12-06T18:00:00+00:00"


@pytest.mark.parametrize("raw", ["invalid", "2026-12-06T18:00:00"])
def test_bad_embedded_kickoff_stays_unknown(raw: str) -> None:
    html = flight_html([{"_id": "1", "category": "NFL", "matchStartTime": raw}])
    assert parse_listing(html, "https://games.example")[0].start is None


def test_conflicting_embedded_kickoffs_are_not_guessed() -> None:
    html = flight_html(
        [
            {"_id": "1", "category": "NFL", "matchStartTime": "2026-12-06T18:00:00Z"},
            {"_id": "1", "category": "NFL", "matchStartTime": "2026-12-07T18:00:00Z"},
        ]
    )
    assert parse_listing(html, "https://games.example")[0].start is None


def test_unsupported_transport_or_unrelated_league_does_not_supply_time() -> None:
    html = flight_html([{"_id": "1", "category": "CFB", "matchStartTime": "2026-12-06T18:00:00Z"}])
    html += "<script>self.__next_f.push(notJSON)</script><script>self.__next_f.push([0])</script>"
    assert parse_listing(html, "https://games.example")[0].start is None
