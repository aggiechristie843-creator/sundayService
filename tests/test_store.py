from datetime import UTC, datetime, timedelta
from pathlib import Path

from sunday_service.core.models import Event, League
from sunday_service.store import Store

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


def _at(event: Event, id_: str, hours: float) -> Event:
    return event.model_copy(update={"id": id_, "start": NOW + timedelta(hours=hours)})


def test_round_trips_events(event: Event, tmp_path: Path) -> None:
    store = Store(tmp_path / "sub" / "m.db")
    store.replace_league(League.NBA, [event], NOW - timedelta(days=1))
    assert store.events() == [event]
    store.close()
    # Data survives a restart.
    reopened = Store(tmp_path / "sub" / "m.db")
    assert reopened.events() == [event]
    reopened.close()


def test_replace_drops_cancelled_future_games_but_keeps_started_ones(event: Event) -> None:
    store = Store(":memory:")
    live = _at(event, "live", -1)
    later = _at(event, "later", 5)
    store.replace_league(League.NBA, [live, later], NOW - timedelta(hours=2))
    # The provider no longer lists either game (live finished on its feed, later was cancelled).
    store.replace_league(League.NBA, [], NOW)
    assert [e.id for e in store.events()] == ["live"]


def test_replace_only_touches_its_league(event: Event) -> None:
    store = Store(":memory:")
    nhl = _at(event, "nhl-game", 5).model_copy(update={"league": League.NHL})
    store.replace_league(League.NHL, [nhl], NOW)
    store.replace_league(League.NBA, [], NOW)
    assert [e.id for e in store.events()] == ["nhl-game"]


def test_prune_removes_finished_games(event: Event) -> None:
    store = Store(":memory:")
    store.replace_league(
        League.NBA, [_at(event, "old", -30), _at(event, "new", 2)], NOW - timedelta(days=2)
    )
    assert store.prune(NOW - timedelta(hours=12)) == 1
    assert [e.id for e in store.events()] == ["new"]


def test_refresh_status_tracks_success_and_failure() -> None:
    store = Store(":memory:")
    store.replace_league(League.NBA, [], NOW)
    store.record_failure(League.NBA, "boom", NOW + timedelta(hours=1))
    store.record_failure(League.NFL, "down", NOW)
    status = store.refresh_status()
    assert status["nba"]["succeeded_at"] == NOW.isoformat()
    assert status["nba"]["error"] == "boom"
    assert status["nfl"] == {"succeeded_at": None, "failed_at": NOW.isoformat(), "error": "down"}
