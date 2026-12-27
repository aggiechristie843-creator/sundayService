from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from practice.mocksite.__main__ import main as site_main
from practice.mocksite.app import PAGE_SIZE
from practice.mocksite.data import Layout, make_games
from practice.mocksite.make_streams import ffmpeg_command
from practice.tests.conftest import DAY


def test_games_are_deterministic_and_well_formed() -> None:
    games = make_games(DAY)
    assert games == make_games(DAY)
    assert len(games) == 18
    assert {g.league for g in games} == {"NFL", "NBA"}
    assert all(g.away != g.home for g in games)
    assert len({g.slug for g in games}) == 18
    assert {g.layout for g in games} == set(Layout)
    for g in games:
        assert (g.layout is Layout.PENDING) == (not g.streams)


def test_every_page_says_it_is_a_mock(client: TestClient) -> None:
    for path in ("/", "/admin/", f"/watch/{make_games(DAY)[0].slug}"):
        assert "MOCK SITE for scraping practice" in client.get(path).text


def test_index_paginates(client: TestClient) -> None:
    first = client.get("/").text
    assert first.count('class="game-link"') == PAGE_SIZE
    assert 'rel="next" href="/?page=2"' in first
    assert 'rel="prev"' not in first
    last = client.get("/?page=3").text
    assert 'rel="prev" href="/?page=2"' in last
    assert 'rel="next"' not in last
    assert client.get("/?page=4").status_code == 404
    assert client.get("/?page=0").status_code == 422


def test_detail_layouts(client: TestClient) -> None:
    by_layout = {g.layout: g for g in make_games(DAY)}
    direct = client.get(f"/watch/{by_layout[Layout.DIRECT].slug}").text
    assert 'class="stream" href="/hls/' in direct
    js = client.get(f"/watch/{by_layout[Layout.JS_API].slug}").text
    assert ".m3u8" not in js
    assert 'const API = "/api/streams/"' in js
    b64 = client.get(f"/watch/{by_layout[Layout.BASE64].slug}").text
    assert ".m3u8" not in b64
    assert "data-src=" in b64
    pending = client.get(f"/watch/{by_layout[Layout.PENDING].slug}").text
    assert "no-streams" in pending
    assert client.get("/watch/nope").status_code == 404


def test_api_and_hidden_json(client: TestClient) -> None:
    game = next(g for g in make_games(DAY) if g.layout is Layout.JS_API)
    data = client.get(f"/api/streams/{game.slug}").json()
    assert data["game"] == game.slug
    assert [s["url"] for s in data["streams"]] == [s.url for s in game.streams]
    listing = client.get("/games.json").json()
    assert len(listing) == 18


def test_robots_and_admin(client: TestClient) -> None:
    robots = client.get("/robots.txt").text
    assert "Disallow: /admin/" in robots
    assert "Crawl-delay: 1" in robots
    assert client.get("/admin/").status_code == 200


def test_hls_serving(client: TestClient) -> None:
    playlist = client.get("/hls/bars/index.m3u8")
    assert playlist.status_code == 200
    assert playlist.headers["content-type"] == "application/vnd.apple.mpegurl"
    assert playlist.text.startswith("#EXTM3U")
    assert client.get("/hls/bars/seg000.ts").headers["content-type"] == "video/mp2t"
    missing = client.get("/hls/clock/index.m3u8")
    assert missing.status_code == 404
    assert "make_streams" in missing.text
    assert client.get("/hls/..%2F..%2Fetc/passwd").status_code == 404


def test_site_main_binds_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: calls.append(kw))
    site_main([])
    assert calls == [{"host": "127.0.0.1", "port": 8765}]


def test_ffmpeg_command_writes_hls(tmp_path: Path) -> None:
    cmd = ffmpeg_command("ffmpeg", "testsrc2", tmp_path, 5)
    assert cmd[0] == "ffmpeg"
    assert "hls" in cmd
    assert cmd[-1] == str(tmp_path / "index.m3u8")
