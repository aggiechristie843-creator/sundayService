"""Command line entry point: ``uv run python -m practice.scraper --help``."""

from __future__ import annotations

import argparse
import time
from collections.abc import Callable
from pathlib import Path

import httpx

from practice.scraper.scrape import Scraper, to_playlist


def main(
    argv: list[str] | None = None,
    client: httpx.Client | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    parser = argparse.ArgumentParser(description="Scrape the MockSports practice site into an M3U.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8765")
    parser.add_argument("--out", type=Path, help="write the M3U here (default: print it)")
    parser.add_argument("--all-streams", action="store_true", help="one channel per stream")
    args = parser.parse_args(argv)

    with client or httpx.Client(timeout=10, follow_redirects=True) as http:
        report = Scraper(http, args.base_url, sleep=sleep).run()

    found = sum(len(g.streams) for g in report.games)
    waiting = [g.title for g in report.games if not g.streams]
    print(f"{len(report.games)} games, {found} .m3u8 links, {report.requests} requests")
    for title in waiting:
        print(f"  no streams yet: {title}")
    for url in report.skipped:
        print(f"  skipped (robots.txt): {url}")

    playlist = to_playlist([g for g in report.games if g.streams], all_streams=args.all_streams)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(playlist)
        print(f"wrote {args.out}")
    else:
        print(playlist, end="")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
