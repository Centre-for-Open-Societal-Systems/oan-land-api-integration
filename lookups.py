"""POST /v1/lookups - called by the registry's ODK and Pula intake enrichers.

Looks an intake's lands up in NRLAIS within the caller's time budget and answers
with the fields to merge into the intake. It writes nothing: a land it could not
finish comes back 'pending', and the normal enqueue finds it once the intake is
approved, because its NRLAIS status is still empty.
"""

from __future__ import annotations

import logging
import secrets
import time
import uuid
from typing import Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

import nrlais
import odoo
import parcel as parcel_map
from config import get_config
from mapping import get_mapping
from pacer import RateLimitTimeout

_logger = logging.getLogger(__name__)
router = APIRouter()

_RESERVE_SECONDS = 0.3  # kept back from the budget for the response


class Land(BaseModel):
    land_internal_record_id: str
    land_id: str = Field(min_length=1, max_length=50)


class Farmer(BaseModel):
    source_farmer_id: str | None = None
    woreda_code: str | None = None


class LookupRequest(BaseModel):
    source: Literal["ODK", "PULA"]
    ingest_message_id: str | None = None
    farmer: Farmer | None = None
    budget_ms: int = Field(8000, ge=1000, le=15000)
    lands: list[Land] = Field(min_length=1, max_length=20)


class _BudgetClient(nrlais.NrlaisClient):
    """NRLAIS client whose waits and timeouts end at a deadline."""

    def __init__(self, config, deadline):
        super().__init__(config)
        self.deadline = deadline
        self.retries = 1

    def _request(self, identifier, value):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise RateLimitTimeout("time budget used")
        self.max_wait = self.timeout = remaining / 2
        return super()._request(identifier, value)


def _answer(status, **fields):
    return {"status": status, "matched_by": None, "from_cache": False, "land_fields": {},
            "warnings": [], "reason_code": None, "reason": None, **fields}


def _look_up(client, mapping, land_id):
    """(answer, farmer_fields) for one land id."""
    try:
        result = client.fetch_parcel(land_id)
    except (RateLimitTimeout, nrlais.AuthError) as exc:
        return _answer("pending", reason=f"{exc}; retried after approval"), {}
    if result.outcome == nrlais.FOUND:
        land, farmer, warnings = parcel_map.build_writes(result.parcel, mapping)
        return _answer("found", matched_by=result.matched_by,
                       land_fields={**land, **odoo.status_fields(mapping, mapping.valid_status)},
                       warnings=[{"code": c, "detail": d} for c, d in warnings]), farmer
    if result.outcome in (nrlais.NOT_FOUND, nrlais.AMBIGUOUS):
        return _answer("not_found", reason_code=result.outcome, reason=result.reason,
                       land_fields=odoo.status_fields(mapping, mapping.invalid_status)), {}
    return _answer("pending", reason=f"{result.reason}; retried after approval"), {}


@router.post("/v1/lookups")
def lookups(body: LookupRequest, x_api_key: str | None = Header(None)):
    started = time.monotonic()
    config = get_config()
    if not config.lookup_api_key:
        raise HTTPException(503, "LAND_SVC_LOOKUP_API_KEY is not set on this service")
    if not secrets.compare_digest((x_api_key or "").encode(), config.lookup_api_key.encode()):
        raise HTTPException(401, "missing or wrong X-API-Key")

    woreda = body.farmer.woreda_code if body.farmer else None
    in_scope = not config.woreda or woreda in config.woreda
    mapping = get_mapping(config.mapping_file)
    try:
        client = _BudgetClient(config, started + body.budget_ms / 1000 - _RESERVE_SECONDS)
    except ValueError as exc:
        raise HTTPException(503, str(exc))

    seen, results, farmer_fields, farmer_from = {}, [], None, None
    for land in body.lands:
        land_id = land.land_id.strip()
        if not in_scope:
            answer, farmer = _answer("skipped", reason="outside this service's woreda scope"), {}
        else:
            if land_id not in seen:
                seen[land_id] = _look_up(client, mapping, land_id)
            answer, farmer = seen[land_id]
        if farmer:
            farmer_fields, farmer_from = farmer, land.land_internal_record_id
        results.append({"land_internal_record_id": land.land_internal_record_id,
                        "land_id": land_id, **answer})
    _logger.info("Lookup %s for %s: %s", body.ingest_message_id, body.source,
                 [r["status"] for r in results])
    return {"lookup_id": "lk_" + uuid.uuid4().hex, "source": body.source,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "farmer_fields": farmer_fields, "farmer_fields_from": farmer_from,
            "results": results}
