from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
from pydantic import HttpUrl

from sunday_service.config import Settings
from sunday_service.core.models import Event
from sunday_service.core.source_matches import match_source
from sunday_service.providers.base import ProviderError
from sunday_service.providers.listing import DiscoveredGame, NFLListingProvider, SourceDiscovery
from sunday_service.server.app import create_app
from sunday_service.service import Service
from sunday_service.store import Store
from tests.fakes import FakeProvider

NOW = datetime(2026, 12, 6, tzinfo=UTC)


def page(event: Event, **changes: object) -> DiscoveredGame:
    game = DiscoveredGame(
        id="source.test",
        title=f"{event.away.name} vs {event.home.name}",
        page_url=HttpUrl("https://games.example/game"),
        league=event.league.value,
        teams=(event.home.name, event.away.name),
        start=event.start,
    )
    return game.model_copy(update=changes)


def test_matches_require_both_teams_league_and_time(event: Event) -> None:
    source = page(event)
    assert match_source(source, [event]).event_id == event.id
    assert match_source(page(event, teams=()), [event]).event_id == event.id
    assert (
        match_source(
            page(event, teams=(event.away.abbreviation, event.home.abbreviation)), [event]
        ).event_id
        == event.id
    )
    assert match_source(page(event, league="nfl"), [event]).status == "unmatched"
    assert (
        match_source(page(event, start=event.start + timedelta(minutes=16)), [event]).status
        == "unmatched"
    )
    assert (
        match_source(page(event, teams=("Wrong", event.home.name)), [event]).status == "unmatched"
    )
    assert match_source(page(event, teams=(), title="RedZone"), [event]).status == "missing_teams"
    missing = match_source(page(event, start=None), [event])
    assert missing.status == "missing_time"
    assert missing.event_id is None
    assert missing.candidate_event_ids == (event.id,)
    duplicate = event.model_copy(update={"id": "another"})
    ambiguous = match_source(source, [duplicate, event])
    assert ambiguous.status == "ambiguous"
    assert ambiguous.event_id is None
    assert len(ambiguous.candidate_event_ids) == 2


def test_persistence_and_schedule_reconciliation(tmp_path: Path, event: Event) -> None:
    path = tmp_path / "existing.db"
    store = Store(path)
    store.replace_sources("listing", [page(event)], NOW)
    assert store.source_associations("listing")[0]["association"]["status"] == "unmatched"
    store.replace_league(event.league, [event], NOW)
    assert store.source_associations("listing")[0]["association"]["event_id"] == event.id
    store.record_source_failure("listing", "offline", NOW + timedelta(minutes=1))
    store.close()
    store = Store(path)
    discovery = SourceDiscovery(
        NFLListingProvider("https://example.com"), 60, store=store, listing_key="listing"
    )
    discovery.restore()
    assert discovery.games == [page(event)]
    assert discovery.error == "offline"
    assert discovery.succeeded_at == NOW
    store.replace_league(event.league, [], NOW)
    assert store.source_associations("listing")[0]["association"]["event_id"] is None
    store.replace_league(event.league, [event], NOW)
    store.prune(event.stop + timedelta(seconds=1))
    assert store.source_associations("listing")[0]["association"]["event_id"] is None
    store.replace_sources("listing", [], NOW)
    assert store.discovered_games("listing") == []
    assert store.source_associations("listing")[0]["association"]["status"] == "inactive"
    status = store.source_refresh_status("listing")
    assert status is not None
    assert status["error"] is None
    store.close()


async def test_discovery_failure_keeps_rows_and_success_clears_error(event: Event) -> None:
    store = Store(":memory:")
    provider = AsyncMock()
    provider.discover.side_effect = [ProviderError("down"), [page(event)], ProviderError("down")]
    discovery = SourceDiscovery(provider, 60, store=store)
    await discovery.refresh()
    restored = SourceDiscovery(provider, 60, store=store)
    restored.restore()
    assert restored.succeeded_at is None
    assert restored.error == "down"
    await discovery.refresh()
    await discovery.refresh()
    assert store.discovered_games("nfl-listing") == [page(event)]
    status = store.source_refresh_status("nfl-listing")
    assert status is not None
    assert status["error"] == "down"
    store.close()


def test_api_exposes_review_status_and_reloads_snapshot(tmp_path: Path, event: Event) -> None:
    path = tmp_path / "state.db"
    store = Store(path)
    store.replace_league(event.league, [event], NOW)
    store.replace_sources("nfl-listing", [page(event, start=None)], NOW)
    store.close()
    service = Service(Settings(), Store(path), FakeProvider([]))
    discovery = SourceDiscovery(NFLListingProvider("https://example.com"), 60)
    with TestClient(create_app(service, discovery=discovery, background_refresh=False)) as client:
        assert len(client.get("/api/sources").json()["games"]) == 1
        record = client.get("/api/source-associations").json()["sources"][0]
        assert record["association"]["status"] == "missing_time"
        assert record["association"]["event_id"] is None
        assert record["needs_review"] is True
