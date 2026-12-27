from datetime import date

from sunday_service.core.models import Event, League
from sunday_service.providers.base import ProviderError


class FakeProvider:
    """In-memory ScheduleProvider. Set ``fail`` to make a league raise ProviderError."""

    name = "fake"

    def __init__(self, events: list[Event] | None = None) -> None:
        self.events = list(events or [])
        self.fail: set[League] = set()
        self.calls: list[tuple[League, date, int]] = []

    @property
    def leagues(self) -> frozenset[League]:
        return frozenset(League)

    async def fetch(self, league: League, start: date, days: int) -> list[Event]:
        self.calls.append((league, start, days))
        if league in self.fail:
            raise ProviderError(f"{league.value} is down")
        return [e for e in self.events if e.league is league]
