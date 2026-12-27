"""Serve ordinary MPEG-TS HLS from public, PNG-packed TIKTIKPX segments.

All upstream requests use the same credential-free HTTP checks as direct playback.
Signed resource addresses live only in bounded, expiring in-memory sessions.
"""

from __future__ import annotations

import asyncio
import binascii
import hashlib
import struct
import time
import uuid
import zlib
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urljoin

import httpx

from sunday_service.public_stream import public_get

MAX_BYTES = 16 * 1024 * 1024
PNG = b"\x89PNG\r\n\x1a\n"


class AdapterError(ValueError):
    """This source cannot be converted to ordinary MPEG-TS HLS."""


def _inflate(data: bytes, *, gzip: bool = False) -> bytes:
    try:
        decoder = zlib.decompressobj(31 if gzip else 15)
        result = decoder.decompress(data, MAX_BYTES + 1)
        if len(result) > MAX_BYTES or decoder.unconsumed_tail:
            raise AdapterError("Compressed media exceeds the supported size")
        if gzip and decoder.unused_data:
            raise AdapterError("Unexpected bytes after the gzip payload")
        if not decoder.eof:
            raise AdapterError("Truncated compressed media")
        return result
    except zlib.error as exc:
        raise AdapterError("Invalid compressed media") from exc


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    return a if pa <= pb and pa <= pc else b if pb <= pc else c


def unpack_segment(data: bytes) -> bytes:
    """Decode the observed RGB8 PNG/gzip envelope, preserving compressed AV packets."""
    if len(data) > MAX_BYTES:
        raise AdapterError("Segment exceeds the supported size")
    if data.startswith(PNG):
        pos = 8
        header: bytes | None = None
        compressed = bytearray()
        ended = False
        while pos + 12 <= len(data):
            size = int.from_bytes(data[pos : pos + 4], "big")
            end = pos + 12 + size
            if end > len(data):
                raise AdapterError("Truncated PNG chunk")
            kind = data[pos + 4 : pos + 8]
            body = data[pos + 8 : end - 4]
            crc = int.from_bytes(data[end - 4 : end], "big")
            if binascii.crc32(kind + body) & 0xFFFFFFFF != crc:
                raise AdapterError("Invalid PNG checksum")
            if kind == b"IHDR":
                if header is not None or pos != 8 or len(body) != 13:
                    raise AdapterError("Invalid PNG header")
                header = body
            elif kind == b"IDAT":
                compressed.extend(body)
            elif kind == b"IEND":
                ended = True
                break
            pos = end
        if header is None or not ended:
            raise AdapterError("Incomplete PNG envelope")
        width, height, depth, color, compression, filtering, interlace = struct.unpack(
            ">IIBBBBB", header
        )
        if (
            not width
            or not height
            or (depth, color, compression, filtering, interlace) != (8, 2, 0, 0, 0)
        ):
            raise AdapterError("Unsupported PNG envelope")
        stride = width * 3
        if height * (stride + 1) > MAX_BYTES:
            raise AdapterError("PNG dimensions exceed the supported size")
        raw = _inflate(bytes(compressed))
        if len(raw) != height * (stride + 1):
            raise AdapterError("Invalid PNG scanline size")
        pixels = bytearray()
        previous = bytearray(stride)
        for y in range(height):
            start = y * (stride + 1)
            mode = raw[start]
            if mode > 4:
                raise AdapterError("Invalid PNG filter")
            row = bytearray(raw[start + 1 : start + stride + 1])
            if mode:
                for x in range(stride):
                    left = row[x - 3] if x >= 3 else 0
                    above = previous[x]
                    corner = previous[x - 3] if x >= 3 else 0
                    predictor = (
                        left
                        if mode == 1
                        else above
                        if mode == 2
                        else (left + above) // 2
                        if mode == 3
                        else _paeth(left, above, corner)
                    )
                    row[x] = (row[x] + predictor) & 255
            pixels.extend(row)
            previous = row
        # Both envelopes carry a big-endian size followed by a gzip MPEG-TS payload.
        if len(pixels) < 15 or pixels[12:15] != b"\x1f\x8b\x08":
            raise AdapterError("PNG does not contain a supported media envelope")
        size = int.from_bytes(pixels[8:12], "big")
        if size < 1 or size > len(pixels) - 12:
            raise AdapterError("Invalid envelope payload length")
        data = _inflate(bytes(pixels[12 : 12 + size]), gzip=True)
    if len(data) < 564 or len(data) % 188 or any(data[i] != 0x47 for i in range(0, len(data), 188)):
        raise AdapterError("Segment is not MPEG-TS")
    return data


@dataclass
class Session:
    url: str
    touched: float
    resources: OrderedDict[str, str] = field(default_factory=OrderedDict)


class HLSAdapter:
    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.transport = transport
        self.clock = clock
        self.sessions: OrderedDict[str, Session] = OrderedDict()
        self.cache: OrderedDict[tuple[str, str], bytes] = OrderedDict()
        self.cache_bytes = 0
        self.gate = asyncio.Semaphore(4)

    def create(self, url: str) -> str:
        for token, session in list(self.sessions.items()):
            if self.clock() - session.touched > 600:
                self.sessions.pop(token)
        while len(self.sessions) >= 32:
            self.sessions.popitem(last=False)
        token = uuid.uuid4().hex
        self.sessions[token] = Session(url, self.clock())
        return token

    def session(self, token: str) -> Session:
        session = self.sessions.get(token)
        if session is None or self.clock() - session.touched > 600:
            self.sessions.pop(token, None)
            raise KeyError("Playback session expired; tune again")
        session.touched = self.clock()
        self.sessions.move_to_end(token)
        return session

    async def manifest(self, token: str) -> str:
        session = self.session(token)
        url = session.url
        for _ in range(4):
            url, body = await public_get(url, manifest=True, transport=self.transport)
            try:
                text = body.decode("utf-8-sig").lstrip()
            except UnicodeError as exc:
                raise AdapterError("Invalid playlist text") from exc
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            resources = [line for line in lines if not line.startswith("#")]
            if not text.startswith("#EXTM3U") or not resources:
                raise AdapterError("Invalid HLS playlist")
            if any(line.startswith("#EXT-X-STREAM-INF:") for line in lines):
                url = urljoin(url, resources[0])
                continue
            if not any(line.startswith("#EXTINF:") for line in lines):
                raise AdapterError("Playlist has no media segments")
            if any(
                line.startswith(("#EXT-X-MAP:", "#EXT-X-BYTERANGE:", "#EXT-X-PART:"))
                or (line.startswith("#EXT-X-KEY:") and "METHOD=NONE" not in line)
                for line in lines
            ):
                raise AdapterError("Adapter supports complete, unencrypted MPEG-TS segments only")
            rendered = []
            for line in lines:
                if line.startswith("#"):
                    rendered.append(line)
                    continue
                address = urljoin(url, line)
                key = hashlib.sha256(address.encode()).hexdigest()[:32]
                session.resources[key] = address
                session.resources.move_to_end(key)
                rendered.append(f"{key}.ts")
            # Keep every URL in the advertised window, plus recent URLs for lagging clients.
            # public_get bounds the size of each incoming manifest.
            while len(session.resources) > max(512, len(resources)):
                session.resources.popitem(last=False)
            return "\n".join(rendered) + "\n"
        raise AdapterError("Too many nested HLS playlists")

    async def segment(self, token: str, key: str) -> bytes:
        session = self.session(token)
        address = session.resources[key]
        cache_key = (token, key)
        if cache_key in self.cache:
            self.cache.move_to_end(cache_key)
            return self.cache[cache_key]
        async with self.gate:
            _, data = await public_get(
                address,
                manifest=False,
                read_all=True,
                max_body_bytes=MAX_BYTES,
                transport=self.transport,
            )
            decoded = await asyncio.to_thread(unpack_segment, data)
            # Concurrent requests for the same resource share a single cache entry.
            if cache_key not in self.cache:
                self.cache[cache_key] = decoded
                self.cache_bytes += len(decoded)
            while self.cache_bytes > 32 * 1024 * 1024:
                _, old = self.cache.popitem(last=False)
                self.cache_bytes -= len(old)
            return decoded
