"""The pacer must SPACE requests, not just cap them per minute.

NRLAIS rejects requests arriving closer together than ~2s (measured: 2s clean,
1s loses half, back-to-back loses three quarters) and reports it as 401. A
per-minute cap alone lets the whole budget go out as one burst, which is what
produced the 401 storm in production.
"""

import time
import types

import redis as redis_lib

from common import REDIS_PORT

import pacer
from pacer import get_pacer, reset_pacer


def make_config(interval, budget=600):
    return types.SimpleNamespace(
        rate_limit_weight_per_minute=budget,
        rate_limit_key=f"test:pacer:{time.time()}",
        min_request_interval=interval,
        broker_url=f"redis://127.0.0.1:{REDIS_PORT}/0",
    )


def stamps(p, n, weight=2):
    out = []
    for _ in range(n):
        p.acquire(weight)
        out.append(time.monotonic())
    return [round(b - a, 2) for a, b in zip(out, out[1:])]


print("--- without an interval, requests burst (the old behaviour) ---")
reset_pacer()
gaps = stamps(get_pacer(make_config(0)), 6)
assert max(gaps) < 0.1, gaps
print("OK  reproduced the burst:", gaps)

print("--- with an interval, requests are spaced ---")
reset_pacer()
gaps = stamps(get_pacer(make_config(0.5)), 6)
assert min(gaps) >= 0.45, gaps
assert max(gaps) < 0.8, gaps
print("OK  evenly spaced:", gaps)

print("--- spacing is shared across processes via Redis ---")
reset_pacer()
key = f"test:pacer:shared:{time.time()}"
cfg = types.SimpleNamespace(rate_limit_weight_per_minute=600, rate_limit_key=key,
                            min_request_interval=0.5,
                            broker_url=f"redis://127.0.0.1:{REDIS_PORT}/0")
a = pacer.get_pacer(cfg)
reset_pacer()
b = pacer.get_pacer(cfg)          # a second "worker" on the same key
started = time.monotonic()
for p in (a, b, a, b):
    p.acquire(2)
elapsed = time.monotonic() - started
assert elapsed >= 1.4, f"two workers ignored each other's slots ({elapsed:.2f}s)"
print(f"OK  4 requests across 2 workers took {elapsed:.2f}s (>= 3 x 0.5s)")

print("--- the per-minute cap still applies ---")
reset_pacer()
p = get_pacer(make_config(0.01, budget=6))
assert p.acquire(2) and p.acquire(2) and p.acquire(2)     # 6 weight spent
# max_wait=0: any wait at all must be refused. (max_wait=1 was flaky - if the
# minute boundary happened to be <1s away the pacer could legitimately wait it
# out and succeed.)
assert p.acquire(2, max_wait=0) is False, "budget exhausted, should refuse"
print("OK  weight budget enforced on top of spacing")

print("\npacer spacing passed")
