"""Command-line entry point."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sunday_service import __version__
from sunday_service.config import ConfigError, load_settings
from sunday_service.core.channels import expand_lanes
from sunday_service.core.models import Channel, Event, League
from sunday_service.output.m3u import build_playlist
from sunday_service.output.validate import validate_guide, validate_playlist
from sunday_service.output.xmltv import build_guide
from sunday_service.providers.base import ProviderError
from sunday_service.providers.espn import ESPNProvider
from sunday_service.sample import sample_channels, sample_events
from sunday_service.store import Store


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sunday-service",
        description="Build an XMLTV guide and M3U channel list of NFL, NBA, NHL and MLB games "
        "for Jellyfin, from official schedule APIs.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command")

    validate = sub.add_parser(
        "validate",
        help="build the guide and playlist from sample data and check them",
    )
    validate.add_argument(
        "--write",
        type=Path,
        metavar="DIR",
        help="also write guide.xml and channels.m3u to DIR",
    )

    refresh = sub.add_parser(
        "refresh", help="fetch real schedules and write the guide and playlist"
    )
    refresh.add_argument(
        "--league",
        dest="leagues",
        action="append",
        type=League,
        choices=list(League),
        metavar="{" + ",".join(league.value for league in League) + "}",
        help="league to fetch; repeat for several (default: nba)",
    )
    refresh.add_argument("--days", type=int, default=7, help="number of days to fetch (default: 7)")
    refresh.add_argument(
        "--start",
        type=date.fromisoformat,
        help="first day, YYYY-MM-DD, US Eastern (default: today)",
    )
    refresh.add_argument(
        "--lanes",
        type=int,
        default=8,
        help="numbered channels per league, so simultaneous games each get one (default: 8)",
    )
    refresh.add_argument(
        "--out", type=Path, default=Path("output"), help="output directory (default: ./output)"
    )
    capture = sub.add_parser(
        "capture", help="capture HLS streams after you click Play in a browser"
    )
    capture.add_argument("--url", required=True, help="NFL listing URL")
    capture.add_argument(
        "--out", type=Path, default=Path("output/games.m3u"), help="M3U output file"
    )
    capture.add_argument(
        "--registry",
        type=Path,
        default=Path("data/captured.json"),
        help="register reviewed game sources here for on-demand playback",
    )
    serve = sub.add_parser("serve", help="run the HTTP server Jellyfin polls")
    serve.add_argument(
        "--config", type=Path, help="YAML settings file (default: $SUNDAY_SERVICE_CONFIG)"
    )
    serve.add_argument("--host", default="127.0.0.1", help="bind address (default: 127.0.0.1)")
    serve.add_argument("--port", type=int, default=8000, help="port (default: 8000)")
    sources = sub.add_parser("sources", help="show discovered source pages and schedule candidates")
    sources.add_argument("--config", type=Path)
    link = sub.add_parser(
        "link-source", help="approve a source page for a specific stored ESPN event"
    )
    link.add_argument("source_id")
    link.add_argument("event_id")
    link.add_argument("--config", type=Path)
    unlink = sub.add_parser("unlink-source", help="clear a manual source approval")
    unlink.add_argument("source_id")
    unlink.add_argument("--config", type=Path)
    parser.add_argument("-v", "--verbose", action="store_true", help="log provider details")
    return parser


EASTERN = ZoneInfo("America/New_York")


def league_channels(leagues: Sequence[League], lanes: int = 1) -> list[Channel]:
    return [
        Channel(
            id=f"sunday-service.{league.value}",
            name="Sunday Service | Game Day"
            if league == League.NFL
            else f"Sunday Service | {league.display_name}",
            leagues=frozenset({league}),
            lanes=lanes,
        )
        for league in leagues
    ]


async def fetch_events(
    provider: ESPNProvider, leagues: Sequence[League], start: date, days: int
) -> list[Event]:
    events: list[Event] = []
    async with provider:
        for league in leagues:
            events += await provider.fetch(league, start, days)
    return events


def _refresh(
    leagues: Sequence[League],
    start: date,
    days: int,
    out: Path,
    lanes: int = 8,
    provider: ESPNProvider | None = None,
) -> int:
    if days < 1:
        print("--days must be at least 1", file=sys.stderr)
        return 2
    if not 1 <= lanes <= 32:
        print("--lanes must be between 1 and 32", file=sys.stderr)
        return 2
    try:
        events = asyncio.run(fetch_events(provider or ESPNProvider(), leagues, start, days))
    except ProviderError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    channels = expand_lanes(league_channels(leagues, lanes), events)
    guide = build_guide(channels, events)
    playlist = build_playlist(channels, guide_url="guide.xml")
    errors = validate_guide(guide) + validate_playlist(playlist)
    if errors:
        for error in errors:
            print(f"invalid output: {error}", file=sys.stderr)
        return 1
    out.mkdir(parents=True, exist_ok=True)
    (out / "guide.xml").write_bytes(guide)
    (out / "channels.m3u").write_text(playlist, encoding="utf-8")
    names = ", ".join(league.display_name for league in leagues)
    print(f"wrote {len(events)} {names} games over {days} days to {out}/")
    return 0


def _serve(config: Path | None, host: str, port: int) -> int:  # pragma: no cover - runs uvicorn
    import uvicorn

    from sunday_service.server.app import create_app
    from sunday_service.service import Service
    from sunday_service.store import Store

    try:
        settings = load_settings(config)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    service = Service(settings=settings, store=Store(settings.database), provider=ESPNProvider())
    uvicorn.run(create_app(service), host=host, port=port, log_level="info")
    return 0


def _validate(write_dir: Path | None) -> int:
    channels, events = sample_channels(), sample_events()
    guide = build_guide(channels, events)
    playlist = build_playlist(channels, guide_url="guide.xml")
    errors = [f"guide.xml: {e}" for e in validate_guide(guide)]
    errors += [f"channels.m3u: {e}" for e in validate_playlist(playlist)]
    if write_dir is not None:
        write_dir.mkdir(parents=True, exist_ok=True)
        (write_dir / "guide.xml").write_bytes(guide)
        (write_dir / "channels.m3u").write_text(playlist, encoding="utf-8")
        print(f"wrote {write_dir / 'guide.xml'} and {write_dir / 'channels.m3u'}")
    if errors:
        for error in errors:
            print(error, file=sys.stderr)
        return 1
    print(f"ok: {len(channels)} channels, {len(events)} events")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    if args.command in {"sources", "link-source", "unlink-source"}:
        return _source_command(
            args.command,
            args.config,
            getattr(args, "source_id", None),
            getattr(args, "event_id", None),
        )
    if args.command == "validate":
        return _validate(args.write)
    if args.command == "capture":
        from sunday_service.capture import run_capture

        return run_capture(args.url, args.out, args.registry)
    if args.command == "serve":
        return _serve(args.config, args.host, args.port)
    if args.command == "refresh":
        start = args.start or datetime.now(EASTERN).date()
        return _refresh(args.leagues or [League.NBA], start, args.days, args.out, args.lanes)
    parser.print_help()
    return 0


def _source_command(
    command: str, config: Path | None, source_id: str | None, event_id: str | None
) -> int:
    try:
        settings = load_settings(config)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if not settings.database.exists():
        print(
            "No schedule database yet. Start sunday-service serve "
            "with source discovery enabled first.",
            file=sys.stderr,
        )
        return 2
    store = Store(settings.database)
    try:
        if command == "link-source" and source_id and event_id:
            store.approve_source(source_id, event_id, datetime.now(UTC))
            print(f"Approved {source_id} -> {event_id}")
        elif command == "unlink-source" and source_id:
            store.clear_source_approval(source_id)
            print(f"Cleared manual approval for {source_id}")
        else:
            key = str(settings.source_listing_url) if settings.source_listing_url else "nfl-listing"
            events = {event.id: event for event in store.events()}
            for row in store.source_associations(key):
                if not row["active"]:
                    continue
                association = row["association"]
                print(f"{row['id']} | {row['title']} | {association['status']}")
                print(f"  {row['page_url']}")
                print(f"  {association['reason']}")
                for identifier in association["candidate_event_ids"]:
                    candidate = events.get(identifier)
                    if candidate:
                        print(
                            f"  candidate: {identifier} | {candidate.title} | "
                            f"{candidate.start.isoformat()}"
                        )
        return 0
    except ValueError as exc:
        print(f"Cannot approve source: {exc}", file=sys.stderr)
        return 2
    finally:
        store.close()
