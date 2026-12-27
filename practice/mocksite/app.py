"""The mock streaming site, as a FastAPI app.

Pages are built with plain f-strings so the HTML a scraper sees is easy to read here.
Every page carries a banner saying it is a mock.
"""

from __future__ import annotations

import base64
import os
from collections.abc import Callable
from datetime import UTC, date, datetime
from html import escape
from math import ceil
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse

from practice.mocksite.data import Game, Layout, make_games

PAGE_SIZE = 6
DEFAULT_STREAMS_DIR = Path(__file__).parent / "streams"

ROBOTS_TXT = """\
# Polite scrapers read this first.
User-agent: *
Disallow: /admin/
Crawl-delay: 1
"""

_CSS = """
body { font-family: system-ui, sans-serif; max-width: 52rem; margin: 0 auto; padding: 1rem;
       background: #0f1115; color: #e8e8e8; }
a { color: #7cc4ff; }
.mock-banner { background: #ffd23f; color: #111; padding: .5rem 1rem; font-weight: 600;
               border-radius: 6px; }
.games { list-style: none; padding: 0; }
.game { border: 1px solid #333; border-radius: 6px; padding: .75rem; margin: .5rem 0; }
.league { font-size: .8rem; background: #333; padding: .1rem .4rem; border-radius: 4px; }
.ad { border: 1px dashed #555; padding: .5rem; color: #999; }
"""

_BANNER = (
    '<p class="mock-banner">MOCK SITE for scraping practice. Every team and game here is made '
    "up, and the streams are test patterns.</p>"
)


def _page(title: str, body: str) -> HTMLResponse:
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{escape(title)} | MockSports</title>
<style>{_CSS}</style>
</head>
<body>
{_BANNER}
<header><a href="/">MockSports</a> &middot; <a href="/admin/">Admin</a></header>
<main>
{body}
</main>
</body>
</html>
"""
    return HTMLResponse(html)


def _game_card(game: Game) -> str:
    return (
        f'<li class="game" data-league="{game.league}">'
        f'<span class="league">{game.league}</span> '
        f'<a class="game-link" href="/watch/{game.slug}">{escape(game.title)}</a> '
        f'<time datetime="{game.start.isoformat()}">{game.start:%a %d %b, %H:%M} UTC</time>'
        "</li>"
    )


def _streams_block(game: Game) -> str:
    match game.layout:
        case Layout.DIRECT:
            links = "".join(
                f'<li><a class="stream" href="{escape(s.url)}">{escape(s.label)}</a></li>'
                for s in game.streams
            )
            return f'<ul class="streams">{links}</ul>'
        case Layout.JS_API:
            # The links are not in the HTML at all. A scraper has to read the script,
            # find the API it calls, and call that API itself.
            return f"""<div id="player" data-game="{game.slug}">
<p class="loading">Loading streams&hellip;</p>
</div>
<script>
const API = "/api/streams/";
const player = document.getElementById("player");
fetch(API + player.dataset.game)
  .then((r) => r.json())
  .then((data) => {{
    player.innerHTML = "<ul class='streams'>" + data.streams
      .map((s) => `<li><a class="stream" href="${{s.url}}">${{s.label}}</a></li>`)
      .join("") + "</ul>";
  }});
</script>"""
        case Layout.BASE64:
            buttons = "".join(
                f'<button class="source" data-src="{_b64(s.url)}">{escape(s.label)}</button>'
                for s in game.streams
            )
            return f"""<div class="sources">{buttons}</div>
<video id="video" controls></video>
<script>
for (const b of document.querySelectorAll(".source")) {{
  b.addEventListener("click", () => {{
    document.getElementById("video").src = atob(b.dataset.src);
  }});
}}
</script>"""
        case Layout.PENDING:
            return '<p class="no-streams">Streams appear here when the game starts.</p>'


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def create_app(
    *,
    today: Callable[[], date] = lambda: datetime.now(UTC).date(),
    streams_dir: Path | None = None,
) -> FastAPI:
    """Build the app. ``today`` and ``streams_dir`` are injectable for tests."""
    hls_root = streams_dir or Path(os.environ.get("MOCKSITE_STREAMS_DIR", DEFAULT_STREAMS_DIR))
    app = FastAPI(title="MockSports (scraping practice)", docs_url=None, redoc_url=None)

    def games() -> list[Game]:
        return make_games(today())

    def find(slug: str) -> Game:
        for game in games():
            if game.slug == slug:
                return game
        raise HTTPException(status_code=404, detail="No such game")

    @app.get("/", response_class=HTMLResponse)
    def index(page: int = Query(default=1, ge=1)) -> HTMLResponse:
        all_games = games()
        pages = max(1, ceil(len(all_games) / PAGE_SIZE))
        if page > pages:
            raise HTTPException(status_code=404, detail="No such page")
        shown = all_games[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
        cards = "\n".join(_game_card(g) for g in shown)
        nav = []
        if page > 1:
            nav.append(f'<a rel="prev" href="/?page={page - 1}">&laquo; Previous</a>')
        if page < pages:
            nav.append(f'<a rel="next" href="/?page={page + 1}">Next &raquo;</a>')
        body = f"""<h1>Upcoming games</h1>
<p class="ad">Advertisement: <a href="https://example.com/ad">Totally real offer</a></p>
<ul class="games">
{cards}
</ul>
<nav class="pagination">Page {page} of {pages} {" ".join(nav)}</nav>"""
        return _page("Upcoming games", body)

    @app.get("/watch/{slug}", response_class=HTMLResponse)
    def watch(slug: str) -> HTMLResponse:
        game = find(slug)
        body = f"""<article class="game-detail" data-slug="{game.slug}">
<h1>{escape(game.title)}</h1>
<p><span class="league">{game.league}</span>
<time datetime="{game.start.isoformat()}">{game.start:%A %d %B %Y, %H:%M} UTC</time></p>
{_streams_block(game)}
</article>
<p><a href="/">&larr; All games</a></p>"""
        return _page(game.title, body)

    @app.get("/api/streams/{slug}")
    def api_streams(slug: str) -> dict[str, object]:
        game = find(slug)
        return {
            "game": game.slug,
            "streams": [{"label": s.label, "url": s.url} for s in game.streams],
        }

    @app.get("/robots.txt", response_class=PlainTextResponse)
    def robots() -> str:
        return ROBOTS_TXT

    @app.get("/admin/", response_class=HTMLResponse)
    def admin() -> HTMLResponse:
        return _page(
            "Admin",
            "<h1>Admin</h1><p>robots.txt asks scrapers to stay out of here. "
            "If your scraper reached this page, it ignored robots.txt.</p>",
        )

    @app.get("/hls/{name}/{filename}")
    def hls(name: str, filename: str) -> FileResponse:
        path = (hls_root / name / filename).resolve()
        if not path.is_relative_to(hls_root.resolve()) or not path.is_file():
            raise HTTPException(
                status_code=404,
                detail="Stream not found. Run `uv run python -m practice.mocksite.make_streams`.",
            )
        media_type = "application/vnd.apple.mpegurl" if path.suffix == ".m3u8" else "video/mp2t"
        return FileResponse(path, media_type=media_type)

    @app.get("/games.json", include_in_schema=False)
    def games_json() -> list[dict[str, str]]:
        # Not linked from any page. Finding endpoints like this is an extra exercise.
        return [
            {"slug": g.slug, "league": g.league, "title": g.title, "start": g.start.isoformat()}
            for g in games()
        ]

    return app
