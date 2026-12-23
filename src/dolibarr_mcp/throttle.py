"""API request throttling with a fair wait-queue (FR-14).

The Dolibarr instance accepts a limited number of simultaneous API connections.
This module caps the MCP server's share and schedules waiting requests fairly:
CFS-style per-user virtual runtime, per-tool dynamic cost weight and aging, so
no user or tool starves. State lives at module level because a new
``DolibarrClient`` (and ``aiohttp.ClientSession``) is created per tool call.
"""

import asyncio
import contextvars
import time
from typing import Callable, Dict, List, Optional

# Tool name of the current tool call, set by the server in handle_call_tool()
# and read by the client at the _make_request choke point. None outside a call.
current_tool_name: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("current_tool_name", default=None)

BASE_COST = 1.0  # vruntime charged for one request of a tool with no recent usage.
AGING_RATE = 1.0  # vruntime units subtracted per second waited: bounded wait, no starvation.
EMA_DECAY = 0.9  # per-arrival decay of the per-tool usage-share EMA (self-balancing).


def current_user_key() -> str:
    """Fairness bucket of the current request: the OAuth ``sub`` claim, else ``anonymous``."""
    from . import oauth  # lazy: keeps the client importable without the OAuth stack

    return oauth.current_oauth_cache_key.get() or "anonymous"


class _Waiter:
    """One queued acquire() call; ``granted`` once the scheduler handed it a slot."""

    __slots__ = ("user_key", "tool_name", "enqueued_at", "seq", "event", "granted")

    def __init__(self, user_key: str, tool_name: str, enqueued_at: float, seq: int) -> None:
        self.user_key = user_key
        self.tool_name = tool_name
        self.enqueued_at = enqueued_at
        self.seq = seq
        self.event = asyncio.Event()
        self.granted = False


class ApiThrottle:
    """Fair wait-queue capping concurrent Dolibarr API requests (FR-14)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._max_concurrent = 0  # 0 = throttling disabled
        self._in_flight = 0
        self._waiters: List[_Waiter] = []
        self._vruntime: Dict[str, float] = {}
        self._tool_ema: Dict[str, float] = {}
        self._total_ema = 0.0
        self._seq = 0

    def configure(self, max_concurrent: int) -> None:
        """Set the concurrency cap; 0 disables throttling. Called per client from config."""
        self._max_concurrent = max(0, int(max_concurrent))

    def reset(self) -> None:
        """Drop all state (test hygiene: pytest-asyncio runs each test on a new event loop)."""
        self._max_concurrent = 0
        self._in_flight = 0
        self._waiters = []
        self._vruntime = {}
        self._tool_ema = {}
        self._total_ema = 0.0
        self._seq = 0

    async def acquire(self, user_key: str, tool_name: str) -> None:
        """Take a slot, queueing fairly when the cap is reached; requests are never rejected."""
        if self._max_concurrent <= 0:
            return  # throttling disabled
        self._seq += 1
        waiter = _Waiter(user_key, tool_name, self._clock(), self._seq)
        self._record_arrival(tool_name)
        self._waiters.append(waiter)
        self._schedule()
        try:
            await waiter.event.wait()
        except asyncio.CancelledError:
            if waiter.granted:
                # The slot was already counted for us: hand it back, don't leak it.
                self._in_flight -= 1
                self._schedule()
            else:
                self._waiters.remove(waiter)
            raise

    def release(self) -> None:
        """Release a slot taken by acquire(); a no-op when none is held (disabled mode)."""
        if self._max_concurrent <= 0 or self._in_flight <= 0:
            return
        self._in_flight -= 1
        self._schedule()

    def _schedule(self) -> None:
        """Grant free slots to the waiters with the lowest effective key (new arrivals queue)."""
        while self._waiters and self._in_flight < self._max_concurrent:
            now = self._clock()
            waiter = min(self._waiters, key=lambda w: (self._effective_key(w, now), w.seq))
            self._waiters.remove(waiter)
            waiter.granted = True
            self._in_flight += 1
            # A first-seen user starts at the current minimum vruntime.
            self._vruntime.setdefault(waiter.user_key, min(self._vruntime.values(), default=0.0))
            self._vruntime[waiter.user_key] += self._cost(waiter.tool_name)
            waiter.event.set()

    def _effective_key(self, waiter: _Waiter, now: float) -> float:
        """vruntime - AGING_RATE x waited_seconds: the longer a request waits, the higher its priority."""
        vruntime = self._vruntime.get(waiter.user_key)
        if vruntime is None:
            vruntime = min(self._vruntime.values(), default=0.0)
        return vruntime - AGING_RATE * (now - waiter.enqueued_at)

    def _record_arrival(self, tool_name: str) -> None:
        """Decaying counters tracking each tool's recent share of queue arrivals."""
        self._total_ema = self._total_ema * EMA_DECAY + 1.0
        self._tool_ema[tool_name] = self._tool_ema.get(tool_name, 0.0) * EMA_DECAY + 1.0

    def _cost(self, tool_name: str) -> float:
        """Request cost: BASE_COST x tool_weight, weight growing with the tool's recent arrival share."""
        if self._total_ema <= 0:
            return BASE_COST
        share = self._tool_ema.get(tool_name, 0.0) / self._total_ema
        return BASE_COST * (1.0 + share)


api_throttle = ApiThrottle()  # singleton: clients/sessions are per-call, throttle state is shared
