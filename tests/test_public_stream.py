import httpx
import pytest

from sunday_service.public_stream import StreamAccessError, public_get, verify_public_stream


async def test_independent_master_variant_key_map_segment_requests() -> None:
    paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        for name in ["cookie", "authorization", "origin", "referer"]:
            assert name not in request.headers
        bodies = {
            "/master.m3u8": "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1\ntracks/media.m3u8",
            "/tracks/media.m3u8": '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key"\n'
            '#EXT-X-MAP:URI="init"\n#EXTINF:5,\nsegment',
        }
        return httpx.Response(
            200,
            text=bodies.get(request.url.path, "bytes"),
            headers={"set-cookie": "session=secret; Path=/"},
        )

    await verify_public_stream(
        "https://media.example/master.m3u8", transport=httpx.MockTransport(respond)
    )
    assert paths == [
        "/master.m3u8",
        "/tracks/media.m3u8",
        "/tracks/key",
        "/tracks/init",
        "/tracks/segment",
    ]


async def test_redirect_does_not_replay_cookies() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert "cookie" not in request.headers
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": "/end", "set-cookie": "a=b; Path=/"})
        return httpx.Response(206, content=b"x")

    url, body = await public_get(
        "https://media.example/start", manifest=False, transport=httpx.MockTransport(respond)
    )
    assert url.endswith("/end")
    assert body == b"x"


@pytest.mark.parametrize(
    "body",
    [
        "<html>Login</html>",
        "#EXTM3U",
        "#EXTM3U\n#OTHER\nsegment",
        '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key"\n#EXTINF:5,\nsegment',
        "#EXTM3U\n#EXT-X-KEY:METHOD=AES-128\n#EXTINF:5,\nsegment",
    ],
)
async def test_rejects_invalid_and_drm_playlists(body: str) -> None:
    with pytest.raises(StreamAccessError):
        await verify_public_stream(
            "https://media.example/index.m3u8",
            transport=httpx.MockTransport(lambda _: httpx.Response(200, text=body)),
        )


@pytest.mark.parametrize("status", [401, 403, 500])
async def test_rejects_protected_or_unavailable_media(status: int) -> None:
    with pytest.raises(StreamAccessError):
        await verify_public_stream(
            "https://media.example/index.m3u8",
            transport=httpx.MockTransport(lambda _: httpx.Response(status)),
        )


@pytest.mark.parametrize("url", ["file:///tmp/test", "https://user:pass@media.example/test"])
async def test_rejects_unsupported_addresses(url: str) -> None:
    with pytest.raises(StreamAccessError):
        await public_get(url, manifest=True)


async def test_browser_cookie_cannot_make_protected_segment_pass() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert "cookie" not in request.headers
        if request.url.path.endswith(".m3u8"):
            return httpx.Response(
                200,
                text="#EXTM3U\n#EXTINF:5,\nsegment",
                headers={"set-cookie": "required=secret; Path=/"},
            )
        return httpx.Response(403)

    with pytest.raises(StreamAccessError):
        await verify_public_stream(
            "https://media.example/index.m3u8", transport=httpx.MockTransport(respond)
        )
