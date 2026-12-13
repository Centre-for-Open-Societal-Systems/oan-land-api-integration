"""Rate pacing shared across Celery workers.

NRLAIS enforces its limit per API key by request *weight*: a parcel-data call
weighs its data-depth, so one depth-3 lookup costs 3 and a UPID miss followed by
an adjudication-id retry costs 6. Every worker process draws from the same
budget, so the counter lives in Redis (a fixed one-minute window keyed by
wall-clock minute - simple, needs no Lua, and cannot leak because the key
expires).

Without Redis (CLI runs) it degrades to an in-process pacer, which is correct
for a single process and merely optimistic for several.
"""

from __future__ import annotations

import logging
import random
import threading
import time

_logger = logging.getLogger(__name__)


class RateLimitTimeout(Exception):
    """No headroom within the caller's wait budget; try again later."""


class NullPacer:
    def acquire(self, weight, max_wait=None):
        return True


class LocalPacer:
    """In-process weight pacer: spreads `weight_per_minute` evenly."""

    def __init__(self, weight_per_minute):
        self._interval = 60.0 / weight_per_minute if weight_per_minute > 0 else 0.0
        self._lock = threading.Lock()
        self._next_at = 0.0

    def acquire(self, weight, max_wait=None):
        if self._interval <= 0:
            return True
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next_at)
            wait = start - now
            if max_wait is not None and wait > max_wait:
                return False
            self._next_at = start + self._interval * weight
        if wait > 0:
            time.sleep(wait)
        return True


class IntervalPacer:
    """Minimum gap between requests, shared across workers via Redis.

    NRLAIS rejects requests that arrive too close together (measured: 2s apart
    is clean, 1s apart loses half, back-to-back loses three quarters), and it
    reports that as 401. A per-minute cap is not enough on its own - it lets a
    whole minute's budget go out as one burst - so requests are handed
    individual time slots instead.

    The slot counter is a Redis float: each caller claims the next slot with an
    atomic INCRBYFLOAT and waits for it. If the counter has fallen behind (idle
    period, or a stale key) it is realigned to now.
    """

    def __init__(self, client, key, interval):
        self._redis = client
        self._key = key
        self._interval = interval

    def acquire(self, weight, max_wait=None):
        if self._interval <= 0:
            return True
        now = time.time()
        try:
            slot = float(self._redis.incrbyfloat(self._key, self._interval))
            self._redis.expire(self._key, 300)
        except Exception as exc:  # Redis blip must not stop the run
            _logger.warning("Interval pacer unavailable (%s); spacing locally", exc)
            time.sleep(self._interval)
            return True

        start = slot - self._interval
        if start < now - self._interval:      # behind schedule: realign
            self._redis.set(self._key, now + self._interval)
            start = now

        wait = start - now
        if wait <= 0:
            return True
        if max_wait is not None and wait > max_wait:
            return False
        time.sleep(wait)
        return True


class CompositePacer:
    """All constraints must allow the request."""

    def __init__(self, *pacers):
        self._pacers = [p for p in pacers if p is not None]

    def acquire(self, weight, max_wait=None):
        return all(p.acquire(weight, max_wait) for p in self._pacers)


class LocalIntervalPacer:
    """In-process minimum gap, for CLI runs with no Redis."""

    def __init__(self, interval):
        self._interval = interval
        self._lock = threading.Lock()
        self._next_at = 0.0

    def acquire(self, weight, max_wait=None):
        if self._interval <= 0:
            return True
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next_at)
            wait = start - now
            if max_wait is not None and wait > max_wait:
                return False
            self._next_at = start + self._interval
        if wait > 0:
            time.sleep(wait)
        return True


class RedisPacer:
    """Fixed-window weight counter shared by every worker on the same key."""

    def __init__(self, client, key_prefix, weight_per_minute):
        self._redis = client
        self._prefix = key_prefix
        self._budget = weight_per_minute

    def acquire(self, weight, max_wait=None):
        if self._budget <= 0:
            return True
        deadline = time.monotonic() + (max_wait if max_wait is not None else 3600)
        while True:
            now = time.time()
            key = f"{self._prefix}:{int(now // 60)}"
            used = self._redis.incrby(key, weight)
            if used == weight:
                self._redis.expire(key, 120)
            if used <= self._budget:
                return True
            # over budget: hand the weight back and wait out the window
            self._redis.decrby(key, weight)
            sleep_for = 60.0 - (now % 60.0) + random.uniform(0.05, 0.75)
            if time.monotonic() + sleep_for > deadline:
                return False
            time.sleep(sleep_for)


_PACER = None


def get_pacer(config):
    global _PACER
    if _PACER is not None:
        return _PACER

    budget = config.rate_limit_weight_per_minute
    interval = getattr(config, "min_request_interval", 0) or 0
    if budget <= 0 and interval <= 0:
        _PACER = NullPacer()
        return _PACER

    broker = config.broker_url or ""
    if broker.startswith("redis"):
        try:
            import redis

            client = redis.Redis.from_url(broker)
            client.ping()
            _PACER = CompositePacer(
                IntervalPacer(client, config.rate_limit_key + ":slot", interval)
                if interval > 0 else None,
                RedisPacer(client, config.rate_limit_key, budget) if budget > 0 else None,
            )
            _logger.info("Rate pacing via Redis: %s weight/min, %.1fs between requests",
                         budget, interval)
            return _PACER
        except Exception as exc:
            _logger.warning("Redis pacer unavailable (%s); using in-process pacing", exc)

    _PACER = CompositePacer(
        LocalIntervalPacer(interval) if interval > 0 else None,
        LocalPacer(budget) if budget > 0 else None,
    )
    return _PACER


def reset_pacer():
    """Test hook."""
    global _PACER
    _PACER = None
