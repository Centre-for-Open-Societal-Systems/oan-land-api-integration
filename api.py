"""FastAPI application: the operator view over the lookup queue.

    GET  /                       the UI
    GET  /api/stats              KPI counts, failure reasons, throughput
    GET  /api/records            land IDs: when requested, state, matched by
    GET  /api/prefixes           which id prefixes actually resolve
    POST /api/records/{id}/retry put one land ID back in the queue
    POST /api/retry              bulk requeue (invalid / dead)
    POST /v1/lookups             NRLAIS lookup for the registry's intake (lookups.py)
    GET  /healthz  /readyz       liveness / readiness

Read-only against the registry; everything it writes goes to this service's
own control database, and a retry is just a queue row set back to 'pending' -
the workers pick it up on their next claim.
"""

from __future__ import annotations

import logging
import os

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse

import analytics
import lookups
import store
from config import get_config
from db import connect_control, cursor, ensure_control_database, ensure_schema, utcnow

_logger = logging.getLogger(__name__)

_UI_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "index.html")

app = FastAPI(
    title="Land API Service",
    version="1.0.0",
    description="NRLAIS land-record enrichment: queue, matches and failures.",
)

app.include_router(lookups.router)

# terminal states a land_id can end in, in display order
STATES = ("pending", "claimed", "awaiting", "valid", "invalid", "rejected", "dead", "skipped")


@app.on_event("startup")
def _startup():
    try:
        ensure_control_database()
        conn = connect_control()
        try:
            ensure_schema(conn)
        finally:
            conn.close()
    except Exception:
        _logger.exception("Startup schema check failed")


def _control():
    return connect_control()


@app.get("/healthz", include_in_schema=False)
def healthz():
    return {"status": "ok"}


@app.get("/readyz", include_in_schema=False)
def readyz():
    conn = _control()
    try:
        with cursor(conn) as cur:
            cur.execute("SELECT 1")
        return {"status": "ready"}
    except Exception as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    finally:
        conn.close()


@app.get("/api/stats")
def stats(fresh: bool = Query(False, description="recompute instead of reading the snapshot")):
    """KPIs from the stored snapshot - a single indexed row read.

    Beat refreshes it every LAND_SVC_ANALYTICS_SCHEDULE_SECONDS. Aggregating
    ~1M queue rows per page load is what made the dashboard slow; the only time
    this computes live is when there is no snapshot yet, or it has gone stale
    (Beat down), or ?fresh=1 is asked for explicitly.
    """
    config = get_config()
    conn = _control()
    try:
        payload = None if fresh else analytics.latest(conn, config.analytics_max_age_seconds)
        if payload is None:
            payload = analytics.compute(conn, config.woreda)
            analytics.save(conn, payload, config.analytics_keep)
            payload["age_seconds"] = 0
            payload["stale"] = True          # computed on demand, not by Beat
        return payload
    finally:
        conn.close()


@app.get("/api/history")
def history(limit: int = Query(48, ge=2, le=500)):
    """Recent snapshots, oldest first - progress over time."""
    conn = _control()
    try:
        return {"rows": analytics.history(conn, limit)}
    finally:
        conn.close()


@app.get("/api/records")
def records(
    q: str | None = Query(None, description="land id, farmer id or partner id"),
    state: str | None = Query(None, description="queue state"),
    reason: str | None = Query(None, description="open failure reason_code"),
    woreda: str | None = Query(None, description="woreda code or name"),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    order: str = Query("updated_at", pattern="^(updated_at|created_at|land_id)$"),
):
    """One row per land ID, with who it belongs to and how it resolved."""
    where, params = [], []
    if state:
        where.append("q.state = %s")
        params.append(state)
    if reason:
        where.append(
            "EXISTS (SELECT 1 FROM land_lookup_failure f WHERE f.land_id = q.land_id "
            "AND f.resolved_at IS NULL AND f.reason_code = %s)"
        )
        params.append(reason)
    if woreda:
        where.append("q.woreda = %s")
        params.append(woreda)
    if q:
        where.append(
            "(q.land_id ILIKE %s OR EXISTS (SELECT 1 FROM land_lookup_failure f "
            " WHERE f.land_id = q.land_id AND (f.farmer_id ILIKE %s OR f.partner_id::text = %s)))"
        )
        params.extend([f"%{q}%", f"%{q}%", q.strip()])

    clause = ("WHERE " + " AND ".join(where)) if where else ""
    sql = f"""
        SELECT q.id, q.land_id, q.woreda, q.state, q.matched_by, q.record_count, q.attempts,
               q.max_attempts, q.priority, q.error_kind, q.last_error,
               q.created_at, q.updated_at, q.available_at,
               f.farmers, f.partners, f.reason_code, f.reason
          FROM land_lookup_queue q
          LEFT JOIN LATERAL (
              SELECT string_agg(DISTINCT farmer_id, ', ')     AS farmers,
                     string_agg(DISTINCT partner_id::text, ', ') AS partners,
                     min(reason_code)                          AS reason_code,
                     min(reason)                               AS reason
                FROM land_lookup_failure
               WHERE land_id = q.land_id AND resolved_at IS NULL
          ) f ON true
          {clause}
         ORDER BY q.{order} DESC NULLS LAST
         LIMIT %s OFFSET %s
    """
    count_sql = f"SELECT count(*) AS n FROM land_lookup_queue q {clause}"

    conn = _control()
    try:
        with cursor(conn) as cur:
            if where:
                cur.execute(count_sql, params)
                total = cur.fetchone()["n"]
            else:
                # unfiltered count over ~1M rows is a seq scan; the snapshot
                # already knows it
                snap = analytics.latest(conn, get_config().analytics_max_age_seconds)
                if snap:
                    total = snap["total"]
                else:
                    cur.execute(count_sql, params)
                    total = cur.fetchone()["n"]
            cur.execute(sql, params + [limit, offset])
            rows = [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()
    return {"total": total, "limit": limit, "offset": offset, "rows": rows}


@app.get("/api/woredas")
def woredas():
    """Per-woreda breakdown, from the same snapshot."""
    config = get_config()
    conn = _control()
    try:
        payload = analytics.latest(conn, config.analytics_max_age_seconds)
        if payload is None:
            payload = analytics.compute(conn, config.woreda)
            analytics.save(conn, payload, config.analytics_keep)
        return {"rows": payload.get("by_woreda") or []}
    finally:
        conn.close()


@app.get("/api/prefixes")
def prefixes(limit: int = Query(15, ge=1, le=100)):
    """Which id prefixes resolve and which never do - from the same snapshot."""
    config = get_config()
    conn = _control()
    try:
        payload = analytics.latest(conn, config.analytics_max_age_seconds)
        if payload is None:
            payload = analytics.compute(conn, config.woreda, prefix_limit=limit)
            analytics.save(conn, payload, config.analytics_keep)
        return {"rows": (payload.get("prefixes") or [])[:limit]}
    finally:
        conn.close()


@app.post("/api/records/{row_id}/retry")
def retry_one(row_id: int):
    """Put one land ID back to pending, whatever state it ended in."""
    conn = _control()
    try:
        with cursor(conn, commit=True) as cur:
            cur.execute(
                """
                UPDATE land_lookup_queue
                   SET state = 'pending', attempts = 0, claimed_at = NULL,
                       available_at = %s, updated_at = %s
                 WHERE id = %s
                RETURNING land_id, state
                """,
                (utcnow(), utcnow(), row_id),
            )
            row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail=f"queue row {row_id} not found")
        return {"land_id": row["land_id"], "state": row["state"]}
    finally:
        conn.close()


@app.post("/api/retry")
def retry_bulk(states: str = Query("invalid,dead", description="comma separated")):
    """Bulk requeue - the UI's 'retry all' for a given set of states."""
    wanted = tuple(s.strip() for s in states.split(",") if s.strip())
    unknown = [s for s in wanted if s not in STATES]
    if unknown:
        raise HTTPException(status_code=400, detail=f"unknown states: {unknown}")
    conn = _control()
    try:
        return {"requeued": store.requeue(conn, wanted), "states": list(wanted)}
    finally:
        conn.close()


@app.get("/api/config")
def configuration():
    """What this deployment is scoped to, for the page header."""
    config = get_config()
    return {
        "woreda": config.woreda,
        "data_depth": config.data_depth,
        "identifiers": config.identifiers,
        "analytics_schedule_seconds": config.analytics_schedule_seconds,
    }


@app.get("/", include_in_schema=False)
def index():
    if not os.path.exists(_UI_FILE):
        raise HTTPException(status_code=404, detail="UI not built into this image")
    return FileResponse(_UI_FILE)
