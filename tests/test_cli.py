import runpy
from collections.abc import Iterator
from pathlib import Path

import pytest
import respx

from sunday_service import __version__, cli
from sunday_service.cli import main


def test_version_flag_prints_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_no_args_prints_help_and_succeeds(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 0
    assert "usage: sunday-service" in capsys.readouterr().out


def test_module_entry_point_runs_main(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["sunday-service"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_module("sunday_service", run_name="__main__")
    assert exc.value.code == 0
    assert "usage: sunday-service" in capsys.readouterr().out


def test_validate_succeeds_on_sample_data(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["validate"]) == 0
    assert "ok: 5 channels, 4 events" in capsys.readouterr().out


def test_validate_writes_files(tmp_path: Path) -> None:
    out = tmp_path / "out"
    assert main(["validate", "--write", str(out)]) == 0
    assert (out / "guide.xml").read_bytes().startswith(b"<?xml")
    assert (out / "channels.m3u").read_text().startswith("#EXTM3U")


def test_validate_reports_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "validate_guide", lambda _doc: ["broken"])
    assert main(["validate"]) == 1
    assert "guide.xml: broken" in capsys.readouterr().err


ESPN_FIXTURE = Path(__file__).parent / "fixtures" / "espn" / "nba-20261207.json"


@pytest.fixture
def espn_nba() -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False) as router:
        router.get(url__regex=r".*/basketball/nba/scoreboard").respond(
            200, content=ESPN_FIXTURE.read_bytes()
        )
        router.get(url__regex=r".*/hockey/nhl/scoreboard").respond(200, json={"events": []})
        yield router


def test_refresh_writes_real_guide(
    espn_nba: respx.MockRouter, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = main(
        [
            "refresh",
            "--league",
            "nba",
            "--league",
            "nhl",
            "--start",
            "2026-12-07",
            "--days",
            "1",
            "--out",
            str(tmp_path),
        ]
    )
    assert code == 0
    assert "wrote 4 NBA, NHL games over 1 days" in capsys.readouterr().out
    guide = (tmp_path / "guide.xml").read_text()
    # Three of the four games overlap, so they are spread across lanes rather than dropped.
    assert guide.count("<programme") == 4
    assert "Miami Heat at Indiana Pacers" in guide
    playlist = (tmp_path / "channels.m3u").read_text()
    assert playlist.count('tvg-id="sunday-service.nba-') == 8
    assert playlist.count('tvg-id="sunday-service.nhl-') == 8


def test_refresh_defaults_to_nba_today(
    espn_nba: respx.MockRouter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["-v", "refresh", "--days", "2"]) == 0
    assert espn_nba.calls.call_count == 2
    assert (tmp_path / "output" / "guide.xml").exists()


def test_refresh_reports_provider_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with respx.mock as router:
        router.get(url__regex=r".*/scoreboard").respond(404)
        assert main(["refresh", "--out", str(tmp_path), "--days", "1"]) == 1
    assert "HTTP 404" in capsys.readouterr().err
    assert not (tmp_path / "guide.xml").exists()


def test_refresh_rejects_bad_days(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["refresh", "--days", "0"]) == 2
    assert "at least 1" in capsys.readouterr().err


def test_refresh_rejects_bad_lanes(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["refresh", "--lanes", "0"]) == 2
    assert "between 1 and 32" in capsys.readouterr().err


def test_refresh_single_lane_drops_overlaps(espn_nba: respx.MockRouter, tmp_path: Path) -> None:
    args = ["refresh", "--start", "2026-12-07", "--days", "1", "--lanes", "1"]
    assert main([*args, "--out", str(tmp_path)]) == 0
    # Only the 7:00 PM game fits; the other three start before it ends.
    assert (tmp_path / "guide.xml").read_text().count("<programme") == 1


def test_refresh_refuses_to_write_invalid_output(
    espn_nba: respx.MockRouter,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "validate_guide", lambda _doc: ["broken"])
    assert main(["refresh", "--days", "1", "--out", str(tmp_path)]) == 1
    assert "invalid output: broken" in capsys.readouterr().err
    assert not (tmp_path / "guide.xml").exists()
