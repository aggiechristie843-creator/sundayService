"""Resolve the reviewed player's published HLS configuration without running scripts.

Only the player configuration request carries its normal page referrer. Actual
playlists and media must remain playable without cookies or special headers.
"""

from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from urllib.parse import urljoin, urlsplit

import httpx

from sunday_service.public_stream import StreamAccessError, verify_public_stream

if TYPE_CHECKING:
    from sunday_service.playback import Source

MAX_PAGE_BYTES = 2 * 1024 * 1024


class PlayerFrameParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.addresses: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "iframe" and values.get("id") == "cx-iframe" and values.get("src"):
            self.addresses.append(values["src"] or "")


def safe_address(url: str, host: str | None = None) -> bool:
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and bool(parts.hostname)
        and not parts.username
        and not parts.password
        and parts.port in {None, 443}
        and (host is None or parts.hostname == host)
    )


async def resolve_embedded_playlist(
    source: Source, *, transport: httpx.AsyncBaseTransport | None = None
) -> str:
    async def read(url: str, host: str, referrer: str | None = None) -> str:
        if not safe_address(url, host):
            raise StreamAccessError("Unapproved player address")
        # A fresh client prevents cookie propagation between page, player and manifest.
        async with (
            httpx.AsyncClient(
                timeout=10, follow_redirects=False, trust_env=False, transport=transport
            ) as client,
            client.stream(
                "GET", url, headers={"Referer": referrer} if referrer else {}
            ) as response,
        ):
            if response.status_code != 200:
                raise StreamAccessError("Player configuration is unavailable")
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_PAGE_BYTES:
                    raise StreamAccessError("Player configuration is too large")
            return body.decode("utf-8-sig")

    try:
        page_url = str(source.page_url)
        page_host = urlsplit(page_url).hostname or ""
        page = await read(page_url, page_host)
        parser = PlayerFrameParser()
        parser.feed(page)
        if not parser.addresses:
            from sunday_service.playback import PlayerUnavailableError

            raise PlayerUnavailableError("This game has no published player yet")
        frames = {
            urljoin(page_url, address)
            for address in parser.addresses
            if safe_address(urljoin(page_url, address), source.player_frame_host)
        }
        if not source.player_frame_host or len(frames) != 1:
            raise StreamAccessError("Expected one approved player frame")
        frame_url = frames.pop()
        player = await read(frame_url, source.player_frame_host)
        values = re.findall(r'\bconst SOURCE\s*=\s*("(?:\\.|[^"\\])*")\s*;', player)
        addresses = {json.loads(value) for value in values}
        if len(addresses) != 1:
            raise StreamAccessError("Expected one published playlist configuration")
        master = addresses.pop()
        if not safe_address(master, source.playlist_host) or not source.accepts(master):
            raise StreamAccessError("Unapproved playlist configuration")
        frame = urlsplit(frame_url)
        manifest = await read(master, source.playlist_host, f"{frame.scheme}://{frame.netloc}/")
        if not manifest.lstrip().startswith("#EXTM3U"):
            raise StreamAccessError("Player configuration did not return HLS")
        if "#EXT-X-STREAM-INF:" not in manifest:
            raise StreamAccessError("Expected a published HLS master playlist")
        # Variants come from the approved master, never from guessed channel IDs/URLs.
        variants: list[tuple[int, str]] = []
        bandwidth: int | None = None
        for line in manifest.splitlines():
            line = line.strip()
            if line.startswith("#EXT-X-STREAM-INF:"):
                match = re.search(r"(?:^|[:,])BANDWIDTH=(\d+)(?:,|$)", line)
                bandwidth = int(match[1]) if match else 0
            elif line and not line.startswith("#") and bandwidth is not None:
                address = urljoin(master, line)
                if safe_address(address):
                    variants.append((bandwidth, address))
                bandwidth = None
        for _, address in sorted(variants, reverse=True)[:6]:
            try:
                await verify_public_stream(address, transport=transport)
                return address
            except StreamAccessError:
                continue
        raise StreamAccessError("No published variant passed independent media checks")
    except (httpx.HTTPError, UnicodeError, ValueError) as exc:
        raise StreamAccessError("Could not read the published player configuration") from exc
