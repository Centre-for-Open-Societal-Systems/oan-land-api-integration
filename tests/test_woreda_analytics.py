"""Woreda scoping (LAND_SVC_WOREDA) and the stored analytics snapshot."""

import json
import os
import time

import seed
from common import ENV, STUB_URL, cli, q

import urllib.request
urllib.request.urlopen(f"{STUB_URL}/__reset?after=99").read()


def run(woreda=None):
    """Fresh databases, then enqueue + run with the given woreda scope."""
    seed.recreate_databases()
    seed.seed_registry()
    env = dict(ENV)
    if woreda:
        env["LAND_SVC_WOREDA"] = woreda
    else:
        env.pop("LAND_SVC_WOREDA", None)
    saved = dict(ENV)
    ENV.clear(); ENV.update(env)
    try:
        cli("init-db")
        out = cli("enqueue")
        cli("run", "--limit", "100")
    finally:
        ENV.clear(); ENV.update(saved)
    return out


print("--- no woreda set: every woreda is in scope ---")
run()
land_ids = {r["land_id"] for r in q("land_api_service_db", "SELECT land_id FROM land_lookup_queue")}
assert len(land_ids) == 8, sorted(land_ids)
print("OK  8 land IDs queued across both woredas")

print("--- scoped by woreda code ---")
run("ET040505")                       # partners 1,2,3 only
scoped = {r["land_id"] for r in q("land_api_service_db", "SELECT land_id FROM land_lookup_queue")}
assert scoped == {"U-DIRECT", "A-FALLBACK"}, sorted(scoped)
print("OK  only that woreda's land IDs queued:", sorted(scoped))

touched = q("odoo_test", """
    SELECT l.id, l.integration_status FROM g2p_land_information l
     JOIN res_partner p ON p.id = l.partner_id WHERE p.woreda = 2""")
assert all(r["integration_status"] in (None, "invalid") for r in touched), touched
assert not any(r["integration_status"] == "valid" for r in touched)
print("OK  out-of-scope records were never enriched")

print("--- scoped by woreda name ---")
run("Dendi")
by_name = {r["land_id"] for r in q("land_api_service_db", "SELECT land_id FROM land_lookup_queue")}
assert "U-DIRECT" not in by_name and len(by_name) == 6, sorted(by_name)
print("OK  name matches as well as code:", len(by_name), "land IDs")

print("--- an unknown woreda scopes to nothing ---")
run("NO-SUCH-WOREDA")
empty = q("land_api_service_db", "SELECT count(*) n FROM land_lookup_queue")[0]["n"]
assert empty == 0, empty
print("OK  nothing queued")

print("--- analytics snapshot ---")
run()
os.environ.update({k: v for k, v in ENV.items() if k.startswith("LAND_SVC_")})
os.environ.pop("LAND_SVC_WOREDA", None)

out = cli("analytics")
payload = json.loads(out.stdout[out.stdout.index("{"):])
assert payload["total"] == 8 and payload["done"] == 8, payload
assert payload["by_state"]["valid"] == 4
assert "took_ms" in payload
stored = q("land_api_service_db", "SELECT count(*) n FROM land_lookup_analytics")[0]["n"]
assert stored >= 1, stored
print(f"OK  snapshot stored, computed in {payload['took_ms']}ms")

import api                                        # after env is set
from fastapi.testclient import TestClient
client = TestClient(api.app)

print("--- the API serves the snapshot, not a live aggregate ---")
first = client.get("/api/stats").json()
assert first["by_state"]["valid"] == 4
assert first["stale"] is False, "should have been served from the stored snapshot"
assert first["prefixes"], "prefixes travel in the same payload"

started = time.monotonic()
for _ in range(20):
    client.get("/api/stats")
per_call = (time.monotonic() - started) / 20 * 1000
print(f"OK  {per_call:.1f}ms per /api/stats call from the snapshot")

print("--- /api/prefixes reads the same snapshot ---")
pref = client.get("/api/prefixes").json()["rows"]
assert pref == first["prefixes"][:len(pref)], "prefixes must not be recomputed separately"
print("OK  no extra aggregate query")

print("--- ?fresh=1 recomputes ---")
fresh = client.get("/api/stats?fresh=1").json()
assert fresh["stale"] is True and fresh["by_state"] == first["by_state"]
print("OK  fresh=1 bypasses the snapshot")

print("--- /api/config reports the scope ---")
cfg = client.get("/api/config").json()
assert cfg["woreda"] == [] and "identifiers" in cfg
print("OK  config endpoint:", cfg["woreda"] or "all woredas")

print("--- /api/history ---")
client.get("/api/stats?fresh=1")
rows = client.get("/api/history").json()["rows"]
assert len(rows) >= 2 and rows[0]["done"] is not None
print("OK  history has", len(rows), "snapshots")

print("--- the woreda travels with each queued land id ---")
rows = q("land_api_service_db",
         "SELECT land_id, woreda FROM land_lookup_queue ORDER BY land_id")
labels = {r["land_id"]: r["woreda"] for r in rows}
assert labels["U-DIRECT"] == "ET040505", labels
assert labels["A-MISSING"] == "ET040506", labels
assert all(v for v in labels.values()), labels
print("OK  every queue row carries its woreda:", sorted(set(labels.values())))

fail_woreda = q("land_api_service_db",
                "SELECT DISTINCT woreda FROM land_lookup_failure WHERE woreda IS NOT NULL")
assert fail_woreda, "failures should carry the woreda too"
print("OK  failures carry it as well:", [r["woreda"] for r in fail_woreda])

print("--- the snapshot breaks results down by woreda ---")
s = client.get("/api/stats").json()
by_woreda = {w["woreda"]: w for w in s["by_woreda"]}
assert set(by_woreda) == {"ET040505", "ET040506"}, by_woreda
assert by_woreda["ET040505"]["total"] + by_woreda["ET040506"]["total"] == s["total"]
print("OK  by_woreda:", {k: v["total"] for k, v in by_woreda.items()})

assert client.get("/api/woredas").json()["rows"], "/api/woredas serves the same breakdown"

print("--- filtering the table by woreda ---")
one = client.get("/api/records?woreda=ET040505").json()
assert one["total"] == by_woreda["ET040505"]["total"], (one["total"], by_woreda)
assert all(r["woreda"] == "ET040505" for r in one["rows"])
assert client.get("/api/records?woreda=NOPE").json()["total"] == 0
print("OK  woreda filter returns", one["total"], "land IDs")

print("\nworeda + analytics passed")
