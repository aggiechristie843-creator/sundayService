"""Provider-independent data model.

Every schedule provider converts its own payloads into these types, so the output
writers never need to know where a game came from.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, HttpUrl, model_validator


class League(StrEnum):
    NFL = "nfl"
    NBA = "nba"
    NHL = "nhl"
    MLB = "mlb"

    @property
    def display_name(self) -> str:
        return self.name

    @property
    def sport(self) -> str:
        return _SPORTS[self]

    @property
    def typical_duration(self) -> timedelta:
        """Broadcast window used when a provider gives no end time."""
        return _DURATIONS[self]


_SPORTS: dict[League, str] = {
    League.NFL: "American Football",
    League.NBA: "Basketball",
    League.NHL: "Ice Hockey",
    League.MLB: "Baseball",
}

_DURATIONS: dict[League, timedelta] = {
    League.NFL: timedelta(hours=3, minutes=30),
    League.NBA: timedelta(hours=2, minutes=30),
    League.NHL: timedelta(hours=2, minutes=45),
    League.MLB: timedelta(hours=3),
}


def _require_tz(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return value


AwareDatetime = Annotated[datetime, AfterValidator(_require_tz)]
Slug = Annotated[str, Field(min_length=1, pattern=r"^[a-z0-9][a-z0-9._-]*$")]


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Team(_Frozen):
    id: Slug
    name: str = Field(min_length=1)
    abbreviation: str = Field(min_length=1, max_length=5)
    logo_url: HttpUrl | None = None


class Event(_Frozen):
    """One scheduled game."""

    id: Slug
    league: League
    home: Team
    away: Team
    start: AwareDatetime
    end: AwareDatetime | None = None
    venue: str | None = None
    broadcasts: tuple[str, ...] = ()
    artwork_url: HttpUrl | None = None

    @model_validator(mode="after")
    def _check(self) -> Event:
        if self.home.id == self.away.id:
            raise ValueError("home and away must be different teams")
        if self.end is not None and self.end <= self.start:
            raise ValueError("end must be after start")
        return self

    @property
    def stop(self) -> datetime:
        return self.end if self.end is not None else self.start + self.league.typical_duration

    @property
    def title(self) -> str:
        return f"{self.away.name} at {self.home.name}"

    @property
    def team_ids(self) -> frozenset[str]:
        return frozenset({self.home.id, self.away.id})

    def describe(self) -> str:
        parts = [f"{self.league.display_name} {self.league.sport}: {self.title}."]
        if self.venue:
            parts.append(f"Venue: {self.venue}.")
        if self.broadcasts:
            parts.append(f"TV: {', '.join(self.broadcasts)}.")
        return " ".join(parts)


class Channel(_Frozen):
    """A virtual channel whose guide is built from the events it matches.

    A channel matches an event when the event's league is in ``leagues`` (an empty set
    means every league), if ``teams`` is set the event involves one of those teams, and if
    ``event_ids`` is set the event is one of them.

    ``lanes`` above 1 asks :func:`sunday_service.core.channels.expand_lanes` to split the channel
    into that many numbered channels, so simultaneous games each get a slot.
    """

    id: Slug
    name: str = Field(min_length=1)
    group: str = "Sports"
    logo_url: HttpUrl | None = None
    stream_url: HttpUrl | None = None
    leagues: frozenset[League] = frozenset()
    teams: frozenset[str] = frozenset()
    event_ids: frozenset[str] = frozenset()
    lanes: int = Field(default=1, ge=1, le=32)

    def matches(self, event: Event) -> bool:
        if self.leagues and event.league not in self.leagues:
            return False
        if self.event_ids and event.id not in self.event_ids:
            return False
        return not self.teams or bool(self.teams & event.team_ids)

    def events(self, events: list[Event]) -> list[Event]:
        """This channel's events in start order, dropping any that overlap an earlier one."""
        picked: list[Event] = []
        for event in sorted(events, key=lambda e: (e.start, e.id)):
            if not self.matches(event):
                continue
            if picked and event.start < picked[-1].stop:
                continue
            picked.append(event)
        return picked
