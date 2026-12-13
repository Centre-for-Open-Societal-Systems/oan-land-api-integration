"""How the client reacts to 401s.

NRLAIS answers 401 intermittently for requests it also serves correctly,
so a single 401 must never abort a run or disable an identifier. Only a
sustained streak counts as a real permission boundary.
"""

import types

from common import STUB_URL

import nrlais
from nrlais import AuthError, NrlaisClient


def make_config(api_key, identifiers=("upid", "adjudication-id"), threshold=10):
    return types.SimpleNamespace(
        nrlais_base_url=f"{STUB_URL}/pub-api/v1", nrlais_parcel_path="/parcel-data",
        nrlais_api_key=api_key, identifiers=list(identifiers), data_depth=3,
        http_timeout=10, http_retries=1, rate_limit_max_wait=5,
        rate_limit_weight_per_minute=0, broker_url="", rate_limit_key="test",
        auth_failure_threshold=threshold,
    )


print("--- a single 401 is transient, not fatal ---")
client = NrlaisClient(make_config("upid-only-key"))

result = client.fetch_parcel("U-DIRECT")
assert result.outcome == nrlais.FOUND and result.matched_by == "upid", result
print("OK  permitted lookups still succeed")

result = client.fetch_parcel("A-FALLBACK")          # upid 404s, adjudication-id 401s
assert result.outcome == nrlais.ERROR, result
assert "consecutive auth failures" in result.reason, result.reason
assert not client._forbidden, "one 401 must not disable an identifier"
print("OK  one 401 -> transient error, land_id stays pending:", result.reason)

print("--- a sustained streak is a real boundary ---")
client = NrlaisClient(make_config("upid-only-key", threshold=3))
outcomes = [client.fetch_parcel("A-FALLBACK").outcome for _ in range(3)]
assert outcomes == [nrlais.ERROR, nrlais.ERROR, nrlais.NOT_FOUND], outcomes
assert client._forbidden == {"adjudication-id"}, client._forbidden
result = client.fetch_parcel("A-FALLBACK")
assert result.identifier == "upid", "the dropped identifier must not be called again"
print("OK  adjudication-id dropped only after 3 consecutive 401s")

print("--- a genuinely bad key still aborts, once the streak proves it ---")
strict = NrlaisClient(make_config("wrong-key", threshold=3))
seen = []
for _ in range(3):
    try:
        strict.fetch_parcel("U-DIRECT")
        seen.append("transient")
    except AuthError:
        seen.append("auth")
assert seen == ["transient", "transient", "auth"], seen
print("OK  transient twice, then AuthError at the threshold")

print("--- an intermittently-401ing deployment rides through on retry ---")
flaky = NrlaisClient(make_config("flaky-key"))
flaky.retries = 3
result = flaky.fetch_parcel("U-DIRECT")
assert result.outcome == nrlais.FOUND, result
assert not flaky._forbidden, flaky._forbidden
print("OK  spurious 401 retried within the same lookup")

print("--- retries are fast for 401s, not exponentially backed off ---")
import time
noisy = NrlaisClient(make_config("very-flaky-key"))
noisy.retries = 6
noisy.auth_retry_delay = 0.05
started = time.monotonic()
result = noisy.fetch_parcel("U-DIRECT")
elapsed = time.monotonic() - started
assert result.outcome == nrlais.FOUND, result
assert elapsed < 2, f"6 attempts took {elapsed:.1f}s - backoff is not fixed-delay"
print(f"OK  rode through a 75%-failure deployment in {elapsed:.2f}s")

print("--- explicit LAND_SVC_IDENTIFIERS=upid never calls adjudication-id ---")
upid_only = NrlaisClient(make_config("upid-only-key", identifiers=("upid",)))
result = upid_only.fetch_parcel("A-FALLBACK")
assert result.outcome == nrlais.NOT_FOUND and result.identifier == "upid", result
assert not upid_only._forbidden, "no 401 should have been provoked at all"
print("OK  single-identifier config makes one request per land_id")

print("\n401 handling passed")
