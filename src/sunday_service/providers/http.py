"""Shared HTTP plumbing: a polite client, a rate limiter and retrying JSON fetches."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from typing import Any

import httpx
from tenacity import (
    AsyncRetrying,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from sunday_service import __version__
from sunday_service.providers.base import ProviderError

USER_AGENT = f"sunday-service/{__version__}"
DEFAULT_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})


def make_client(**kwargs: Any) -> httpx.AsyncClient:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    headers.update(kwargs.pop("headers", {}))
    return httpx.AsyncClient(headers=headers, timeout=DEFAULT_TIMEOUT, **kwargs)


class RateLimiter:
    """Allows at most one request every ``min_interval`` seconds, across tasks."""

    def __init__(self, min_interval: float) -> None:
        self.min_interval = min_interval
        self._lock = asyncio.Lock()
        self._last = float("-inf")

    async def wait(self) -> None:
        async with self._lock:
            delay = self._last + self.min_interval - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self._last = time.monotonic()


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRY_STATUSES
    return isinstance(exc, httpx.TransportError)


async def get_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: Mapping[str, str] | None = None,
    limiter: RateLimiter | None = None,
    attempts: int = 3,
    backoff: float = 0.5,
    max_wait: float = 8.0,
) -> Any:
    """GET ``url`` and decode JSON, retrying timeouts, 429s and 5xx with backoff."""
    retrying = AsyncRetrying(
        retry=retry_if_exception(_is_retryable),
        stop=stop_after_attempt(attempts),
        wait=wait_exponential_jitter(multiplier=backoff, max=max_wait, jitter=backoff),
        reraise=True,
    )
    try:
        async for attempt in retrying:
            with attempt:
                if limiter is not None:
                    await limiter.wait()
                response = await client.get(url, params=params)
                response.raise_for_status()
                return response.json()
    except httpx.HTTPStatusError as exc:
        raise ProviderError(f"{url} returned HTTP {exc.response.status_code}") from exc
    except httpx.TransportError as exc:
        raise ProviderError(f"{url} failed: {exc!r}") from exc
    except ValueError as exc:
        raise ProviderError(f"{url} did not return valid JSON") from exc
    raise AssertionError("unreachable")  # pragma: no cover
