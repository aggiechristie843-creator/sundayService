"""Read the NFL listing's explicit matchup names and Eastern kickoff times."""

import hashlib
import re
from datetime import datetime
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from sunday_service.providers.listing import DiscoveredGame

from pydantic import HttpUrl


def parse_games(html: str, base_url: str) -> list["DiscoveredGame"]:
    from sunday_service.providers.listing import DiscoveredGame

    class Parser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.url: str | None = None
            self.parts: list[str] = []
            self.games: dict[str, DiscoveredGame] = {}

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag == "a":
                url = urljoin(base_url, dict(attrs).get("href") or "")
                p = urlsplit(url)
                self.url = (
                    url
                    if (
                        p.scheme in {"http", "https"}
                        and p.netloc == urlsplit(base_url).netloc
                        and p.path.startswith("/live/nfl/")
                    )
                    else None
                )
                self.parts = []

        def handle_data(self, data: str) -> None:
            if self.url:
                self.parts.append(data)

        def handle_endtag(self, tag: str) -> None:
            if tag != "a" or not self.url:
                return
            text = " ".join(" ".join(self.parts).split())
            match = re.fullmatch(r"(.+?)\s+(\d{2}:\d{2}) ET - ([A-Za-z]{3}/\d{2}/\d{4})", text)
            if match:
                title, time, date = match.groups()
                teams = tuple(re.split(r"\s+vs\.?\s+", title, flags=re.I))
                try:
                    stamp = datetime.strptime(date + " " + time, "%b/%d/%Y %H:%M").replace(
                        tzinfo=ZoneInfo("America/New_York")
                    )
                except ValueError:
                    stamp = None
                if len(teams) == 2 and stamp is not None:
                    self.games[self.url] = DiscoveredGame(
                        id="source.nfl." + hashlib.sha256(self.url.encode()).hexdigest()[:20],
                        title=title,
                        page_url=HttpUrl(self.url),
                        teams=teams,
                        start=stamp,
                    )
            self.url = None

    parser = Parser()
    parser.feed(html)
    parser.close()
    return list(parser.games.values())
