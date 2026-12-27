"""Settings, loaded from a YAML file with environment-variable overrides."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, ValidationError, model_validator

from sunday_service.core.models import Channel, League, Slug
from sunday_service.output.m3u import DEFAULT_PLACEHOLDER_URL

CONFIG_ENV = "SUNDAY_SERVICE_CONFIG"


class ConfigError(ValueError):
    """The config file is missing, unreadable or invalid."""


class AutoSourceProfile(BaseModel):
    """An approved player/delivery pattern, never a copied game's stream address."""

    model_config = ConfigDict(extra="forbid")
    resolution_mode: Literal["browser", "embedded_hls"] = "browser"
    page_host: str = Field(min_length=1)
    player_frame_host: str = Field(min_length=1)
    playlist_host: str = Field(min_length=1)
    playlist_subdomains: bool = False
    preferred_playlist_host: str | None = Field(default=None, min_length=1)
    playlist_suffix: str = Field(default="/index.m3u8", min_length=1)
    master: bool = False
    delivery: Literal["redirect", "normalized_hls"] = "normalized_hls"


class FavoriteChannel(BaseModel):
    """A user-defined channel, for example one that follows your teams."""

    model_config = ConfigDict(extra="forbid")

    id: Slug
    name: str = Field(min_length=1)
    teams: list[str] = Field(default_factory=list)
    leagues: list[League] = Field(default_factory=list)
    stream_url: HttpUrl | None = None
    logo_url: HttpUrl | None = None
    lanes: int = Field(default=1, ge=1, le=32)

    def to_channel(self) -> Channel:
        return Channel(
            id=f"sunday-service.{self.id}",
            name=self.name,
            group="Favorites",
            teams=frozenset(self.teams),
            leagues=frozenset(self.leagues),
            stream_url=self.stream_url,
            logo_url=self.logo_url,
            lanes=self.lanes,
        )


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    leagues: list[League] = Field(default_factory=lambda: list(League), min_length=1)
    days: int = Field(default=7, ge=1, le=31, description="days ahead to fetch")
    standalone_source_ids: set[str] = Field(default_factory=set)
    jellyfin_url: HttpUrl | None = None
    jellyfin_key_file: Path | None = None
    jellyfin_guide_file: Path | None = None
    idle_channel_id: str | None = None
    guide_lead_minutes: int | None = Field(default=None, ge=0, le=1440)
    keep_past_hours: int = Field(default=12, ge=0, le=168, description="finished games to keep")
    lanes: int = Field(default=8, ge=1, le=32, description="numbered channels per league")
    refresh_minutes: int = Field(default=60, ge=5, le=1440)
    database: Path = Path("data/sunday-service.db")
    capture_registry: Path = Path("data/captured.json")
    source_listing_url: HttpUrl | None = None
    source_refresh_minutes: int = Field(default=15, ge=1, le=1440)
    auto_source_profile: AutoSourceProfile | None = None
    default_player_profile: AutoSourceProfile | None = None
    event_backup_sources: dict[Slug, list[Slug]] = Field(default_factory=dict)
    playback_timeout_seconds: int = Field(default=45, ge=1, le=120)
    public_url: HttpUrl | None = Field(
        default=None,
        description="URL Jellyfin uses to reach sunday-service, for url-tvg in the M3U",
    )
    placeholder_stream_url: str = DEFAULT_PLACEHOLDER_URL
    #: Stream URL per league channel lane, e.g. {"nba-1": "http://tuner/auto/v7.1"}.
    streams: dict[str, HttpUrl] = Field(default_factory=dict)
    favorites: list[FavoriteChannel] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_automatic_profile(self) -> Settings:
        if self.auto_source_profile is not None:
            if self.source_listing_url is None:
                raise ValueError("auto_source_profile requires source_listing_url")
            if self.auto_source_profile.page_host != self.source_listing_url.host:
                raise ValueError("automatic profile page_host must match the listing hostname")
            if League.NFL not in self.leagues:
                raise ValueError("automatic source preparation requires the NFL league")
        return self

    def channels(self) -> list[Channel]:
        """Channel definitions before lane expansion: one per league, then favorites."""
        league_channels = [
            Channel(
                id=f"sunday-service.{league.value}",
                name="Sunday Service | Game Day"
                if league == League.NFL
                else f"Sunday Service | {league.display_name}",
                leagues=frozenset({league}),
                lanes=self.lanes,
            )
            for league in self.leagues
        ]
        return [*league_channels, *(f.to_channel() for f in self.favorites)]

    def stream_for(self, channel: Channel) -> HttpUrl | None:
        """A configured stream for an expanded channel id like ``sunday-service.nba-1``."""
        return self.streams.get(channel.id.removeprefix("sunday-service."), channel.stream_url)


def load_settings(path: Path | None = None) -> Settings:
    """Load settings from ``path``, else ``$SUNDAY_SERVICE_CONFIG``, else defaults."""
    if path is None and os.environ.get(CONFIG_ENV):
        path = Path(os.environ[CONFIG_ENV])
    data: Any = {}
    if path is not None:
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except OSError as exc:
            raise ConfigError(f"cannot read {path}: {exc.strerror or exc}") from exc
        except yaml.YAMLError as exc:
            raise ConfigError(f"{path} is not valid YAML: {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError(f"{path} must contain a mapping of settings")
    try:
        return Settings.model_validate(data)
    except ValidationError as exc:
        where = f" in {path}" if path else ""
        raise ConfigError(f"invalid settings{where}:\n{exc}") from exc
