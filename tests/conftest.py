from datetime import UTC, datetime

import pytest
from pydantic import HttpUrl

from sunday_service.core.models import Channel, Event, League, Team
from sunday_service.sample import sample_channels, sample_events


@pytest.fixture
def home() -> Team:
    return Team(
        id="nba.nyk",
        name="New York Knicks",
        abbreviation="NYK",
        logo_url=HttpUrl("https://example.com/nyk.png"),
    )


@pytest.fixture
def away() -> Team:
    return Team(id="nba.bos", name="Boston Celtics", abbreviation="BOS")


@pytest.fixture
def event(home: Team, away: Team) -> Event:
    return Event(
        id="nba.401",
        league=League.NBA,
        home=home,
        away=away,
        start=datetime(2026, 12, 7, 0, 30, tzinfo=UTC),
    )


@pytest.fixture
def channels() -> list[Channel]:
    return sample_channels()


@pytest.fixture
def events() -> list[Event]:
    return sample_events()
