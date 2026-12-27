import binascii
import gzip
import struct
import zlib
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import HttpUrl

from sunday_service.config import Settings
from sunday_service.hls_adapter import MAX_BYTES, PNG, AdapterError, HLSAdapter, unpack_segment
from sunday_service.playback import read_sources, write_sources
from sunday_service.public_stream import StreamAccessError, public_get
from sunday_service.server.app import create_app
from sunday_service.service import Service
from sunday_service.store import Store
from tests.fakes import FakeProvider

TS = (b"\x47" + bytes(range(187))) * 4


def chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", binascii.crc32(kind + data) & 0xFFFFFFFF)
    )


def envelope(payload: bytes = TS, mode: int = 0, marker: bytes = b"TIKTIKPX") -> bytes:
    packed = gzip.compress(payload)
    pixels = marker + struct.pack(">I", len(packed)) + packed
    width = 17
    stride = width * 3
    pixels += b"\0" * (-len(pixels) % stride)
    height = len(pixels) // stride
    encoded = bytearray()
    for y in range(height):
        row = pixels[y * stride : (y + 1) * stride]
        previous = pixels[(y - 1) * stride : y * stride] if y else bytes(stride)
        encoded.append(mode)
        for x, value in enumerate(row):
            a = row[x - 3] if x >= 3 else 0
            b = previous[x]
            c = previous[x - 3] if x >= 3 else 0
            if mode == 0:
                prediction = 0
            elif mode == 1:
                prediction = a
            elif mode == 2:
                prediction = b
            elif mode == 3:
                prediction = (a + b) // 2
            else:
                distances = [abs(b - c), abs(a - c), abs(a + b - 2 * c)]
                prediction = [a, b, c][distances.index(min(distances))]
            encoded.append((value - prediction) & 255)
    return (
        PNG
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(encoded))
        + chunk(b"IEND", b"")
    )


@pytest.mark.parametrize("mode", range(5))
def test_unpacks_pixels_with_all_png_scanline_filters(mode: int) -> None:
    assert unpack_segment(envelope(mode=mode)) == TS


def test_unpacks_alternate_png_envelope() -> None:
    for marker in (bytes.fromhex("1a278ee4d1e44136"), b"ALTSTAMP"):
        assert unpack_segment(envelope(marker=marker)) == TS


def test_plain_transport_stream_is_preserved() -> None:
    assert unpack_segment(TS) == TS


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"html error",
        TS[:-1],
        TS[:188] + b"X" + TS[189:],
        PNG,
        envelope()[:-4],
        envelope(payload=b"not MPEG-TS", marker=b"NOTMEDIA"),
    ],
)
def test_rejects_invalid_media(data: bytes) -> None:
    with pytest.raises(AdapterError):
        unpack_segment(data)


def test_rejects_checksum_corruption_and_decompression_bombs() -> None:
    corrupt = bytearray(envelope())
    corrupt[-1] ^= 1
    with pytest.raises(AdapterError, match="checksum"):
        unpack_segment(bytes(corrupt))
    huge = (
        PNG
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 100000, 100000, 8, 2, 0, 0, 0))
        + chunk(b"IEND", b"")
    )
    with pytest.raises(AdapterError, match="dimensions"):
        unpack_segment(huge)
    with pytest.raises(AdapterError, match="size"):
        unpack_segment(envelope(bytes(MAX_BYTES + 1)))


async def test_manifest_refresh_and_segments_never_replay_credentials() -> None:
    sequence = [1]
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        for name in ["cookie", "authorization", "origin", "referer"]:
            assert name not in request.headers
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": "/master", "set-cookie": "a=b"})
        if request.url.path == "/master":
            text = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\nmedia/list"
        elif request.url.path == "/media/list":
            text = f"#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:{sequence[0]}\n#EXTINF:4,\nimage?secret=private"
        else:
            assert "range" not in request.headers
            return httpx.Response(200, content=envelope(), headers={"set-cookie": "a=b"})
        return httpx.Response(200, text=text, headers={"set-cookie": "a=b"})

    adapter = HLSAdapter(transport=httpx.MockTransport(respond))
    token = adapter.create("https://media.example/start")
    manifest = await adapter.manifest(token)
    assert "private" not in manifest
    assert "media.example" not in manifest
    key = manifest.splitlines()[-1].removesuffix(".ts")
    assert await adapter.segment(token, key) == TS
    count = len(requests)
    assert await adapter.segment(token, key) == TS
    assert len(requests) == count
    sequence[0] = 2
    assert "#EXT-X-MEDIA-SEQUENCE:2" in await adapter.manifest(token)


@pytest.mark.parametrize(
    "text",
    [
        "html",
        "#EXTM3U",
        "#EXTM3U\n#COMMENT\nimage",
        '#EXTM3U\n#EXTINF:4,\n#EXT-X-KEY:METHOD=AES-128,URI="key"\nimage',
        '#EXTM3U\n#EXTINF:4,\n#EXT-X-MAP:URI="init"\nimage',
    ],
)
async def test_rejects_unsupported_playlists(text: str) -> None:
    adapter = HLSAdapter(transport=httpx.MockTransport(lambda _: httpx.Response(200, text=text)))
    with pytest.raises(AdapterError):
        await adapter.manifest(adapter.create("https://media.example/list"))


def test_sessions_expire_and_are_bounded() -> None:
    clock = [0.0]
    adapter = HLSAdapter(clock=lambda: clock[0])
    first = adapter.create("https://media.example/list")
    for _ in range(32):
        adapter.create("https://media.example/list")
    assert len(adapter.sessions) == 32
    with pytest.raises(KeyError):
        adapter.session(first)
    last = next(reversed(adapter.sessions))
    clock[0] = 601
    with pytest.raises(KeyError):
        adapter.session(last)
    adapter.create("https://media.example/list")
    assert len(adapter.sessions) == 1


async def test_full_media_reads_are_bounded_and_credential_free() -> None:
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=b"abcdef"))
    with pytest.raises(StreamAccessError, match="size"):
        await public_get(
            "https://media.example/a",
            manifest=False,
            read_all=True,
            max_body_bytes=4,
            transport=transport,
        )


def test_server_normalizes_only_explicitly_configured_sources(tmp_path: Path) -> None:
    from sunday_service.playback import Source

    registry = tmp_path / "captured.json"
    source = Source(
        id="test.game",
        title="Game",
        page_url=HttpUrl("https://games.example/match"),
        playlist_host="media.example",
        playlist_suffix="/list",
        master=False,
        delivery="normalized_hls",
    )
    write_sources(registry, [source])
    resolver = AsyncMock()
    resolver.resolve.return_value = "https://media.example/list"

    def respond(r: httpx.Request) -> httpx.Response:
        if r.url.path == "/list":
            return httpx.Response(200, text="#EXTM3U\n#EXTINF:4,\nseg")
        return httpx.Response(200, content=envelope())

    adapter = HLSAdapter(transport=httpx.MockTransport(respond))
    service = Service(Settings(capture_registry=registry), Store(":memory:"), FakeProvider([]))
    with TestClient(
        create_app(service, background_refresh=False, resolver=resolver, adapter=adapter)
    ) as client:
        result = client.get("/play/test.game", follow_redirects=False)
        assert result.status_code == 307
        location = result.headers["location"]
        manifest = client.get(location)
        assert manifest.status_code == 200
        assert "media.example" not in manifest.text
        segment = client.get(location.rsplit("/", 1)[0] + "/" + manifest.text.splitlines()[-1])
        assert segment.content == TS
        assert segment.headers["content-type"] == "video/mp2t"
        assert client.get("/normalized/missing/index.m3u8").status_code == 404
        assert client.get("/normalized/missing/unknown.ts").status_code == 404
    assert read_sources(registry)[0].delivery == "normalized_hls"


async def test_long_playlist_keeps_first_advertised_segment() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/list":
            entries = "".join(f"#EXTINF:4,\n{i}.ts\n" for i in range(600))
            return httpx.Response(200, text="#EXTM3U\n" + entries)
        return httpx.Response(200, content=TS)

    adapter = HLSAdapter(transport=httpx.MockTransport(respond))
    token = adapter.create("https://media.example/list")
    manifest = await adapter.manifest(token)
    keys = [line.removesuffix(".ts") for line in manifest.splitlines() if not line.startswith("#")]
    assert len(keys) == 600
    assert await adapter.segment(token, keys[0]) == TS
    assert await adapter.segment(token, keys[-1]) == TS
