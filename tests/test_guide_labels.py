import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from sunday_service.config import Settings
from sunday_service.core.models import Event, League, Team
from sunday_service.jellyfin_sync import update_guide_provider
from sunday_service.service import Service
from sunday_service.store import Store
from tests.fakes import FakeProvider


def test_each_game_channel_has_matching_name_pregame_and_kickoff_programme() -> None:
    kickoff = datetime(2026, 12, 27, 18, tzinfo=UTC)
    teams = [Team(id=f"nfl.t{i}", name=f"Team {i}", abbreviation=f"T{i}") for i in range(4)]
    games = [
        Event(
            id=f"nfl.game{i}",
            league=League.NFL,
            home=teams[2 * i],
            away=teams[2 * i + 1],
            start=kickoff,
        )
        for i in range(2)
    ]
    store = Store(":memory:")
    store.replace_league(League.NFL, games, kickoff - timedelta(hours=1))
    service = Service(
        settings=Settings(
            leagues=[League.NFL],
            lanes=2,
            guide_lead_minutes=60,
            idle_channel_id="sunday-service.nfl-1",
        ),
        store=store,
        provider=FakeProvider(games),
        clock=lambda: kickoff - timedelta(minutes=30),
    )
    rendered = service.render()
    root = ET.fromstring(rendered.guide)  # noqa: S314 - locally generated XML
    channel_names = {c.attrib["id"]: c.findtext("display-name") for c in root.findall("channel")}
    for channel in service._channels():
        if channel.id not in channel_names:
            continue
        playback_channel = service.playback_channel(channel.id)
        assert playback_channel is not None
        game = playback_channel.events(games)[0]
        assert channel_names[channel.id] == f"Sunday Service | {game.title}"
        programmes = [p for p in root.findall("programme") if p.attrib["channel"] == channel.id]
        assert len(programmes) == 2
        assert (programmes[0].findtext("title") or "").startswith("Pregame: " + game.title)
        assert programmes[1].findtext("title") == game.title
        assert f'tvg-id="{channel.id}"' in rendered.playlist
        assert f"/play/{channel.id}" in rendered.playlist
    service.clock = lambda: kickoff
    live = ET.fromstring(service.render().guide)  # noqa: S314 - locally generated XML
    assert len(live.findall("programme")) == 2
    assert all(
        not (p.findtext("title") or "").startswith("Pregame:") for p in live.findall("programme")
    )
    store.close()


async def test_provider_cache_revision_preserves_mappings_and_unrelated_epg() -> None:
    posts: list[dict[str, Any]] = []
    provider = {
        "Id": "sunday",
        "Type": "xmltv",
        "Path": "/data/guide.xml",
        "EnabledTuners": ["sports"],
        "ChannelMappings": [{"Name": "a", "Value": "sunday-service.nfl-1"}],
    }
    other = {"Id": "other", "Type": "xmltv", "Path": "https://other.example/guide.xml"}

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"ListingProviders": [other, provider]})
        import json

        posts.append(json.loads(request.content))
        return httpx.Response(200, json=posts[-1])

    async with httpx.AsyncClient(
        base_url="http://jellyfin", transport=httpx.MockTransport(respond)
    ) as client:
        await update_guide_provider(
            client, {}, Path("/data/guide.xml"), "http://sunday:8000", '"abc"'
        )
    assert len(posts) == 1
    assert posts[0] == {**provider, "Path": "http://sunday:8000/guide.xml?revision=abc"}
