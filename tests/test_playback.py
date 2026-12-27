import asyncio
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from playwright.async_api import BrowserContext, Error
from pydantic import HttpUrl

from sunday_service import playback
from sunday_service.capture import Candidate, Game
from sunday_service.config import Settings
from sunday_service.public_stream import StreamAccessError
from sunday_service.server.app import create_app
from sunday_service.service import Service
from sunday_service.store import Store
from tests.fakes import FakeProvider

GAME = Game("A vs B", "https://games.example/live/nfl/match/a/1")
MEDIA = "https://media.example/secure/token/pl_new/index.m3u8?secret=old"
FRESH = "https://media.example/secure/fresh/pl_new/index.m3u8?secret=new"


@pytest.fixture
def registry(tmp_path: Path) -> Path:
    path = tmp_path / "data" / "captured.json"
    playback.register_source(path, "capture.nfl.a", GAME, Candidate(MEDIA, True))
    return path


@pytest.fixture
def source(registry: Path) -> playback.Source:
    return playback.read_sources(registry)[0]


def test_registry_and_upcoming_games(registry: Path) -> None:
    source = playback.read_sources(registry)[0]
    assert source.playlist_suffix == "/pl_new/index.m3u8"
    assert "secret=old" not in registry.read_text()
    assert "/secure/token" not in registry.read_text()
    playback.write_sources(registry, [source.model_copy(update={"play_selector": "#player"})])
    playback.register_source(registry, source.id, GAME, Candidate(FRESH, True))
    assert playback.read_sources(registry)[0].play_selector == "#player"
    pending = Game("Upcoming", "https://games.example/live/nfl/match/b/2")
    foreign = Game("Foreign", "https://other.example/live/nfl/match/c/3")
    playback.register_upcoming(registry, [GAME, pending, foreign])
    playback.register_upcoming(registry, [pending])
    sources = playback.read_sources(registry)
    assert [s.title for s in sources] == [GAME.title, "Upcoming"]
    assert sources[1].playlist_host == "media.example"
    assert not registry.with_suffix(".json.tmp").exists()


def test_no_reviewed_source_and_stable_playlist(tmp_path: Path, source: playback.Source) -> None:
    path = tmp_path / "missing.json"
    playback.register_upcoming(path, [GAME])
    assert not path.exists()
    text = playback.stable_playlist([source], "http://sunday-service.local:8000/")
    assert "http://sunday-service.local:8000/play/capture.nfl.a" in text
    assert "media.example" not in text


async def test_fresh_on_every_tune_and_retry_after_failure(source: playback.Source) -> None:
    resolve = AsyncMock(side_effect=[MEDIA, Error("pending"), FRESH])
    resolver = playback.BrowserResolver(resolve=resolve, verify=AsyncMock())
    assert await resolver.resolve(source) == MEDIA
    with pytest.raises(playback.ResolutionError):
        await resolver.resolve(source)
    assert await resolver.resolve(source) == FRESH
    assert resolve.await_count == 3


async def test_deadline(source: playback.Source) -> None:
    async def never(_source: playback.Source) -> str:
        await asyncio.Event().wait()
        return MEDIA

    with pytest.raises(playback.ResolutionError):
        await playback.BrowserResolver(timeout=0.01, resolve=never, verify=AsyncMock()).resolve(
            source
        )


async def test_serializes_browser_launches(source: playback.Source) -> None:
    active = 0
    peak = 0

    async def resolve(_source: playback.Source) -> str:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.01)
        active -= 1
        return FRESH

    resolver = playback.BrowserResolver(resolve=resolve, concurrency=1, verify=AsyncMock())
    results = await asyncio.gather(resolver.resolve(source), resolver.resolve(source))
    assert all(result == FRESH for result in results)
    assert peak == 1


@pytest.mark.parametrize(
    "url", ["https://ad.example/pl_new/index.m3u8", "https://media.example/other.m3u8"]
)
async def test_rejects_unapproved_media(source: playback.Source, url: str) -> None:
    with pytest.raises(playback.ResolutionError):
        await playback.BrowserResolver(
            resolve=AsyncMock(return_value=url), verify=AsyncMock()
        ).resolve(source)


def test_server_playlist_redirect_pending_and_registry_updates(registry: Path) -> None:
    settings = Settings(
        capture_registry=registry, public_url=HttpUrl("http://sunday-service.local:8000")
    )
    service = Service(settings, Store(":memory:"), FakeProvider([]))
    resolver = MagicMock()
    resolver.resolve = AsyncMock(side_effect=[playback.StreamPendingError("pending"), FRESH])
    with TestClient(create_app(service, background_refresh=False, resolver=resolver)) as client:
        playlist = client.get("/captured.m3u")
        assert playlist.status_code == 200
        assert "http://sunday-service.local:8000/play/capture.nfl.a" in playlist.text
        assert "secret" not in playlist.text
        assert playlist.headers["cache-control"] == "no-store"
        assert client.get("/play/unknown").status_code == 404
        resolver.resolve.assert_not_awaited()
        first = client.get("/play/capture.nfl.a", follow_redirects=False)
        assert first.status_code == 503
        assert first.headers["retry-after"] == "30"
        assert "not available yet" in first.json()["error"]
        second = client.get("/play/capture.nfl.a", follow_redirects=False)
        assert second.status_code == 307
        assert second.headers["location"] == FRESH
        assert second.headers["cache-control"] == "no-store"
        playback.register_upcoming(registry, [Game("Upcoming", GAME.url + "-next")])
        assert "Upcoming" in client.get("/captured.m3u").text
        registry.write_text("not JSON")
        assert client.get("/captured.m3u").status_code == 503
        assert client.get("/play/capture.nfl.a").status_code == 503


@pytest.mark.parametrize(
    ("identities", "expected"), [(["same", "same"], 1), (["first", "second"], 2)]
)
async def test_tracks_individual_controls_in_same_frame(
    identities: list[str], expected: int
) -> None:
    context = MagicMock()
    frame = MagicMock(url="https://player.example/embed")
    context.pages = [MagicMock(frames=[frame])]
    buttons = frame.locator.return_value
    buttons.count = AsyncMock(return_value=1)
    button = buttons.nth.return_value
    button.is_visible = AsyncMock(return_value=True)
    button.click = AsyncMock()
    button.evaluate = AsyncMock(side_effect=identities)
    clicked: set[str] = set()
    await playback.click_play(cast(BrowserContext, context), "#play", clicked)
    await playback.click_play(cast(BrowserContext, context), "#play", clicked)
    assert button.click.await_count == expected


@pytest.mark.parametrize("extensionless", [False, True])
@pytest.mark.parametrize("automatic", [False, True])
async def test_browser_filters_media(
    source: playback.Source,
    monkeypatch: pytest.MonkeyPatch,
    extensionless: bool,
    automatic: bool,
) -> None:
    target = FRESH
    if extensionless:
        target = "https://media.example/stream/web92?secret=new"
        source = source.model_copy(update={"playlist_suffix": "/web92"})
    context = MagicMock()
    page = MagicMock()
    context.new_page = AsyncMock(return_value=page)
    browser = MagicMock()
    browser.new_context = AsyncMock(return_value=context)
    browser.close = AsyncMock()
    playwright = MagicMock()
    playwright.firefox.launch = AsyncMock(return_value=browser)
    manager = MagicMock()
    manager.__aenter__ = AsyncMock(return_value=playwright)
    manager.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(playback, "async_playwright", lambda: manager)
    monkeypatch.setattr(playback, "select_player_provider", AsyncMock())
    if automatic:
        source = source.model_copy(
            update={"automatic": True, "player_frame_host": "player.example"}
        )
    approved_frame = MagicMock(url="https://player.example/embed", parent_frame=None, page=page)
    nested_frame = MagicMock(url="https://nested.example/", parent_frame=approved_frame, page=page)
    wrong_frame = MagicMock(url="https://ad.example/", parent_frame=None, page=page)
    wrong = MagicMock(url=target, status=200)
    wrong.request.frame = wrong_frame
    wrong.text = AsyncMock(return_value="#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nad.m3u8")

    async def navigate(*_args: object, **_kwargs: object) -> MagicMock:
        callback = next(
            call.args[1] for call in context.on.call_args_list if call.args[0] == "response"
        )
        if automatic:
            callback(wrong)
        for url, body in [
            ("https://ad.example/pl_new/index.m3u8", "#EXTM3U\n#EXTINF:5,\nad.ts"),
            (target, "#EXTM3U\n#EXTINF:5,\nmedia.ts"),
            (target, "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\ntracks/index.m3u8"),
        ]:
            response = MagicMock(url=url, status=200)
            response.request.frame = nested_frame
            response.text = AsyncMock(return_value=body)
            callback(response)
        await asyncio.sleep(0)
        return MagicMock(ok=True)

    page.goto = navigate
    assert await playback.browser_resolve(source) == target
    if automatic:
        wrong.text.assert_not_awaited()
    browser.close.assert_awaited_once()


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (playback.ResolutionError("failed"), "player_failed"),
        (playback.StreamPendingError("pending"), "stream_pending"),
        (StreamAccessError("protected"), "stream_not_public"),
    ],
)
def test_distinct_player_errors(registry: Path, error: Exception, code: str) -> None:
    resolver = MagicMock()
    resolver.resolve = AsyncMock(side_effect=error)
    service = Service(Settings(capture_registry=registry), Store(":memory:"), FakeProvider([]))
    with TestClient(create_app(service, background_refresh=False, resolver=resolver)) as client:
        response = client.get("/play/capture.nfl.a")
        assert response.json()["code"] == code
        assert response.status_code == (503 if code == "stream_pending" else 502)


@pytest.mark.parametrize("popup_count", [2, 11])
async def test_retries_play_after_popups(
    source: playback.Source, monkeypatch: pytest.MonkeyPatch, popup_count: int
) -> None:
    context = MagicMock()
    page = MagicMock()
    page.goto = AsyncMock(return_value=MagicMock(ok=True))
    page.bring_to_front = AsyncMock()
    context.new_page = AsyncMock(return_value=page)
    browser = MagicMock()
    browser.new_context = AsyncMock(return_value=context)
    browser.close = AsyncMock()
    playwright = MagicMock()
    playwright.firefox.launch = AsyncMock(return_value=browser)
    manager = MagicMock()
    manager.__aenter__ = AsyncMock(return_value=playwright)
    manager.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(playback, "async_playwright", lambda: manager)
    popups: list[MagicMock] = []
    attempts = 0

    async def click(*args: object, **kwargs: object) -> bool:
        nonlocal attempts
        assert kwargs["original"] is page
        # An interrupted control must become eligible for another click.
        clicked = cast(set[str], args[2])
        assert not clicked
        clicked.add("play")
        attempts += 1
        callbacks = {call.args[0]: call.args[1] for call in context.on.call_args_list}
        if attempts <= popup_count:
            popup = MagicMock()
            popup.close = AsyncMock()
            popups.append(popup)
            callbacks["page"](popup)
        else:
            response = MagicMock(url=FRESH, status=200)
            response.text = AsyncMock(
                return_value="#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\ntracks/index.m3u8"
            )
            callbacks["response"](response)
        return True

    monkeypatch.setattr(playback, "click_play", click)
    if popup_count > 10:
        with pytest.raises(playback.ResolutionError, match="Too many advertising popups"):
            await asyncio.wait_for(playback.browser_resolve(source), timeout=8)
        assert attempts == 11
    else:
        assert await asyncio.wait_for(playback.browser_resolve(source), timeout=8) == FRESH
        assert attempts == 3
    for popup in popups:
        popup.close.assert_awaited_once()
    assert page.bring_to_front.await_count == len(popups)
    browser.close.assert_awaited_once()


async def test_play_control_in_nested_frame_stays_in_original_page() -> None:
    context = MagicMock()
    original = MagicMock()
    popup = MagicMock()
    context.pages = [original, popup]
    root = MagicMock(url="https://player.example/embed", parent_frame=None)
    leaf = MagicMock(url="https://nested.example/video", parent_frame=root)
    tracker = MagicMock(url="https://tracker.example/?ref=player.example", parent_frame=None)
    original.frames = [tracker, leaf]
    buttons = leaf.locator.return_value
    buttons.count = AsyncMock(return_value=1)
    button = buttons.nth.return_value
    button.is_visible = AsyncMock(return_value=True)
    button.evaluate = AsyncMock(return_value="play")
    button.click = AsyncMock()
    assert await playback.click_play(
        cast(BrowserContext, context),
        "#play",
        set(),
        "player.example",
        original=original,
        frame_host="player.example",
    )
    button.click.assert_awaited_once()
    popup.locator.assert_not_called()
    tracker.locator.assert_not_called()


async def test_stuck_frame_does_not_block_other_player_controls() -> None:
    context = MagicMock()
    stuck = MagicMock(url="https://ad.example/", parent_frame=None)

    async def hang() -> int:
        await asyncio.Event().wait()
        return 0

    stuck.locator.return_value.count = hang
    player = MagicMock(url="https://player.example/", parent_frame=None)
    buttons = player.locator.return_value
    buttons.count = AsyncMock(return_value=1)
    button = buttons.nth.return_value
    button.is_visible = AsyncMock(return_value=True)
    button.evaluate = AsyncMock(return_value="play")
    button.click = AsyncMock()
    context.pages = [MagicMock(frames=[stuck, player])]
    assert await asyncio.wait_for(
        playback.click_play(cast(BrowserContext, context), "#play", set()), timeout=4
    )
    button.click.assert_awaited_once()


async def test_selects_provider_after_server_numbers_change() -> None:
    page = MagicMock()
    buttons = MagicMock()
    buttons.all_text_contents = AsyncMock(return_value=["Server 1", "Server 9", "Play"])
    first = MagicMock()
    first.wait_for = AsyncMock()
    first.get_attribute = AsyncMock(return_value="https://other.example/player")
    ninth = MagicMock()
    ninth.wait_for = AsyncMock()
    ninth.get_attribute = AsyncMock(return_value="https://approved.example/player")
    selectors = {
        "button": buttons,
        'iframe[title="Server 1"]': first,
        'iframe[title="Server 9"]': ninth,
    }
    page.locator.side_effect = selectors.__getitem__
    page.get_by_role.return_value.click = AsyncMock()
    await playback.select_player_provider(page, "approved.example")
    assert [call.kwargs["name"] for call in page.get_by_role.call_args_list] == [
        "Server 1",
        "Server 9",
    ]
    with pytest.raises(playback.ResolutionError, match="unavailable"):
        await playback.select_player_provider(page, "missing.example")


@pytest.mark.asyncio
async def test_direct_playlist_requires_approval_and_independent_verification(
    source: playback.Source,
) -> None:
    resolve = AsyncMock()
    verify = AsyncMock()
    resolver = playback.BrowserResolver(resolve=resolve, verify=verify)
    direct = source.model_copy(update={"direct_playlist_url": HttpUrl(FRESH)})
    assert await resolver.resolve(direct) == FRESH
    resolve.assert_not_awaited()
    verify.assert_awaited_once_with(FRESH)
    bad = direct.model_copy(update={"playlist_host": "unapproved.example"})
    with pytest.raises(playback.ResolutionError):
        await resolver.resolve(bad)
    verify.side_effect = StreamAccessError("unavailable")
    with pytest.raises(StreamAccessError):
        await resolver.resolve(direct)


@pytest.mark.asyncio
async def test_embedded_source_dispatches_to_configuration_resolver(
    source: playback.Source, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sunday_service import embedded_playlist

    resolved = AsyncMock(return_value="https://published-cdn.example/current/feed")
    monkeypatch.setattr(embedded_playlist, "resolve_embedded_playlist", resolved)
    browser = AsyncMock()
    verify = AsyncMock()
    configured = source.model_copy(update={"resolution_mode": "embedded_hls"})
    resolver = playback.BrowserResolver(resolve=browser, verify=verify)
    assert await resolver.resolve(configured) == "https://published-cdn.example/current/feed"
    browser.assert_not_awaited()
    resolved.assert_awaited_once_with(configured)
    verify.assert_awaited_once_with("https://published-cdn.example/current/feed")
