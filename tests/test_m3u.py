from pydantic import HttpUrl
from syrupy.assertion import SnapshotAssertion

from sunday_service.core.models import Channel
from sunday_service.output.m3u import DEFAULT_PLACEHOLDER_URL, build_playlist
from sunday_service.output.validate import validate_playlist


def test_sample_playlist_matches_snapshot(
    channels: list[Channel], snapshot: SnapshotAssertion
) -> None:
    assert build_playlist(channels, guide_url="http://sunday-service:8000/guide.xml") == snapshot


def test_sample_playlist_passes_validator(channels: list[Channel]) -> None:
    assert validate_playlist(build_playlist(channels)) == []


def test_mapped_stream_and_logo_are_used() -> None:
    channel = Channel(
        id="nba",
        name="NBA",
        logo_url=HttpUrl("https://example.com/nba.png"),
        stream_url=HttpUrl("http://hdhomerun.local:5004/auto/v7.1"),
    )
    lines = build_playlist([channel]).splitlines()
    assert lines == [
        "#EXTM3U",
        '#EXTINF:-1 tvg-id="nba" tvg-name="NBA" tvg-logo="https://example.com/nba.png" '
        'group-title="Sports",NBA',
        "http://hdhomerun.local:5004/auto/v7.1",
    ]


def test_guide_only_channel_uses_placeholder() -> None:
    playlist = build_playlist([Channel(id="nba", name="NBA")])
    assert playlist.splitlines()[-1] == DEFAULT_PLACEHOLDER_URL
    custom = build_playlist([Channel(id="nba", name="NBA")], placeholder_url="http://x/none")
    assert custom.splitlines()[-1] == "http://x/none"


def test_quotes_and_newlines_cannot_break_entries() -> None:
    channel = Channel(id="nba", name='The "Big"\nGame, Live', group='A "group"')
    lines = build_playlist([channel]).splitlines()
    assert len(lines) == 3
    assert "tvg-name=\"The 'Big' Game, Live\"" in lines[1]
    assert "group-title=\"A 'group'\"" in lines[1]
    assert lines[1].endswith(',The "Big" Game, Live')
