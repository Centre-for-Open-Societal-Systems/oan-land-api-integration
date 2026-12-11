"""The dashboard's numbers, computed once and stored.

Aggregating ~1M queue rows per page load is seconds of database work every
refresh. Beat runs `refresh()` on a schedule instead, and the API serves the
newest snapshot - so the UI is a single indexed row read.

The payload is deliberately whole: everything the page draws comes from one
snapshot, so nothing on screen is half a minute newer than the rest.
"""

from __future__ import annotations

import json
import logging
import time

from db import cursor, transaction, utcnow

_logger = logging.getLogger(__name__)

STATES = ("pending", "claimed", "awaiting", "valid", "invalid", "rejected", "dead", "skipped")


def compute(conn, woredas=None, prefix_limit=15):
    """Aggregate the control database into one payload."""
    started = time.monotonic()
    with cursor(conn) as cur:
        cur.execute("SELECT state, count(*) AS n FROM land_lookup_queue GROUP BY state")
        by_state = {row["state"]: row["n"] for row in cur.fetchall()}

        cur.execute(
            """
            SELECT matched_by, count(*) AS n, coalesce(sum(record_count), 0) AS records
              FROM land_lookup_queue WHERE state = 'valid' GROUP BY matched_by
            """
        )
        matched_by = [dict(row) for row in cur.fetchall()]

        cur.execute(
            """
            SELECT reason_code, count(*) AS n
              FROM land_lookup_failure WHERE resolved_at IS NULL
             GROUP BY reason_code ORDER BY n DESC
            """
        )
        reasons = [dict(row) for row in cur.fetchall()]

        cur.execute(
            """
            SELECT count(*) FILTER (WHERE updated_at > now() - interval '1 hour')     AS last_hour,
                   count(*) FILTER (WHERE updated_at > now() - interval '10 minutes') AS last_10min
              FROM land_lookup_queue WHERE state <> 'pending'
            """
        )
        throughput = dict(cur.fetchone() or {})

        cur.execute(
            "SELECT coalesce(sum(record_count), 0) AS n FROM land_lookup_queue WHERE state = 'valid'"
        )
        enriched_records = cur.fetchone()["n"]

        cur.execute(
            """
            SELECT coalesce(woreda, '(unknown)') AS woreda,
                   count(*) FILTER (WHERE state = 'valid')   AS matched,
                   count(*) FILTER (WHERE state = 'invalid') AS not_found,
                   count(*) FILTER (WHERE state = 'pending') AS pending,
                   count(*)                                  AS total
              FROM land_lookup_queue
             GROUP BY 1 ORDER BY total DESC LIMIT 30
            """
        )
        by_woreda = [dict(row) for row in cur.fetchall()]

        cur.execute(
            """
            SELECT upper(split_part(land_id, '/', 1) || '/' || split_part(land_id, '/', 2)) AS prefix,
                   count(*) FILTER (WHERE state = 'valid')   AS matched,
                   count(*) FILTER (WHERE state = 'invalid') AS not_found,
                   count(*)                                  AS total
              FROM land_lookup_queue
             GROUP BY 1 ORDER BY matched DESC, total DESC LIMIT %s
            """,
            (prefix_limit,),
        )
        prefixes = [dict(row) for row in cur.fetchall()]

    total = sum(by_state.values())
    return {
        "by_state": {state: by_state.get(state, 0) for state in STATES},
        "total": total,
        "done": sum(by_state.get(s, 0) for s in ("awaiting", "valid", "invalid", "rejected", "dead", "skipped")),
        "matched_by": matched_by,
        "reasons": reasons,
        "throughput": throughput,
        "enriched_records": enriched_records,
        "prefixes": prefixes,
        "by_woreda": by_woreda,
        "woreda": list(woredas or []),
        "generated_at": utcnow().isoformat(timespec="seconds"),
        "took_ms": int((time.monotonic() - started) * 1000),
    }


def save(conn, payload, keep=200):
    """Store a snapshot and trim the history."""
    with transaction(conn) as cur:
        cur.execute(
            "INSERT INTO land_lookup_analytics (took_ms, payload) VALUES (%s, %s) RETURNING id",
            (payload.get("took_ms"), json.dumps(payload, default=str)),
        )
        new_id = cur.fetchone()["id"]
        # strictly older than the oldest row we are keeping - `<=` here would
        # delete that row too, leaving history one snapshot deep
        cur.execute(
            """
            DELETE FROM land_lookup_analytics
             WHERE id < (SELECT min(id) FROM (
                   SELECT id FROM land_lookup_analytics ORDER BY id DESC LIMIT %s) keep)
            """,
            (keep,),
        )
    return new_id


def latest(conn, max_age_seconds=None):
    """Newest snapshot, or None when there is none / it is too old."""
    with cursor(conn) as cur:
        cur.execute(
            """
            SELECT payload, computed_at,
                   extract(epoch FROM (now() AT TIME ZONE 'utc') - computed_at) AS age
              FROM land_lookup_analytics ORDER BY id DESC LIMIT 1
            """
        )
        row = cur.fetchone()
    if not row:
        return None
    if max_age_seconds is not None and row["age"] is not None and row["age"] > max_age_seconds:
        return None
    payload = dict(row["payload"])
    payload["age_seconds"] = int(row["age"] or 0)
    payload["stale"] = False
    return payload


def refresh(conn, woredas=None, keep=200):
    payload = compute(conn, woredas)
    save(conn, payload, keep)
    _logger.info("Analytics refreshed in %sms: %s of %s land IDs done",
                 payload["took_ms"], payload["done"], payload["total"])
    return payload


def history(conn, limit=48):
    """Recent snapshots, oldest first - for the progress-over-time sparkline."""
    with cursor(conn) as cur:
        cur.execute(
            """
            SELECT computed_at,
                   (payload->'by_state'->>'valid')::bigint   AS valid,
                   (payload->'by_state'->>'invalid')::bigint AS invalid,
                   (payload->'by_state'->>'pending')::bigint AS pending,
                   (payload->>'done')::bigint                AS done
              FROM land_lookup_analytics ORDER BY id DESC LIMIT %s
            """,
            (limit,),
        )
        return list(reversed([dict(row) for row in cur.fetchall()]))
