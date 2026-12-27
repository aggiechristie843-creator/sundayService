"""Publish local XMLTV changes and request a Jellyfin import at guide boundaries."""

import asyncio
import logging
from pathlib import Path
from urllib.parse import urlencode, urlsplit

import httpx

from sunday_service.service import Service

log = logging.getLogger(__name__)


async def update_guide_provider(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    target: Path,
    public_url: str,
    etag: str,
) -> None:
    """Give Jellyfin a fresh XMLTV cache key while retaining the provider and mappings."""
    endpoint = public_url.rstrip("/") + "/guide.xml"
    response = await client.get("/System/Configuration/livetv", headers=headers)
    response.raise_for_status()
    providers = response.json().get("ListingProviders", [])
    for provider in providers:
        path = provider.get("Path", "")
        if provider.get("Type") != "xmltv" or not (
            path in {str(target), str(target.resolve())}
            or urlsplit(path)._replace(query="", fragment="").geturl() == endpoint
        ):
            continue
        address = endpoint + "?" + urlencode({"revision": etag.strip('"')})
        if path != address:
            updated = {**provider, "Path": address}
            response = await client.post("/LiveTv/ListingProviders", headers=headers, json=updated)
            response.raise_for_status()
        return
    raise ValueError("The Sunday Service XMLTV provider is not configured in Jellyfin")


async def sync_guide(service: Service) -> None:
    settings = service.settings
    target = settings.jellyfin_guide_file
    key = settings.jellyfin_key_file
    if target is None or key is None:
        log.error("Jellyfin guide sync requires a guide file and API key file")
        return
    submitted = None
    async with httpx.AsyncClient(base_url=str(settings.jellyfin_url), trust_env=False) as client:
        while True:
            try:
                guide = service.render()
                if guide.guide_etag != submitted:
                    temporary = target.with_suffix(".xml.tmp")
                    temporary.write_bytes(guide.guide)
                    temporary.replace(target)
                    headers = {"Authorization": f'MediaBrowser Token="{key.read_text().strip()}"'}
                    if settings.public_url is not None:
                        await update_guide_provider(
                            client, headers, target, str(settings.public_url), guide.guide_etag
                        )
                    response = await client.get("/ScheduledTasks", headers=headers)
                    response.raise_for_status()
                    for task in response.json():
                        if task["Key"] == "RefreshGuide" and task["State"] == "Idle":
                            response = await client.post(
                                f"/ScheduledTasks/Running/{task['Id']}", headers=headers
                            )
                            response.raise_for_status()
                            submitted = guide.guide_etag
                            break
            except (OSError, ValueError, KeyError, httpx.HTTPError) as exc:
                log.warning("Retrying Jellyfin guide sync after %s", type(exc).__name__)
            await asyncio.sleep(15)
