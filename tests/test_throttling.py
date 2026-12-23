"""Tests for FR-14: API request throttling with a fair wait-queue."""

# pylint: disable=protected-access,duplicate-code

import asyncio
from typing import List
from unittest.mock import AsyncMock, patch

import pytest

from dolibarr_mcp.config import Config
from dolibarr_mcp.dolibarr_client import DolibarrAPIError, DolibarrClient
from dolibarr_mcp.throttle import BASE_COST, ApiThrottle, api_throttle


class FakeClock:
    """Deterministic manual clock for throttle tests."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def _reset_shared_throttle():
    """The module-level singleton must not leak state between tests (new event loop per test)."""
    api_throttle.reset()
    yield
    api_throttle.reset()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def throttle(clock: FakeClock) -> ApiThrottle:
    return ApiThrottle(clock=clock)


async def _settle() -> None:
    """Let all pending tasks run up to their next suspension point."""
    for _ in range(20):
        await asyncio.sleep(0)


# --- Concurrency cap ---


@pytest.mark.asyncio
async def test_cap_never_exceeded(throttle: ApiThrottle) -> None:
    throttle.configure(2)
    gate = asyncio.Event()
    in_flight = 0
    max_seen = 0

    async def worker() -> None:
        nonlocal in_flight, max_seen
        await throttle.acquire("user", "tool")
        in_flight += 1
        max_seen = max(max_seen, in_flight)
        await gate.wait()  # hold the slot until the test opens the gate
        in_flight -= 1
        throttle.release()

    tasks = [asyncio.create_task(worker()) for _ in range(5)]
    await _settle()
    assert max_seen == 2  # only 2 slots granted, the other 3 workers queue
    assert len(throttle._waiters) == 3
    gate.set()
    await asyncio.gather(*tasks)  # nobody is rejected, all 5 complete
    assert throttle._in_flight == 0


@pytest.mark.asyncio
async def test_disabled_mode_never_waits(throttle: ApiThrottle) -> None:
    throttle.configure(0)

    async def worker() -> None:
        await throttle.acquire("user", "tool")
        throttle.release()

    await asyncio.wait_for(asyncio.gather(*[worker() for _ in range(10)]), timeout=1)
    assert throttle._in_flight == 0
    assert throttle._waiters == []


# --- Per-user fairness ---


@pytest.mark.asyncio
async def test_flooding_user_does_not_starve_other(throttle: ApiThrottle) -> None:
    throttle.configure(1)
    # "idle" stays near the minimum vruntime; "flooder" accumulates a high one.
    await throttle.acquire("idle", "tool")
    throttle.release()
    for _ in range(5):
        await throttle.acquire("flooder", "tool")
        throttle.release()
    assert throttle._vruntime["flooder"] > throttle._vruntime["idle"]

    order: List[str] = []

    async def worker(name: str, user: str) -> None:
        await throttle.acquire(user, "tool")
        order.append(name)
        throttle.release()

    await throttle.acquire("holder", "tool")  # occupy the only slot
    tasks = [
        asyncio.create_task(worker("F1", "flooder")),
        asyncio.create_task(worker("F2", "flooder")),
        asyncio.create_task(worker("B", "newcomer")),
    ]
    await _settle()
    assert len(throttle._waiters) == 3
    throttle.release()
    await asyncio.gather(*tasks)
    # The newcomer arrived last but starts at the minimum vruntime, so it is
    # served before the flooder's queued requests: flooding does not starve.
    assert order == ["B", "F1", "F2"]


# --- Per-tool dynamic cost weight ---


@pytest.mark.asyncio
async def test_tool_weight_grows_with_recent_usage_share(throttle: ApiThrottle) -> None:
    throttle.configure(1)
    assert throttle._cost("fresh") == BASE_COST  # no recorded arrivals yet
    for _ in range(20):
        await throttle.acquire("user", "busy")
        throttle.release()
    assert throttle._cost("busy") > throttle._cost("fresh")

    # ...and a busy-tool request charges more vruntime than a fresh-tool one.
    before = throttle._vruntime["user"]
    await throttle.acquire("user", "busy")
    throttle.release()
    busy_delta = throttle._vruntime["user"] - before
    before = throttle._vruntime["user"]
    await throttle.acquire("user", "fresh")
    throttle.release()
    fresh_delta = throttle._vruntime["user"] - before
    assert busy_delta > fresh_delta > 0


# --- Aging ---


@pytest.mark.asyncio
async def test_aging_old_low_priority_waiter_beats_fresh_one(throttle: ApiThrottle, clock: FakeClock) -> None:
    throttle.configure(1)
    await throttle.acquire("light", "tool")
    throttle.release()
    for _ in range(5):
        await throttle.acquire("heavy", "tool")
        throttle.release()
    # Without aging, "light" (lower vruntime) would always win the schedule.
    assert throttle._vruntime["heavy"] > throttle._vruntime["light"]

    order: List[str] = []

    async def worker(name: str, user: str) -> None:
        await throttle.acquire(user, "tool")
        order.append(name)
        throttle.release()

    await throttle.acquire("holder", "tool")  # occupy the only slot
    t_heavy = asyncio.create_task(worker("heavy", "heavy"))
    await _settle()
    clock.advance(100.0)  # the old waiter ages while a fresh one arrives
    t_light = asyncio.create_task(worker("light", "light"))
    await _settle()
    throttle.release()
    await asyncio.gather(t_heavy, t_light)
    assert order == ["heavy", "light"]


# --- Cancellation ---


@pytest.mark.asyncio
async def test_cancelled_waiter_is_removed_and_cancellation_reraised(throttle: ApiThrottle) -> None:
    throttle.configure(1)
    await throttle.acquire("holder", "tool")  # hold the only slot

    async def waiter() -> None:
        await throttle.acquire("waiter", "tool")

    task = asyncio.create_task(waiter())
    await _settle()
    assert len(throttle._waiters) == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert throttle._waiters == []
    throttle.release()
    assert throttle._in_flight == 0
    # The queue still works: a new arrival is granted immediately.
    await throttle.acquire("next", "tool")
    throttle.release()
    assert throttle._in_flight == 0


@pytest.mark.asyncio
async def test_cancellation_after_grant_hands_slot_back(throttle: ApiThrottle) -> None:
    throttle.configure(1)
    await throttle.acquire("holder", "tool")

    async def waiter() -> None:
        await throttle.acquire("waiter", "tool")

    task = asyncio.create_task(waiter())
    await _settle()
    throttle.release()  # grants the waiter its slot...
    task.cancel()  # ...before the waiter task resumes: the slot must not leak
    with pytest.raises(asyncio.CancelledError):
        await task
    assert throttle._in_flight == 0
    await throttle.acquire("next", "tool")  # immediately grantable again
    throttle.release()


# --- Config ---


def test_config_default_cap() -> None:
    config = Config(dolibarr_url="https://test.dolibarr.com", dolibarr_api_key="key")
    assert config.mcp_api_max_concurrent == 50


def test_config_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_API_MAX_CONCURRENT", "7")
    config = Config(dolibarr_url="https://test.dolibarr.com", dolibarr_api_key="key")
    assert config.mcp_api_max_concurrent == 7


def test_config_negative_rejected() -> None:
    with pytest.raises(ValueError, match="MCP_API_MAX_CONCURRENT"):
        Config(dolibarr_url="https://test.dolibarr.com", dolibarr_api_key="key", mcp_api_max_concurrent=-1)


# --- Client wiring: slot released after every attempt ---


@pytest.mark.asyncio
@patch("aiohttp.ClientSession.request")
async def test_make_request_releases_slot_on_success(mock_request: AsyncMock) -> None:
    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.text.return_value = '{"ok": true}'
    mock_request.return_value.__aenter__.return_value = mock_response

    config = Config(dolibarr_url="https://test.dolibarr.com", dolibarr_api_key="key", mcp_api_max_concurrent=3)
    async with DolibarrClient(config) as client:
        assert api_throttle._max_concurrent == 3  # client configured the singleton
        result = await client.request("GET", "users")
    assert result == {"ok": True}
    assert api_throttle._in_flight == 0
    assert api_throttle._waiters == []


@pytest.mark.asyncio
@patch("aiohttp.ClientSession.request")
async def test_make_request_releases_slot_on_api_error(mock_request: AsyncMock) -> None:
    mock_response = AsyncMock()
    mock_response.status = 500
    mock_response.reason = "Internal Server Error"
    mock_response.text.return_value = '{"error": {"message": "boom"}}'
    mock_request.return_value.__aenter__.return_value = mock_response

    config = Config(dolibarr_url="https://test.dolibarr.com", dolibarr_api_key="key")
    async with DolibarrClient(config) as client:
        with pytest.raises(DolibarrAPIError):
            await client.request("GET", "users")
    assert api_throttle._in_flight == 0
    assert api_throttle._waiters == []
