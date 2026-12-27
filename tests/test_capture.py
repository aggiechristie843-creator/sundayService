"""Browser capture behavior without requiring external sites or browser binaries."""

import asyncio
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from playwright.async_api import Browser, Error, Response

from sunday_service import capture as module
from sunday_service.cli import main
from sunday_service.public_stream import StreamAccessError

MASTER = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\ntracks/index.m3u8\n"
MEDIA = "#EXTM3U\n#EXTINF:5,\nsegment.ts\n"
STREAM = "https://media.example/secure/token/index.m3u8?secret=hidden"
GAME = module.Game("Falcons vs Lions", "https://example.com/live/nfl/match/falcons/123")


@pytest.fixture(autouse=True)
def public_media(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "verify_public_stream", AsyncMock())


def browser_mock() -> MagicMock:
    browser = MagicMock()
    context = MagicMock()
    browser.new_context = AsyncMock(return_value=context)
    context.new_page = AsyncMock(return_value=MagicMock())
    context.close = AsyncMock()
    context.new_page.return_value.goto = AsyncMock()
    return browser


def response_mock(url: str, body: str) -> Response:
    response = MagicMock()
    response.url = url
    response.status = 200
    response.headers = {}
    response.text = AsyncMock(return_value=body)
    return cast(Response, response)


def test_discovery_filters_deduplicates_and_preserves_titles() -> None:
    html = """
    <a href="/live/nfl/match/a/1" aria-label="A &amp; B"><h3>A</h3><h3>B</h3></a>
    <a href="/live/nfl/match/a/1">duplicate</a>
    <a href="/live/nfl/match/c/2"><h3>C <b>City</b></h3><h3>D</h3></a>
    <a href="/live/nfl/match/e/3">No heading</a>
    <a href="https://elsewhere.example/live/nfl/match/ad/4">Offsite</a>
    <a href="/live/cfb/match/college/5">College</a>
    """
    games = module.discover_games(html, "https://example.com/listing")
    assert [g.title for g in games] == ["A & B", "C City vs D", "NFL game"]
    assert games[0].url == "https://example.com/live/nfl/match/a/1"


@pytest.mark.parametrize(
    ("url", "status", "body", "expected"),
    [
        (STREAM, 200, MASTER, module.Candidate(STREAM, True)),
        (STREAM, 200, "\ufeff" + MEDIA, module.Candidate(STREAM, False)),
        (STREAM, 200, "<html>Error</html>", None),
        (STREAM, 403, MASTER, None),
        (STREAM, 200, "#EXTM3U\n", None),
        ("file:///index.m3u8", 200, MASTER, None),
        (
            "https://example.com/web92",
            200,
            MEDIA,
            module.Candidate("https://example.com/web92", False),
        ),
    ],
)
def test_candidate_validation(
    url: str, status: int, body: str, expected: module.Candidate | None
) -> None:
    assert module.hls_candidate(url, status, body) == expected


async def test_manual_capture_reviews_master_before_media(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    browser = browser_mock()
    context = browser.new_context.return_value
    answers = iter(["", "99", "1"])
    emitted = False

    async def ask(_prompt: str) -> str:
        nonlocal emitted
        if not emitted:
            emitted = True
            callback = next(
                call.args[1] for call in context.on.call_args_list if call.args[0] == "response"
            )
            callback(response_mock("https://ad.example/index.m3u8", MEDIA))
            callback(response_mock(STREAM, MASTER))
            callback(response_mock(STREAM, MASTER))
            callback(response_mock("https://example.com/a.js", "javascript"))
            callback(response_mock("https://example.com/error.m3u8", "error"))
            await asyncio.sleep(0)
        return next(answers)

    monkeypatch.setattr(module, "ask", ask)
    result = await module.capture_game(cast(Browser, browser), GAME)
    assert result == module.Candidate(STREAM, True)
    log = capsys.readouterr().err
    assert log.index("media.example") < log.index("ad.example")
    assert "secret=hidden" not in log
    assert "/secure/token" not in log
    context.close.assert_awaited_once()
    assert {call.args[0] for call in context.remove_listener.call_args_list} == {"page", "response"}


@pytest.mark.parametrize("answer", ["s", ""])
async def test_capture_skip_or_no_stream(answer: str, monkeypatch: pytest.MonkeyPatch) -> None:
    browser = browser_mock()
    monkeypatch.setattr(module, "ask", AsyncMock(side_effect=[answer, "s"]))
    assert await module.capture_game(cast(Browser, browser), GAME) is None
    browser.new_context.return_value.close.assert_awaited_once()


async def test_capture_default_selection_and_response_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser = browser_mock()
    context = browser.new_context.return_value
    emitted = False

    async def ask(_prompt: str) -> str:
        nonlocal emitted
        if not emitted:
            emitted = True
            callback = next(
                call.args[1] for call in context.on.call_args_list if call.args[0] == "response"
            )
            broken = response_mock("https://bad.example/index.m3u8", MASTER)
            cast(MagicMock, broken).text.side_effect = Error("discarded")
            callback(broken)
            callback(response_mock(STREAM, MASTER))
            await asyncio.sleep(0)
        return ""

    monkeypatch.setattr(module, "ask", ask)
    assert await module.capture_game(cast(Browser, browser), GAME) == module.Candidate(STREAM, True)


async def test_collect_keeps_success_despite_failed_and_skipped_games(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out" / "games.m3u"
    capture = AsyncMock(side_effect=[Error("failure"), module.Candidate(STREAM, True), None])
    monkeypatch.setattr(module, "capture_game", capture)
    monkeypatch.setattr("sunday_service.capture.asyncio.sleep", AsyncMock())
    messages: list[str] = []
    count = await module.collect_games(
        cast(Browser, browser_mock()),
        [GAME] * 3,
        out,
        notify=messages.append,
        registry=tmp_path / "captured.json",
    )
    assert count == 1
    playlist = out.read_text()
    assert playlist.startswith("#EXTM3U\n")
    assert playlist.count("#EXTINF") == 1
    assert STREAM in playlist
    assert "mock." not in playlist
    registry_text = (tmp_path / "captured.json").read_text()
    assert GAME.url in registry_text
    assert "secret=hidden" not in registry_text
    assert not out.with_name("games.m3u.tmp").exists()
    assert any("continuing" in message for message in messages)


async def test_interruption_keeps_already_saved_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "games.m3u"
    monkeypatch.setattr(
        module, "capture_game", AsyncMock(side_effect=[module.Candidate(STREAM, True), EOFError()])
    )
    monkeypatch.setattr("sunday_service.capture.asyncio.sleep", AsyncMock())
    with pytest.raises(EOFError):
        await module.collect_games(cast(Browser, browser_mock()), [GAME, GAME], out)
    assert STREAM in out.read_text()


@pytest.mark.parametrize("success", [True, False])
async def test_capture_listing(
    success: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    browser = MagicMock()
    browser.close = AsyncMock()
    browser.new_page = AsyncMock()
    page = browser.new_page.return_value
    page.goto = AsyncMock()
    page.goto.return_value.ok = True
    page.url = "https://example.com/listing"
    page.content = AsyncMock(return_value=f'<a href="{GAME.url}"><h3>Game</h3></a>')
    page.close = AsyncMock()
    playwright = MagicMock()
    playwright.firefox.launch = AsyncMock(return_value=browser)
    manager = MagicMock()
    manager.__aenter__ = AsyncMock(return_value=playwright)
    manager.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(module, "async_playwright", lambda: manager)
    collect = AsyncMock(return_value=int(success))
    monkeypatch.setattr(module, "collect_games", collect)
    assert await module.capture(page.url, tmp_path / "games.m3u", tmp_path / "registry.json") == (
        0 if success else 1
    )
    collect.assert_awaited_once()
    browser.close.assert_awaited_once()


@pytest.mark.parametrize("error", [Error("no browser"), EOFError(), OSError("disk")])
def test_cli_reports_failure(error: Exception, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "capture", AsyncMock(side_effect=error))
    assert main(["capture", "--url", module.DEFAULT_LISTING]) == (
        130 if isinstance(error, EOFError) else 1
    )


def test_cli_routes_defaults_and_rejects_invalid_url(monkeypatch: pytest.MonkeyPatch) -> None:
    capture = AsyncMock(return_value=0)
    monkeypatch.setattr(module, "capture", capture)
    assert main(["capture", "--url", module.DEFAULT_LISTING]) == 0
    capture.assert_awaited_once_with(
        module.DEFAULT_LISTING, Path("output/games.m3u"), Path("data/captured.json")
    )
    assert main(["capture", "--url", "file:///tmp/listing"]) == 2


async def test_capture_skips_stream_that_needs_browser_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        module, "capture_game", AsyncMock(return_value=module.Candidate(STREAM, True))
    )
    monkeypatch.setattr(
        module, "verify_public_stream", AsyncMock(side_effect=StreamAccessError("protected"))
    )
    out = tmp_path / "games.m3u"
    count = await module.collect_games(cast(Browser, browser_mock()), [GAME], out)
    assert count == 0
    assert not out.exists()


async def test_capture_accepts_extensionless_hls_content_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    browser = browser_mock()
    context = browser.new_context.return_value
    emitted = False
    url = "https://media.example/stream/web92"

    async def ask(_prompt: str) -> str:
        nonlocal emitted
        if not emitted:
            emitted = True
            callback = next(
                call.args[1] for call in context.on.call_args_list if call.args[0] == "response"
            )
            response = response_mock(url, MEDIA)
            cast(MagicMock, response).headers = {
                "content-type": "application/vnd.apple.mpegurl; charset=utf-8"
            }
            callback(response)
            await asyncio.sleep(0)
        return ""

    monkeypatch.setattr(module, "ask", ask)
    assert await module.capture_game(cast(Browser, browser), GAME) == module.Candidate(url, False)
