from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from practice.mocksite.data import Layout, make_games
from practice.scraper import parse
from practice.scraper.__main__ import main as scraper_main
from practice.scraper.scrape import Scraper, is_hls, to_playlist
from practice.tests.conftest import BASE, DAY


def make_scraper(client: TestClient, sleeps: list[float] | None = None) -> Scraper:
    log = sleeps if sleeps is not None else []
    return Scraper(client, BASE, sleep=log.append)


def test_scraper_finds_every_stream(client: TestClient) -> None:
    report = make_scraper(client).run()
    expected = {g.slug: g for g in make_games(DAY)}
    assert {g.slug for g in report.games} == set(expected)
    for game in report.games:
        truth = expected[game.slug]
        assert game.title == truth.title
        assert game.league == truth.league
        assert game.start == truth.start
        urls = [s.url for s in game.streams]
        assert urls == [httpx.URL(BASE).join(s.url).__str__() for s in truth.streams]
        found_by = {s.found_by for s in game.streams}
        match truth.layout:
            case Layout.PENDING:
                assert found_by == set()
            case layout:
                assert found_by == {layout.value}


def test_scraper_honours_crawl_delay(client: TestClient) -> None:
    sleeps: list[float] = []
    scraper = make_scraper(client, sleeps)
    scraper.run()
    assert scraper.delay == 1.0
    # TestClient answers in well under a second, so nearly every request had to wait.
    assert len(sleeps) >= scraper.report.requests - 2
    assert all(0 < s <= 1.0 for s in sleeps)


def test_scraper_respects_robots(client: TestClient) -> None:
    scraper = make_scraper(client)
    scraper.load_robots()
    assert not scraper._allowed(f"{BASE}/admin/")
    assert scraper.report.skipped == [f"{BASE}/admin/"]
    assert not scraper._allowed("https://example.com/ad")  # off-site, not reported
    assert scraper.report.skipped == [f"{BASE}/admin/"]


def test_missing_robots_allows_everything() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(404))
    with httpx.Client(transport=transport) as http:
        scraper = Scraper(http, BASE)
        scraper.load_robots()
        assert scraper.delay == 0
        assert scraper._allowed(f"{BASE}/admin/")


def test_playlist_uses_sunday_service_writer(client: TestClient) -> None:
    games = [g for g in make_scraper(client).run().games if g.streams]
    primary = to_playlist(games)
    assert primary.startswith("#EXTM3U\n")
    assert primary.count("#EXTINF") == len(games)
    assert 'group-title="Mock NFL"' in primary
    every = to_playlist(games, all_streams=True)
    assert every.count("#EXTINF") == sum(len(g.streams) for g in games)
    assert f'tvg-id="mock.{games[0].slug}.2"' in every


def test_cli_writes_m3u(
    client: TestClient, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "mock.m3u"
    assert (
        scraper_main(["--base-url", BASE, "--out", str(out)], client=client, sleep=lambda _: None)
        == 0
    )
    text = capsys.readouterr().out
    assert "18 games" in text
    assert "no streams yet" in text
    assert out.read_text().count("#EXTINF") == 16


def test_cli_prints_m3u(client: TestClient, capsys: pytest.CaptureFixture[str]) -> None:
    assert scraper_main(["--base-url", BASE], client=client, sleep=lambda _: None) == 0
    assert "#EXTM3U" in capsys.readouterr().out


def test_parse_helpers() -> None:
    page = parse.parse(
        '<a class="game-link" href="/a">A</a><a class="game-link" href="/a">A</a>'
        '<a rel="next" href="/?page=2">Next</a><b data-src="not base64!">x</b>'
        "<script>let x = 1;</script><h1>Title</h1>"
    )
    assert parse.game_links(page) == ["/a"]
    assert parse.next_page(page) == "/?page=2"
    assert parse.decoded_data_srcs(page) == ["not base64!"]
    assert parse.api_base(page) is None
    assert page.title == "Title"


def test_is_hls() -> None:
    assert is_hls("http://x/a/index.m3u8")
    assert is_hls("http://x/a/index.m3u8?token=1")
    assert not is_hls("http://x/a/seg.ts")
