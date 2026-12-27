"""Probe HLS using independent requests with no browser credentials or cookie replay."""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit

import httpx


class StreamAccessError(Exception):
    """Media could not be validated independently of the browser."""


async def public_get(
    url: str,
    *,
    manifest: bool,
    transport: httpx.AsyncBaseTransport | None = None,
    read_all: bool = False,
    max_body_bytes: int = 1024 * 1024,
) -> tuple[str, bytes]:
    for _ in range(4):
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username:
            raise StreamAccessError("Unsupported media address")
        # A new client for each request/redirect prevents Set-Cookie replay too.
        try:
            async with (
                httpx.AsyncClient(
                    timeout=10, follow_redirects=False, trust_env=False, transport=transport
                ) as client,
                client.stream(
                    "GET", url, headers={} if manifest or read_all else {"Range": "bytes=0-0"}
                ) as response,
            ):
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        raise StreamAccessError("Invalid media redirect")
                    url = urljoin(url, location)
                    continue
                if response.status_code not in {200, 206}:
                    raise StreamAccessError("Media is unavailable without browser credentials")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if not manifest and not read_all and body:
                        return url, bytes(body[:1])
                    if len(body) > max_body_bytes:
                        raise StreamAccessError("Media response exceeds the supported size")
                if not body:
                    raise StreamAccessError("Media response is empty")
                return url, bytes(body)
        except httpx.HTTPError as exc:
            raise StreamAccessError("Independent media request failed") from exc
    raise StreamAccessError("Too many media redirects")


async def verify_public_stream(
    url: str, *, transport: httpx.AsyncBaseTransport | None = None
) -> None:
    for _ in range(4):
        url, body = await public_get(url, manifest=True, transport=transport)
        try:
            text = body.decode("utf-8-sig").lstrip()
        except UnicodeError as exc:
            raise StreamAccessError("Invalid playlist text") from exc
        if not text.startswith("#EXTM3U"):
            raise StreamAccessError("Media address did not return HLS")
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        resources = [line for line in lines if not line.startswith("#")]
        if not resources:
            raise StreamAccessError("Playlist has no media")
        if any(line.startswith("#EXT-X-STREAM-INF:") for line in lines):
            url = urljoin(url, resources[0])
            continue
        if not any(line.startswith("#EXTINF:") for line in lines):
            raise StreamAccessError("Unsupported media playlist")
        for line in lines:
            if line.startswith("#EXT-X-KEY:") and "METHOD=NONE" not in line:
                if "METHOD=AES-128" not in line or (
                    "KEYFORMAT=" in line and 'KEYFORMAT="identity"' not in line
                ):
                    raise StreamAccessError("DRM streams are unsupported")
                match = re.search(r'URI="([^"]+)"', line)
                if not match:
                    raise StreamAccessError("Missing encryption key address")
                await public_get(urljoin(url, match[1]), manifest=False, transport=transport)
            if line.startswith("#EXT-X-MAP:"):
                match = re.search(r'URI="([^"]+)"', line)
                if match:
                    await public_get(urljoin(url, match[1]), manifest=False, transport=transport)
        await public_get(urljoin(url, resources[0]), manifest=False, transport=transport)
        return
    raise StreamAccessError("Playlist nesting limit exceeded")
