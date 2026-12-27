from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from lxml import etree
from pydantic import HttpUrl
from syrupy.assertion import SnapshotAssertion

from sunday_service.core.models import Channel, Event, League
from sunday_service.output.validate import validate_guide
from sunday_service.output.xmltv import build_guide, format_time


def _find(doc: etree._Element, path: str) -> etree._Element:
    el = doc.find(path)
    assert el is not None, path
    return el


DTD_PATH = Path(__file__).parent / "fixtures" / "xmltv-subset.dtd"


def test_format_time_normalises_to_utc() -> None:
    eastern = timezone(timedelta(hours=-5))
    assert format_time(datetime(2026, 12, 6, 19, 30, tzinfo=eastern)) == "20261207003000 +0000"


def test_sample_guide_matches_snapshot(
    channels: list[Channel], events: list[Event], snapshot: SnapshotAssertion
) -> None:
    assert build_guide(channels, events).decode() == snapshot


def test_sample_guide_is_valid_against_dtd(channels: list[Channel], events: list[Event]) -> None:
    doc = etree.fromstring(build_guide(channels, events))
    dtd = etree.DTD(str(DTD_PATH))
    assert dtd.validate(doc), str(dtd.error_log)


def test_sample_guide_passes_validator(channels: list[Channel], events: list[Event]) -> None:
    assert validate_guide(build_guide(channels, events)) == []


def test_guide_includes_icons_and_escapes_text(event: Event) -> None:
    tricky = event.model_copy(update={"venue": "Garden & <Arena>"})
    channel = Channel(
        id="nba",
        name="NBA & Friends",
        logo_url=HttpUrl("https://example.com/nba.png"),
        leagues=frozenset({League.NBA}),
    )
    doc = etree.fromstring(build_guide([channel], [tricky]))
    assert doc.findtext("channel/display-name") == "NBA & Friends"
    assert _find(doc, "channel/icon").get("src") == "https://example.com/nba.png"
    assert "Garden & <Arena>" in (doc.findtext("programme/desc") or "")
    # Falls back to the home team's logo when the event has no artwork.
    assert _find(doc, "programme/icon").get("src") == "https://example.com/nyk.png"


def test_empty_guide_is_valid() -> None:
    guide = build_guide([], [])
    assert validate_guide(guide) == []
    assert b"<programme" not in guide


def test_output_is_deterministic(channels: list[Channel], events: list[Event]) -> None:
    assert build_guide(channels, events) == build_guide(channels, list(reversed(events)))


def test_times_are_utc(event: Event) -> None:
    channel = Channel(id="nba", name="NBA")
    doc = etree.fromstring(build_guide([channel], [event]))
    prog = _find(doc, "programme")
    assert prog.get("start") == format_time(datetime(2026, 12, 7, 0, 30, tzinfo=UTC))
    assert prog.get("stop") == "20261207030000 +0000"
