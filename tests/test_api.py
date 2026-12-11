"""The UI's API, against a real control database.

Runs the full pipeline first so there is something to look at, then exercises
every endpoint the page calls: KPIs, search, filters, prefix coverage, and both
retry paths.
"""

import os

from fastapi.testclient import TestClient

import seed
from common import ENV, STUB_URL, cli, q

import urllib.request

urllib.request.urlopen(f"{STUB_URL}/__reset?after=99").read()   # A-BOOM keeps failing
seed.recreate_databases()
seed.seed_registry()

os.environ.update({k: v for k, v in ENV.items() if k.startswith("LAND_SVC_")})
cli("init-db")
cli("enqueue")
cli("run", "--limit", "100")

import api                                    # imported after the env is set
client = TestClient(api.app)

print("--- /healthz + /readyz ---")
assert client.get("/healthz").json() == {"status": "ok"}
assert client.get("/readyz").json() == {"status": "ready"}
print("OK  health endpoints")

print("--- /api/stats ---")
s = client.get("/api/stats").json()
print(s["by_state"], "| matched_by:", s["matched_by"], "| reasons:", [r["reason_code"] for r in s["reasons"]])
assert s["by_state"]["valid"] == 4 and s["by_state"]["invalid"] == 3 and s["by_state"]["dead"] == 1
assert s["total"] == 8 and s["done"] == 8
assert s["enriched_records"] == 6, s["enriched_records"]      # land records behind the 4 matches
matched = {m["matched_by"]: m["n"] for m in s["matched_by"]}
assert matched == {"upid": 3, "adjudication-id": 1}, matched
assert {r["reason_code"] for r in s["reasons"]} == {
    "not_found", "ambiguous_adjudication_id", "http_error", "missing_geometry", "geometry_error"}
print("OK  KPI counts, matched-by split and reason breakdown")

print("--- /api/records ---")
r = client.get("/api/records?limit=100").json()
assert r["total"] == 8, r["total"]
by_land = {row["land_id"]: row for row in r["rows"]}
assert by_land["U-DIRECT"]["state"] == "valid" and by_land["U-DIRECT"]["matched_by"] == "upid"
assert by_land["A-FALLBACK"]["matched_by"] == "adjudication-id"
assert by_land["A-FALLBACK"]["record_count"] == 2      # two land records share it
assert by_land["A-MISSING"]["reason_code"] == "not_found"
assert by_land["A-MISSING"]["farmers"] == "FR-0004", by_land["A-MISSING"]
assert by_land["A-BOOM"]["state"] == "dead"
assert all(row["created_at"] and row["updated_at"] for row in r["rows"])
print("OK  rows carry state, matched_by, records, farmer and reason")

print("--- search ---")
assert client.get("/api/records?q=FALLBACK").json()["total"] == 1
assert client.get("/api/records?q=FR-0004").json()["total"] == 3      # that farmer's three failing land ids
assert client.get("/api/records?q=4").json()["total"] >= 1            # partner id
assert client.get("/api/records?q=nothing-here").json()["total"] == 0
print("OK  search by land id, farmer id and partner id")

print("--- filters ---")
assert client.get("/api/records?state=valid").json()["total"] == 4
assert client.get("/api/records?state=invalid").json()["total"] == 3
assert client.get("/api/records?reason=not_found").json()["total"] == 2
assert client.get("/api/records?reason=geometry_error").json()["total"] == 1
print("OK  state and reason filters")

print("--- paging + ordering ---")
first = client.get("/api/records?limit=3&offset=0&order=land_id").json()
second = client.get("/api/records?limit=3&offset=3&order=land_id").json()
assert len(first["rows"]) == 3 and len(second["rows"]) == 3
assert not ({r["land_id"] for r in first["rows"]} & {r["land_id"] for r in second["rows"]})
print("OK  pages do not overlap")

print("--- /api/prefixes ---")
rows = client.get("/api/prefixes").json()["rows"]
assert rows and all("prefix" in row for row in rows)
print("OK  prefix coverage:", [(r["prefix"], r["matched"], r["not_found"]) for r in rows][:3])

print("--- retry one ---")
row_id = by_land["A-MISSING"]["id"]
assert client.post(f"/api/records/{row_id}/retry").json()["land_id"] == "A-MISSING"
state = q("land_api_service_db", "SELECT state FROM land_lookup_queue WHERE id=%s", (row_id,))[0]["state"]
assert state == "pending", state
assert client.post("/api/records/999999/retry").status_code == 404
print("OK  single retry re-queues the row; unknown id 404s")

print("--- retry all ---")
res = client.post("/api/retry?states=invalid,dead").json()
assert res["requeued"] == 3, res          # 2 invalid left + 1 dead
assert client.post("/api/retry?states=bogus").status_code == 400
# /api/stats serves the stored snapshot, so a write is only visible once the
# snapshot is refreshed - which is exactly what the UI asks for after a retry
assert client.get("/api/stats").json()["by_state"]["pending"] == 0, "snapshot should be stale"
pending = client.get("/api/stats?fresh=1").json()["by_state"]["pending"]
assert pending == 4, pending
print("OK  bulk retry re-queues invalid + dead, rejects unknown states")

print("--- the UI itself ---")
page = client.get("/")
assert page.status_code == 200 and "Land Enrichment" in page.text
# prefixes now travel inside the stats snapshot, so the page no longer calls
# /api/prefixes separately
for needed in ("/api/stats", "/api/records", "/api/config", "Retry"):
    assert needed in page.text, needed
print("OK  index.html served and wired to the endpoints")

print("\napi + ui passed")
