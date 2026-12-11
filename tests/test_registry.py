"""The Gen2 registry side: signing, change requests, approvals, intake lookups."""

import hashlib
import json
import os
import urllib.request

import jwt
from fastapi.testclient import TestClient

import seed
from common import ENV, SIGNING_KEY, STUB_URL, cli, q

os.environ.update({k: v for k, v in ENV.items() if k.startswith("LAND_SVC_")})

import api
import approvals
import registry_api
from config import get_config
from mapping import get_mapping


def stub(query):
    urllib.request.urlopen(f"{STUB_URL}/{query}").read()


def fresh():
    stub("__reset?after=99")
    stub("__registry")
    seed.recreate_databases()
    seed.seed_registry()
    cli("init-db")
    cli("enqueue")


def queue():
    return {r["land_id"]: r for r in q("land_api_service_db", "SELECT * FROM land_lookup_queue")}


config = get_config()

print("--- messages are signed the way the registry verifies them ---")
message = {"search_response": [{"data": {"reg_records": [{"rows": [{"b": 1, "a": "ä"}]}]}}]}
envelope = registry_api.signed_envelope(config, message)
header = envelope["header"]
claims = jwt.decode(envelope["signature"], SIGNING_KEY.public_key(), algorithms=["RS256"])
canonical = json.dumps(message, sort_keys=True, separators=(",", ":"), allow_nan=False)
assert claims["body_sha256"] == hashlib.sha256(canonical.encode()).hexdigest()
assert claims["iss"] == header["sender_id"] and claims["message_id"] == header["message_id"]
assert claims["exp"] - claims["iat"] == 300
print("OK  RS256 JWT binds the message id and body")

print("--- a change request waits for approval, then settles ---")
fresh()
cli("run", "--limit", "100", settle=False)
assert queue()["A-FALLBACK"]["state"] == "awaiting"
assert q("odoo_test", "SELECT integration_status s FROM g2p_land_information WHERE id=3")[0]["s"] is None
cli("enqueue")
assert queue()["A-FALLBACK"]["state"] == "awaiting", "enqueue must not send it twice"
# two farmers share A-FALLBACK: one change request each
assert len(q("land_api_service_db", "SELECT 1 FROM land_change_request c JOIN land_lookup_queue k "
             "ON k.id = c.queue_id WHERE k.land_id = 'A-FALLBACK'")) == 2
cli("approvals")
assert queue()["A-FALLBACK"]["state"] == "valid"
assert q("odoo_test", "SELECT integration_status s FROM g2p_land_information WHERE id=3")[0]["s"] == "valid"
print("OK  awaiting -> approved -> valid")

print("--- an officer's rejection is final ---")
fresh()
stub("__registry?decision=REJECTED")
cli("run", "--limit", "100")
cli("enqueue")
rows = queue()
assert rows["U-DIRECT"]["state"] == "rejected" and rows["A-MISSING"]["state"] == "rejected", rows
assert "officer_rejected" in {r["reason_code"] for r in q(
    "land_api_service_db", "SELECT reason_code FROM land_lookup_open_failures")}
print("OK  rejected, and enqueue leaves it alone")

print("--- a land on a form awaiting approval is saved there ---")
fresh()
stub("__registry?answer=form")
cli("run", "--limit", "100", settle=False)
rows = queue()
assert rows["U-DIRECT"]["state"] == "valid" and rows["A-MISSING"]["state"] == "invalid", rows
assert q("land_api_service_db", "SELECT 1 FROM land_change_request") == []
print("OK  done at once, with no change request to follow")

print("--- a land that went away and came back is looked up again ---")
q("land_api_service_db", "UPDATE land_lookup_queue SET state = 'skipped' WHERE land_id = 'U-DIRECT' RETURNING id",
  commit=True)
cli("enqueue")
assert queue()["U-DIRECT"]["state"] == "pending"
print("OK  skipped -> pending")

for answer, state, reason in (("pending", "pending", "deferred"),
                              ("approved", "pending", "deferred"),
                              ("refuse", "rejected", "registry_rejected"),
                              ("fault", "dead", "write_error")):
    print(f"--- Partner API answers: {answer} ---")
    fresh()
    stub(f"__registry?answer={answer}")
    cli("run", "--limit", "100")
    row = queue()["U-DIRECT"]
    assert row["state"] == state and row["error_kind"] == reason, row
    assert reason != "deferred" or row["attempts"] == 0, "a deferral must not spend an attempt"
    print(f"OK  {answer} -> {state} ({reason})")
stub("__registry")

print("--- the approver only vouches for its own change requests ---")
mapping = get_mapping()
good = {"source_partner_id": config.partner_sender_id, "section_id": "farmer_lands",
        "change_payload": [{"internal_record_id": "1", "edit_action": "UPDATE", "land_size": "5",
                            "nrlais_status": "valid", "area_in_hectare": 1}]}
row = good["change_payload"][0]
assert approvals.objection(config, mapping, good, ["1"]) is None
for bad in ({"source_partner_id": "someone"}, {"section_id": "farmer_location"}, {"change_payload": []},
            {"change_payload": [{**row, "owner_name": "x"}]},
            {"change_payload": [{**row, "edit_action": "DELETE"}]},
            {"change_payload": [{**row, "internal_record_id": "2"}]}):
    assert approvals.objection(config, mapping, {**good, **bad}, ["1"]), bad
print("OK  anything else is left to an officer")

print("--- POST /v1/lookups ---")
client = TestClient(api.app)
body = {"source": "PULA", "budget_ms": 8000, "lands": [
    {"land_internal_record_id": "a", "land_id": " U-DIRECT "},
    {"land_internal_record_id": "b", "land_id": "A-MISSING"},
    {"land_internal_record_id": "c", "land_id": "A-BOOM"}]}
key = {"X-API-Key": "test-lookup-key"}
assert client.post("/v1/lookups", json=body).status_code == 401
answer = client.post("/v1/lookups", json=body, headers=key).json()
found, missing, boom = answer["results"]
assert found["status"] == "found" and found["matched_by"] == "upid"
fields = found["land_fields"]
assert fields["shape_type"] == "POLYGON" and fields["shape_coordinates_json"]["type"] == "Polygon"
assert fields["land_size"] == "1.25" and fields["unit"] == "SQUARE_METER"
assert fields["current_land_use"] == "AGRICULTURAL" and fields["nrlais_status"] == "valid"
assert missing["status"] == "not_found" and missing["land_fields"]["nrlais_status"] == "invalid"
assert boom["status"] == "pending" and boom["land_fields"] == {}
assert answer["farmer_fields"] == {"is_orphan": True} and answer["farmer_fields_from"] == "a"
assert client.post("/v1/lookups", json={**body, "lands": []}, headers=key).status_code == 422
print("OK  found / not_found / pending, and the key is required")

print("\nregistry e2e passed")
