"""The interface every schedule provider implements."""

from __future__ import annotations

from datetime import date
from typing import Protocol, runtime_checkable

from sunday_service.core.models import Event, League


class ProviderError(RuntimeError):
    """A provider could not return a schedule (network failure, bad payload, etc.)."""


@runtime_checkable
class ScheduleProvider(Protocol):
    """Fetches upcoming games for one or more leagues.

    Implementations must return timezone-aware events, must not raise for an empty day,
    and should raise :class:`ProviderError` for anything the caller can't fix.
    """

    name: str

    @property
    def leagues(self) -> frozenset[League]: ...

    async def fetch(self, league: League, start: date, days: int) -> list[Event]: ...
