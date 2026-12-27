# Sunday Service

*Blessed be the stream.*


Sunday Service is a self-hosted service that turns official sports schedules into a TV guide (XMLTV) and a
channel list (M3U) for [Jellyfin](https://jellyfin.org) Live TV. It covers the **NFL, NBA, NHL and MLB**.

> **Status:** early development (milestone M3). `sunday-service serve` runs a small server that keeps the
> guide fresh for Jellyfin. A Docker image arrives in M4.

## What it does (planned)

- Pulls upcoming games from schedule APIs (ESPN's public scoreboard JSON, the MLB Stats API, TheSportsDB for artwork).
- Normalizes them into one timezone-correct data model.
- Serves `/guide.xml` (XMLTV) and `/channels.m3u` over HTTP, so Jellyfin points at a URL.
- Builds virtual channels, such as one per league or one per favorite team.
- Maps each channel to a stream **you supply and are entitled to watch**, or shows it as guide only.

## Stream sources

The schedule server uses stream URLs supplied in your configuration, such as your own tuner or
an IPTV service. The separate `capture` command can export HLS URLs observed during manual browser
playback. Use sources you are authorized to access. It does not bypass DRM or access controls.

## Capture game streams into an M3U

```bash
uv sync
uv run playwright install firefox
uv run sunday-service capture --url "$LISTING_URL" --out output/games.m3u
```

Set `LISTING_URL` to a listing page you are authorized to access before capturing.
For each game, a visible Firefox browser opens. Click Play, wait for playback, then press Enter in the
terminal. Choose the detected HLS playlist that belongs to the game (master playlists appear
first), or type `s` to skip. Advertisements may also request playlists; only select the game.
If no stream has been detected when you press Enter, the current page stays open. Wait for the
embedded player to finish loading and click its Play control, then try Enter again; only `s`
explicitly skips that page.
Capture and on-demand resolution both use Playwright's Firefox build. This is a separate browser
session from your personal Firefox profile, so it does not import your logins, cookies, or
extensions. The visible capture window uses native sizing and can be resized or maximized.
New windows are closed inside this dedicated session, returning focus to the game. If a Play
click opened an advertisement, click Play again in the original player.
The browser observes embedded players as well as the main page. It validates playlist
content and writes each selected entry immediately, so earlier entries survive a later failure
or interruption. It never prints captured signed URLs to the terminal.
Playlist detection checks HLS content and also accepts extensionless URLs advertised with an
HLS content type. Playback recipes validate HLS content at their approved host and path.

Add the resulting file as a Jellyfin M3U tuner, using a file path that the Jellyfin server can
read, or serve the file over HTTP. This is a separate export: `sunday-service serve` does not import it
into `/channels.m3u`, and this command does not generate XMLTV guide data. The mock site and its
HTML scraper remain in `practice/` for local exercises.

The exported file contains signed URLs that may expire; keep it private. For on-demand refresh,
use the stable playback endpoints below instead of importing this file.

## Stable playback URLs for Jellyfin

### Periodic game-page discovery

Set `source_listing_url` and `source_refresh_minutes` in your server configuration (see
`config.example.yaml`). With that configuration, `sunday-service serve --config config.yaml` discovers
NFL game pages on startup and every 15 minutes by default, independently of ESPN refreshes.
Discovery reads the listing page only; upcoming games do not need a player or playable stream.
`GET /api/sources` reports the discovered pages, team headings, explicit kickoff timestamps when
available, last refresh attempt/success, and errors. The parser reads HTML `time` attributes and
embedded Next.js game records, tying `matchStartTime` to the exact game ID in the page link.
It decodes JSON transport chunks without executing page scripts. Conflicting or timezone-free
timestamps remain unknown; countdown text and creation dates are never used as kickoff times.
If the listing fails or has no recognized game links, the last successful snapshot is retained.
Games removed from a later successful listing disappear from that snapshot.

Discovery is disabled when `source_listing_url` is unset. Snapshots, last-success/error status,
and source-to-event associations are stored in the existing SQLite database and restored after
restart. New tables are added automatically to existing databases. A successful listing marks
missing pages inactive; failures preserve the last known pages. Discovered pages do not yet
automatically become playable channels or inherit another game's CDN rules.

`GET /api/source-associations` lists persisted pages, `active`, `last_seen`, `needs_review`, and
an `association` containing its status, confirmed `event_id`, candidate IDs, and reason. Exact
normalized team names (or ESPN abbreviations), league, and kickoff within 15 minutes must agree
for automatic confirmation. Home/away order may differ. When headings do not provide two team
names, an explicit `A vs B` or `A at B` title is used. No fuzzy team-name guessing is performed.
Statuses include `matched`, `ambiguous`, `missing_time`, `missing_teams`, `unmatched`, and
`inactive`. Missing timestamps never produce a confirmed association, even with one team-pair
candidate. Active unconfirmed pages have `needs_review: true`. Schedule updates and pruning
recompute associations, clearing links that no longer match. This endpoint exposes review flags;
Embedded kickoff metadata allows automatic matching even when the visible card has no `time`
element. When a source still lacks a kickoff time, approve a specific stored schedule event locally:

```bash
uv run sunday-service sources --config config.yaml
uv run sunday-service link-source SOURCE_ID ESPN_EVENT_ID --config config.yaml
```

The first command lists source IDs, page addresses, review reasons, and candidate event IDs with
their teams and explicit timezone-aware kickoff timestamps. Review the date/time before selecting
an event, especially when the same teams appear more than once. The approval command verifies the
source is active and the selected event agrees on teams and league; an explicit conflicting
source kickoff cannot be overridden. A missing source timestamp can be resolved by this manual
selection without inventing a timestamp. Approvals are stored in SQLite, survive ordinary refreshes
and restarts, and appear as `association.method: manual` with `status: matched`. The running
server uses the association on its next playback request; no restart is needed.

If a source's metadata or the event's teams/kickoff change, the approval becomes stale and needs
review again. Removed/inactive sources cannot be used. To return a source to automatic matching:

```bash
uv run sunday-service unlink-source SOURCE_ID --config config.yaml
```

Start the server with discovery enabled and let both schedules and source pages refresh before
using these commands. They use the configured database and do not fetch new schedules themselves.

### Numbered-channel playback

Use `/channels.m3u` with `/guide.xml` for the integrated setup. Both outputs use the existing
league lane and favorite channel IDs. Every server playlist entry points to `/play/<channel-id>`.
On each tune, Sunday Service checks that channel's guide assignments and selects the event for which
`start <= now < stop`. It uses the same overlap filtering as XMLTV, so simultaneous games go to
their assigned lanes and later games reuse those channel URLs. End times use the schedule's
duration estimate when no explicit end is supplied; this does not track overtime automatically.

A channel with an explicit configured stream redirects directly to that stream. Otherwise its
current event must have exactly one active, confirmed source association for the configured
listing. The source page must also have an exact-page player recipe in the capture registry;
Sunday Service passes that recipe to the resolver. No current game, unmatched/ambiguous source, or
missing player recipe returns HTTP 503 without launching a browser. Unknown channel IDs return
404. Legacy `/captured.m3u` channels remain available separately.

Set `public_url` to the address Jellyfin uses to reach Sunday Service, including any reverse-proxy path
prefix. When unset, server playlist links use the incoming request's base URL. The standalone
`sunday-service refresh` file export continues to use its existing supplied/placeholder stream behavior.
Discovery alone does not establish usable player settings. Manual capture or an explicitly
configured automatic provider profile supplies those settings. For full NFL weekends, use
`lanes: 16` to allow overlapping afternoon broadcast windows without dropping games.

After you review at least one working stream with `sunday-service capture`, the command saves its
game page, approved playlist host/path pattern, and Play selector in `data/captured.json`.
It also registers the other games found on the same site using that reviewed pattern, including
games that have not started. This happens when capture finishes or is interrupted. A first run
with no reviewed stream cannot infer a player pattern; run it when a stream is available.
Existing registered games are preserved when you capture again.

Start the server from the same directory:

```bash
uv run sunday-service serve --host 0.0.0.0 --port 8000
```

In Jellyfin, add an M3U tuner using `http://<sunday-service-host>:8000/captured.m3u`.
Each channel points to `/play/<channel-id>`. Every playback request opens a fresh headless Firefox browser,
looks for a Play button in the main page or embedded players, and validates a new HLS playlist
matching the reviewed host, path suffix, and master/media type. The endpoint redirects Jellyfin to
that new URL. It does not reuse a cached signed URL. Up to two browser resolutions run at once, bounded
by `playback_timeout_seconds` (45 seconds by default, including time waiting for another launch).

Before kickoff, or when the page explicitly says its stream is pending, the endpoint returns HTTP
503 with `Retry-After: 30`; another tune tries again. A player failure/timeout returns 502 with
`code: player_failed`; independent media validation failure returns 502 with `code: stream_not_public`.
Jellyfin may show a playback error and require you
to retry; the response does not make Jellyfin automatically wait until kickoff.

Set `public_url` if the URL seen by Jellyfin differs from the incoming server address.
Use `capture_registry` to change the registry path, matching `capture --registry`.
The registry is re-read on each playlist/playback request, so updates do not require a restart.
You can customize a game's `play_selector` in the registry for a specific player. Capturing the
same game again preserves that selector. The default recognizes labeled Play buttons and common
Video.js/JW Player controls.
Controls are tracked individually, so replacing a button with another Play button in the same
frame is supported without repeatedly toggling the original control. A recipe can specify an
ordered `play_steps` array such as `[{"selector": "#watch", "frame_url_contains": ""}]` for
controls that do not match the default Play selector. Each step waits for a matching visible
control in any matching frame; automatic Play detection resumes afterward. `pending_selector`
can identify an explicit waiting message; it is checked after a five-second loading grace period.
During resolution, new windows are closed without interacting with their content, and the
interrupted Play action is retried. Attempts stop after ten popups or the overall resolution
deadline. Controls are clicked only in the original page and its embedded frames. If a source
intentionally opens its player in a separate window, set `dismiss_popups` to `false` in its
registry entry; automatic controls still stay in the original page.

Without `auto_source_profile`, these endpoints refresh manually registered games only. Rerun
capture to discover more games, and remove old entries when no longer needed. Those individual
entries are separate from the scheduled channels in `/channels.m3u`.

With `source_listing_url` and an approved `auto_source_profile` configured, each successful
listing refresh prepares recipes for identified upcoming and current NFL games. It uses the
page's own teams and kickoff, and a provider/media-host pattern rather than another game's
stream identifier. Manual recipes take precedence. Automatic entries for finished or removed
games are pruned on the next successful refresh; a failed listing request preserves the previous
snapshot. Recipe preparation does not open browsers or claim that a future stream is playable.

In this mode, `/captured.m3u` also includes the same stable numbered channels as `/channels.m3u`,
with matching `/guide.xml` channel IDs. Saved game recipes remain available for scheduled playback.
List continuous channels such as RedZone in `standalone_source_ids` to publish them separately.

For a co-located Jellyfin server, set `jellyfin_url`, `jellyfin_key_file` (a private
API key file), and `jellyfin_guide_file` (a writable local XMLTV path). Configure
the Sunday Service XMLTV provider in Jellyfin to read that same file. Sunday Service checks
for guide changes every 15 seconds and requests an import when the guide task is idle.
Refresh Jellyfin once after enabling this mode and add `/guide.xml` as its XMLTV provider for
the Sunday Service tuner. Future games then reuse the existing numbered channels. At tune time,
Sunday Service matches the scheduled game to its confirmed source page, chooses the approved provider
by iframe host, resolves a fresh media URL, and checks independent access. Normalized sources
also validate and unpack a complete segment before returning the HLS endpoint.

Pregame requests do not launch a browser. A missing approved provider returns 503 with
`provider_unavailable`; an explicitly unpublished stream returns `stream_pending`. The client
may require a manual retry later. Unsupported media, source changes, or ambiguous schedule
matches can still prevent playback; automatic preparation is not a guarantee that every listed
game has a usable feed. `/api/sources` exposes automatic preparation failures, and
`POST /api/refresh` refreshes both schedules and source pages.
Only streams that pass independent HTTP checks are exported or redirected to Jellyfin. These
requests never send browser cookies, Authorization, Origin, or Referer headers, and do not replay
Set-Cookie responses across requests or redirects. Validation checks the master playlist, first
advertised variant, first segment, and any initialization/AES key referenced by that media
playlist. DRM is rejected. This is a sample access check, not a guarantee that every quality or
future segment remains available. Signed URL parameters may still expire; tuning again resolves
a fresh URL. No cookie storage or browser-header forwarding is supported.

A verified source can set `delivery` to `normalized_hls` when its public segments use the
observed RGB8 PNG `TIKTIKPX` envelope. Sunday Service then fetches each segment without browser
credentials, unpacks the PNG pixels and gzip payload, and serves ordinary MPEG-TS HLS to
Jellyfin. H.264/AAC packets are preserved without re-encoding. This is an opt-in format adapter;
direct sources keep the default `redirect` delivery. Other image envelopes, encrypted segments,
and fragmented MP4 are not supported by this adapter.

Normalized playback sends media through the Sunday Service machine and needs its network bandwidth
and CPU for unpacking. Sessions expire after ten minutes without requests; active playback
renews them. The adapter retains at most 32 sessions, 512 resource addresses per session, and
32 MiB of decoded segments. Upstream signed addresses are held only in memory. A server restart
clears sessions, and tuning again creates a fresh one. Background resolver browsers are muted.
For this site's server buttons, `player_frame_host` can select the approved provider by its
iframe hostname instead of a server number. This waits for page initialization and confines
automatic Play clicks to that provider and its nested frames, avoiding unrelated ad frames.
Tests cover next-day channel reuse without manual capture, independent media access, and the
PNG adapter. Live playback has also been checked with Jellyfin's media engine; a full game
session and every future source are not covered by those short checks.

Team names and logos are trademarks of their owners. Sunday Service displays artwork from API URLs on your own
server and does not redistribute it.

## Quick start

```bash
uv sync
cp config.example.yaml config.yaml      # optional: pick leagues, add streams and favorite teams
uv run sunday-service serve --config config.yaml --host 0.0.0.0 --port 8000
```

The server fetches schedules on startup and then every `refresh_minutes` (default 60), stores them
in SQLite, and serves:

| Endpoint | What it is |
|---|---|
| `GET /channels.m3u` | Channel list for Jellyfin's M3U tuner |
| `GET /captured.m3u` | Registered game channels with stable playback URLs |
| `GET /play/<channel-id>` | Resolve a fresh HLS URL and redirect, or 503 if unavailable |
| `GET /guide.xml` | XMLTV guide for Jellyfin's guide provider |
| `GET /healthz` | 200 once any league has refreshed successfully, else 503 |
| `GET /api/status` | Last success and error per league, plus channel and game counts |
| `GET /api/events` | Stored games as JSON |
| `POST /api/refresh` | Refresh now |
| `GET /docs` | Interactive API docs |

The guide and playlist send an `ETag`, so Jellyfin's polling costs almost nothing when nothing has
changed. If ESPN is down, each league keeps serving its last good schedule.

**In Jellyfin:** go to **Dashboard > Live TV > Tuner Devices > Add > M3U Tuner** and enter
`http://<sunday-service-host>:8000/channels.m3u`. Then go to **TV Guide Data Providers > Add > XMLTV** and
enter `http://<sunday-service-host>:8000/guide.xml`.

Each league gets 8 numbered channels (`Sunday Service | NBA 1` to `Sunday Service | NBA 8`, set with `lanes`), so
games that air at the same time each get a slot. Favorite-team channels are set in the config.

For a one-off file instead of a server: `uv run sunday-service refresh --league nba --out output/`.

## Data sources

| Source | Used for | Notes |
|---|---|---|
| ESPN scoreboard JSON | Schedules for all four leagues | Undocumented, so no published terms or stability promise. Sunday Service sends one request per league per day, identifies itself in the User-Agent, and retries politely |

## How it fits together

```
providers/espn.py --> service.py --> store.py (SQLite, last good schedule)
 (httpx, retries,     (refresh loop)        |
  rate limiting)                            v
                      core/channels.py (lanes, favorites) + config.py
                                            |
                      output/xmltv.py, output/m3u.py --> server/app.py (FastAPI, ETag)
                                                           /guide.xml  /channels.m3u
```

A `Channel` is a filter over events (by league, by team, or both). Each channel's guide lists its
matching games in start order and drops any game that overlaps an earlier one, because a TV channel
can only show one thing at a time. All times are timezone-aware and written to the guide in UTC.

## Development

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12 or newer.

```bash
uv sync                      # create .venv and install dev tools
uv run pre-commit install    # run lint, format and type checks on each commit
uv run pytest                # tests with coverage
uv run ruff check . && uv run ruff format --check .
uv run mypy                  # strict type checking
uv run sunday-service --help
uv run sunday-service validate --write out/   # build guide.xml + channels.m3u from sample data
```

Snapshot tests guard the exact XMLTV and M3U output. After an intended output change, review the diff
and refresh them with `uv run pytest --snapshot-update`.

CI runs the same checks on Python 3.12 and 3.13 for every push and pull request.

## Roadmap

| Milestone | Scope |
|---|---|
| M0 | Project skeleton, tooling, CI |
| M1 | Core models, XMLTV and M3U writers with snapshot tests |
| M2 | First provider (ESPN, NBA) with recorded fixtures |
| M3 | FastAPI server, scheduler, SQLite cache, config |
| M4 | Docker image, compose example with Jellyfin, releases |
| M5 | NFL, NHL and MLB providers, artwork, stream mapping |
| M6 | Docs site, architecture diagram, v0.1.0 |

## License

[MIT](LICENSE)

### Playback fallback

Use `event_backup_sources` in the server configuration to list backup recipe IDs
for an exact event ID from `/api/events`. Add the recipes to the capture registry
and confirm the matchup and kickoff for each. At tune time the server tries the
confirmed primary recipe, then the backup IDs in order. All attempts share
`playback_timeout_seconds` and each candidate must pass the stream check.
Reopen the channel to try again if playback stops.


## Recent updates

- Automatic NFL listing discovery reads explicit matchup cards and Eastern kickoff times.
- Embedded HLS resolution reads the configured player frame and its published master playlist.
- Only the configuration request uses the player page referrer; media must pass independent checks.
- Published variants are tried from higher to lower bandwidth; missing players report temporary unavailability.
- Direct playlist recipes are supported for stable endpoints, with verification on each tune.
- Game channel names identify their matchup, and every visible game gets a pregame guide entry.
- Jellyfin guide updates use revision URLs to avoid stale XMLTV channel caches.

No provider account, playlist, credentials or local configuration is bundled. Configure your own
authorized listing and reviewed player/playlist hosts. The card parser accepts same-site
`/live/nfl/` links with two team names and explicit `HH:MM ET - Mon/DD/YYYY` timestamps.

### Embedded HLS recipes

Set `auto_source_profile.resolution_mode: embedded_hls` for a compatible reviewed player.
The game page must contain one `iframe` with `id="cx-iframe"` on the configured
`player_frame_host`. The player must publish one JSON string `const SOURCE` pointing
to a master playlist matching `playlist_host` and `playlist_suffix`. No script is
executed and no game-specific stream IDs are guessed. Signed addresses are resolved
at tune time, not stored in release files.

A recipe may alternatively set `direct_playlist_url` to a stable HLS endpoint; it
still must match the approved host/path and pass independent playback checks.

### macOS startup

Keep the checkout in a location accessible at login, such as `~/sunday-service`.
See `scripts/macos-service.command` for an optional per-user login service. It runs
the installed project with `config.yaml`, keeps its working directory consistent,
and writes logs under `~/Library/Logs/Sunday Service`.
