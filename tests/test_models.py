from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from sunday_service.core.models import Channel, Event, League, Team


def test_league_metadata_is_complete() -> None:
    for league in League:
        assert league.display_name == league.name
        assert league.sport
        assert league.typical_duration > timedelta(hours=2)


def test_event_stop_defaults_to_league_duration(event: Event) -> None:
    assert event.stop == event.start + timedelta(hours=2, minutes=30)


def test_event_stop_uses_explicit_end(event: Event) -> None:
    end = event.start + timedelta(hours=2)
    assert event.model_copy(update={"end": end}).stop == end


def test_event_title_and_description(event: Event) -> None:
    assert event.title == "Boston Celtics at New York Knicks"
    with_details = event.model_copy(update={"venue": "MSG", "broadcasts": ("ESPN", "MSG")})
    assert with_details.describe() == (
        "NBA Basketball: Boston Celtics at New York Knicks. Venue: MSG. TV: ESPN, MSG."
    )
    assert event.describe() == "NBA Basketball: Boston Celtics at New York Knicks."


def test_event_rejects_naive_datetime(home: Team, away: Team) -> None:
    with pytest.raises(ValidationError, match="timezone-aware"):
        Event(id="x", league=League.NBA, home=home, away=away, start=datetime(2026, 12, 7))  # noqa: DTZ001


def test_event_rejects_same_team_twice(home: Team) -> None:
    with pytest.raises(ValidationError, match="different teams"):
        Event(id="x", league=League.NBA, home=home, away=home, start=datetime.now(UTC))


def test_event_rejects_end_before_start(home: Team, away: Team) -> None:
    start = datetime(2026, 12, 7, tzinfo=UTC)
    with pytest.raises(ValidationError, match="end must be after start"):
        Event(id="x", league=League.NBA, home=home, away=away, start=start, end=start)


@pytest.mark.parametrize("bad_id", ["", "Has Caps", "-leading-dash", "spa ce"])
def test_ids_must_be_slugs(bad_id: str) -> None:
    with pytest.raises(ValidationError):
        Team(id=bad_id, name="Team", abbreviation="T")


def test_models_are_immutable(event: Event) -> None:
    with pytest.raises(ValidationError):
        event.id = "changed"


def test_channel_matching_by_league_and_team(event: Event) -> None:
    assert Channel(id="all", name="All").matches(event)
    assert Channel(id="nba", name="NBA", leagues=frozenset({League.NBA})).matches(event)
    assert not Channel(id="nfl", name="NFL", leagues=frozenset({League.NFL})).matches(event)
    assert Channel(id="knicks", name="Knicks", teams=frozenset({"nba.nyk"})).matches(event)
    assert not Channel(id="nets", name="Nets", teams=frozenset({"nba.bkn"})).matches(event)


def test_channel_events_sorted_and_without_overlaps(event: Event) -> None:
    clash = event.model_copy(update={"id": "nba.402", "start": event.start + timedelta(hours=1)})
    later = event.model_copy(update={"id": "nba.403", "start": event.start + timedelta(days=1)})
    channel = Channel(id="nba", name="NBA", leagues=frozenset({League.NBA}))
    assert [e.id for e in channel.events([later, clash, event])] == ["nba.401", "nba.403"]


def test_sample_favorites_channel_drops_overlapping_game(
    channels: list[Channel], events: list[Event]
) -> None:
    favorites = next(c for c in channels if c.id == "sunday-service.new-york")
    # The Knicks tip off while the Rangers game is still on, so only the earlier game stays.
    assert [e.id for e in favorites.events(events)] == [
        "sample.nfl.1",
        "sample.nhl.1",
        "sample.mlb.1",
    ]
