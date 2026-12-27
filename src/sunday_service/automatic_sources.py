"""Prepare per-page recipes from approved provider patterns without starting streams."""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from sunday_service.config import AutoSourceProfile
from sunday_service.core.models import League
from sunday_service.playback import Source, read_sources, write_sources
from sunday_service.providers.listing import DiscoveredGame


def prepare_sources(
    registry: Path, games: list[DiscoveredGame], profile: AutoSourceProfile, now: datetime
) -> int:
    previous = read_sources(registry)
    # Manual captures, including continuous channels, always take precedence.
    sources = {source.id: source for source in previous if not source.automatic}
    manual_pages = {str(source.page_url) for source in sources.values()}
    prepared = 0
    for game in games:
        if (
            str(game.page_url) in manual_pages
            or urlsplit(str(game.page_url)).hostname != profile.page_host
            or game.league != "nfl"
            or len([team for team in game.teams if team.strip()]) != 2
            or game.start is None
        ):
            continue
        end = game.start + League.NFL.typical_duration
        if end <= now:
            continue
        identifier = "capture.nfl." + hashlib.sha256(str(game.page_url).encode()).hexdigest()[:20]
        sources[identifier] = Source(
            id=identifier,
            title=game.title,
            page_url=game.page_url,
            resolution_mode=profile.resolution_mode,
            playlist_host=profile.playlist_host,
            playlist_subdomains=profile.playlist_subdomains,
            playlist_suffix=profile.playlist_suffix,
            master=profile.master,
            delivery=profile.delivery,
            player_frame_host=profile.player_frame_host,
            automatic=True,
            available_from=game.start,
            available_until=end,
        )
        prepared += 1
    updated = list(sources.values())
    if updated != previous:
        write_sources(registry, updated)
    return prepared
