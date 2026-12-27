"""Interactive browser capture: game pages -> reviewed HLS URLs -> M3U.

The user starts playback and chooses which detected playlist belongs to the game.
No cookies, browser profiles or request headers are exported.
"""

from __future__ import annotations

import asyncio
import hashlib
import sys
from collections.abc import Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Browser, Error, Response, async_playwright
from pydantic import HttpUrl

from sunday_service.browser_popups import PopupGuard
from sunday_service.core.models import Channel
from sunday_service.output.m3u import build_playlist
from sunday_service.public_stream import StreamAccessError, verify_public_stream

DEFAULT_LISTING = "https://sports.example/list"
GAME_PREFIX = "/live/nfl/match/"


@dataclass(frozen=True)
class Game:
    title: str
    url: str


@dataclass(frozen=True)
class Candidate:
    url: str
    master: bool


class GameParser(HTMLParser):
    """Read matchup anchors, including their aria-label or individual team headings."""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.games: dict[str, Game] = {}
        self._url: str | None = None
        self._label = ""
        self._teams: list[str] = []
        self._heading: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "a":
            self._url = None
            href = values.get("href") or ""
            url = urljoin(self.base_url, href)
            parts = urlsplit(url)
            if (
                parts.scheme in {"http", "https"}
                and parts.netloc == urlsplit(self.base_url).netloc
                and parts.path.startswith(GAME_PREFIX)
            ):
                self._url = url
                self._label = values.get("aria-label") or ""
                self._teams = []
        elif tag == "h3" and self._url:
            self._heading = []

    def handle_data(self, data: str) -> None:
        if self._heading is not None:
            self._heading.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "h3" and self._heading is not None:
            self._teams.append(" ".join("".join(self._heading).split()))
            self._heading = None
        elif tag == "a" and self._url:
            title = " ".join((self._label or " vs ".join(self._teams)).split())
            self.games.setdefault(self._url, Game(title or "NFL game", self._url))
            self._url = None
            self._heading = None


def discover_games(html: str, base_url: str) -> list[Game]:
    parser = GameParser(base_url)
    parser.feed(html)
    parser.close()
    return list(parser.games.values())


def hls_candidate(url: str, status: int, body: str) -> Candidate | None:
    """Require HTTP(S) and HLS content; some players use extensionless playlist URLs."""
    parts = urlsplit(url)
    if (
        status != 200
        or parts.scheme not in {"https", "http"}
        or not body.lstrip("\ufeff \t\r\n").startswith("#EXTM3U")
    ):
        return None
    master = "#EXT-X-STREAM-INF:" in body
    return Candidate(url, master) if master or "#EXTINF:" in body else None


def write_playlist(out: Path, channels: list[Channel]) -> None:
    """Replace atomically so interruptions cannot leave a half-written playlist."""
    out.parent.mkdir(parents=True, exist_ok=True)
    temporary = out.with_name(out.name + ".tmp")
    temporary.write_text(build_playlist(channels), encoding="utf-8")
    temporary.replace(out)


async def ask(prompt: str) -> str:
    # Keep the event loop running so network responses arrive during manual playback.
    return await asyncio.to_thread(input, prompt)


async def capture_game(browser: Browser, game: Game) -> Candidate | None:
    context = await browser.new_context(no_viewport=True)
    candidates: dict[str, Candidate] = {}
    pending: set[asyncio.Task[None]] = set()

    async def inspect(response: Response) -> None:
        content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
        if response.status != 200 or not (
            urlsplit(response.url).path.lower().endswith(".m3u8")
            or content_type
            in {
                "application/vnd.apple.mpegurl",
                "application/x-mpegurl",
                "audio/mpegurl",
                "audio/x-mpegurl",
            }
        ):
            return
        try:
            found = hls_candidate(response.url, response.status, await response.text())
            if found:
                candidates.setdefault(found.url, found)
        except Error:
            pass  # Navigation and closed players can discard in-flight responses.

    def on_response(response: Response) -> None:
        task = asyncio.create_task(inspect(response))
        pending.add(task)
        task.add_done_callback(pending.discard)

    # Context events also cover embedded players and popup pages.
    context.on("response", on_response)
    guard: PopupGuard | None = None
    try:
        page = await context.new_page()
        guard = PopupGuard(context, page)
        print(f"\n{game.title}\n{game.url}", file=sys.stderr)
        await page.goto(game.url, wait_until="domcontentloaded", timeout=30_000)
        while True:
            action = await ask("Click Play, wait for video, then press Enter here (s = skip): ")
            if action.strip().lower() == "s":
                return None
            if pending:
                await asyncio.wait(tuple(pending), timeout=5)
            choices = sorted(candidates.values(), key=lambda candidate: not candidate.master)
            if not choices:
                print(
                    "No stream detected yet. This page stays open; wait or type s to skip.",
                    file=sys.stderr,
                )
                continue
            break
        for index, candidate in enumerate(choices, 1):
            # Do not print signed paths or query tokens into terminal logs.
            host = urlsplit(candidate.url).hostname
            kind = "master playlist" if candidate.master else "media playlist"
            print(f"  {index}. {host} ({kind})", file=sys.stderr)
        print("Choose the game's playlist; skip any advertisement.", file=sys.stderr)
        while True:
            answer = (await ask("Playlist number [1], or s to skip: ")).strip().lower()
            if answer == "s":
                return None
            if not answer:
                return choices[0]
            if answer.isdecimal() and 1 <= int(answer) <= len(choices):
                return choices[int(answer) - 1]
            print("Enter a listed number or s.", file=sys.stderr)
    finally:
        if guard:
            await guard.close()
        context.remove_listener("response", on_response)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        await context.close()


async def collect_games(
    browser: Browser,
    games: list[Game],
    out: Path,
    *,
    notify: Callable[[str], None] = lambda message: print(message, file=sys.stderr),
    registry: Path | None = None,
) -> int:
    channels: list[Channel] = []
    for game in games:
        try:
            candidate = await capture_game(browser, game)
        except Error:
            # Browser errors can contain signed URLs; keep diagnostics free of tokens.
            notify(f"Could not load/capture {game.title}; continuing.")
            continue
        if candidate is None:
            continue
        try:
            await verify_public_stream(candidate.url)
        except StreamAccessError:
            notify(
                f"Skipping {game.title}: stream could not be played without browser credentials."
            )
            continue
        identifier = hashlib.sha256(game.url.encode()).hexdigest()[:20]
        if registry is not None:
            from sunday_service.playback import register_source

            register_source(registry, f"capture.nfl.{identifier}", game, candidate)
        channels.append(
            Channel(
                id=f"capture.nfl.{identifier}",
                name=game.title,
                group="NFL",
                stream_url=HttpUrl(candidate.url),
            )
        )
        write_playlist(out, channels)
        notify(f"Saved {game.title} ({len(channels)} channels).")
        await asyncio.sleep(1)
    return len(channels)


async def capture(listing_url: str, out: Path, registry: Path = Path("data/captured.json")) -> int:
    async with async_playwright() as playwright:
        browser = await playwright.firefox.launch(headless=False)
        try:
            page = await browser.new_page()
            response = await page.goto(listing_url, wait_until="domcontentloaded", timeout=30_000)
            if response is None or not response.ok:
                print("Could not load the game listing.", file=sys.stderr)
                return 1
            games = discover_games(await page.content(), page.url)
            await page.close()
            if not games:
                print(
                    "No NFL game links found; existing output was left untouched.", file=sys.stderr
                )
                return 1
            print(f"Found {len(games)} games. Output: {out}", file=sys.stderr)
            try:
                count = await collect_games(browser, games, out, registry=registry)
            finally:
                from sunday_service.playback import register_upcoming

                register_upcoming(registry, games)
            print(
                f"Saved {count} channels to {out}" if count else "No channels saved.",
                file=sys.stderr,
            )
            return 0 if count else 1
        finally:
            await browser.close()


def run_capture(listing_url: str, out: Path, registry: Path = Path("data/captured.json")) -> int:
    if urlsplit(listing_url).scheme not in {"http", "https"}:
        print("--url must be an HTTP(S) listing URL.", file=sys.stderr)
        return 2
    try:
        return asyncio.run(capture(listing_url, out, registry))
    except (KeyboardInterrupt, EOFError):
        print("Stopped. Any entries already saved are retained.", file=sys.stderr)
        return 130
    except Error:
        print(
            "Browser capture failed. Install Firefox with: uv run playwright install firefox",
            file=sys.stderr,
        )
        return 1
    except OSError as exc:
        print(f"Could not write the playlist: {exc.strerror}", file=sys.stderr)
        return 1
