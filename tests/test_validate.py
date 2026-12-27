import pytest

from sunday_service.output.validate import validate_guide, validate_playlist

CHANNEL = '<channel id="c"><display-name>C</display-name></channel>'


def _guide(body: str) -> bytes:
    return f"<tv>{body}</tv>".encode()


def _prog(
    start: str = "20261206180000 +0000",
    stop: str = "20261206200000 +0000",
    channel: str = "c",
    title: str = "<title>Game</title>",
) -> str:
    return f'<programme start="{start}" stop="{stop}" channel="{channel}">{title}</programme>'


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        (b"<tv>", "not well-formed"),
        (b"<guide/>", "expected <tv>"),
        (_guide("<channel/>"), "channel without an id"),
        (_guide(CHANNEL + CHANNEL), "duplicate channel id"),
        (_guide('<channel id="c"/>'), "has no display-name"),
        (_guide(CHANNEL + _prog(channel="x")), "unknown channel"),
        (_guide(CHANNEL + _prog(start="tomorrow")), "malformed start"),
        (_guide(CHANNEL + _prog(stop="")), "malformed stop"),
        (_guide(CHANNEL + _prog(stop="20261206170000 +0000")), "stops before it starts"),
        (
            _guide(
                CHANNEL + _prog() + _prog(start="20261206190000 +0000", stop="20261206210000 +0000")
            ),
            "overlaps",
        ),
        (_guide(CHANNEL + _prog(title="")), "has no title"),
    ],
)
def test_validate_guide_reports_problems(document: bytes, expected: str) -> None:
    errors = validate_guide(document)
    assert any(expected in e for e in errors), errors


def test_validate_guide_accepts_good_document() -> None:
    assert validate_guide(_guide(CHANNEL + _prog())) == []


@pytest.mark.parametrize(
    ("playlist", "expected"),
    [
        ("", "must start with #EXTM3U"),
        ("#EXTM3U\nhttp://x\n", "expected #EXTINF"),
        ('#EXTM3U\n#EXTINF:-1 tvg-name="a",A\nhttp://x\n', "no tvg-id"),
        ('#EXTM3U\n#EXTINF:-1 tvg-id="a",A\n', "no stream URL"),
    ],
)
def test_validate_playlist_reports_problems(playlist: str, expected: str) -> None:
    errors = validate_playlist(playlist)
    assert any(expected in e for e in errors), errors
