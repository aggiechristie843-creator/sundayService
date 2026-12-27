"""Render channels and events as an XMLTV guide (https://wiki.xmltv.org/index.php/XMLTVFormat)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Iterable
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sunday_service import __version__
from sunday_service.core.models import Channel, Event

XMLTV_TIME_FORMAT = "%Y%m%d%H%M%S %z"
DOCTYPE = '<!DOCTYPE tv SYSTEM "xmltv.dtd">'


def format_time(value: datetime) -> str:
    """XMLTV timestamp, normalised to UTC so output is stable across hosts."""
    return value.astimezone(UTC).strftime(XMLTV_TIME_FORMAT)


def _sub(parent: ET.Element, tag: str, text: str | None = None, **attrs: str) -> ET.Element:
    el = ET.SubElement(parent, tag, attrs)
    if text is not None:
        el.text = text
    return el


def build_guide(
    channels: Iterable[Channel],
    events: Iterable[Event],
    *,
    kickoff_notice: bool = False,
    notice: tuple[str, datetime, datetime, str] | None = None,
    notices: Iterable[tuple[str, datetime, datetime, str]] = (),
) -> bytes:
    """Return a complete XMLTV document as UTF-8 bytes.

    Output is deterministic for the same input: channels keep their given order and
    programmes are sorted by start time.
    """
    channel_list = list(channels)
    event_list = list(events)

    tv = ET.Element(
        "tv",
        {
            "generator-info-name": f"sunday-service/{__version__}",
        },
    )

    for channel in channel_list:
        el = _sub(tv, "channel", id=channel.id)
        _sub(el, "display-name", channel.name)
        if channel.logo_url:
            _sub(el, "icon", src=str(channel.logo_url))

    channel_notices = {item[0]: item for item in notices}
    if notice:
        channel_notices[notice[0]] = notice
    for channel in channel_list:
        if channel.id in channel_notices:
            _, start, stop, title = channel_notices[channel.id]
            prog = _sub(
                tv,
                "programme",
                start=format_time(start),
                stop=format_time(stop),
                channel=channel.id,
            )
            _sub(prog, "title", title, lang="en")
            _sub(prog, "desc", "Playback begins at kickoff when the feed is available.", lang="en")
        for event in channel.events(event_list):
            prog = _sub(
                tv,
                "programme",
                start=format_time(event.start),
                stop=format_time(event.stop),
                channel=channel.id,
            )
            _sub(prog, "title", event.title, lang="en")
            description = event.describe()
            if kickoff_notice:
                kickoff = event.start.astimezone(ZoneInfo("America/New_York")).strftime(
                    "%I:%M %p %Z"
                )
                description = (
                    f"Stream available from {kickoff.lstrip('0')} at the earliest. {description}"
                )
            _sub(prog, "desc", description, lang="en")
            # Jellyfin treats the "Sports" category as a sports programme.
            _sub(prog, "category", "Sports", lang="en")
            _sub(prog, "category", event.league.display_name, lang="en")
            artwork = event.artwork_url or event.home.logo_url
            if artwork:
                _sub(prog, "icon", src=str(artwork))

    ET.indent(tv, space="  ")
    body = ET.tostring(tv, encoding="unicode")
    return f'<?xml version="1.0" encoding="UTF-8"?>\n{DOCTYPE}\n{body}\n'.encode()
