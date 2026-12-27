import asyncio
import time

import httpx

from sunday_service.providers.http import USER_AGENT, RateLimiter, make_client


async def test_rate_limiter_spaces_requests() -> None:
    limiter = RateLimiter(0.05)
    started = time.monotonic()
    await asyncio.gather(*(limiter.wait() for _ in range(3)))
    # The first call is immediate, the next two wait one interval each.
    assert time.monotonic() - started >= 0.09


async def test_rate_limiter_zero_interval_never_waits() -> None:
    limiter = RateLimiter(0)
    started = time.monotonic()
    for _ in range(50):
        await limiter.wait()
    assert time.monotonic() - started < 0.05


async def test_client_identifies_itself() -> None:
    async with make_client(headers={"X-Extra": "1"}) as client:
        assert client.headers["user-agent"] == USER_AGENT
        assert client.headers["x-extra"] == "1"
        assert isinstance(client.timeout, httpx.Timeout)
