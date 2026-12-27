from pathlib import Path

import pytest

from sunday_service.config import ConfigError, Settings, load_settings
from sunday_service.core.models import League

EXAMPLE = Path(__file__).parent.parent / "config.example.yaml"


def test_defaults_without_a_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SUNDAY_SERVICE_CONFIG", raising=False)
    settings = load_settings()
    assert settings.leagues == list(League)
    assert settings.lanes == 8
    assert [c.id for c in settings.channels()] == [
        "sunday-service.nfl",
        "sunday-service.nba",
        "sunday-service.nhl",
        "sunday-service.mlb",
    ]


def test_example_config_is_valid() -> None:
    assert load_settings(EXAMPLE) == Settings()


def test_full_config(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        """
leagues: [nba, nhl]
lanes: 4
refresh_minutes: 30
public_url: http://sunday-service.local:8000
streams:
  nba-1: http://tuner.local/auto/v7.1
favorites:
  - id: new-york
    name: New York Teams
    teams: [nba.ny, nhl.nyr]
    stream_url: http://tuner.local/auto/v2.1
"""
    )
    settings = load_settings(path)
    channels = settings.channels()
    assert [c.id for c in channels] == [
        "sunday-service.nba",
        "sunday-service.nhl",
        "sunday-service.new-york",
    ]
    favorite = channels[-1]
    assert favorite.group == "Favorites"
    assert favorite.teams == frozenset({"nba.ny", "nhl.nyr"})
    assert str(settings.stream_for(favorite)) == "http://tuner.local/auto/v2.1"
    lane = channels[0].model_copy(update={"id": "sunday-service.nba-1"})
    assert str(settings.stream_for(lane)) == "http://tuner.local/auto/v7.1"
    assert settings.stream_for(channels[1]) is None


def test_env_var_points_at_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "c.yaml"
    path.write_text("leagues: [mlb]\n")
    monkeypatch.setenv("SUNDAY_SERVICE_CONFIG", str(path))
    assert load_settings().leagues == [League.MLB]


def test_empty_file_means_defaults(tmp_path: Path) -> None:
    path = tmp_path / "c.yaml"
    path.write_text("")
    assert load_settings(path) == Settings()


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("leagues: [nba\n", "not valid YAML"),
        ("- just\n- a list\n", "must contain a mapping"),
        ("leagues: [cricket]\n", "invalid settings"),
        ("refresh_minutes: 1\n", "invalid settings"),
        ("unknown_key: 1\n", "invalid settings"),
        ("leagues: []\n", "invalid settings"),
    ],
)
def test_bad_config_is_reported(tmp_path: Path, content: str, message: str) -> None:
    path = tmp_path / "c.yaml"
    path.write_text(content)
    with pytest.raises(ConfigError, match=message):
        load_settings(path)


def test_missing_file_is_reported(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read"):
        load_settings(tmp_path / "nope.yaml")
