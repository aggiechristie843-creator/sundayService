import logging
from datetime import timedelta

import pytest

from sunday_service.core.channels import expand_lanes
from sunday_service.core.models import Channel, Event, League


def _game(base: Event, n: int, offset_minutes: int) -> Event:
    return base.model_copy(
        update={"id": f"nba.{n}", "start": base.start + timedelta(minutes=offset_minutes)}
    )


def test_single_lane_channels_pass_through(event: Event) -> None:
    channel = Channel(id="nba", name="NBA")
    assert expand_lanes([channel], [event]) == [channel]


def test_simultaneous_games_get_separate_lanes(event: Event) -> None:
    games = [_game(event, 1, 0), _game(event, 2, 30), _game(event, 3, 0), _game(event, 4, 180)]
    channel = Channel(id="nba", name="NBA", leagues=frozenset({League.NBA}), lanes=3)
    lanes = expand_lanes([channel], games)

    assert [c.id for c in lanes] == ["nba-1", "nba-2", "nba-3"]
    assert [c.name for c in lanes] == ["NBA 1", "NBA 2", "NBA 3"]
    assert [[e.id for e in c.events(games)] for c in lanes] == [
        ["nba.1", "nba.4"],  # nba.4 starts after nba.1 ends, so it reuses lane 1
        ["nba.3"],
        ["nba.2"],
    ]
    assert all(c.lanes == 1 for c in lanes)


def test_empty_lanes_stay_in_the_list_and_match_nothing(event: Event) -> None:
    lanes = expand_lanes([Channel(id="nba", name="NBA", lanes=3)], [event])
    assert [len(c.events([event])) for c in lanes] == [1, 0, 0]


def test_games_beyond_capacity_are_logged(event: Event, caplog: pytest.LogCaptureFixture) -> None:
    games = [_game(event, n, 0) for n in range(3)]
    with caplog.at_level(logging.WARNING):
        lanes = expand_lanes([Channel(id="nba", name="NBA", lanes=2)], games)
    assert sum(len(c.events(games)) for c in lanes) == 2
    assert "no free lane" in caplog.text


def test_lanes_respect_channel_filters(event: Event) -> None:
    nfl = Channel(id="nfl", name="NFL", leagues=frozenset({League.NFL}), lanes=2)
    lanes = expand_lanes([nfl], [event])
    assert all(c.events([event]) == [] for c in lanes)
