# Scraping practice: MockSports

> **This is a mock.** MockSports is a fake streaming site that runs on your own computer so
> you can practice scraping safely. Every team and game is made up, and every stream is a
> test pattern. This HTML scraper is a local exercise, separate from Sunday Service's interactive
> browser capture command (see the main [README](../README.md#capture-game-streams-into-an-m3u)).

## What's here

| Path | What it is |
|---|---|
| `mocksite/` | The fake site (FastAPI). Game list, detail pages, a JSON API, robots.txt and HLS files |
| `mocksite/make_streams.py` | Generates two short local HLS test streams with ffmpeg |
| `scraper/` | An example scraper: list pages, then detail pages, then `.m3u8` links, then an M3U |
| `tests/` | Tests for both, run by the normal `uv run pytest` |

## Run it

```bash
uv sync
uv run python -m practice.mocksite.make_streams    # optional, needs ffmpeg; writes mocksite/streams/
uv run python -m practice.mocksite                 # http://127.0.0.1:8765
```

In a second terminal:

```bash
uv run python -m practice.scraper --out practice/out/mock.m3u
uv run python -m practice.scraper --all-streams     # print one channel per stream instead
```

The scraper waits 1 second between requests because robots.txt asks it to, so a full run
takes about 30 seconds.

To try the result in Jellyfin, add an M3U tuner pointing at the file (or serve it). The
local test-pattern streams play as long as the mock site is running and you ran
`make_streams`. The backup links point at public HLS test streams from Apple and Mux.
If Jellyfin runs in Docker, start the site with `--host 0.0.0.0` and scrape it with a
`--base-url` that Jellyfin can reach, because `127.0.0.1` inside a container is the container.

## What the site does

- **`/`** lists 18 upcoming games (9 NFL, 9 NBA), 6 per page, with `rel="next"` links.
  Dates move with today's date, so the slate always looks current.
- **`/watch/<slug>`** is a game page. Each one hides its stream links in one of four ways:

  | Layout | What the HTML has | How the scraper gets the links |
  |---|---|---|
  | `direct` | `<a class="stream" href="...m3u8">` | Read the `href`s |
  | `js-api` | An empty `#player` div and a script that calls `/api/streams/<slug>` | Find the API URL in the script and call it |
  | `base64` | `<button data-src="aHR0cHM6...">` that a script decodes with `atob` | Base64-decode the attribute |
  | `pending` | "Streams appear here when the game starts" | Nothing to find; report it |

- **`/robots.txt`** disallows `/admin/` and sets `Crawl-delay: 1`.
- **`/hls/<name>/index.m3u8`** serves the streams from `make_streams`.
- There is also an endpoint that no page links to. Finding it is an exercise.

## How the scraper works

1. `load_robots()` reads robots.txt and the crawl delay.
2. `discover_games()` follows the "next" links and collects every `a.game-link`.
3. `scrape_game()` parses each detail page with the standard library's `html.parser`, tries
   all three techniques, keeps only `.m3u8` URLs, and makes them absolute.
4. `to_playlist()` turns the results into Sunday Service `Channel`s and writes them with Sunday Service's
   own `build_playlist`, so the output is the same M3U format `/channels.m3u` serves.

It only follows links on the site you point it at, and it identifies itself in the
User-Agent.

## Exercises

1. Find the hidden endpoint, and write a second scraper that uses it instead of HTML.
   Which version is faster and which is more fragile?
2. Add a `--league nba` filter to the scraper.
3. Check each `.m3u8` before writing the M3U: fetch it, confirm it starts with `#EXTM3U`,
   and drop broken ones. Remember to keep honoring the crawl delay.
4. Make the scraper async with `httpx.AsyncClient`, but keep at most one request per second.
5. Add a fifth layout to the site (for example a link inside an `<iframe>` page, or a URL
   split across two variables in the script) and teach the scraper to handle it.
6. Have the scraper also write an XMLTV guide for the games with `sunday_service.output.xmltv`.

Only run scrapers against sites you own or have permission to scrape, and follow their
robots.txt and terms.
