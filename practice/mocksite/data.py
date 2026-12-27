"""Made-up teams and games for the mock site.

Games are generated relative to a reference day, so the site always shows a fresh
upcoming slate, and the same day always gives the same games (handy for tests).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum


class Layout(StrEnum):
    """How a game's detail page exposes its stream links. Each needs a different technique."""

    #: Plain ``<a href="...m3u8">`` links in the HTML.
    DIRECT = "direct"
    #: Links are fetched from a JSON API by JavaScript after the page loads.
    JS_API = "js-api"
    #: Links sit base64-encoded in ``data-src`` attributes and JavaScript decodes them.
    BASE64 = "base64"
    #: The game has not started, so the page has no links yet.
    PENDING = "pending"


@dataclass(frozen=True, slots=True)
class Stream:
    label: str
    url: str


@dataclass(frozen=True, slots=True)
class Game:
    slug: str
    league: str
    away: str
    home: str
    start: datetime
    layout: Layout
    streams: tuple[Stream, ...]

    @property
    def title(self) -> str:
        return f"{self.away} at {self.home}"


TEAMS: dict[str, tuple[str, ...]] = {
    "NFL": (
        "Harbor City Gulls",
        "Red Mesa Coyotes",
        "Lakeport Anchors",
        "Ironvale Forgers",
        "Summit Peaks",
        "Bayou Herons",
        "Prairie Thunder",
        "Coastline Marlins",
    ),
    "NBA": (
        "Springfield Comets",
        "Northgate Owls",
        "Riverside Rapids",
        "Desert Vipers",
        "Metro Lynx",
        "Highland Stags",
        "Capital Foxes",
        "Pinewood Bears",
    ),
}

#: Public HLS test streams published by Apple and Mux for player testing.
PUBLIC_TEST_STREAMS: tuple[Stream, ...] = (
    Stream(
        "Apple bipbop (fMP4)",
        "https://devstreaming-cdn.apple.com/videos/streaming/examples/"
        "img_bipbop_adv_example_fmp4/master.m3u8",
    ),
    Stream("Mux test stream", "https://test-streams.mux.dev/x36xhzz/x36xhzz.m3u8"),
)

#: Names of the streams that ``make_streams`` generates and the site serves under ``/hls/``.
LOCAL_STREAM_NAMES: tuple[str, ...] = ("bars", "clock")

_LAYOUT_CYCLE = (Layout.DIRECT, Layout.JS_API, Layout.BASE64, Layout.JS_API, Layout.DIRECT)
_KICKOFFS = (time(17, 0), time(20, 30), time(23, 45))


def _streams_for(index: int, base_url: str) -> tuple[Stream, ...]:
    local = LOCAL_STREAM_NAMES[index % len(LOCAL_STREAM_NAMES)]
    public = PUBLIC_TEST_STREAMS[index % len(PUBLIC_TEST_STREAMS)]
    return (
        Stream("HD (local test pattern)", f"{base_url}/hls/{local}/index.m3u8"),
        Stream(f"Backup ({public.label})", public.url),
    )


def make_games(day: date, base_url: str = "") -> list[Game]:
    """Build the slate: 9 NFL and 9 NBA games over the three days starting at ``day``.

    ``base_url`` prefixes local stream links. Leave it empty for root-relative links.
    """
    games: list[Game] = []
    index = 0
    for league, teams in TEAMS.items():
        for n in range(9):
            # 3n + 5 is odd when n is even and vice versa, so a team never plays itself.
            away = teams[n % len(teams)]
            home = teams[(3 * n + 5 + n // 8) % len(teams)]
            start = datetime.combine(day + timedelta(days=n // 3), _KICKOFFS[n % 3], UTC)
            layout = Layout.PENDING if n == 8 else _LAYOUT_CYCLE[index % len(_LAYOUT_CYCLE)]
            streams = () if layout is Layout.PENDING else _streams_for(index, base_url)
            slug = f"{league.lower()}-{start:%Y%m%d}-{n + 1:02d}"
            games.append(Game(slug, league, away, home, start, layout, streams))
            index += 1
    games.sort(key=lambda g: (g.start, g.slug))
    return games
