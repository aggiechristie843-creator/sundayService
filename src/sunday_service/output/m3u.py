"""Render channels as an extended M3U playlist that Jellyfin's M3U tuner accepts."""

from __future__ import annotations

from collections.abc import Iterable

from sunday_service.core.models import Channel

#: Used for guide-only channels that have no stream mapped yet.
DEFAULT_PLACEHOLDER_URL = "http://127.0.0.1/sunday-service/no-stream"


def _attr(value: str) -> str:
    # M3U attributes are double-quoted with no escape syntax, and a newline would end the entry.
    return value.replace('"', "'").replace("\r", " ").replace("\n", " ")


def build_playlist(
    channels: Iterable[Channel],
    *,
    guide_url: str | None = None,
    placeholder_url: str = DEFAULT_PLACEHOLDER_URL,
) -> str:
    header = "#EXTM3U"
    if guide_url:
        header += f' url-tvg="{_attr(guide_url)}"'
    lines = [header]
    for channel in channels:
        attrs = [
            f'tvg-id="{_attr(channel.id)}"',
            f'tvg-name="{_attr(channel.name)}"',
        ]
        if channel.logo_url:
            attrs.append(f'tvg-logo="{_attr(str(channel.logo_url))}"')
        attrs.append(f'group-title="{_attr(channel.group)}"')
        name = channel.name.replace("\r", " ").replace("\n", " ")
        lines.append(f"#EXTINF:-1 {' '.join(attrs)},{name}")
        lines.append(str(channel.stream_url) if channel.stream_url else placeholder_url)
    return "\n".join(lines) + "\n"
