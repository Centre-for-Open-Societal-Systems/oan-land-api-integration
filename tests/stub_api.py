"""Stub NRLAIS /pub-api/v1/parcel-data server for tests. usage: stub_api.py PORT

It also plays the Gen2 registry: a change request posted to the Partner API is
applied to odoo_test once its AWE task is approved. /__registry?answer=pending|
refuse|fault|approved makes the Partner API answer with that error; answer=form
saves the message on a form instead, with no change request; ?decision=REJECTED
makes an officer turn the next change requests down.
"""
import json, sys, threading, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from common import q as sql

PARCEL = {
    "upid": "OR/07/06/0001", "parcelArea": 1.25, "landUse": "Annual Crop",
    "geometryWkt": "POLYGON((38.7 9.0, 38.7001 9.0, 38.7001 9.0001, 38.7 9.0001, 38.7 9.0))",
    "rights": [{"rightType": "Ownership", "party": {"name": "Abebe", "isorphan": "Yes"}}],
    "restrictions": [{"restrictionType": "Mortgage"}],
}
NO_GEOM = {"upid": "U-NOGEOM", "parcelArea": 2.0, "landUse": "Grazing", "rights": []}

STATE = {"boom_calls": 0, "boom_recovers_after": 99, "flaky_calls": 0}
REGISTRY = {"answer": "", "decision": "", "change_requests": {}}
ERRORS = {"pending": ("REQ-VAL-000", "A pending change request already exists for this record"),
          "refuse": ("REQ-VAL-000", "invalid field"), "fault": ("SYS-ERR-001", "bad signature"),
          "approved": ("REQ-VAL-000", "these lands were just approved; send it again later")}
LOCK = threading.Lock()


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        parsed = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        if parsed.path.endswith("/__reset"):
            with LOCK:
                STATE["boom_calls"] = 0
                STATE["boom_recovers_after"] = int(q.get("after", 99))
            return self.send(200, {"ok": True})
        if parsed.path.endswith("/__registry"):
            REGISTRY.update(answer=q.get("answer", ""), decision=q.get("decision", ""))
            return self.send(200, {"ok": True})
        if parsed.path == "/v1/awe/tasks":
            return self.send(200, {"items": [
                {"id": key, "artifact_id": key, "artifact_type": "registry.change_request"}
                for key, cr in REGISTRY["change_requests"].items()
                if cr["approval_status"] == "PENDING"]})
        if not parsed.path.endswith("/pub-api/v1/parcel-data"):
            # spec V1.2 versions by path; there is no ?version= parameter
            return self.send(404, {"error": f"no such endpoint: {parsed.path}"})
        key = self.headers.get("api-key")
        if key == "flaky-key":
            # models NRLAIS: ~50% of requests 401, including ones it
            # serves correctly moments later
            with LOCK:
                STATE["flaky_calls"] += 1
                odd = STATE["flaky_calls"] % 2 == 1
            if odd:
                return self.send(401, {"error": "Unauthorized"})
            key = "test-key"
        if key == "very-flaky-key":
            # 3 of every 4 requests rejected - worse than production
            with LOCK:
                STATE["flaky_calls"] += 1
                reject = STATE["flaky_calls"] % 4 != 0
            if reject:
                return self.send(401, {"error": "Unauthorized"})
            key = "test-key"
        if key == "upid-only-key" and "upid" not in q:
            # models a key licensed for UPID lookups but not adjudication-id
            return self.send(401, {"error": "Unauthorized"})
        if key not in ("test-key", "upid-only-key"):
            return self.send(401, {"error": "invalid api key"})
        if q.get("data-depth") != "3":
            return self.send(400, {"error": "expected data-depth=3"})
        # V1.2 accepts exactly one identifier plus data-depth. Anything else --
        # notably the old API's ?version=v1 -- must not be sent.
        allowed = {"upid", "title-deed-no", "adjudication-id", "national-id", "data-depth"}
        unexpected = set(q) - allowed
        if unexpected:
            return self.send(400, {"error": f"unexpected query parameters: {sorted(unexpected)}"})
        identifiers = set(q) & (allowed - {"data-depth"})
        if len(identifiers) != 1:
            return self.send(400, {"error": "exactly one identifier must be supplied"})

        if "upid" in q:
            if q["upid"] == "U-DIRECT":
                return self.send(200, {"parcel": PARCEL})
            if q["upid"] == "U-NOGEOM":
                return self.send(200, {"parcel": NO_GEOM})
            if q["upid"] == "U-BADGEOM":
                return self.send(200, {"parcel": {**PARCEL, "geometryWkt": "POLYGON((oops))"}})
            return self.send(404, {"error": "no parcel for upid"})

        adj = q.get("adjudication-id", "")
        if adj == "A-FALLBACK":
            return self.send(200, {"parcel": PARCEL})
        if adj == "A-AMBIG":
            return self.send(400, {"error": "Multiple parcels match adjudication id"})
        if adj == "A-BOOM":
            with LOCK:
                STATE["boom_calls"] += 1
                recovered = STATE["boom_calls"] > STATE["boom_recovers_after"]
            if recovered:
                return self.send(200, {"parcel": PARCEL})
            return self.send(500, {"error": "boom"})
        return self.send(404, {"error": "no parcel for adjudication id"})

    def do_POST(self):
        path = urlparse(self.path).path
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if path == "/token":
            return self.send(200, {"access_token": "t", "expires_in": 300})
        body = json.loads(raw)
        if path == "/partner/ingest_data":
            if REGISTRY["answer"] in ERRORS:
                code, message = ERRORS[REGISTRY["answer"]]
                return self.send(200, {"response_header": {
                    "response_status": "ERROR", "response_error_code": code,
                    "response_error_message": message}})
            # the registry's own checks (ingestion_pipeline/nrlais_ingest.py)
            try:
                (response,) = body["message"]["search_response"]
                (payload,) = response["data"]["reg_records"]
                problem = None if body.get("signature") else "signature is missing"
                assert response["data"]["reg_type"] == response["data"]["reg_record_type"] == "Farmer"
            except (KeyError, TypeError, ValueError):
                problem = "send one record in message.search_response[0].data.reg_records"
            if not problem and any(isinstance(row.get("land_size"), str) for row in payload["rows"]):
                problem = "land_size must be a number of at least 0"
            if problem:
                return self.send(200, {"response_header": {
                    "response_status": "ERROR", "response_error_code": "REQ-VAL-000",
                    "response_error_message": problem}})
            if REGISTRY["answer"] == "form":
                return self.answer({"correlation_id": f"intake-form:{uuid.uuid4()}"})
            key = str(uuid.uuid4())
            REGISTRY["change_requests"][key] = {
                "approval_status": REGISTRY["decision"] or "PENDING",
                "section_id": payload["section_id"],
                "source_partner_id": body["header"]["sender_id"],
                "change_payload": [{"edit_action": "UPDATE", **row} for row in payload["rows"]]}
            return self.answer({"correlation_id": key})
        if path == "/change-requests/get_change_request":
            key = body["request_body"]["request_payload"]["change_request_id"]
            return self.answer(REGISTRY["change_requests"][key])
        if path.startswith("/v1/awe/tasks/"):
            change_request = REGISTRY["change_requests"][path.split("/")[4]]
            change_request["approval_status"] = "APPROVED"
            for row in change_request["change_payload"]:
                shape = row.get("shape_coordinates_json")
                sql("odoo_test", """
                    UPDATE g2p_land_information SET integration_status = %s,
                        polygon_data = COALESCE(%s, polygon_data),
                        total_land_area = COALESCE(%s, total_land_area),
                        current_land_use = COALESCE(%s, current_land_use)
                    WHERE id = %s RETURNING id""",
                    (row["nrlais_status"], json.dumps(shape) if shape else None,
                     row.get("land_size"), row.get("current_land_use"),
                     int(row["internal_record_id"])), commit=True)
            return self.send(201, {})
        return self.send(404, {"error": f"no such endpoint: {path}"})

    def answer(self, payload):
        self.send(200, {"response_header": {"response_status": "SUCCESS"},
                        "response_body": {"response_payload": payload}})

    def send(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
