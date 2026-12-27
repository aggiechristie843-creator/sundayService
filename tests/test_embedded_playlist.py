import httpx
import pytest
from pydantic import HttpUrl

from sunday_service.embedded_playlist import resolve_embedded_playlist
from sunday_service.playback import Source
from sunday_service.public_stream import StreamAccessError

PAGE = "https://games.example/live/nfl/game"
FRAME = "https://player.example/new-stream-embed/123?x=1"
MASTER = "https://config.example/playlist/123/load-playlist"
HIGH = "https://cdn.example/playlist/123/high"
LOW = "https://cdn.example/playlist/123/low"


def source() -> Source:
    return Source(
        id="game.test",
        title="A vs B",
        page_url=HttpUrl(PAGE),
        resolution_mode="embedded_hls",
        player_frame_host="player.example",
        playlist_host="config.example",
        playlist_suffix="/load-playlist",
        delivery="normalized_hls",
    )


def responder(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    assert not request.headers.get("cookie")
    if url == PAGE:
        return httpx.Response(
            200,
            text=f'<iframe id="cx-iframe" src="{FRAME}"></iframe>',
            headers={"set-cookie": "secret=page"},
        )
    if url == FRAME:
        return httpx.Response(
            200, text=f'const SOURCE = "{MASTER}";', headers={"set-cookie": "secret=player"}
        )
    if url == MASTER:
        assert request.headers["referer"] == "https://player.example/"
        return httpx.Response(
            200,
            text=f"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100\n{LOW}\n#EXT-X-STREAM-INF:BANDWIDTH=200\n{HIGH}\n",
        )
    assert "referer" not in request.headers
    if url in {HIGH, LOW}:
        return httpx.Response(200, text="#EXTM3U\n#EXTINF:6,\nsegment.txt\n")
    if url == "https://cdn.example/playlist/123/segment.txt":
        return httpx.Response(200, content=b"G")
    raise AssertionError(url)


async def test_resolves_fresh_configuration_and_checks_media_without_browser_credentials() -> None:
    transport = httpx.MockTransport(responder)
    assert await resolve_embedded_playlist(source(), transport=transport) == HIGH


async def test_uses_lower_variant_when_high_variant_is_unavailable() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url) == HIGH:
            return httpx.Response(403)
        return responder(request)

    assert await resolve_embedded_playlist(source(), transport=httpx.MockTransport(respond)) == LOW


@pytest.mark.parametrize(
    "kind", ["frame", "master", "ambiguous", "script-only", "denied", "not-hls", "no-variants"]
)
async def test_rejects_changed_or_unapproved_player_configuration(kind: str) -> None:
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen.append(url)
        if url == PAGE and kind == "frame":
            return httpx.Response(
                200, text='<iframe id="cx-iframe" src="https://ad.example/player"></iframe>'
            )
        if url == FRAME:
            if kind == "master":
                return httpx.Response(
                    200, text='const SOURCE = "https://ad.example/load-playlist";'
                )
            if kind == "ambiguous":
                return httpx.Response(
                    200,
                    text=f'const SOURCE = "{MASTER}"; const SOURCE = "https://config.example/other/load-playlist";',
                )
            if kind == "script-only":
                return httpx.Response(200, text="const SOURCE = calculateAddress();")
        if url == MASTER:
            if kind == "denied":
                return httpx.Response(403)
            if kind == "not-hls":
                return httpx.Response(200, text="<html>error</html>")
            if kind == "no-variants":
                return httpx.Response(200, text="#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100\n")
        return responder(request)

    with pytest.raises(StreamAccessError):
        await resolve_embedded_playlist(source(), transport=httpx.MockTransport(respond))
    assert not any("ad.example" in url for url in seen)


async def test_unpublished_player_is_reported_as_temporarily_unavailable() -> None:
    from sunday_service.playback import PlayerUnavailableError

    def respond(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == PAGE
        return httpx.Response(200, text="<h1>A vs B</h1>")

    with pytest.raises(PlayerUnavailableError):
        await resolve_embedded_playlist(source(), transport=httpx.MockTransport(respond))
