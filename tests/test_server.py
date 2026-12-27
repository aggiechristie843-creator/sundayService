import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from pydantic import HttpUrl

from sunday_service.config import Settings
from sunday_service.core.models import Event, League
from sunday_service.output.validate import validate_guide, validate_playlist
from sunday_service.server.app import create_app
from sunday_service.service import Service
from sunday_service.store import Store
from tests.fakes import FakeProvider

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


@pytest.fixture
def provider(event: Event) -> FakeProvider:
    games = [
        event.model_copy(update={"id": f"nba.{n}", "start": NOW + timedelta(hours=6, minutes=m)})
        for n, m in enumerate([0, 30, 0])
    ]
    return FakeProvider(games)


@pytest.fixture
def service(provider: FakeProvider) -> Service:
    settings = Settings(
        leagues=[League.NBA, League.NHL],
        lanes=3,
        public_url=HttpUrl("http://sunday-service.local:8000"),
        streams={"nba-1": HttpUrl("http://tuner.local/auto/v7.1")},
    )
    return Service(settings=settings, store=Store(":memory:"), provider=provider, clock=lambda: NOW)


@pytest.fixture
def client(service: Service) -> Iterator[TestClient]:
    with TestClient(create_app(service, background_refresh=False)) as c:
        yield c


def test_guide_and_playlist_after_refresh(client: TestClient, provider: FakeProvider) -> None:
    assert client.post("/api/refresh").json() == {"nba": "ok: 3 games", "nhl": "ok: 0 games"}
    assert provider.calls[0] == (League.NBA, NOW.date(), 7)

    guide = client.get("/guide.xml")
    assert guide.status_code == 200
    assert guide.headers["content-type"].startswith("application/xml")
    assert guide.content.count(b"<programme") == 3
    assert validate_guide(guide.content) == []

    playlist = client.get("/channels.m3u")
    assert playlist.status_code == 200
    text = playlist.text
    assert validate_playlist(text) == []
    assert text.startswith('#EXTM3U url-tvg="http://sunday-service.local:8000/guide.xml"')
    assert text.count("#EXTINF") == 3  # Only the NBA lanes have scheduled games.
    assert "http://sunday-service.local:8000/play/sunday-service.nba-1" in text


def test_etag_allows_304(client: TestClient) -> None:
    client.post("/api/refresh")
    first = client.get("/guide.xml")
    etag = first.headers["etag"]
    again = client.get("/guide.xml", headers={"If-None-Match": etag})
    assert again.status_code == 304
    assert again.content == b""
    m3u = client.get("/channels.m3u")
    assert (
        client.get("/channels.m3u", headers={"If-None-Match": m3u.headers["etag"]}).status_code
        == 304
    )


def test_etag_changes_when_schedule_changes(
    client: TestClient, provider: FakeProvider, event: Event
) -> None:
    client.post("/api/refresh")
    before = client.get("/guide.xml").headers["etag"]
    provider.events.append(
        event.model_copy(update={"id": "nba.new", "start": NOW + timedelta(days=1)})
    )
    client.post("/api/refresh")
    assert client.get("/guide.xml").headers["etag"] != before


def test_failed_league_keeps_previous_schedule(client: TestClient, provider: FakeProvider) -> None:
    client.post("/api/refresh")
    provider.fail.add(League.NBA)
    result = client.post("/api/refresh").json()
    assert result["nba"] == "error: nba is down"
    assert client.get("/guide.xml").content.count(b"<programme") == 3
    status = client.get("/api/status").json()
    assert status["leagues"]["nba"]["error"] == "nba is down"
    assert status["leagues"]["nba"]["succeeded_at"] is not None
    assert status["events"] == 3
    assert status["channels"] == 3


def test_healthz_reflects_data(client: TestClient, provider: FakeProvider) -> None:
    assert client.get("/healthz").status_code == 503
    provider.fail.add(League.NHL)
    client.post("/api/refresh")
    assert client.get("/healthz").json() == {"ok": True}


def test_events_endpoint(client: TestClient) -> None:
    client.post("/api/refresh")
    events = client.get("/api/events").json()
    assert [e["id"] for e in events] == ["nba.0", "nba.2", "nba.1"]
    assert events[0]["league"] == "nba"


def test_empty_guide_before_first_refresh(client: TestClient) -> None:
    guide = client.get("/guide.xml")
    assert guide.status_code == 200
    assert b"<programme" not in guide.content


def test_openapi_docs_available(client: TestClient) -> None:
    assert "/guide.xml" in client.get("/openapi.json").json()["paths"]


def test_background_refresh_runs_on_startup(service: Service, provider: FakeProvider) -> None:
    with TestClient(create_app(service)) as client:
        for _ in range(50):
            if provider.calls:
                break
            client.get("/healthz")
        assert provider.calls


async def test_run_forever_survives_unexpected_errors(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    async def broken() -> dict[str, str]:
        nonlocal calls
        calls += 1
        raise RuntimeError("bug")

    real_sleep = asyncio.sleep

    async def fast_sleep(_: float) -> None:
        if calls >= 2:
            raise asyncio.CancelledError
        await real_sleep(0)

    monkeypatch.setattr(service, "refresh", broken)
    monkeypatch.setattr("sunday_service.service.asyncio.sleep", fast_sleep)
    with pytest.raises(asyncio.CancelledError):
        await service.run_forever()
    assert calls == 2


def test_one_hour_guide_window(service: Service, client: TestClient) -> None:
    service.settings.guide_lead_minutes = 60
    client.post("/api/refresh")
    assert b"<programme" not in client.get("/guide.xml").content
    service.clock = lambda: NOW + timedelta(hours=5)
    guide = client.get("/guide.xml").content
    assert guide.count(b"<programme") == 4
    assert b"Stream available from 1:00 PM EST at the earliest." in guide
    assert client.get("/channels.m3u").text.count("#EXTINF") == 2
    service.clock = lambda: NOW + timedelta(hours=5, minutes=30)
    assert client.get("/guide.xml").content.count(b"<programme") == 6
