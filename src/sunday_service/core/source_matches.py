"""Conservative association of discovered pages with scheduled games."""

from __future__ import annotations

import re
from datetime import timedelta
from typing import Literal

from pydantic import BaseModel

from sunday_service.core.models import Event
from sunday_service.providers.listing import DiscoveredGame


class SourceMatch(BaseModel):
    status: Literal[
        "matched", "ambiguous", "missing_time", "missing_teams", "unmatched", "inactive"
    ]
    event_id: str | None = None
    candidate_event_ids: tuple[str, ...] = ()
    reason: str
    method: Literal["automatic", "manual"] = "automatic"


def normalized(value: str) -> str:
    return "".join(c for c in value.casefold() if c.isalnum())


def match_source(game: DiscoveredGame, events: list[Event]) -> SourceMatch:
    teams = game.teams
    if len(teams) != 2:
        teams = tuple(re.split(r"\s+(?:vs\.?|at)\s+", game.title, flags=re.IGNORECASE))
    if len(teams) != 2 or not all(normalized(t) for t in teams):
        return SourceMatch(status="missing_teams", reason="Two explicit team names are required")
    names = tuple(normalized(t) for t in teams)
    candidates = []
    for event in events:
        if event.league.value != game.league:
            continue
        home = {normalized(event.home.name), normalized(event.home.abbreviation)}
        away = {normalized(event.away.name), normalized(event.away.abbreviation)}
        if (names[0] in home and names[1] in away) or (names[1] in home and names[0] in away):
            candidates.append(event)
    ids = tuple(sorted(event.id for event in candidates))
    if game.start is None:
        return SourceMatch(
            status="missing_time",
            candidate_event_ids=ids,
            reason="Kickoff time is unknown; team names alone cannot confirm a match",
        )
    candidates = [
        event for event in candidates if abs(event.start - game.start) <= timedelta(minutes=15)
    ]
    ids = tuple(sorted(event.id for event in candidates))
    if len(ids) == 1:
        return SourceMatch(
            status="matched",
            event_id=ids[0],
            candidate_event_ids=ids,
            reason="Both teams and kickoff within 15 minutes agree",
        )
    if len(ids) > 1:
        return SourceMatch(
            status="ambiguous",
            candidate_event_ids=ids,
            reason="Multiple schedule events match the teams and kickoff",
        )
    return SourceMatch(
        status="unmatched", reason="No schedule event matches both teams and kickoff"
    )
