# Sunday Service

Sports schedules, game channels, and an XMLTV guide for Jellyfin. Supports NFL,
NBA, NHL, and MLB schedules from ESPN.

## Install and run

Requires Python 3.12 or newer and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp config.example.yaml config.yaml
uv run sunday-service serve --config config.yaml --host 0.0.0.0 --port 8000
```

Configure the leagues and stream sources in `config.yaml`. Runtime data is stored
in SQLite under `data/`; local configuration and credentials are excluded from Git.

In Jellyfin, add:

- **M3U tuner:** `http://SERVER:8000/channels.m3u`
- **XMLTV provider:** `http://SERVER:8000/guide.xml`

Set `public_url` to the address Jellyfin uses to reach this server. Schedule refreshes
run at startup and every 60 minutes by default. Failed refreshes retain the previous
schedule.

## Channels and guide

Simultaneous games use separate numbered channels. Later games reuse those channel
IDs. `lanes` controls capacity; 16 lanes accommodate overlapping NFL broadcast windows.
Favorite-team channels can be configured separately.

NFL channels are grouped into daytime and primetime games. When
`guide_lead_minutes` is configured, channels appear that many minutes before kickoff.
Their names identify the matchup, with a pregame guide entry followed by the game.
Estimated end times do not account for overtime.

Tuning a channel resolves the game assigned to that channel at the current time.
An explicitly configured stream takes precedence. Otherwise, the scheduled game
must have a confirmed source page and a playback recipe. Games are matched by
league, both teams, and kickoff time within 15 minutes. Ambiguous matches require
review.

## Stream sources

Configure streams from a tuner, IPTV provider, or another source authorized for use.
No stream provider, account, or live playlist is included.

### Automatic discovery

Set `source_listing_url` to a compatible NFL listing. Discovery runs at startup
and every `source_refresh_minutes` (default 15). The parser supports:

- Same-site `/live/nfl/match/` links with explicit team and kickoff metadata.
- Same-site `/live/nfl/` matchup cards containing two teams and a
  `HH:MM ET - Mon/DD/YYYY` timestamp.

HTML `time` attributes and supported Next.js game records provide kickoff metadata.
Timezone-free or conflicting timestamps are not used for automatic matching.
Failed listing requests retain the previous snapshot.

Configure `auto_source_profile` to prepare playback recipes for discovered games.
The profile specifies the game-page host, player-frame host, playlist host/path,
resolution method, and delivery format. Manual recipes take precedence.

```yaml
source_listing_url: https://sports.example/nflstreams
source_refresh_minutes: 15
auto_source_profile:
  resolution_mode: embedded_hls
  page_host: sports.example
  player_frame_host: player.example
  playlist_host: media.example
  playlist_suffix: /load-playlist
  delivery: normalized_hls
```

These are placeholder hosts. Replace them with the reviewed source's actual hosts.

### Playback resolution

`resolution_mode: embedded_hls` reads the game page's `cx-iframe` and the player's
published `const SOURCE` master-playlist address. Both must match the configured
hosts and path. Only the master-configuration request carries the player page's
referrer. Published variants are tried in descending bandwidth order; media must
pass independent requests without cookies or browser headers.

`resolution_mode: browser` uses Playwright Firefox to find a fresh playlist in the
configured player. Install its browser before using this mode:

```bash
uv run playwright install firefox
```

A manual recipe can set `direct_playlist_url` for a stable endpoint. The endpoint
must match the recipe's host/path and pass the same media checks.

Signed media addresses remain in memory and are resolved again on each tune.
Missing or unpublished players return HTTP 503; invalid media or resolution
failures return HTTP 502. A failed tune may require reopening the channel after
the source becomes available. Discovery does not guarantee a playable feed.

### Delivery

`delivery: redirect` sends Jellyfin to the verified playlist.

`delivery: normalized_hls` serves MPEG-TS segments through Sunday Service. It
supports ordinary MPEG-TS and the supported RGB8 PNG/gzip media envelope, preserving
H.264/AAC packets without re-encoding. Encrypted segments, fragmented MP4, and
unsupported envelopes are rejected. Playback sessions expire after ten idle minutes.

### Manual capture and source review

```bash
uv run sunday-service capture --url "$LISTING_URL" --out output/games.m3u
uv run sunday-service sources --config config.yaml
uv run sunday-service link-source SOURCE_ID EVENT_ID --config config.yaml
uv run sunday-service unlink-source SOURCE_ID --config config.yaml
```

Capture opens a separate Firefox session. Start the video, press Enter in Terminal,
and select the game's detected playlist. Recipes are saved to `data/captured.json`.
The exported M3U contains temporary addresses and is separate from the scheduled
guide. Use the server's stable channel URLs for ongoing playback.

Source approvals are stored in SQLite. They become stale if the matchup or source
metadata changes. `event_backup_sources` can list reviewed alternate recipes for
an event; attempts share the configured playback deadline.

## Jellyfin guide synchronization

For a co-located server, configure `jellyfin_url`, `jellyfin_key_file`, and
`jellyfin_guide_file`. Add an XMLTV provider using that guide file and restrict it
to the Sunday Service tuner.

The server checks for guide changes every 15 seconds. It updates that provider to
a revision-specific guide URL and requests a Jellyfin import, preserving existing
provider settings and channel mappings. Jellyfin must be able to reach `public_url`.
Other XMLTV providers are left unchanged.

## macOS login service

Keep the checkout accessible at login, for example `~/sunday-service`. After
`uv sync` and configuring `config.yaml`:

```bash
./scripts/macos-service.command install
./scripts/macos-service.command status
./scripts/macos-service.command restart
./scripts/macos-service.command stop
```

The per-user service starts at login and restarts after exit. `stop` also disables
login startup; `install` enables it again. Logs are stored under
`~/Library/Logs/Sunday Service/`. The installer binds to `127.0.0.1:8000` for a
co-located Jellyfin server. Do not run a second copy on the same port.

## Endpoints

| Endpoint | Purpose |
|---|---|
| `/channels.m3u` | Scheduled channels |
| `/captured.m3u` | Scheduled and configured standalone channels |
| `/guide.xml` | XMLTV guide |
| `/play/CHANNEL_ID` | Resolve the assigned game's stream |
| `/healthz` | Liveness and schedule freshness |
| `/api/status` | Schedule refresh status |
| `/api/sources` | Discovered pages and listing status |
| `/api/source-associations` | Match and review status |
| `/api/events` | Stored schedule |
| `POST /api/refresh` | Refresh schedules and listings |
| `/docs` | API reference |

## Development

```bash
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest
```

CI checks formatting, lint, types, and tests on Python 3.12 and 3.13. Snapshot tests
cover the M3U and XMLTV output. Review intended output changes before updating
snapshots with `uv run pytest --snapshot-update`.

## License

[MIT](LICENSE). Team names and artwork belong to their respective owners.
