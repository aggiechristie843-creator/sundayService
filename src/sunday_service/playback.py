"""Stable channel URLs backed by bounded, on-demand browser resolution."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal, Protocol
from urllib.parse import urlsplit

from playwright.async_api import BrowserContext, Error, Frame, Page, Response, async_playwright
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, TypeAdapter

from sunday_service.browser_popups import PopupGuard
from sunday_service.capture import Candidate, Game, hls_candidate
from sunday_service.core.models import AwareDatetime, Channel, Slug
from sunday_service.output.m3u import build_playlist
from sunday_service.public_stream import verify_public_stream

DEFAULT_PLAY_SELECTOR = (
    'button[aria-label*="play" i], [role="button"][aria-label*="play" i], '
    '.vjs-big-play-button, .jw-icon-display, #play-button, #playButton, button:has-text("Play")'
)


class PlayStep(BaseModel):
    selector: str = Field(min_length=1)
    frame_url_contains: str = ""


class Source(BaseModel):
    """A reviewed game source. Signed URLs and browser credentials are never persisted here."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    id: Slug
    title: str = Field(min_length=1)
    page_url: HttpUrl
    resolution_mode: Literal["browser", "embedded_hls"] = "browser"
    direct_playlist_url: HttpUrl | None = None
    playlist_host: str = Field(min_length=1)
    playlist_subdomains: bool = False
    playlist_suffix: str = Field(min_length=1)
    master: bool | None = True
    use_default_player: bool = False
    play_selector: str = Field(default=DEFAULT_PLAY_SELECTOR, min_length=1)
    play_steps: list[PlayStep] = Field(default_factory=list, max_length=10)
    dismiss_popups: bool = True
    delivery: Literal["redirect", "normalized_hls"] = "redirect"
    player_frame_host: str | None = None
    automatic: bool = False
    available_from: AwareDatetime | None = None
    available_until: AwareDatetime | None = None
    pending_selector: str = (
        "text=/no video sources available|waiting for kickoff|streams appear.*starts/i"
    )

    def accepts(self, url: str) -> bool:
        parts = urlsplit(url)
        host = parts.hostname or ""
        allowed = host == self.playlist_host or (
            self.playlist_subdomains and host.endswith("." + self.playlist_host)
        )
        return allowed and parts.path.endswith(self.playlist_suffix)


SOURCES = TypeAdapter(list[Source])


def read_sources(path: Path) -> list[Source]:
    if not path.exists():
        return []
    return SOURCES.validate_json(path.read_bytes())


def write_sources(path: Path, sources: list[Source]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps([source.model_dump(mode="json") for source in sources], indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)


def register_source(path: Path, identifier: str, game: Game, candidate: Candidate) -> None:
    parts = urlsplit(candidate.url)
    source = Source(
        id=identifier,
        title=game.title,
        page_url=HttpUrl(game.url),
        playlist_host=parts.hostname or "",
        playlist_suffix="/" + "/".join(parts.path.strip("/").split("/")[-2:]),
        master=candidate.master,
    )
    existing = {entry.id: entry for entry in read_sources(path)}
    # Preserve a manually configured selector when refreshing an existing game.
    if identifier in existing:
        previous = existing[identifier]
        source = source.model_copy(
            update={
                key: getattr(previous, key)
                for key in (
                    "play_selector",
                    "play_steps",
                    "pending_selector",
                    "dismiss_popups",
                    "delivery",
                    "player_frame_host",
                )
            }
        )
    existing[identifier] = source
    write_sources(path, list(existing.values()))


def register_upcoming(path: Path, games: list[Game]) -> None:
    """Use an already reviewed player pattern for other games on the same site."""
    sources = {source.id: source for source in read_sources(path)}
    for game in games:
        identifier = "capture.nfl." + hashlib.sha256(game.url.encode()).hexdigest()[:20]
        if identifier in sources or any(
            str(source.page_url) == game.url for source in sources.values()
        ):
            continue
        template = next(
            (
                s
                for s in sources.values()
                if urlsplit(str(s.page_url)).netloc == urlsplit(game.url).netloc
            ),
            None,
        )
        if template is not None:
            sources[identifier] = Source(
                **{
                    **template.model_dump(),
                    "id": identifier,
                    "title": game.title,
                    "page_url": game.url,
                }
            )
    if sources:
        write_sources(path, list(sources.values()))


def stable_playlist(sources: list[Source], public_url: str) -> str:
    channels = [
        Channel(
            id=source.id,
            name="Sunday Service | Red Zone"
            if source.title.casefold().replace(" ", "") in {"redzone", "nflredzone"}
            else source.title,
            group="Sports",
            logo_url=HttpUrl(f"{public_url.rstrip('/')}/sunday-service-logo.png"),
            stream_url=HttpUrl(f"{public_url.rstrip('/')}/play/{source.id}"),
        )
        for source in sources
    ]
    return build_playlist(channels)


class ResolutionError(Exception):
    """The approved stream could not be obtained without user interaction."""


class StreamPendingError(ResolutionError):
    """The page explicitly says its stream has not been published yet."""


class PlayerUnavailableError(ResolutionError):
    """The page does not currently offer the approved player provider."""


class Resolver(Protocol):
    async def resolve(self, source: Source) -> str: ...


async def select_player_provider(page: Page, host: str) -> None:
    """Select this listing site's provider by iframe host rather than a changing server number."""
    # The server-rendered buttons can appear before their click handlers are hydrated.
    await asyncio.sleep(2)
    labels = await page.locator("button").all_text_contents()
    for label in [text.strip() for text in labels if re.fullmatch(r"Server \d+", text.strip())][
        :16
    ]:
        try:
            await page.get_by_role("button", name=label, exact=True).click(timeout=1500)
            frame = page.locator(f'iframe[title="{label}"]')
            await frame.wait_for(state="attached", timeout=1000)
            address = await frame.get_attribute("src", timeout=1000)
            if address and urlsplit(address).hostname == host:
                return
        except Error:
            continue
    raise PlayerUnavailableError("The approved player provider is unavailable")


async def click_play(
    context: BrowserContext,
    selector: str,
    clicked: set[str],
    frame_url_contains: str = "",
    *,
    original: Page | None = None,
    frame_host: str | None = None,
) -> bool:
    if len(clicked) >= 32:
        raise ResolutionError("Player exceeded the allowed number of controls")
    for page in [original] if original is not None else context.pages:
        for frame in page.frames:
            ancestor: Frame | None = frame
            while ancestor and (
                urlsplit(ancestor.url).hostname != frame_host
                if frame_host
                else frame_url_contains not in ancestor.url
            ):
                ancestor = ancestor.parent_frame
            if ancestor is None:
                continue
            try:
                async with asyncio.timeout(2.5):
                    buttons = frame.locator(selector)
                    for index in range(min(await buttons.count(), 5)):
                        button = buttons.nth(index)
                        if await button.is_visible():
                            identity = await button.evaluate(
                                "el => el.__sunday-serviceControlId ||= "
                                "Math.random().toString(36).slice(2)",
                                timeout=1500,
                            )
                            key = f"{id(frame)}:{identity}"
                            if key in clicked:
                                continue
                            await button.click(timeout=1500)
                            clicked.add(key)
                            return True
            except (Error, TimeoutError):
                continue  # Frames may navigate or disappear while the player loads.
    return False


async def browser_resolve(source: Source) -> str:
    """Run inside the resolver's overall deadline, including navigation and browser startup."""
    async with async_playwright() as playwright:
        browser = await playwright.firefox.launch(
            headless=True, firefox_user_prefs={"media.volume_scale": "0.0"}
        )
        try:
            context = await browser.new_context()
            ready: asyncio.Future[str] = asyncio.get_running_loop().create_future()
            pending: set[asyncio.Task[None]] = set()

            async def inspect(response: Response) -> None:
                if ready.done() or response.status != 200 or not source.accepts(response.url):
                    return
                try:
                    if source.automatic and source.player_frame_host:
                        frame: Frame | None = response.request.frame
                        while frame and urlsplit(frame.url).hostname != source.player_frame_host:
                            frame = frame.parent_frame
                        if frame is None or frame.page != page:
                            return
                    found = hls_candidate(response.url, response.status, await response.text())
                    if (
                        found
                        and (source.master is None or found.master == source.master)
                        and not ready.done()
                    ):
                        ready.set_result(found.url)
                except Error:
                    pass

            def on_response(response: Response) -> None:
                task = asyncio.create_task(inspect(response))
                pending.add(task)
                task.add_done_callback(pending.discard)

            context.on("response", on_response)
            guard: PopupGuard | None = None
            try:
                page = await context.new_page()
                if source.dismiss_popups:
                    guard = PopupGuard(context, page)
                response = await page.goto(str(source.page_url), wait_until="domcontentloaded")
                if response is None or not response.ok:
                    raise ResolutionError("Game page is unavailable")
                if source.player_frame_host and not source.use_default_player:
                    await select_player_provider(page, source.player_frame_host)
                clicked: set[str] = set()
                step = 0
                last_step = 0
                popups_seen = 0
                waiting_since = asyncio.get_running_loop().time()
                while not ready.done():
                    if guard and guard.count > guard.limit:
                        raise ResolutionError(
                            "Too many advertising popups; stopped playback attempts"
                        )
                    if guard and guard.count != popups_seen:
                        popups_seen = guard.count
                        clicked.clear()
                        step = last_step
                    if step < len(source.play_steps):
                        action = source.play_steps[step]
                        last_step = step
                        if await click_play(
                            context,
                            action.selector,
                            clicked,
                            action.frame_url_contains,
                            original=page,
                        ):
                            step += 1
                    else:
                        last_step = step
                        await click_play(
                            context,
                            source.play_selector,
                            clicked,
                            source.player_frame_host or "",
                            original=page,
                            frame_host=source.player_frame_host,
                        )
                    if (
                        source.pending_selector
                        and asyncio.get_running_loop().time() - waiting_since > 5
                    ):
                        for tab in context.pages:
                            for frame in tab.frames:
                                try:
                                    if await frame.locator(
                                        source.pending_selector
                                    ).first.is_visible():
                                        raise StreamPendingError(
                                            "The player has no published source yet"
                                        )
                                except Error:
                                    continue
                    await asyncio.sleep(0.25)
                return ready.result()
            finally:
                if guard:
                    await guard.close()
                context.remove_listener("response", on_response)
                tasks = tuple(pending)
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            await browser.close()


class BrowserResolver:
    """Bound concurrent browser launches; every tune resolves afresh with a deadline."""

    def __init__(
        self,
        timeout: float = 45,
        resolve: Callable[[Source], Awaitable[str]] = browser_resolve,
        concurrency: int = 2,
        verify: Callable[[str], Awaitable[None]] = verify_public_stream,
    ) -> None:
        self._verify = verify
        self.timeout = timeout
        self._resolve = resolve
        if concurrency < 1:
            raise ValueError("concurrency must be positive")
        self._gate = asyncio.Semaphore(concurrency)

    async def resolve(self, source: Source) -> str:
        try:
            async with asyncio.timeout(self.timeout), self._gate:
                embedded = (
                    source.direct_playlist_url is None and source.resolution_mode == "embedded_hls"
                )
                if embedded:
                    from sunday_service.embedded_playlist import resolve_embedded_playlist

                    url = await resolve_embedded_playlist(source)
                else:
                    url = (
                        str(source.direct_playlist_url)
                        if source.direct_playlist_url is not None
                        else await self._resolve(source)
                    )
                if (not embedded and not source.accepts(url)) or urlsplit(url).scheme not in {
                    "http",
                    "https",
                }:
                    raise ResolutionError("Unapproved media address")
                await self._verify(url)
                return url
        except (Error, TimeoutError) as exc:
            raise ResolutionError(
                "Player resolution failed or exceeded the playback deadline"
            ) from exc
