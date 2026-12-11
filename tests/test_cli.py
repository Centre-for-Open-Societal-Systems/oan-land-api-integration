"""CLI end-to-end: own control DB, queue, Odoo writes, failure ledger."""
import json, os, subprocess, sys, tempfile, time

import psycopg2
import psycopg2.extras

import seed
from common import ENV, STUB_URL, cli, first_json, q

import urllib.request
urllib.request.urlopen(f"{STUB_URL}/__reset?after=99").read()  # stub: A-BOOM keeps failing

seed.recreate_databases()
seed.seed_registry()

print("--- init-db (control DB must be created, not the Odoo one) ---")
out = cli("init-db")
print(out.stdout.strip())
tables = {r["table_name"] for r in q("land_api_service_db",
          "SELECT table_name FROM information_schema.tables WHERE table_schema='public'")}
assert {"land_lookup_queue", "land_lookup_failure", "land_lookup_run_log"} <= tables, tables
odoo_tables = {r["table_name"] for r in q("odoo_test",
               "SELECT table_name FROM information_schema.tables WHERE table_schema='public'")}
assert not any(t.startswith("land_lookup") for t in odoo_tables), odoo_tables
print("OK  control schema in its own DB; registry DB untouched")

print("--- preview (dry run) ---")
out = cli("preview", "--limit", "10")
counts = first_json(out.stdout)
print(counts)
assert counts["land_ids"] == 8, counts   # distinct trimmed land_ids; the whitespace variant collapses
assert counts["never_attempted"] == 7 and counts["retry_invalid"] == 1, counts
assert counts["found_by_upid"] == 3 and counts["found_by_adjudication-id"] == 1, counts
assert counts["not_found"] == 2 and counts["ambiguous"] == 1 and counts["error"] == 1, counts
assert q("land_api_service_db", "SELECT count(*) n FROM land_lookup_queue")[0]["n"] == 0
assert q("odoo_test", "SELECT count(*) n FROM g2p_land_information WHERE integration_status IS NOT NULL")[0]["n"] == 3  # the seeded non-NULL rows
print("OK  dry run wrote to neither database")

print("--- enqueue ---")
out = cli("enqueue")
summary = first_json(out.stdout)
print(summary)
assert summary["enqueued"] == 8 and summary["pending"] == 8, summary
rows = q("land_api_service_db", "SELECT land_id, priority FROM land_lookup_queue ORDER BY priority, id")
assert rows[0]["priority"] == 0, rows
assert rows[-1]["land_id"] == "A-INVALID-ONLY" and rows[-1]["priority"] == 1, rows
assert sum(1 for r in rows if r["priority"] == 0) == 7, rows
print("OK  8 land_ids queued, never-attempted first (priority 0), whitespace normalised")

print("--- enqueue again (must be idempotent) ---")
summary2 = first_json(cli("enqueue").stdout)
assert summary2["enqueued"] == 0 and summary2["pending"] == 8, summary2
print("OK  re-enqueue is a no-op")

print("--- run ---")
out = cli("run", "--limit", "100")
result = first_json(out.stdout)
print(result)

land = {(r["land_id"], r["partner_id"], r["id"]): r for r in
        q("odoo_test", "SELECT * FROM g2p_land_information ORDER BY id")}
by_id = {r["id"]: r for r in q("odoo_test", "SELECT * FROM g2p_land_information ORDER BY id")}
for rid, row in by_id.items():
    print(rid, row["land_id"], row["integration_status"], row["total_land_area"],
          row["current_land_use"], (row["polygon_data"] or "")[:18])

assert by_id[1]["integration_status"] == "valid" and float(by_id[1]["total_land_area"]) == 1.25
assert by_id[1]["polygon_data"].startswith('{"type": "Polygon"')
assert by_id[2]["integration_status"] == "valid" and by_id[3]["integration_status"] == "valid"
assert by_id[4]["integration_status"] == "invalid"
assert by_id[5]["integration_status"] == "invalid"
assert by_id[6]["integration_status"] is None, "transient 500 must leave the record pending"
assert by_id[7]["integration_status"] == "valid" and by_id[7]["polygon_data"] is None
assert float(by_id[7]["total_land_area"]) == 2.0
assert by_id[8]["integration_status"] == "valid" and by_id[8]["polygon_data"] is None
assert by_id[9]["integration_status"] == "valid", "whitespace land_id resolved by the same lookup"
assert by_id[10]["integration_status"] is None
assert by_id[11]["integration_status"] == "valid" and by_id[11]["current_land_use"] is None
print("OK  registry writes per outcome")

partners = {r["id"]: r for r in q("odoo_test", "SELECT * FROM res_partner ORDER BY id")}
assert all(p["partner_latitude"] is None and p["is_orphan"] is None for p in partners.values())
print("OK  the farmer's own record is never written")

print("--- queue states ---")
states = {r["state"]: r["n"] for r in q("land_api_service_db",
          "SELECT state, count(*) n FROM land_lookup_queue GROUP BY state")}
print(states)
assert states.get("valid") == 4, states        # U-DIRECT, A-FALLBACK, U-NOGEOM, U-BADGEOM
assert states.get("invalid") == 3, states      # A-MISSING, A-AMBIG, A-INVALID-ONLY
assert states.get("dead") == 1, states         # A-BOOM after max_attempts=2
assert "claimed" not in states and "pending" not in states, states
matched = {r["land_id"]: r["matched_by"] for r in q("land_api_service_db",
           "SELECT land_id, matched_by FROM land_lookup_queue WHERE state='valid'")}
assert matched["U-DIRECT"] == "upid" and matched["A-FALLBACK"] == "adjudication-id", matched
print("OK  queue terminal states + matched_by")

print("--- failure ledger ---")
failures = q("land_api_service_db", """
    SELECT farmer_id, partner_id, land_id, land_record_id, reason_code, reason,
           identifier, http_status, record_state, attempts
    FROM land_lookup_failure ORDER BY land_record_id""")
for f in failures:
    print(dict(f))
by_record = {int(f["land_record_id"]): f for f in failures}

assert by_record[4]["reason_code"] == "not_found"
assert by_record[4]["farmer_id"] == "FR-0004" and by_record[4]["partner_id"] == "4"
assert by_record[4]["land_id"] == "A-MISSING" and by_record[4]["record_state"] == "invalid"
assert by_record[5]["reason_code"] == "ambiguous_adjudication_id"
assert by_record[5]["http_status"] == 400 and by_record[5]["identifier"] == "adjudication-id"
assert by_record[5]["farmer_id"] is None and by_record[5]["partner_id"] == "5", "partner without farmer_id"
assert by_record[6]["reason_code"] == "http_error" and by_record[6]["http_status"] == 500
assert by_record[6]["record_state"] == "dead" and by_record[6]["attempts"] == 2, by_record[6]
assert by_record[7]["reason_code"] == "missing_geometry" and by_record[7]["record_state"] == "valid_partial"
assert by_record[8]["reason_code"] == "geometry_error" and by_record[8]["record_state"] == "valid_partial"
assert by_record[12]["reason_code"] == "not_found" and by_record[12]["record_state"] == "invalid"
assert 1 not in by_record and 2 not in by_record and 3 not in by_record
print("OK  failures carry farmer_id, partner_id, land_id, reason, record fate")

print("--- status / failures CSV ---")
print(cli("status").stdout)
csv_path = os.path.join(tempfile.gettempdir(), "land_api_failures.csv")
print(cli("failures", "--csv", csv_path).stdout.strip())
with open(csv_path) as fh:
    lines = fh.read().strip().split("\n")
assert lines[0].startswith("farmer_id,partner_id,land_id,land_record_id,reason_code"), lines[0]
assert len(lines) == 7, lines
print(cli("failures", "--reason", "not_found").stdout.strip())
print("OK  status + CSV export")

print("--- recovery: stub heals, requeue, re-run ---")
import urllib.request
urllib.request.urlopen(f"{STUB_URL}/__reset?after=0").read()
print(cli("requeue").stdout.strip())
cli("enqueue")
cli("run", "--limit", "100")
assert q("odoo_test", "SELECT integration_status s FROM g2p_land_information WHERE id=6")[0]["s"] == "valid"
assert q("odoo_test", "SELECT integration_status s FROM g2p_land_information WHERE id=4")[0]["s"] == "invalid"
resolved = q("land_api_service_db",
             "SELECT resolved_at FROM land_lookup_failure WHERE land_record_id='6'")[0]
assert resolved["resolved_at"] is not None, "recovered record's failure must be resolved"
still_open = {r["reason_code"] for r in q("land_api_service_db",
              "SELECT reason_code FROM land_lookup_failure WHERE resolved_at IS NULL")}
assert "http_error" not in still_open, still_open
print("OK  recovered land_id revalidated and its failure closed")

print("--- old-API URL shapes are refused at startup ---")
for bad, why in (
    (f"{STUB_URL}/pub-api/parcel-data?version=v1", "the pre-V1.2 ?version= shape"),
    (f"{STUB_URL}/pub-api/v1/parcel-data", "base already ends with the endpoint path"),
):
    saved = ENV["LAND_SVC_NRLAIS_BASE_URL"]
    ENV["LAND_SVC_NRLAIS_BASE_URL"] = bad
    try:
        out = cli("preview", "--limit", "1", expect_ok=False)
        assert out.returncode == 2, (bad, out.returncode, out.stdout, out.stderr)
        assert "V1.2" in out.stderr or "requested twice" in out.stderr, out.stderr
        print(f"OK  refused ({why})")
    finally:
        ENV["LAND_SVC_NRLAIS_BASE_URL"] = saved

print("\ncli e2e passed")
