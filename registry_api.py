"""HTTP calls to the Gen2 Farmer Registry.

    send_land_update()   Partner API: one signed message = one change request
    change_request()     Staff API: read a change request back (status, payload)
    open_tasks() / approve_task()   AWE: the nrlais-approver account

The Partner API answers HTTP 200 for errors too. SYS-* codes are the registry's
own faults and are retried; any other code is the registry refusing the message.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from datetime import datetime, timezone

import jwt
import requests


class Unavailable(Exception):
    """Transient: timeout, 5xx, malformed answer. Retry later."""


class Refused(Exception):
    """The registry rejected the message. Retrying does not change that."""


class PendingChange(Refused):
    """The farmer already has an open change request on this section."""


# The registry allows one open change request per farmer and section. And a form approved a moment
# ago is not in the register yet.
_PENDING_MARKERS = ("pending change request already exists", "earlier pending change request",
                    "send it again later")

# Lands of a form that is draft or awaiting approval are saved on the form: the registry answers
# with its id after this, and there is no change request to follow.
_FORM_PREFIX = "intake-form:"


def saved_on_form(change_request_id):
    return change_request_id.startswith(_FORM_PREFIX)


def _request(method, url, timeout=60, **kwargs):
    try:
        return requests.request(method, url, timeout=timeout, **kwargs)
    except requests.exceptions.RequestException as exc:
        raise Unavailable(f"{url}: {type(exc).__name__}: {exc}") from exc


def _json(response):
    if response.status_code >= 300:
        raise Unavailable(f"{response.url}: HTTP {response.status_code}: {response.text[:300]}")
    try:
        body = response.json()
    except ValueError as exc:
        raise Unavailable(f"{response.url}: answer is not JSON") from exc
    if not isinstance(body, dict):
        raise Unavailable(f"{response.url}: unexpected answer")
    return body


def _payload(response):
    """response_payload of a registry answer; raises on response_status ERROR."""
    body = _json(response)
    header = body.get("response_header") or {}
    if header.get("response_status") == "ERROR":
        code = str(header.get("response_error_code") or "")
        message = str(header.get("response_error_message") or "")
        if any(marker in message.lower() for marker in _PENDING_MARKERS):
            raise PendingChange(message)
        if not code or code.startswith("SYS-"):
            raise Unavailable(f"{code or 'error'}: {message}")
        raise Refused(f"{code}: {message}")
    payload = (body.get("response_body") or {}).get("response_payload")
    if not isinstance(payload, dict):
        raise Unavailable(f"{response.url}: answer carries no payload")
    return payload


# --- Partner API ----------------------------------------------------------

def signed_envelope(config, message):
    """The message plus an RS256 JWT over its id and SHA-256, valid five minutes."""
    message_id, now = str(uuid.uuid4()), int(time.time())
    canonical = json.dumps(message, sort_keys=True, separators=(",", ":"), allow_nan=False)
    signature = jwt.encode(
        {"iss": config.partner_sender_id, "iat": now, "exp": now + 300,
         "message_id": message_id,
         "body_sha256": hashlib.sha256(canonical.encode()).hexdigest()},
        config.partner_signing_private_key_pem, algorithm="RS256",
        headers={"kid": config.partner_signing_kid},
    )
    return {"signature": signature,
            "header": {"message_id": message_id, "sender_id": config.partner_sender_id,
                       "signature_algorithm": "RS256"},
            "message": message}


def send_land_update(config, section_id, farmer_id, rows):
    """Post one farmer's land changes. Returns the change request id (see saved_on_form)."""
    # DCI-shaped: the registry takes exactly one record per message
    record = {"farmer_internal_record_id": farmer_id, "section_id": section_id, "rows": rows}
    message = {"search_response": [{"data": {
        "reg_type": "Farmer", "reg_record_type": "Farmer", "reg_records": [record]}}]}
    payload = _payload(_request(
        "POST", f"{config.partner_api_url}/partner/ingest_data", timeout=120,
        params={"data_model": config.partner_data_model},
        json=signed_envelope(config, message),
    ))
    if not payload.get("correlation_id"):
        raise Unavailable("Partner API: no correlation id in the answer")
    return str(payload["correlation_id"])


# --- Staff API and AWE ----------------------------------------------------

_TOKENS = {}


def _bearer(token_url, client_id, client_secret):
    token, expires = _TOKENS.get(client_id, (None, 0))
    if time.monotonic() >= expires:
        body = _json(_request("POST", token_url, data={
            "grant_type": "client_credentials", "client_id": client_id,
            "client_secret": client_secret}))
        token = body["access_token"]
        _TOKENS[client_id] = (token, time.monotonic() + max(int(body.get("expires_in", 60)) - 30, 0))
    return f"Bearer {token}"


def change_request(config, change_request_id):
    """One change request as the Staff API shows it."""
    csrf = uuid.uuid4().hex  # the Staff API wants the same value as cookie and header
    return _payload(_request(
        "POST", f"{config.staff_api_url}/change-requests/get_change_request",
        headers={"Authorization": _bearer(config.keycloak_token_url, config.keycloak_client_id,
                                          config.keycloak_client_secret),
                 "X-CSRF-Token": csrf, "Cookie": f"X-CSRF-Token={csrf}"},
        json={"request_header": {"sender_app_mnemonic": "land-api-service",
                                 "sender_app_url": "land-api-service",
                                 "request_id": str(uuid.uuid4()),
                                 "request_timestamp": datetime.now(timezone.utc).isoformat()},
              "request_body": {"request_payload": {"change_request_id": change_request_id}}},
    ))


def _awe(config, method, path, **kwargs):
    token = _bearer(config.approver_token_url, config.approver_client_id,
                    config.approver_client_secret)
    return _json(_request(method, f"{config.awe_url}/v1/awe/tasks{path}",
                          headers={"Authorization": token}, **kwargs))


def open_tasks(config):
    return _awe(config, "GET", "", params={"status": "open", "page_size": 100}).get("items") or []


def approve_task(config, task_id, comment):
    _awe(config, "POST", f"/{task_id}/decision", json={"action": "approve", "comment": comment})
