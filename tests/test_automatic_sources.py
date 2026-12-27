import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
from pydantic import HttpUrl

from sunday_service.automatic_sources import prepare_sources
from sunday_service.config import AutoSourceProfile, Settings
from sunday_service.core.models import Event, League, Team
from sunday_service.playback import PlayerUnavailableError, Source, read_sources, write_sources
from sunday_service.providers.base import ProviderError
from sunday_service.providers.listing import DiscoveredGame, SourceDiscovery
from sunday_service.public_stream import StreamAccessError
from sunday_service.server.app import create_app
from sunday_service.service import Service
from sunday_service.store import Store
from tests.fakes import FakeProvider

NOW = datetime(2026, 12, 6, 22, tzinfo=UTC)
PROFILE = AutoSourceProfile(
    page_host="games.example",
    player_frame_host="player.example",
    playlist_host="media.example",
    delivery="redirect",
)
HOME = Team(id="nfl.nyg", name="New York Giants", abbreviation="NYG")
AWAY = Team(id="nfl.sf", name="San Francisco 49ers", abbreviation="SF")


def matchup(identifier: str, start: datetime) -> tuple[Event, DiscoveredGame]:
    event = Event(id=identifier, league=League.NFL, home=HOME, away=AWAY, start=start)
    page = DiscoveredGame(
        id="source." + identifier,
        title=event.title,
        page_url=HttpUrl("https://games.example/live/nfl/match/" + identifier + "/1"),
        teams=(HOME.name, AWAY.name),
        start=start,
    )
    return event, page


class Listing:
    def __init__(self, pages: list[DiscoveredGame]) -> None:
        self.pages = pages
        self.fail = False

    async def discover(self) -> list[DiscoveredGame]:
        if self.fail:
            raise ProviderError("offline")
        return self.pages


def test_next_days_game_works_on_same_channel_without_manual_capture(tmp_path: Path) -> None:
    current, page = matchup("now", NOW - timedelta(minutes=30))
    tomorrow, next_page = matchup("tomorrow", NOW + timedelta(days=1))
    listing = Listing([page, next_page])
    discovery = SourceDiscovery(listing, 60)
    schedule = FakeProvider([current, tomorrow])
    settings = Settings(
        leagues=[League.NFL],
        lanes=2,
        capture_registry=tmp_path / "sources.json",
        source_listing_url=HttpUrl("https://games.example/list"),
        auto_source_profile=PROFILE,
    )
    clock = [NOW]
    service = Service(settings, Store(":memory:"), schedule, clock=lambda: clock[0])
    resolver = AsyncMock()
    resolver.resolve.side_effect = lambda source: (
        "https://media.example/" + str(source.page_url).split("/")[-2] + "/index.m3u8"
    )
    with TestClient(
        create_app(service, background_refresh=False, discovery=discovery, resolver=resolver)
    ) as client:
        client.post("/api/refresh").raise_for_status()
        recipes = read_sources(settings.capture_registry)
        assert len(recipes) == 2
        assert all(s.automatic for s in recipes)
        assert {s.playlist_suffix for s in recipes} == {"/index.m3u8"}
        before = client.get("/captured.m3u").text
        assert "sunday-service.nfl-1" in before
        assert "capture.nfl." not in before
        guide = ET.fromstring(client.get("/guide.xml").content)  # noqa: S314 - generated locally
        assert {p.get("channel") for p in guide.findall("programme")} == {"sunday-service.nfl-1"}
        live = client.get("/play/sunday-service.nfl-1", follow_redirects=False)
        assert live.status_code == 307
        assert "/now/" in live.headers["location"]
        next_source = next(s for s in recipes if str(s.page_url) == str(next_page.page_url))
        pending = client.get("/play/" + next_source.id)
        assert pending.status_code == 503
        assert pending.json()["code"] == "stream_pending"
        assert resolver.resolve.await_count == 1
        clock[0] = tomorrow.start
        listing.pages = [next_page]
        schedule.events = [tomorrow]
        client.post("/api/refresh").raise_for_status()
        assert client.get("/captured.m3u").text == before
        response = client.get("/play/sunday-service.nfl-1", follow_redirects=False)
        assert response.status_code == 307
        assert "/tomorrow/" in response.headers["location"]
        assert str(resolver.resolve.call_args.args[0].page_url) == str(next_page.page_url)
        assert len(read_sources(settings.capture_registry)) == 1
        resolver.resolve.side_effect = PlayerUnavailableError("not published")
        missing = client.get("/play/sunday-service.nfl-1")
        assert missing.status_code == 503
        assert missing.json()["code"] == "provider_unavailable"


def test_preserves_manual_recipes_and_rejects_unsafe_or_unknown_pages(tmp_path: Path) -> None:
    registry = tmp_path / "sources.json"
    _, page = matchup("future", NOW + timedelta(days=1))
    manual = Source(
        id="manual",
        title="Manually approved",
        page_url=page.page_url,
        playlist_host="other.example",
        playlist_suffix="/specific/index.m3u8",
    )
    write_sources(registry, [manual])
    _, valid = matchup("new", NOW + timedelta(days=1))
    _, old = matchup("old", NOW - timedelta(days=1))
    bad = valid.model_copy(update={"page_url": HttpUrl("https://ad.example/game")})
    unknown = valid.model_copy(update={"start": None})
    continuous = valid.model_copy(update={"teams": ("NFL Network", "")})
    assert (
        prepare_sources(registry, [page, valid, old, bad, unknown, continuous], PROFILE, NOW) == 1
    )
    sources = read_sources(registry)
    assert sources[0] == manual
    assert sources[1].automatic
    assert prepare_sources(registry, [], PROFILE, NOW) == 0
    assert read_sources(registry) == [manual]


async def test_failed_listing_does_not_remove_prepared_games(tmp_path: Path) -> None:
    _, page = matchup("next", NOW + timedelta(days=1))
    registry = tmp_path / "sources.json"
    listing = Listing([page])

    def prepare(games: list[DiscoveredGame]) -> None:
        prepare_sources(registry, games, PROFILE, NOW)

    discovery = SourceDiscovery(listing, 60, on_discovered=prepare)
    await discovery.refresh()
    saved = registry.read_bytes()
    listing.fail = True
    await discovery.refresh()
    assert registry.read_bytes() == saved
    assert discovery.error


async def test_preparation_failure_is_reported_without_losing_discovery(tmp_path: Path) -> None:
    _, page = matchup("next", NOW + timedelta(days=1))
    registry = tmp_path / "sources.json"
    registry.write_text("invalid JSON")

    def prepare(games: list[DiscoveredGame]) -> None:
        prepare_sources(registry, games, PROFILE, NOW)

    discovery = SourceDiscovery(Listing([page]), 60, on_discovered=prepare)
    await discovery.refresh()
    assert discovery.error is None
    assert discovery.games == [page]
    assert discovery.preparation_error
    assert registry.read_text() == "invalid JSON"


def test_new_media_host_rejection_falls_back_to_original(tmp_path: Path) -> None:
    game, page = matchup("live", NOW - timedelta(minutes=30))
    settings = Settings(
        leagues=[League.NFL],
        lanes=2,
        capture_registry=tmp_path / "sources.json",
        source_listing_url=HttpUrl("https://games.example/list"),
        auto_source_profile=PROFILE.model_copy(
            update={"preferred_playlist_host": "new-media.example"}
        ),
    )
    service = Service(settings, Store(":memory:"), FakeProvider([game]), clock=lambda: NOW)
    resolver = AsyncMock()
    resolver.resolve.side_effect = [
        StreamAccessError("HTTP 403"),
        "https://media.example/index.m3u8",
    ]
    with TestClient(
        create_app(
            service,
            background_refresh=False,
            discovery=SourceDiscovery(Listing([page]), 60),
            resolver=resolver,
        )
    ) as client:
        client.post("/api/refresh").raise_for_status()
        response = client.get("/play/sunday-service.nfl-1", follow_redirects=False)
        assert response.status_code == 307
        assert response.headers["location"] == "https://media.example/index.m3u8"
        assert [call.args[0].playlist_host for call in resolver.resolve.await_args_list] == [
            "new-media.example",
            "media.example",
        ]


def test_preparation_preserves_embedded_resolution_strategy(tmp_path: Path) -> None:
    _, game = matchup("new-provider", NOW)
    profile = PROFILE.model_copy(update={"resolution_mode": "embedded_hls"})
    registry = tmp_path / "captured.json"
    assert prepare_sources(registry, [game], profile, NOW) == 1
    assert read_sources(registry)[0].resolution_mode == "embedded_hls"
