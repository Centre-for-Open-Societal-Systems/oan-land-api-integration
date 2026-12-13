"""Control-plane repository: the lookup queue and the failure ledger.

Every function takes the CONTROL connection. Nothing here touches Odoo.
"""

from __future__ import annotations

import logging

import psycopg2.extras

from db import cursor, transaction, utcnow

_logger = logging.getLogger(__name__)

# priority 0 sorts first: land records Odoo has never attempted
# (integration_status IS NULL) are looked up before ones already marked invalid.
PRIORITY_NEW = 0
PRIORITY_RETRY_INVALID = 1

# reason codes used in land_lookup_failure.reason_code
REASON_NOT_FOUND = "not_found"                       # 404 as UPID and as adjudication id
REASON_AMBIGUOUS = "ambiguous_adjudication_id"       # 400: matches >1 parcel
REASON_HTTP = "http_error"                           # timeout / 5xx / 429 after retries
REASON_AUTH = "auth_error"                           # 401 / 403
REASON_GEOMETRY = "geometry_error"                   # parcel found, geometryWkt unusable
REASON_NO_GEOMETRY = "missing_geometry"              # parcel found, no geometryWkt at all
REASON_WRITE = "write_error"                         # the registry could not be reached
REASON_UNMAPPED = "value_unmapped"                   # parcel value has no crosswalk entry
REASON_DEFERRED = "deferred"                         # farmer already has an open change request
REASON_REJECTED = "registry_rejected"                # the registry refused the change
REASON_OFFICER = "officer_rejected"                  # an officer rejected the change request

# what happened to the Odoo land record, recorded alongside the reason
RECORD_INVALID = "invalid"        # integration_status set to 'invalid'
RECORD_UNCHANGED = "unchanged"    # left pending, will be retried
RECORD_PARTIAL = "valid_partial"  # marked valid but some fields could not be filled


# --------------------------------------------------------------------------
# queue
# --------------------------------------------------------------------------

def enqueue(conn, items):
    """Upsert (land_id, priority, woreda) triples. Returns (inserted, revived).

    Rows already pending/claimed/invalid/dead are left alone - re-running
    enqueue must never reset a backoff or resurrect a row the operator
    deliberately left invalid (use requeue() for that). A row in state 'valid'
    or 'skipped' (its land had gone, e.g. with a rejected form) IS revived, because
    the only way Odoo hands us that land_id again is a new
    unprocessed land record carrying it.
    """
    if not items:
        return 0, 0
    now = utcnow()
    with transaction(conn) as cur:
        before = _count_state(cur, "pending")
        psycopg2.extras.execute_values(
            cur,
            """
            INSERT INTO land_lookup_queue (land_id, priority, woreda, available_at, updated_at)
            VALUES %s
            ON CONFLICT (land_id) DO UPDATE
            SET
                -- the woreda label is refreshed for every row, so existing
                -- rows backfill on the next enqueue
                woreda = COALESCE(EXCLUDED.woreda, land_lookup_queue.woreda),
                priority = LEAST(land_lookup_queue.priority, EXCLUDED.priority),
                -- only a 'valid' or 'skipped' row is revived: Odoo handing us that land_id
                -- again means a new unprocessed record carries it. Everything
                -- else keeps its state, attempts, backoff and updated_at, so a
                -- re-enqueue never disturbs in-flight work or the throughput
                -- figures.
                state = CASE WHEN land_lookup_queue.state IN ('valid', 'skipped')
                             THEN 'pending' ELSE land_lookup_queue.state END,
                attempts = CASE WHEN land_lookup_queue.state IN ('valid', 'skipped')
                                THEN 0 ELSE land_lookup_queue.attempts END,
                available_at = CASE WHEN land_lookup_queue.state IN ('valid', 'skipped')
                                    THEN EXCLUDED.available_at ELSE land_lookup_queue.available_at END,
                updated_at = CASE WHEN land_lookup_queue.state IN ('valid', 'skipped')
                                  THEN EXCLUDED.updated_at ELSE land_lookup_queue.updated_at END
            """,
            [(land_id, priority, woreda, now, now) for land_id, priority, woreda in items],
            page_size=1000,
        )
        touched = cur.rowcount
        after = _count_state(cur, "pending")
    inserted = max(after - before, 0)
    return inserted, max(touched - inserted, 0)


def _count_state(cur, state):
    cur.execute("SELECT count(*) AS n FROM land_lookup_queue WHERE state = %s", (state,))
    return cur.fetchone()["n"]


def pending_ids(conn, limit):
    """Queue row ids ready to run, highest priority first."""
    with cursor(conn) as cur:
        cur.execute(
            """
            SELECT id FROM land_lookup_queue
            WHERE state = 'pending' AND available_at <= %s
            ORDER BY priority, available_at, id
            LIMIT %s
            """,
            (utcnow(), limit),
        )
        return [row["id"] for row in cur.fetchall()]


def claim(conn, row_id, max_attempts):
    """Claim one specific pending row. Returns the row, or None if not claimable.

    SKIP LOCKED means a duplicate delivery of the same task simply finds
    nothing to claim instead of doing the work twice.
    """
    with transaction(conn) as cur:
        cur.execute(
            """
            WITH claimed AS (
                SELECT id FROM land_lookup_queue
                WHERE id = %s AND state = 'pending' AND available_at <= %s
                FOR UPDATE SKIP LOCKED
            )
            UPDATE land_lookup_queue q
            SET state = 'claimed', claimed_at = %s, updated_at = %s,
                attempts = q.attempts + 1, max_attempts = %s
            FROM claimed
            WHERE q.id = claimed.id
            RETURNING q.*
            """,
            (row_id, utcnow(), utcnow(), utcnow(), max_attempts),
        )
        return cur.fetchone()


def claim_batch(conn, limit, max_attempts):
    """Claim up to `limit` pending rows, highest priority first."""
    with transaction(conn) as cur:
        cur.execute(
            """
            WITH claimed AS (
                SELECT id FROM land_lookup_queue
                WHERE state = 'pending' AND available_at <= %s
                ORDER BY priority, available_at, id
                LIMIT %s
                FOR UPDATE SKIP LOCKED
            )
            UPDATE land_lookup_queue q
            SET state = 'claimed', claimed_at = %s, updated_at = %s,
                attempts = q.attempts + 1, max_attempts = %s
            FROM claimed
            WHERE q.id = claimed.id
            RETURNING q.*
            """,
            (utcnow(), limit, utcnow(), utcnow(), max_attempts),
        )
        return cur.fetchall()


def finish(conn, row_id, state, matched_by=None, record_count=None,
           error_kind=None, last_error=None):
    """Terminal state for a claimed row: valid | invalid | dead."""
    with transaction(conn) as cur:
        cur.execute(
            """
            UPDATE land_lookup_queue
            SET state = %s, matched_by = %s, record_count = %s,
                error_kind = %s, last_error = %s,
                claimed_at = NULL, updated_at = %s
            WHERE id = %s
            """,
            (state, matched_by, record_count, error_kind, _trim(last_error), utcnow(), row_id),
        )


def release_for_retry(conn, row, error_kind, last_error, delay_seconds, refund_attempt=False):
    """Put a transiently-failed row back to pending after a backoff.

    Returns True if it will be retried, False once attempts are exhausted (the
    row is then marked 'dead' and its records stay pending in Odoo).

    `refund_attempt` undoes the attempt the claim counted, for failures that say
    nothing about the row itself - no rate-limit headroom, or a rejected API
    key. Those must not burn a land_id's retry budget.
    """
    if refund_attempt:
        with transaction(conn) as cur:
            cur.execute(
                """
                UPDATE land_lookup_queue
                SET state = 'pending', claimed_at = NULL,
                    attempts = GREATEST(attempts - 1, 0),
                    available_at = (now() AT TIME ZONE 'utc') + make_interval(secs => %s),
                    error_kind = %s, last_error = %s, updated_at = %s
                WHERE id = %s
                """,
                (delay_seconds, error_kind, _trim(last_error), utcnow(), row["id"]),
            )
        return True

    attempts = row["attempts"]
    max_attempts = row["max_attempts"]
    if attempts >= max_attempts:
        finish(conn, row["id"], "dead", error_kind=error_kind, last_error=last_error)
        return False
    with transaction(conn) as cur:
        cur.execute(
            """
            UPDATE land_lookup_queue
            SET state = 'pending', claimed_at = NULL,
                available_at = (now() AT TIME ZONE 'utc') + make_interval(secs => %s),
                error_kind = %s, last_error = %s, updated_at = %s
            WHERE id = %s
            """,
            (delay_seconds, error_kind, _trim(last_error), utcnow(), row["id"]),
        )
    return True


def reclaim_stuck(conn, timeout_minutes):
    """Return rows claimed by a worker that died back to pending."""
    with transaction(conn) as cur:
        cur.execute(
            """
            UPDATE land_lookup_queue
            SET state = 'pending', claimed_at = NULL, updated_at = %s,
                error_kind = 'stuck', last_error = 'claim timed out'
            WHERE state = 'claimed'
              AND claimed_at < (now() AT TIME ZONE 'utc') - make_interval(mins => %s)
            RETURNING id
            """,
            (utcnow(), timeout_minutes),
        )
        rows = cur.fetchall()
    if rows:
        _logger.warning("Reclaimed %s stuck queue rows", len(rows))
    return len(rows)


def requeue(conn, states=("invalid", "dead")):
    """Reset terminal rows to pending. Used after new parcels land in NRLAIS."""
    with transaction(conn) as cur:
        cur.execute(
            """
            UPDATE land_lookup_queue
            SET state = 'pending', attempts = 0, claimed_at = NULL,
                available_at = %s, updated_at = %s
            WHERE state = ANY(%s)
            RETURNING id
            """,
            (utcnow(), utcnow(), list(states)),
        )
        return len(cur.fetchall())


# --------------------------------------------------------------------------
# change requests
# --------------------------------------------------------------------------

def record_change_request(conn, change_request_id, queue_id, land_record_ids):
    with transaction(conn) as cur:
        cur.execute(
            """
            INSERT INTO land_change_request (change_request_id, queue_id, land_record_ids)
            VALUES (%s, %s, %s) ON CONFLICT (change_request_id) DO NOTHING
            """,
            (change_request_id, queue_id, list(land_record_ids)),
        )


def open_change_requests(conn):
    with cursor(conn) as cur:
        cur.execute(
            """
            SELECT c.*, q.land_id FROM land_change_request c
            JOIN land_lookup_queue q ON q.id = c.queue_id
            WHERE c.status = 'open' AND q.state <> 'claimed'  -- not while a worker is still on it
            ORDER BY c.created_at
            """
        )
        return cur.fetchall()


def settle_change_request(conn, row, status):
    """Close a decided change request and move its queue row along.

    A rejected land_id ends in 'rejected', which enqueue never revives: an
    officer's decision is not sent again.
    """
    with transaction(conn) as cur:
        cur.execute(
            "UPDATE land_change_request SET status = %s, updated_at = %s WHERE change_request_id = %s",
            (status.lower(), utcnow(), row["change_request_id"]),
        )
        if status == "APPROVED":
            cur.execute(
                """
                UPDATE land_lookup_queue SET state = 'valid', updated_at = %s
                WHERE id = %s AND state = 'awaiting' AND NOT EXISTS (
                    SELECT 1 FROM land_change_request WHERE queue_id = %s AND status = 'open')
                """,
                (utcnow(), row["queue_id"], row["queue_id"]),
            )
        else:
            cur.execute(
                """
                UPDATE land_lookup_queue SET state = 'rejected', error_kind = %s, updated_at = %s
                WHERE id = %s AND state <> 'claimed'
                """,
                (REASON_OFFICER, utcnow(), row["queue_id"]),
            )
    if status != "APPROVED":
        record_failures(conn, [
            {"land_record_id": record_id, "land_id": row["land_id"], "reason_code": REASON_OFFICER,
             "reason": f"change request {row['change_request_id']} {status.lower()}; not sent again",
             "record_state": RECORD_UNCHANGED}
            for record_id in row["land_record_ids"]
        ])


def queue_stats(conn):
    with cursor(conn) as cur:
        cur.execute("SELECT state, count(*) AS n FROM land_lookup_queue GROUP BY state")
        return {row["state"]: row["n"] for row in cur.fetchall()}


# --------------------------------------------------------------------------
# failure ledger
# --------------------------------------------------------------------------

def record_failures(conn, failures):
    """Upsert one row per failed land record.

    `failures` are dicts with land_record_id, land_id, partner_id, farmer_id,
    reason_code, reason, identifier, http_status, record_state. Re-failing the
    same record bumps attempts and last_failed_at instead of adding a duplicate,
    and clears any previous resolution.
    """
    if not failures:
        return 0
    now = utcnow()
    rows = [
        (
            f["land_record_id"], f.get("land_id"), f.get("partner_id"), f.get("farmer_id"),
            f.get("woreda"),
            f["reason_code"], _trim(f.get("reason")), f.get("identifier"),
            f.get("http_status"), f.get("record_state"), now, now,
        )
        for f in failures
    ]
    with transaction(conn) as cur:
        psycopg2.extras.execute_values(
            cur,
            """
            INSERT INTO land_lookup_failure (
                land_record_id, land_id, partner_id, farmer_id, woreda,
                reason_code, reason, identifier, http_status, record_state,
                first_failed_at, last_failed_at)
            VALUES %s
            ON CONFLICT (land_record_id) DO UPDATE
            SET land_id      = EXCLUDED.land_id,
                partner_id   = COALESCE(EXCLUDED.partner_id, land_lookup_failure.partner_id),
                farmer_id    = COALESCE(EXCLUDED.farmer_id, land_lookup_failure.farmer_id),
                woreda       = COALESCE(EXCLUDED.woreda, land_lookup_failure.woreda),
                reason_code  = EXCLUDED.reason_code,
                reason       = EXCLUDED.reason,
                identifier   = EXCLUDED.identifier,
                http_status  = EXCLUDED.http_status,
                record_state = EXCLUDED.record_state,
                attempts     = land_lookup_failure.attempts + 1,
                last_failed_at = EXCLUDED.last_failed_at,
                resolved_at  = NULL
            """,
            rows,
            page_size=1000,
        )
    return len(rows)


def resolve_failures(conn, land_record_ids):
    """Close open failures for records that have since succeeded."""
    if not land_record_ids:
        return 0
    with transaction(conn) as cur:
        cur.execute(
            """
            UPDATE land_lookup_failure
            SET resolved_at = %s
            WHERE land_record_id = ANY(%s) AND resolved_at IS NULL
            RETURNING id
            """,
            (utcnow(), list(land_record_ids)),
        )
        return len(cur.fetchall())


def failure_stats(conn):
    with cursor(conn) as cur:
        cur.execute(
            """
            SELECT reason_code, count(*) AS n
            FROM land_lookup_failure WHERE resolved_at IS NULL
            GROUP BY reason_code ORDER BY n DESC
            """
        )
        return {row["reason_code"]: row["n"] for row in cur.fetchall()}


def open_failures(conn, limit=100, reason_code=None):
    with cursor(conn) as cur:
        cur.execute(
            """
            SELECT farmer_id, partner_id, land_id, land_record_id, reason_code,
                   reason, identifier, http_status, record_state, attempts, last_failed_at
            FROM land_lookup_failure
            WHERE resolved_at IS NULL AND (%s IS NULL OR reason_code = %s)
            ORDER BY last_failed_at DESC
            LIMIT %s
            """,
            (reason_code, reason_code, limit),
        )
        return cur.fetchall()


def _trim(text, limit=2000):
    if text is None:
        return None
    text = str(text)
    return text if len(text) <= limit else text[:limit] + "..."
