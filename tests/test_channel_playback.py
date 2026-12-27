import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient
from pydantic import HttpUrl

from sunday_service.capture import Candidate, Game
from sunday_service.config import Settings
from sunday_service.core.models import Event
from sunday_service.playback import register_source
from sunday_service.providers.listing import DiscoveredGame
from sunday_service.server.app import create_app
from sunday_service.service import Service
from sunday_service.store import Store
from tests.fakes import FakeProvider

NOW = datetime(2026, 12, 7, 18, tzinfo=UTC)


def setup(event: Event, tmp_path: Path) -> tuple[Service, list[Event], MagicMock, list[datetime]]:
    games = [
        event.model_copy(update={"id": "game.a", "start": NOW - timedelta(minutes=30)}),
        event.model_copy(update={"id": "game.b", "start": NOW - timedelta(minutes=5)}),
        event.model_copy(update={"id": "game.c", "start": NOW + timedelta(hours=4)}),
    ]
    settings = Settings(
        leagues=[event.league],
        lanes=2,
        source_listing_url=HttpUrl("https://games.example/listing"),
        capture_registry=tmp_path / "registry.json",
    )
    store = Store(":memory:")
    store.replace_league(event.league, games, NOW - timedelta(hours=1))
    pages = [
        DiscoveredGame(
            id="source." + g.id,
            title=g.title,
            page_url=HttpUrl("https://games.example/" + g.id),
            league=g.league.value,
            teams=(g.home.name, g.away.name),
            start=g.start,
        )
        for g in games
    ]
    store.replace_sources(str(settings.source_listing_url), pages, NOW)
    for page in pages:
        register_source(
            settings.capture_registry,
            page.id,
            Game(page.title, str(page.page_url)),
            Candidate("https://media.example/pl_new/index.m3u8", True),
        )
    clock = [NOW]
    service = Service(settings, store, FakeProvider(games), clock=lambda: clock[0])
    resolver = MagicMock()
    resolver.resolve = AsyncMock(
        side_effect=lambda source: "https://media.example/" + source.id + ".m3u8"
    )
    return service, games, resolver, clock


def test_shared_ids_simultaneous_lanes_and_next_game(event: Event, tmp_path: Path) -> None:
    service, games, resolver, clock = setup(event, tmp_path)
    prefix = "sunday-service." + event.league.value
    with TestClient(create_app(service, background_refresh=False, resolver=resolver)) as client:
        playlist = client.get("/channels.m3u").text
        guide = ET.fromstring(client.get("/guide.xml").content)  # noqa: S314 - generated locally
        ids = set(re.findall(r'tvg-id="([^"]+)"', playlist))
        assert ids == {c.attrib["id"] for c in guide.findall("channel")}
        for identifier in ids:
            assert "http://testserver/play/" + identifier in playlist
        for lane, game in [(1, games[0]), (2, games[1])]:
            response = client.get(f"/play/{prefix}-{lane}", follow_redirects=False)
            assert response.status_code == 307
            assert game.id in response.headers["location"]
            assert str(resolver.resolve.call_args.args[0].page_url).endswith(game.id)
        clock[0] = games[0].stop
        assert client.get(f"/play/{prefix}-1").status_code == 503
        assert resolver.resolve.await_count == 2
        clock[0] = games[2].start
        response = client.get(f"/play/{prefix}-1", follow_redirects=False)
        assert response.status_code == 307
        assert games[2].id in response.headers["location"]


def test_pregame_unmatched_and_missing_recipe_do_not_launch_browser(
    event: Event, tmp_path: Path
) -> None:
    service, games, resolver, clock = setup(event, tmp_path)
    route = f"/play/sunday-service.{event.league.value}-1"
    with TestClient(create_app(service, background_refresh=False, resolver=resolver)) as client:
        clock[0] = games[0].start - timedelta(seconds=1)
        assert client.get(route).status_code == 503
        clock[0] = NOW
        service.settings.capture_registry.unlink()
        assert "recipe" in client.get(route).json()["error"]
        key = str(service.settings.source_listing_url)
        service.store.replace_sources(key, [], NOW)
        assert "confirmed source" in client.get(route).json()["error"]
        resolver.resolve.assert_not_awaited()


def test_multiple_confirmed_pages_require_review(event: Event, tmp_path: Path) -> None:
    service, games, resolver, _ = setup(event, tmp_path)
    game = games[0]
    pages = [
        DiscoveredGame(
            id=f"source.{n}",
            title=game.title,
            page_url=HttpUrl(f"https://games.example/{n}"),
            league=game.league.value,
            teams=(game.home.name, game.away.name),
            start=game.start,
        )
        for n in [1, 2]
    ]
    service.store.replace_sources(str(service.settings.source_listing_url), pages, NOW)
    with TestClient(create_app(service, background_refresh=False, resolver=resolver)) as client:
        assert client.get(f"/play/sunday-service.{event.league.value}-1").status_code == 503
        resolver.resolve.assert_not_awaited()


def test_static_override_and_explicit_public_url(event: Event, tmp_path: Path) -> None:
    service, _, resolver, _ = setup(event, tmp_path)
    lane = event.league.value + "-1"
    service.settings.streams[lane] = HttpUrl("https://tuner.example/live")
    service.settings.public_url = HttpUrl("https://sunday-service.example/base/")
    with TestClient(create_app(service, background_refresh=False, resolver=resolver)) as client:
        playlist = client.get("/channels.m3u").text
        assert f"https://sunday-service.example/base/play/sunday-service.{lane}" in playlist
        response = client.get(f"/play/sunday-service.{lane}", follow_redirects=False)
        assert response.headers["location"] == "https://tuner.example/live"
        resolver.resolve.assert_not_awaited()


def test_tune_tries_only_configured_backups_for_current_game(event: Event, tmp_path: Path) -> None:
    from sunday_service.playback import ResolutionError, Source

    service, games, resolver, _ = setup(event, tmp_path)
    # Simulate two reviewed alternate recordings of the first game.
    for name in ("first", "second"):
        register_source(
            service.settings.capture_registry,
            f"backup.{name}",
            Game(games[0].title, f"https://backup.example/{name}"),
            Candidate("https://media.example/index.m3u8", True),
        )
    service.settings.event_backup_sources = {games[0].id: ["backup.first", "backup.second"]}

    def resolve(source: Source) -> str:
        if source.id != "backup.second":
            raise ResolutionError("Offline")
        return "https://media.example/backup.m3u8"

    resolver.resolve.side_effect = resolve
    route = f"/play/sunday-service.{event.league.value}"
    with TestClient(create_app(service, background_refresh=False, resolver=resolver)) as client:
        response = client.get(route + "-1", follow_redirects=False)
        assert response.status_code == 307
        assert response.headers["location"] == "https://media.example/backup.m3u8"
        assert [call.args[0].id for call in resolver.resolve.await_args_list] == [
            "source.game.a",
            "backup.first",
            "backup.second",
        ]
        resolver.resolve.reset_mock()
        assert client.get(route + "-2").status_code == 502
        assert [call.args[0].id for call in resolver.resolve.await_args_list] == ["source.game.b"]
