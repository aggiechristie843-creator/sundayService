"""Turn channel definitions into the concrete channels written to the guide."""

from __future__ import annotations

import logging
from collections.abc import Iterable

from sunday_service.core.models import Channel, Event

log = logging.getLogger(__name__)


def expand_lanes(channels: Iterable[Channel], events: Iterable[Event]) -> list[Channel]:
    """Split each multi-lane channel into ``lanes`` numbered channels.

    A league channel with ``lanes=8`` becomes ``<id>-1`` to ``<id>-8``. Games are assigned
    greedily in start order to the lowest-numbered lane that is free, so lane 1 is always the
    busiest and the channel list stays the same size from day to day (Jellyfin keys channels
    by id). Games that don't fit in any lane are logged and left out.
    """
    event_list = sorted(events, key=lambda e: (e.start, e.id))
    expanded: list[Channel] = []
    for channel in channels:
        if channel.lanes == 1:
            expanded.append(channel)
            continue
        assigned: list[list[Event]] = [[] for _ in range(channel.lanes)]
        for event in event_list:
            if not channel.matches(event):
                continue
            lane = next((a for a in assigned if not a or a[-1].stop <= event.start), None)
            if lane is None:
                log.warning(
                    "%s: no free lane for %s at %s; raise lanes above %d to include it",
                    channel.id,
                    event.title,
                    event.start.isoformat(),
                    channel.lanes,
                )
                continue
            lane.append(event)
        for number, lane_events in enumerate(assigned, start=1):
            expanded.append(
                channel.model_copy(
                    update={
                        "id": f"{channel.id}-{number}",
                        "name": channel.name
                        if number == 1 and channel.name.startswith("Sunday Service | ")
                        else f"{channel.name} {number}",
                        "lanes": 1,
                        # An impossible id keeps an empty lane from matching every game.
                        "event_ids": frozenset(e.id for e in lane_events) or frozenset({"-"}),
                    }
                )
            )
    return expanded
