"""Sanity checks on generated output, catching problems that make Jellyfin drop guide data."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import datetime

from sunday_service.output.xmltv import XMLTV_TIME_FORMAT


def _parse_time(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        return datetime.strptime(value, XMLTV_TIME_FORMAT)  # noqa: DTZ007 - format has %z
    except ValueError:
        return None


def validate_guide(document: bytes) -> list[str]:
    """Return a list of problems with an XMLTV document; empty means it looks valid."""
    try:
        root = ET.fromstring(document)  # noqa: S314 - we only parse documents we generated
    except ET.ParseError as exc:
        return [f"not well-formed XML: {exc}"]
    if root.tag != "tv":
        return [f"root element is <{root.tag}>, expected <tv>"]

    errors: list[str] = []
    channel_ids: set[str] = set()
    for channel in root.iter("channel"):
        cid = channel.get("id")
        if not cid:
            errors.append("channel without an id")
            continue
        if cid in channel_ids:
            errors.append(f"duplicate channel id {cid!r}")
        channel_ids.add(cid)
        if channel.find("display-name") is None:
            errors.append(f"channel {cid!r} has no display-name")

    last_stop: dict[str, datetime] = {}
    for index, prog in enumerate(root.iter("programme"), start=1):
        where = f"programme #{index}"
        cid = prog.get("channel")
        if cid not in channel_ids:
            errors.append(f"{where} references unknown channel {cid!r}")
        start = _parse_time(prog.get("start"))
        stop = _parse_time(prog.get("stop"))
        if start is None:
            errors.append(f"{where} has a missing or malformed start time")
        if stop is None:
            errors.append(f"{where} has a missing or malformed stop time")
        if start and stop:
            if stop <= start:
                errors.append(f"{where} stops before it starts")
            if cid and cid in last_stop and start < last_stop[cid]:
                errors.append(f"{where} overlaps the previous programme on {cid!r}")
            if cid:
                last_stop[cid] = stop
        if not (prog.findtext("title") or "").strip():
            errors.append(f"{where} has no title")
    return errors


def validate_playlist(playlist: str) -> list[str]:
    """Return a list of problems with an extended M3U playlist; empty means it looks valid."""
    lines = [line for line in playlist.splitlines() if line.strip()]
    if not lines or not lines[0].startswith("#EXTM3U"):
        return ["playlist must start with #EXTM3U"]
    errors: list[str] = []
    entries = lines[1:]
    for i in range(0, len(entries), 2):
        info = entries[i]
        if not info.startswith("#EXTINF:"):
            errors.append(f"line {i + 2}: expected #EXTINF, got {info[:40]!r}")
            continue
        if 'tvg-id="' not in info:
            errors.append(f"line {i + 2}: entry has no tvg-id")
        if i + 1 >= len(entries) or entries[i + 1].startswith("#"):
            errors.append(f"line {i + 2}: entry has no stream URL")
    return errors
