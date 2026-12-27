"""SQLite persistence: the last good schedule survives restarts and provider outages."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sunday_service.core.models import Event, League
from sunday_service.core.source_matches import SourceMatch, match_source
from sunday_service.providers.listing import DiscoveredGame

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    league TEXT NOT NULL,
    start TEXT NOT NULL,
    stop TEXT NOT NULL,
    payload TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_stop ON events (stop);
CREATE TABLE IF NOT EXISTS refreshes (
    league TEXT PRIMARY KEY,
    succeeded_at TEXT,
    failed_at TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS source_pages (
    id TEXT PRIMARY KEY,
    listing_key TEXT NOT NULL,
    payload TEXT NOT NULL,
    active INTEGER NOT NULL,
    last_seen TEXT NOT NULL,
    association TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_refreshes (
    listing_key TEXT PRIMARY KEY,
    attempted_at TEXT NOT NULL,
    succeeded_at TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS source_approvals (
    source_id TEXT PRIMARY KEY,
    event_id TEXT NOT NULL,
    source_signature TEXT NOT NULL,
    event_signature TEXT NOT NULL,
    approved_at TEXT NOT NULL
);
"""


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


class Store:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._db:
            yield self._db

    def replace_league(self, league: League, events: Iterable[Event], now: datetime) -> int:
        """Replace a league's upcoming schedule with ``events``.

        Games that already started are kept even if the provider stopped returning them,
        so a game in progress doesn't vanish from the guide.
        """
        rows = [
            (e.id, e.league.value, _iso(e.start), _iso(e.stop), e.model_dump_json(), _iso(now))
            for e in events
        ]
        with self._tx() as db:
            db.execute(
                "DELETE FROM events WHERE league = ? AND start > ?", (league.value, _iso(now))
            )
            db.executemany("INSERT OR REPLACE INTO events VALUES (?, ?, ?, ?, ?, ?)", rows)
            db.execute(
                "INSERT INTO refreshes (league, succeeded_at) VALUES (?, ?) "
                "ON CONFLICT (league) DO UPDATE SET succeeded_at = excluded.succeeded_at",
                (league.value, _iso(now)),
            )
            self._reconcile_sources(db)
        return len(rows)

    def record_failure(self, league: League, error: str, now: datetime) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT INTO refreshes (league, failed_at, error) VALUES (?, ?, ?) "
                "ON CONFLICT (league) DO UPDATE SET failed_at = excluded.failed_at, "
                "error = excluded.error",
                (league.value, _iso(now), error),
            )

    def prune(self, before: datetime) -> int:
        """Delete games that ended before ``before``."""
        with self._tx() as db:
            count = db.execute("DELETE FROM events WHERE stop < ?", (_iso(before),)).rowcount
            self._reconcile_sources(db)
            return count

    def _reconcile_sources(self, db: sqlite3.Connection) -> None:
        events = self.events()
        rows = db.execute("SELECT id, payload FROM source_pages WHERE active = 1").fetchall()
        for row in rows:
            association = self._source_match(
                DiscoveredGame.model_validate_json(row["payload"]), events
            )
            db.execute(
                "UPDATE source_pages SET association = ? WHERE id = ?",
                (association.model_dump_json(), row["id"]),
            )

    def replace_sources(self, key: str, games: list[DiscoveredGame], now: datetime) -> None:
        with self._tx() as db:
            db.execute(
                "UPDATE source_pages SET active = 0, association = ? WHERE listing_key = ?",
                (
                    json.dumps(
                        {
                            "status": "inactive",
                            "event_id": None,
                            "candidate_event_ids": [],
                            "reason": "Not in latest listing",
                        }
                    ),
                    key,
                ),
            )
            for game in games:
                association = self._source_match(game, self.events())
                db.execute(
                    "INSERT INTO source_pages VALUES (?, ?, ?, 1, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET listing_key=excluded.listing_key, "
                    "payload=excluded.payload, active=1, last_seen=excluded.last_seen, "
                    "association=excluded.association",
                    (
                        game.id,
                        key,
                        game.model_dump_json(),
                        _iso(now),
                        association.model_dump_json(),
                    ),
                )
            db.execute(
                "INSERT INTO source_refreshes VALUES (?, ?, ?, NULL) "
                "ON CONFLICT(listing_key) DO UPDATE SET attempted_at=excluded.attempted_at, "
                "succeeded_at=excluded.succeeded_at, error=NULL",
                (key, _iso(now), _iso(now)),
            )

    def record_source_failure(self, key: str, error: str, now: datetime) -> None:
        with self._tx() as db:
            db.execute(
                "INSERT INTO source_refreshes VALUES (?, ?, NULL, ?) "
                "ON CONFLICT(listing_key) DO UPDATE SET attempted_at=excluded.attempted_at, "
                "error=excluded.error",
                (key, _iso(now), error),
            )

    @staticmethod
    def _event_signature(event: Event) -> str:
        return json.dumps(
            [event.id, event.league.value, event.home.id, event.away.id, _iso(event.start)]
        )

    @staticmethod
    def _source_signature(game: DiscoveredGame) -> str:
        return hashlib.sha256(game.model_dump_json().encode()).hexdigest()

    def _source_match(self, game: DiscoveredGame, events: list[Event]) -> SourceMatch:
        automatic = match_source(game, events)
        approval = self._db.execute(
            "SELECT * FROM source_approvals WHERE source_id = ?", (game.id,)
        ).fetchone()
        if approval is None:
            return automatic
        event = next((event for event in events if event.id == approval["event_id"]), None)
        if (
            event is None
            or approval["source_signature"] != self._source_signature(game)
            or approval["event_signature"] != self._event_signature(event)
        ):
            return SourceMatch(
                status="unmatched",
                reason="Manual approval is stale; review and approve again",
                candidate_event_ids=automatic.candidate_event_ids,
                method="manual",
            )
        return SourceMatch(
            status="matched",
            event_id=event.id,
            candidate_event_ids=(event.id,),
            reason="Manually reviewed source and ESPN event",
            method="manual",
        )

    def approve_source(self, source_id: str, event_id: str, now: datetime) -> None:
        with self._tx() as db:
            row = db.execute(
                "SELECT payload FROM source_pages WHERE id = ? AND active = 1", (source_id,)
            ).fetchone()
            if row is None:
                raise ValueError("Source page is unknown or inactive")
            game = DiscoveredGame.model_validate_json(row["payload"])
            event = next((event for event in self.events() if event.id == event_id), None)
            if event is None:
                raise ValueError("ESPN event is not in the stored schedule")
            check = match_source(game, [event])
            if event_id not in check.candidate_event_ids:
                raise ValueError("Teams, league, or explicit kickoff do not agree with this event")
            db.execute(
                "INSERT INTO source_approvals VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(source_id) DO UPDATE SET event_id=excluded.event_id, "
                "source_signature=excluded.source_signature, "
                "event_signature=excluded.event_signature, "
                "approved_at=excluded.approved_at",
                (
                    source_id,
                    event_id,
                    self._source_signature(game),
                    self._event_signature(event),
                    _iso(now),
                ),
            )
            self._reconcile_sources(db)

    def clear_source_approval(self, source_id: str) -> None:
        with self._tx() as db:
            db.execute("DELETE FROM source_approvals WHERE source_id = ?", (source_id,))
            self._reconcile_sources(db)

    def source_refresh_status(self, key: str) -> dict[str, str | None] | None:
        row = self._db.execute(
            "SELECT * FROM source_refreshes WHERE listing_key = ?", (key,)
        ).fetchone()
        return dict(row) if row else None

    def discovered_games(self, key: str) -> list[DiscoveredGame]:
        return [
            DiscoveredGame.model_validate_json(row["payload"])
            for row in self._db.execute(
                "SELECT payload FROM source_pages WHERE listing_key = ? AND active = 1 ORDER BY id",
                (key,),
            )
        ]

    def source_associations(self, key: str) -> list[dict[str, Any]]:
        return [
            {
                **json.loads(row["payload"]),
                "active": bool(row["active"]),
                "last_seen": row["last_seen"],
                "association": json.loads(row["association"]),
                "needs_review": bool(row["active"])
                and json.loads(row["association"])["status"] != "matched",
            }
            for row in self._db.execute(
                "SELECT * FROM source_pages WHERE listing_key = ? ORDER BY id", (key,)
            )
        ]

    def matched_pages(self, key: str, event_id: str) -> list[DiscoveredGame]:
        return [
            DiscoveredGame.model_validate(record)
            for row in self.source_associations(key)
            if row["active"]
            and row["association"]["status"] == "matched"
            and row["association"]["event_id"] == event_id
            for record in [{field: row[field] for field in DiscoveredGame.model_fields}]
        ]

    def events(self) -> list[Event]:
        rows = self._db.execute("SELECT payload FROM events ORDER BY start, id").fetchall()
        return [Event.model_validate_json(row["payload"]) for row in rows]

    def refresh_status(self) -> dict[str, dict[str, str | None]]:
        rows = self._db.execute("SELECT * FROM refreshes ORDER BY league").fetchall()
        return {
            row["league"]: {
                "succeeded_at": row["succeeded_at"],
                "failed_at": row["failed_at"],
                "error": row["error"],
            }
            for row in rows
        }
