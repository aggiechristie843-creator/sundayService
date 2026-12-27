"""A small fixed dataset for demos, ``sunday-service validate`` and tests."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from sunday_service.core.models import Channel, Event, League, Team

ET_ZONE = ZoneInfo("America/New_York")

_TEAMS = {
    "nyg": Team(id="nfl.nyg", name="New York Giants", abbreviation="NYG"),
    "phi": Team(id="nfl.phi", name="Philadelphia Eagles", abbreviation="PHI"),
    "bos": Team(id="nba.bos", name="Boston Celtics", abbreviation="BOS"),
    "nyk": Team(id="nba.nyk", name="New York Knicks", abbreviation="NYK"),
    "nyr": Team(id="nhl.nyr", name="New York Rangers", abbreviation="NYR"),
    "njd": Team(id="nhl.njd", name="New Jersey Devils", abbreviation="NJD"),
    "nym": Team(id="mlb.nym", name="New York Mets", abbreviation="NYM"),
    "atl": Team(id="mlb.atl", name="Atlanta Braves", abbreviation="ATL"),
}


def sample_events() -> list[Event]:
    t = _TEAMS
    return [
        Event(
            id="sample.nfl.1",
            league=League.NFL,
            home=t["phi"],
            away=t["nyg"],
            start=datetime(2026, 12, 6, 13, 0, tzinfo=ET_ZONE),
            venue="Lincoln Financial Field",
            broadcasts=("FOX",),
        ),
        Event(
            id="sample.nba.1",
            league=League.NBA,
            home=t["nyk"],
            away=t["bos"],
            start=datetime(2026, 12, 6, 19, 30, tzinfo=ET_ZONE),
            venue="Madison Square Garden",
            broadcasts=("ESPN",),
        ),
        Event(
            id="sample.nhl.1",
            league=League.NHL,
            home=t["njd"],
            away=t["nyr"],
            start=datetime(2026, 12, 6, 19, 0, tzinfo=ET_ZONE),
            end=datetime(2026, 12, 6, 21, 40, tzinfo=ET_ZONE),
            venue="Prudential Center",
        ),
        Event(
            id="sample.mlb.1",
            league=League.MLB,
            home=t["nym"],
            away=t["atl"],
            start=datetime(2027, 4, 1, 13, 10, tzinfo=ET_ZONE),
            venue="Citi Field",
            broadcasts=("SNY", "MLB.TV"),
        ),
    ]


def sample_channels() -> list[Channel]:
    league_channels = [
        Channel(
            id=f"sunday-service.{league.value}",
            name="Sunday Service | Game Day"
            if league == League.NFL
            else f"Sunday Service | {league.display_name}",
            leagues=frozenset({league}),
        )
        for league in League
    ]
    return [
        *league_channels,
        Channel(
            id="sunday-service.new-york",
            name="Sunday Service New York",
            group="Favorites",
            teams=frozenset({"nfl.nyg", "nba.nyk", "nhl.nyr", "mlb.nym"}),
        ),
    ]
