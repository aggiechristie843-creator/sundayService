"""FastAPI application.

All endpoints are async so every SQLite access happens on the event loop thread.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

from sunday_service import __version__
from sunday_service.automatic_sources import prepare_sources
from sunday_service.hls_adapter import AdapterError, HLSAdapter
from sunday_service.jellyfin_sync import sync_guide
from sunday_service.playback import (
    BrowserResolver,
    PlayerUnavailableError,
    ResolutionError,
    Resolver,
    Source,
    StreamPendingError,
    read_sources,
    stable_playlist,
)
from sunday_service.providers.listing import DiscoveredGame, NFLListingProvider, SourceDiscovery
from sunday_service.public_stream import StreamAccessError
from sunday_service.service import Service


def _conditional(request: Request, body: bytes, etag: str, media_type: str) -> Response:
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if etag in request.headers.get("if-none-match", ""):
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type=media_type, headers=headers)


def create_app(
    service: Service,
    *,
    background_refresh: bool = True,
    resolver: Resolver | None = None,
    discovery: SourceDiscovery | None = None,
    adapter: HLSAdapter | None = None,
) -> FastAPI:
    playback = resolver or BrowserResolver(timeout=service.settings.playback_timeout_seconds)
    normalized = adapter or HLSAdapter()
    if discovery is None and service.settings.source_listing_url:
        discovery = SourceDiscovery(
            NFLListingProvider(str(service.settings.source_listing_url)),
            service.settings.source_refresh_minutes * 60,
        )
    if discovery is not None:
        discovery.store = service.store
        if service.settings.source_listing_url:
            discovery.listing_key = str(service.settings.source_listing_url)
        discovery.restore()
        profile = service.settings.auto_source_profile
        if profile is not None:

            def prepare(games: list[DiscoveredGame]) -> None:
                prepare_sources(service.settings.capture_registry, games, profile, service.clock())

            discovery.on_discovered = prepare
            # A restored snapshot can prepare tomorrow's recipes even while the site is offline.
            if discovery.games:
                discovery.prepare()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        task = asyncio.create_task(service.run_forever()) if background_refresh else None
        source_task = (
            asyncio.create_task(discovery.run_forever())
            if background_refresh and discovery is not None
            else None
        )
        guide_task = (
            asyncio.create_task(sync_guide(service))
            if background_refresh and service.settings.jellyfin_url
            else None
        )
        try:
            yield
        finally:
            if guide_task is not None:
                guide_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await guide_task
            if source_task is not None:
                source_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await source_task
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            service.store.close()

    app = FastAPI(
        title="Sunday Service",
        version=__version__,
        description="Sports guide (XMLTV) and channel list (M3U) for Jellyfin.",
        lifespan=lifespan,
    )

    @app.get("/sunday-service-logo.png", include_in_schema=False)
    async def sunday_service_logo() -> FileResponse:
        return FileResponse(
            Path(__file__).resolve().parents[1] / "assets" / "sunday-service-logo.png"
        )

    @app.get("/guide.xml", summary="XMLTV guide")
    async def guide(request: Request) -> Response:
        rendered = service.render(str(request.base_url))
        return _conditional(request, rendered.guide, rendered.guide_etag, "application/xml")

    @app.get("/channels.m3u", summary="M3U channel list")
    async def channels(request: Request) -> Response:
        rendered = service.render(str(request.base_url))
        return _conditional(
            request, rendered.playlist.encode(), rendered.playlist_etag, "audio/x-mpegurl"
        )

    @app.get("/healthz", summary="Liveness and data freshness")
    async def healthz() -> JSONResponse:
        status = service.store.refresh_status()
        ok = any(s["succeeded_at"] for s in status.values())
        return JSONResponse({"ok": ok}, status_code=200 if ok else 503)

    def registered() -> list[Source]:
        return read_sources(service.settings.capture_registry)

    @app.get("/captured.m3u", summary="Captured games with stable playback URLs")
    async def captured(request: Request) -> Response:
        try:
            sources = registered()
        except (OSError, ValueError):
            return JSONResponse({"error": "Capture registry could not be read"}, status_code=503)
        public = str(service.settings.public_url or request.base_url)
        if service.settings.auto_source_profile is not None:
            # Keep the existing tuner URL, but give it stable channels that survive each new game.
            numbered = service.render(public).playlist
            standalone = service.settings.standalone_source_ids
            legacy = stable_playlist(
                [s for s in sources if not s.automatic and s.id in standalone],
                public,
            )
            body = numbered.rstrip() + "\n" + legacy.partition("\n")[2]
        else:
            body = stable_playlist(sources, public)
        return Response(
            body,
            media_type="audio/x-mpegurl",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/normalized/{token}/index.m3u8", include_in_schema=False)
    async def normalized_manifest(token: str) -> Response:
        try:
            body = await normalized.manifest(token)
        except KeyError:
            return JSONResponse({"error": "Playback session expired; tune again"}, status_code=404)
        except (AdapterError, StreamAccessError):
            return JSONResponse({"error": "Media conversion failed"}, status_code=502)
        return Response(
            body,
            media_type="application/vnd.apple.mpegurl",
            headers={"Cache-Control": "no-store", "Connection": "close"},
        )

    @app.get("/normalized/{token}/{key}.ts", include_in_schema=False)
    async def normalized_segment(token: str, key: str) -> Response:
        try:
            body = await normalized.segment(token, key)
        except KeyError:
            return JSONResponse({"error": "Unknown or expired media segment"}, status_code=404)
        except (AdapterError, StreamAccessError):
            return JSONResponse({"error": "Media conversion failed"}, status_code=502)
        return Response(
            body,
            media_type="video/mp2t",
            headers={"Cache-Control": "no-store", "Connection": "close"},
        )

    @app.get("/play/{channel_id}", summary="Resolve a fresh stream when playback starts")
    async def play(channel_id: str, request: Request) -> Response:
        channel = service.playback_channel(channel_id)
        if channel is not None:
            if channel.stream_url is not None:
                return RedirectResponse(
                    str(channel.stream_url), status_code=307, headers={"Cache-Control": "no-store"}
                )
            event = service.current_event(channel)
            if event is None:
                return JSONResponse(
                    {"error": "No game is currently scheduled on this channel"},
                    status_code=503,
                    headers={"Cache-Control": "no-store", "Retry-After": "30"},
                )
            pages = (
                service.store.matched_pages(discovery.listing_key, event.id) if discovery else []
            )
            backup_ids = service.settings.event_backup_sources.get(event.id, [])
            if len(pages) != 1 and not backup_ids:
                return JSONResponse(
                    {
                        "error": "Current game needs one confirmed source page; "
                        "review source associations"
                    },
                    status_code=503,
                    headers={"Cache-Control": "no-store", "Retry-After": "30"},
                )
        else:
            pages = []
            backup_ids = []
        try:
            sources = {source.id: source for source in registered()}
        except (OSError, ValueError):
            return JSONResponse({"error": "Capture registry could not be read"}, status_code=503)
        if channel is None:
            primary = sources.get(channel_id)
        elif len(pages) == 1:
            primary = next((s for s in sources.values() if s.page_url == pages[0].page_url), None)
        else:
            primary = None
        candidates = {primary.id: primary} if primary else {}
        for identifier in backup_ids:
            if identifier in sources:
                candidates.setdefault(identifier, sources[identifier])
        if not candidates:
            if channel is not None:
                return JSONResponse(
                    {"error": "Current game has no registered player recipe"},
                    status_code=503,
                    headers={"Cache-Control": "no-store", "Retry-After": "30"},
                )
            return JSONResponse({"error": "Unknown channel"}, status_code=404)
        failures = (AdapterError, ResolutionError, StreamAccessError, KeyError, TimeoutError)
        try:
            remaining = list(candidates.values())
            profile = service.settings.auto_source_profile
            if (
                primary is not None
                and primary.automatic
                and profile is not None
                and profile.preferred_playlist_host
                and primary.playlist_host != profile.preferred_playlist_host
            ):
                remaining.insert(
                    0,
                    primary.model_copy(
                        update={
                            "playlist_host": profile.preferred_playlist_host,
                            "playlist_subdomains": False,
                            "master": None,
                        }
                    ),
                )
            default = service.settings.default_player_profile
            if (
                primary is not None
                and primary.automatic
                and default is not None
                and urlsplit(str(primary.page_url)).hostname == default.page_host
            ):
                remaining.insert(
                    0,
                    primary.model_copy(
                        update={
                            "use_default_player": True,
                            "player_frame_host": default.player_frame_host,
                            "playlist_host": default.playlist_host,
                            "playlist_subdomains": default.playlist_subdomains,
                            "playlist_suffix": default.playlist_suffix,
                            "master": None,
                            "delivery": default.delivery,
                        }
                    ),
                )
            loop = asyncio.get_running_loop()
            deadline = loop.time() + service.settings.playback_timeout_seconds
            for index, source in enumerate(remaining):
                try:
                    budget = (deadline - loop.time()) / (len(remaining) - index)
                    async with asyncio.timeout(max(0, budget)):
                        if source.automatic and (
                            (
                                source.available_from is not None
                                and service.clock() < source.available_from
                            )
                            or (
                                source.available_until is not None
                                and service.clock() >= source.available_until
                            )
                        ):
                            raise StreamPendingError(
                                "No stream is scheduled for this source right now"
                            )
                        url = await playback.resolve(source)
                        if source.delivery == "normalized_hls":
                            token = normalized.create(url)
                            manifest = await normalized.manifest(token)
                            first = next(
                                (
                                    line
                                    for line in manifest.splitlines()
                                    if line and not line.startswith("#")
                                ),
                                None,
                            )
                            if first is None:
                                raise AdapterError("Playlist has no media segments")
                            await normalized.segment(token, first.removesuffix(".ts"))
                            public = str(service.settings.public_url or request.base_url).rstrip(
                                "/"
                            )
                            url = f"{public}/normalized/{token}/index.m3u8"
                        return RedirectResponse(
                            url, status_code=307, headers={"Cache-Control": "no-store"}
                        )
                except failures:
                    if index == len(remaining) - 1:
                        raise
        except (AdapterError, KeyError):
            return JSONResponse(
                {"code": "stream_format_unsupported", "error": "Media conversion failed"},
                status_code=502,
                headers={"Cache-Control": "no-store"},
            )
        except PlayerUnavailableError:
            return JSONResponse(
                {
                    "code": "provider_unavailable",
                    "error": "The approved provider has no player for this game yet.",
                },
                status_code=503,
                headers={"Cache-Control": "no-store", "Retry-After": "30"},
            )
        except StreamPendingError:
            return JSONResponse(
                {"code": "stream_pending", "error": "Stream not available yet. Try again later."},
                status_code=503,
                headers={"Cache-Control": "no-store", "Retry-After": "30"},
            )
        except (ResolutionError, TimeoutError):
            return JSONResponse(
                {"code": "player_failed", "error": "Player resolution failed"},
                status_code=502,
                headers={"Cache-Control": "no-store"},
            )
        except StreamAccessError:
            return JSONResponse(
                {
                    "code": "stream_not_public",
                    "error": "Stream could not be played independently of the browser",
                },
                status_code=502,
                headers={"Cache-Control": "no-store"},
            )
        raise AssertionError("Playback requires at least one candidate")

    @app.get("/api/status", summary="Refresh history and counts")
    async def api_status() -> dict[str, Any]:
        rendered = service.render()
        return {
            "version": __version__,
            "leagues": service.store.refresh_status(),
            "channels": rendered.channels,
            "events": rendered.events,
            "refresh_minutes": service.settings.refresh_minutes,
        }

    @app.get("/api/events", summary="Stored games")
    async def api_events() -> list[dict[str, Any]]:
        return [e.model_dump(mode="json") for e in service.store.events()]

    @app.get("/api/sources", summary="Discovered game pages and listing refresh status")
    async def api_sources() -> dict[str, Any]:
        return {
            "enabled": discovery is not None,
            "attempted_at": discovery.attempted_at if discovery else None,
            "succeeded_at": discovery.succeeded_at if discovery else None,
            "error": discovery.error if discovery else None,
            "automatic_preparation_enabled": service.settings.auto_source_profile is not None,
            "preparation_error": discovery.preparation_error if discovery else None,
            "games": [game.model_dump(mode="json") for game in discovery.games]
            if discovery
            else [],
        }

    @app.post("/api/refresh", summary="Refresh now")
    async def api_refresh() -> dict[str, str]:
        result = await service.refresh()
        if discovery is not None:
            await discovery.refresh()
        return result

    @app.get("/api/source-associations", summary="Source/event matches and review flags")
    async def api_source_associations() -> dict[str, Any]:
        rows = service.store.source_associations(discovery.listing_key) if discovery else []
        return {"sources": rows}

    return app
