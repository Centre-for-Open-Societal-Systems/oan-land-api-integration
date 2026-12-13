"""Celery tasks.

Topology:

    Beat ── land.enqueue ──────► copies Odoo's outstanding land_ids into
                                 land_lookup_queue (never-attempted first),
                                 then starts N land.drain tasks
    Beat ── land.reclaim_stuck ► returns timed-out 'claimed' rows to 'pending'

    land.drain ─► claims a batch, looks each land_id up, writes the results,
                  and re-dispatches itself while work remains.

Workers pull work from the queue table rather than receiving land_ids in the
message, so a duplicate delivery finds nothing to claim and exits.

Each task opens and closes its own DB connections; connections are never shared
across the worker pool.
"""

from __future__ import annotations

import logging

from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import worker_ready

import analytics
import analytics
import approvals
import store
from celery_app import app
from config import get_config
from db import (
    connect_control,
    connect_odoo,
    ensure_control_database,
    ensure_schema,
    record_run,
    utcnow,
)
from nrlais import NrlaisClient
from worker import enqueue_pending, process_row

_logger = logging.getLogger(__name__)

_CLIENT = None


def _client(config):
    """One client (and one connection pool) per worker process."""
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = NrlaisClient(config)
    return _CLIENT


def _with_conns(fn):
    ctrl = connect_control()
    odoo_conn = connect_odoo()
    try:
        return fn(ctrl, odoo_conn)
    finally:
        for conn in (ctrl, odoo_conn):
            try:
                conn.close()
            except Exception:
                pass


@worker_ready.connect
def _ensure_schema_on_boot(**_kwargs):
    """Create the control DB + tables when a worker comes up."""
    try:
        config = get_config()
        config.validate()
        ensure_control_database()
        ctrl = connect_control()
        try:
            ensure_schema(ctrl)
        finally:
            ctrl.close()
        _logger.info("Worker ready: %s", config.describe())
    except Exception:
        _logger.exception("Worker boot check failed")


@app.task(name="land.enqueue", bind=True)
def enqueue(self, dispatch=True):
    """Refresh the queue from Odoo, then start draining it."""
    config = get_config()

    def _run(ctrl, odoo_conn):
        ensure_schema(ctrl)
        summary = enqueue_pending(ctrl, odoo_conn, config)
        summary.update(store.queue_stats(ctrl))
        summary["finished_at"] = utcnow()
        record_run(ctrl, "enqueue", summary)
        return summary

    summary = _with_conns(_run)

    started = 0
    if dispatch:
        pending = summary.get("pending", 0)
        started = max(1, min(config.max_parallel_drains,
                             -(-pending // max(config.batch_size, 1)))) if pending else 0
        for _ in range(started):
            drain.apply_async(queue=config.lookup_queue)

    refresh_analytics.apply_async(queue=config.control_queue)
    _logger.info("Enqueue %s, started %s drain tasks", summary, started)
    return {**summary, "drains_started": started}


@app.task(name="land.drain", bind=True)
def drain(self):
    """Claim a batch of land_ids, process them, continue while work remains."""
    config = get_config()
    client = _client(config)
    counts = {}
    claimed = 0

    ctrl = connect_control()
    odoo_conn = connect_odoo()
    try:
        rows = store.claim_batch(ctrl, config.batch_size, config.max_attempts)
        claimed = len(rows)
        for row in rows:
            try:
                outcome = process_row(ctrl, odoo_conn, client, config, row)
                counts[outcome["outcome"]] = counts.get(outcome["outcome"], 0) + 1
            except SoftTimeLimitExceeded:
                # give the row back before the hard limit kills the process
                store.release_for_retry(ctrl, row, "timeout", "task soft time limit",
                                        config.backoff_for(row["attempts"]))
                raise
            except Exception as exc:
                _logger.exception("land_id %s failed", row["land_id"])
                store.release_for_retry(ctrl, row, type(exc).__name__, str(exc),
                                        config.backoff_for(row["attempts"]))
                counts["exception"] = counts.get("exception", 0) + 1
    finally:
        for conn in (ctrl, odoo_conn):
            try:
                conn.close()
            except Exception:
                pass

    # a full batch means there is very likely more waiting
    if claimed >= config.batch_size:
        drain.apply_async(queue=config.lookup_queue)

    _logger.info("Drained %s land_ids: %s", claimed, counts)
    return {"claimed": claimed, **counts}


@app.task(name="land.refresh_analytics", bind=True)
def refresh_analytics(self):
    """Recompute the dashboard snapshot so the UI never aggregates live."""
    config = get_config()
    ctrl = connect_control()
    try:
        payload = analytics.refresh(ctrl, config.woreda, config.analytics_keep)
    finally:
        ctrl.close()
    return {"took_ms": payload["took_ms"], "done": payload["done"], "total": payload["total"]}


@app.task(name="land.refresh_analytics", bind=True)
def refresh_analytics(self):
    """Recompute the dashboard snapshot so the UI never aggregates on demand."""
    config = get_config()
    ctrl = connect_control()
    try:
        payload = analytics.refresh(ctrl, config.woreda, config.analytics_keep)
    finally:
        ctrl.close()
    return {"took_ms": payload["took_ms"], "total": payload["total"], "done": payload["done"]}


@app.task(name="land.approvals", bind=True)
def run_approvals(self):
    """Approve our open change requests and settle the decided ones."""
    config = get_config()
    ctrl = connect_control()
    try:
        return approvals.run(ctrl, config)
    finally:
        ctrl.close()


@app.task(name="land.reclaim_stuck", bind=True)
def reclaim_stuck(self):
    config = get_config()
    ctrl = connect_control()
    try:
        reclaimed = store.reclaim_stuck(ctrl, config.claim_timeout_minutes)
    finally:
        ctrl.close()
    if reclaimed:
        drain.apply_async(queue=config.lookup_queue)
    return {"reclaimed": reclaimed}


@app.task(name="land.requeue", bind=True)
def requeue(self, states=("invalid", "dead")):
    """Reset terminal rows to pending - use after new parcels reach NRLAIS."""
    config = get_config()
    ctrl = connect_control()
    try:
        count = store.requeue(ctrl, tuple(states))
        record_run(ctrl, "requeue", {"requeued": count, "states": list(states)})
    finally:
        ctrl.close()
    if count:
        drain.apply_async(queue=config.lookup_queue)
    return {"requeued": count}
