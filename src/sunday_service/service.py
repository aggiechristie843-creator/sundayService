"""Refreshing schedules and rendering the outputs Jellyfin reads."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from pydantic import HttpUrl

from sunday_service.config import Settings
from sunday_service.core.channels import expand_lanes
from sunday_service.core.models import Channel, Event
from sunday_service.output.m3u import build_playlist
from sunday_service.output.validate import validate_guide
from sunday_service.output.xmltv import build_guide
from sunday_service.providers.base import ProviderError, ScheduleProvider
from sunday_service.store import Store

log = logging.getLogger(__name__)
EASTERN = ZoneInfo("America/New_York")


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class Rendered:
    guide: bytes
    playlist: str
    guide_etag: str
    playlist_etag: str
    channels: int
    events: int
    rendered_at: datetime


def _etag(data: bytes) -> str:
    return '"' + hashlib.sha256(data).hexdigest()[:32] + '"'


@dataclass
class Service:
    settings: Settings
    store: Store
    provider: ScheduleProvider
    clock: Callable[[], datetime] = utcnow
    _rendered: Rendered | None = field(default=None, init=False)
    _rendered_base: str | None = field(default=None, init=False)
    _lineup_expires: datetime | None = field(default=None, init=False)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    async def refresh(self) -> dict[str, str]:
        """Fetch every configured league. A failing league keeps its previous schedule."""
        async with self._lock:
            now = self.clock()
            start = now.astimezone(EASTERN).date()
            results: dict[str, str] = {}
            for league in self.settings.leagues:
                try:
                    events = await self.provider.fetch(league, start, self.settings.days)
                except ProviderError as exc:
                    log.warning("refresh failed for %s: %s", league.display_name, exc)
                    self.store.record_failure(league, str(exc), now)
                    results[league.value] = f"error: {exc}"
                    continue
                count = self.store.replace_league(league, events, now)
                results[league.value] = f"ok: {count} games"
            pruned = self.store.prune(now - timedelta(hours=self.settings.keep_past_hours))
            if pruned:
                log.info("pruned %d finished games", pruned)
            self._rendered = None
            return results

    def _channels(self) -> list[Channel]:
        events = self.store.events()
        definitions = []
        for channel in self.settings.channels():
            if channel.id != "sunday-service.nfl":
                definitions.append(channel)
                continue
            games = [e for e in events if channel.matches(e)]
            for evening, name in ((False, "Game Day"), (True, "Primetime")):
                ids = {e.id for e in games if (e.start.astimezone(EASTERN).hour >= 19) == evening}
                if evening and not ids:
                    continue
                definitions.append(
                    channel.model_copy(
                        update={
                            "id": "sunday-service.primetime" if evening else channel.id,
                            "name": f"Sunday Service | {name}",
                            "event_ids": frozenset(ids or {"-"}),
                        }
                    )
                )
        expanded = expand_lanes(definitions, events)
        return [c.model_copy(update={"stream_url": self.settings.stream_for(c)}) for c in expanded]

    def playback_channel(self, channel_id: str) -> Channel | None:
        return next((channel for channel in self._channels() if channel.id == channel_id), None)

    def current_event(self, channel: Channel) -> Event | None:
        now = self.clock()
        return next(
            (
                event
                for event in channel.events(self.store.events())
                if event.start <= now < event.stop
            ),
            None,
        )

    def render(self, public_url: str | None = None) -> Rendered:
        """Build the guide and playlist from stored games, cached until the next refresh."""
        public = str(self.settings.public_url or public_url or "http://127.0.0.1:8000").rstrip("/")
        now = self.clock()
        if (
            self._rendered is not None
            and self._rendered_base == public
            and (self._lineup_expires is None or now < self._lineup_expires)
        ):
            return self._rendered
        events = self.store.events()
        channels = []
        expirations = []
        lead = self.settings.guide_lead_minutes
        visible = events
        if lead is not None:
            visible = []
            for event in events:
                opens = event.start - timedelta(minutes=lead)
                if now < opens:
                    expirations.append(opens)
                elif now < event.stop:
                    visible.append(event)
                    expirations.append(event.stop)
        notice = None
        notices = []
        for channel in self._channels():
            pinned = channel.id == self.settings.idle_channel_id and lead is not None
            if pinned and lead is not None:
                schedule = channel.events(events)
                upcoming = next((e for e in schedule if e.stop > now), None)
                if upcoming is None or now < upcoming.start:
                    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
                    stop = start + timedelta(days=1)
                    title = "No scheduled programming"
                    if upcoming:
                        opens = upcoming.start - timedelta(minutes=lead)
                        kickoff = upcoming.start.astimezone(EASTERN).strftime(
                            "%a %b %d, %I:%M %p %Z"
                        )
                        if now < opens:
                            stop = opens
                            title = f"Next: {upcoming.title} · {kickoff}"
                        else:
                            start, stop = opens, upcoming.start
                            title = f"Pregame: {upcoming.title} · {kickoff}"
                    prime = min(
                        (
                            e
                            for e in events
                            if e.league.value == "nfl"
                            and e.start.astimezone(EASTERN).hour >= 19
                            and e.stop > now
                        ),
                        key=lambda e: e.start,
                        default=None,
                    )
                    if prime and (upcoming is None or prime.start < stop):
                        kickoff = prime.start.astimezone(EASTERN).strftime("%a %b %d, %I:%M %p %Z")
                        if prime.start > now:
                            title = f"Next on Primetime: {prime.title} · {kickoff}"
                            stop = prime.start
                        else:
                            title = f"On Primetime: {prime.title}"
                            stop = min(stop, prime.stop)
                    start = max([start, *(e.stop for e in schedule if e.stop <= now)])
                    notice = (channel.id, start, stop, title)
                    expirations.append(stop)
            if not pinned and (lead is not None or channel.event_ids):
                last_stop = max((event.stop for event in channel.events(visible)), default=None)
                if last_stop is None or last_stop <= now:
                    continue
                expirations.append(last_stop)
            name = channel.name
            if lead is not None:
                upcoming = next((e for e in channel.events(visible) if e.stop > now), None)
                if upcoming is not None:
                    if channel.id.startswith(("sunday-service.nfl-", "sunday-service.primetime-")):
                        name = f"Sunday Service | {upcoming.title}"
                    if upcoming.start > now and not pinned:
                        kickoff = upcoming.start.astimezone(EASTERN).strftime("%I:%M %p %Z")
                        notices.append(
                            (
                                channel.id,
                                upcoming.start - timedelta(minutes=lead),
                                upcoming.start,
                                f"Pregame: {upcoming.title} · {kickoff.lstrip('0')}",
                            )
                        )
                        expirations.append(upcoming.start)
                if pinned and upcoming is not None and upcoming.start > now:
                    expirations.append(upcoming.start)
            logo = channel.logo_url or HttpUrl(f"{public}/sunday-service-logo.png")
            channels.append(
                channel.model_copy(update={"name": name, "logo_url": logo, "group": "Sports"})
            )
        self._lineup_expires = min(expirations, default=None)
        guide = build_guide(
            channels, visible, kickoff_notice=lead is not None, notice=notice, notices=notices
        )
        problems = validate_guide(guide)
        if problems:  # pragma: no cover - guarded by tests; would indicate a writer bug
            log.error("generated guide failed validation: %s", "; ".join(problems))
        playlist = build_playlist(
            [
                channel.model_copy(update={"stream_url": HttpUrl(f"{public}/play/{channel.id}")})
                for channel in channels
            ],
            guide_url=f"{public}/guide.xml",
        )
        self._rendered = Rendered(
            guide=guide,
            playlist=playlist,
            guide_etag=_etag(guide),
            playlist_etag=_etag(playlist.encode()),
            channels=len(channels),
            events=len(events),
            rendered_at=self.clock(),
        )
        self._rendered_base = public
        return self._rendered

    async def run_forever(self) -> None:
        """Refresh now, then every ``refresh_minutes``. Never raises except on cancel."""
        while True:
            try:
                await self.refresh()
            except Exception:  # keep the loop alive on unexpected bugs
                log.exception("unexpected error during refresh")
            await asyncio.sleep(self.settings.refresh_minutes * 60)
