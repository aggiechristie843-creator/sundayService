from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import HttpUrl

from sunday_service.cli import main
from sunday_service.core.models import Event
from sunday_service.providers.listing import DiscoveredGame
from sunday_service.store import Store

NOW = datetime(2026, 12, 6, tzinfo=UTC)


def source(event: Event) -> DiscoveredGame:
    return DiscoveredGame(
        id="source.review",
        title=event.title,
        page_url=HttpUrl("https://games.example/game"),
        league=event.league.value,
        teams=(event.home.name, event.away.name),
    )


def test_approval_without_timestamp_survives_refresh_and_restart(
    tmp_path: Path, event: Event
) -> None:
    path = tmp_path / "state.db"
    store = Store(path)
    game = source(event)
    store.replace_league(event.league, [event], NOW)
    store.replace_sources("listing", [game], NOW)
    store.approve_source(game.id, event.id, NOW)
    store.replace_sources("listing", [game], NOW)
    store.close()
    store = Store(path)
    assert store.matched_pages("listing", event.id) == [game]
    row = store.source_associations("listing")[0]
    assert row["association"]["method"] == "manual"
    assert row["needs_review"] is False
    store.clear_source_approval(game.id)
    assert store.matched_pages("listing", event.id) == []
    assert store.source_associations("listing")[0]["association"]["status"] == "missing_time"
    store.close()


def test_reschedule_or_changed_source_invalidates_approval(event: Event) -> None:
    store = Store(":memory:")
    game = source(event)
    store.replace_league(event.league, [event], NOW)
    store.replace_sources("listing", [game], NOW)
    store.approve_source(game.id, event.id, NOW)
    changed = event.model_copy(update={"start": event.start + timedelta(days=1)})
    store.replace_league(event.league, [changed], NOW)
    assert store.matched_pages("listing", event.id) == []
    assert store.source_associations("listing")[0]["needs_review"] is True
    store.approve_source(game.id, event.id, NOW)
    store.replace_sources("listing", [game.model_copy(update={"title": "Changed page"})], NOW)
    assert store.matched_pages("listing", event.id) == []
    store.close()


def test_rejects_unknown_inactive_and_conflicting_selections(event: Event) -> None:
    store = Store(":memory:")
    game = source(event)
    store.replace_league(event.league, [event], NOW)
    store.replace_sources("listing", [game], NOW)
    with pytest.raises(ValueError, match="unknown"):
        store.approve_source("missing", event.id, NOW)
    with pytest.raises(ValueError, match="schedule"):
        store.approve_source(game.id, "missing", NOW)
    wrong = game.model_copy(update={"teams": ("Wrong team", event.home.name)})
    store.replace_sources("listing", [wrong], NOW)
    with pytest.raises(ValueError, match="agree"):
        store.approve_source(game.id, event.id, NOW)
    wrong = game.model_copy(update={"start": event.start + timedelta(days=1)})
    store.replace_sources("listing", [wrong], NOW)
    with pytest.raises(ValueError, match="agree"):
        store.approve_source(game.id, event.id, NOW)
    store.replace_sources("listing", [], NOW)
    with pytest.raises(ValueError, match="inactive"):
        store.approve_source(game.id, event.id, NOW)
    store.close()


def test_cli_review_link_and_unlink(
    tmp_path: Path, event: Event, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "state.db"
    config = tmp_path / "config.yaml"
    config.write_text(f"database: {path}\nsource_listing_url: https://games.example/listing\n")
    args = ["--config", str(config)]
    assert main(["sources", *args]) == 2
    store = Store(path)
    store.replace_league(event.league, [event], NOW)
    store.replace_sources("https://games.example/listing", [source(event)], NOW)
    store.close()
    assert main(["sources", *args]) == 0
    output = capsys.readouterr().out
    assert event.id in output
    assert event.start.isoformat() in output
    assert main(["link-source", "source.review", event.id, *args]) == 0
    store = Store(path)
    assert len(store.matched_pages("https://games.example/listing", event.id)) == 1
    store.close()
    assert main(["unlink-source", "source.review", *args]) == 0
    assert main(["link-source", "missing", event.id, *args]) == 2
    assert main(["sources", "--config", str(tmp_path / "missing.yaml")]) == 2
