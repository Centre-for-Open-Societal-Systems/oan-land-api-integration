"""What actually happens to one queued land_id.

Kept free of Celery so the same code path runs from the CLI (`main.py run
--local`) and from a worker task. tasks.py only adds scheduling, retries and
fan-out around these functions.
"""

from __future__ import annotations

import logging

import nrlais
import odoo
import parcel as parcel_map
import registry_api
import store
from mapping import get_mapping
from db import record_run, utcnow
from pacer import RateLimitTimeout

_logger = logging.getLogger(__name__)


def enqueue_pending(ctrl, odoo_conn, config):
    """Copy Odoo's outstanding land_ids into the queue, never-attempted first."""
    pairs = odoo.pending_land_ids(
        odoo_conn,
        get_mapping(config.mapping_file),
        include_invalid=config.enqueue_include_invalid,
        limit=config.enqueue_limit,
        woredas=config.woreda,
    )
    inserted, revived = store.enqueue(ctrl, pairs)
    summary = {
        "pending_land_ids": len(pairs),
        "never_attempted": sum(1 for _, priority, _w in pairs if priority == store.PRIORITY_NEW),
        "retry_invalid": sum(1 for _, priority, _w in pairs if priority != store.PRIORITY_NEW),
        "enqueued": inserted,
        "revived": revived,
        "woreda": config.woreda or "all",
    }
    _logger.info("Enqueue: %s", summary)
    return summary


def process_row(ctrl, odoo_conn, client, config, row):
    """Look up one claimed queue row and apply the outcome everywhere.

    Returns a small dict describing what happened. Raises nothing for ordinary
    data outcomes; transient problems are turned into a retry on the queue row.
    """
    mapping = get_mapping(config.mapping_file)
    land_id = row["land_id"]
    records = odoo.records_for_land_id(odoo_conn, mapping, land_id, woredas=config.woreda)

    if not records:
        # every land record carrying this id was resolved or deleted meanwhile
        store.finish(ctrl, row["id"], "skipped", record_count=0,
                     error_kind="no_pending_records")
        return {"land_id": land_id, "outcome": "skipped", "records": 0}

    try:
        result = client.fetch_parcel(land_id)
    except nrlais.AuthError as exc:
        # a rejected key is a deployment problem, not a data problem: retry the
        # row without spending an attempt, and let the task fail loudly.
        store.release_for_retry(ctrl, row, "auth_error", str(exc),
                                config.backoff_for(1), refund_attempt=True)
        raise
    except RateLimitTimeout as exc:
        store.release_for_retry(ctrl, row, "rate_limited", str(exc),
                                config.backoff_for(1), refund_attempt=True)
        return {"land_id": land_id, "outcome": "rate_limited", "records": len(records)}

    if result.outcome == nrlais.FOUND:
        return _apply_found(ctrl, config, mapping, row, records, result)

    if result.outcome in (nrlais.NOT_FOUND, nrlais.AMBIGUOUS):
        return _apply_missing(ctrl, config, mapping, row, records, result)

    return _apply_transient(ctrl, config, row, records, result)


def _settle_write(ctrl, config, row, records, change_requests, errors):
    """Record what the registry took and refused.

    Returns (outcome, accepted records); outcome is None when the caller should
    finish the queue row itself.
    """
    land_id = row["land_id"]
    for change_request_id, record_ids in change_requests:
        if registry_api.saved_on_form(change_request_id):
            continue
        store.record_change_request(ctrl, change_request_id, row["id"], record_ids)

    accepted = [record for record in records if record["id"] not in errors]
    if not errors:
        return None, accepted

    def reason_for(exc):
        if isinstance(exc, registry_api.Unavailable):
            return store.REASON_WRITE
        if isinstance(exc, registry_api.PendingChange):
            return store.REASON_DEFERRED
        return store.REASON_REJECTED

    reasons = {record_id: reason_for(exc) for record_id, exc in errors.items()}
    store.record_failures(ctrl, [
        _failure(record, land_id, reasons[record["id"]], str(errors[record["id"]]),
                 record_state=store.RECORD_UNCHANGED)
        for record in records if record["id"] in errors
    ])
    detail = str(next(iter(errors.values())))
    if store.REASON_WRITE in reasons.values():
        outcome = store.REASON_WRITE
        store.release_for_retry(ctrl, row, outcome, detail, config.backoff_for(row["attempts"]))
    elif store.REASON_DEFERRED in reasons.values():
        # someone's change request is open on this farmer; says nothing about the row
        outcome = store.REASON_DEFERRED
        store.release_for_retry(ctrl, row, outcome, detail, config.deferred_backoff_seconds,
                                refund_attempt=True)
    elif not accepted:
        outcome = store.REASON_REJECTED
        store.finish(ctrl, row["id"], "rejected", record_count=len(records),
                     error_kind=outcome, last_error=detail)
    else:
        return None, accepted
    return {"land_id": land_id, "outcome": outcome, "records": len(records)}, accepted


def _apply_found(ctrl, config, mapping, row, records, result):
    land_id = row["land_id"]
    land_fields, _, warnings = parcel_map.build_writes(result.parcel, mapping)
    change_requests, errors = odoo.write_valid(config, mapping, records, land_fields)
    outcome, records = _settle_write(ctrl, config, row, records, change_requests, errors)
    if outcome:
        return outcome

    record_ids = [record["id"] for record in records]
    if warnings:
        reason_code, reason = warnings[0]
        store.record_failures(ctrl, [
            _failure(record, land_id, reason_code, reason,
                     identifier=result.matched_by, http_status=result.http_status,
                     record_state=store.RECORD_PARTIAL)
            for record in records
        ])
    else:
        store.resolve_failures(ctrl, record_ids)

    # 'valid' once the registry approves the change requests (approvals.py); at once without any
    on_forms = all(registry_api.saved_on_form(i) for i, _ in change_requests)
    store.finish(ctrl, row["id"], "valid" if on_forms else "awaiting", matched_by=result.matched_by,
                 record_count=len(records))
    return {
        "land_id": land_id, "outcome": "valid", "records": len(records),
        "matched_by": result.matched_by,
        "partial": [code for code, _ in warnings] or None,
    }


def _apply_missing(ctrl, config, mapping, row, records, result):
    """404 on both identifiers, or a non-unique adjudication id: mark invalid."""
    land_id = row["land_id"]
    reason_code = (store.REASON_AMBIGUOUS if result.outcome == nrlais.AMBIGUOUS
                   else store.REASON_NOT_FOUND)
    outcome, records = _settle_write(ctrl, config, row, records,
                                     *odoo.write_invalid(config, mapping, records))
    if outcome:
        return outcome
    store.record_failures(ctrl, [
        _failure(record, land_id, reason_code, result.reason,
                 identifier=result.identifier, http_status=result.http_status,
                 record_state=store.RECORD_INVALID)
        for record in records
    ])
    store.finish(ctrl, row["id"], "invalid", record_count=len(records),
                 error_kind=reason_code, last_error=result.reason)
    return {"land_id": land_id, "outcome": reason_code, "records": len(records)}


def _apply_transient(ctrl, config, row, records, result):
    """Timeout / 5xx / 429: leave Odoo untouched so the record stays pending."""
    land_id = row["land_id"]
    will_retry = store.release_for_retry(
        ctrl, row, store.REASON_HTTP, result.reason, config.backoff_for(row["attempts"])
    )
    store.record_failures(ctrl, [
        _failure(record, land_id, store.REASON_HTTP, result.reason,
                 identifier=result.identifier, http_status=result.http_status,
                 record_state=store.RECORD_UNCHANGED if will_retry else "dead")
        for record in records
    ])
    return {
        "land_id": land_id, "outcome": "http_error", "records": len(records),
        "will_retry": will_retry,
    }


def _failure(record, land_id, reason_code, reason, identifier=None,
             http_status=None, record_state=None):
    return {
        "land_record_id": record["id"],
        "land_id": land_id,
        "partner_id": record.get("partner_id"),
        "farmer_id": record.get("farmer_id"),
        "woreda": record.get("woreda"),
        "reason_code": reason_code,
        "reason": reason,
        "identifier": identifier,
        "http_status": http_status,
        "record_state": record_state,
    }


def run_batch(ctrl, odoo_conn, client, config, limit):
    """Claim and process up to `limit` rows in-process (CLI / single worker)."""
    started = utcnow()
    counts = {}
    processed = 0
    while processed < limit:
        rows = store.claim_batch(ctrl, min(config.batch_size, limit - processed),
                                 config.max_attempts)
        if not rows:
            break
        for row in rows:
            outcome = process_row(ctrl, odoo_conn, client, config, row)
            counts[outcome["outcome"]] = counts.get(outcome["outcome"], 0) + 1
            processed += 1
    summary = {"processed": processed, "started_at": started,
               "finished_at": utcnow(), **counts}
    record_run(ctrl, "run", summary)
    return summary


def preview(odoo_conn, client, config, limit):
    """Dry run: fetch, report, write nothing to either database."""
    pairs = odoo.pending_land_ids(odoo_conn, get_mapping(config.mapping_file),
                                  config.enqueue_include_invalid, limit,
                                  woredas=config.woreda)
    counts = {"never_attempted": 0, "retry_invalid": 0}
    for land_id, priority, _woreda in pairs:
        counts["never_attempted" if priority == store.PRIORITY_NEW else "retry_invalid"] += 1
        result = client.fetch_parcel(land_id)
        key = result.outcome if result.outcome != nrlais.FOUND else f"found_by_{result.matched_by}"
        counts[key] = counts.get(key, 0) + 1
    counts["land_ids"] = len(pairs)
    return counts
