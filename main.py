"""CLI for the NRLAIS land API service.

The Celery worker and Beat are the normal way to run this (see entrypoint.sh);
this CLI is for bootstrapping, dry runs, one-off catch-up runs and reading the
failure ledger without a broker.

    python main.py init-db                 # create the control DB + tables
    python main.py preview --limit 50      # dry run: fetch, report, write nothing
    python main.py enqueue                 # refresh the queue from Odoo
    python main.py run --limit 500         # claim + process in this process
    python main.py approvals               # approve + settle change requests
    python main.py status                  # queue and failure counts
    python main.py failures --csv out.csv  # open failures with farmer/partner/land id
    python main.py requeue                 # invalid + dead -> pending
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import sys

import analytics
import approvals
import store
from config import get_config
from db import (
    connect_control,
    connect_odoo,
    ensure_control_database,
    ensure_schema,
)
from nrlais import NrlaisClient
from worker import enqueue_pending, preview, run_batch


def _setup_logging(config):
    logging.basicConfig(
        level=getattr(logging, config.log_level.upper(), logging.INFO),
        format="%(asctime)s - %(levelname)s - %(message)s",
    )


def cmd_init_db(args, config):
    ensure_control_database()
    conn = connect_control()
    try:
        ensure_schema(conn)
    finally:
        conn.close()
    print(f"Control database ready: {config.control_pg_database or config.control_database_url}")


def cmd_enqueue(args, config):
    ctrl, odoo_conn = connect_control(), connect_odoo()
    try:
        ensure_schema(ctrl)
        summary = enqueue_pending(ctrl, odoo_conn, config)
        summary.update(store.queue_stats(ctrl))
    finally:
        ctrl.close(); odoo_conn.close()
    print(json.dumps(summary, indent=2, default=str))

    if args.dispatch:
        from tasks import drain  # imported late: only this path needs a broker
        for _ in range(config.max_parallel_drains):
            drain.apply_async(queue=config.lookup_queue)
        print(f"Dispatched {config.max_parallel_drains} drain tasks to Celery")


def cmd_run(args, config):
    config.validate()
    ctrl, odoo_conn = connect_control(), connect_odoo()
    try:
        ensure_schema(ctrl)
        client = NrlaisClient(config)
        summary = run_batch(ctrl, odoo_conn, client, config, args.limit)
        summary.update(store.queue_stats(ctrl))
    finally:
        ctrl.close(); odoo_conn.close()
    print(json.dumps(summary, indent=2, default=str))


def cmd_approvals(args, config):
    ctrl = connect_control()
    try:
        summary = approvals.run(ctrl, config)
    finally:
        ctrl.close()
    print(json.dumps(summary, indent=2, default=str))


def cmd_preview(args, config):
    config.validate()
    odoo_conn = connect_odoo()
    try:
        client = NrlaisClient(config)
        counts = preview(odoo_conn, client, config, args.limit)
    finally:
        odoo_conn.close()
    print(json.dumps(counts, indent=2, default=str))
    print("\nDRY RUN - nothing was written to either database.")


def cmd_analytics(args, config):
    """Recompute the dashboard snapshot the UI reads."""
    conn = connect_control()
    try:
        ensure_schema(conn)
        payload = analytics.refresh(conn, config.woreda, config.analytics_keep)
    finally:
        conn.close()
    print(json.dumps({k: v for k, v in payload.items() if k != "prefixes"}, indent=2, default=str))


def cmd_status(args, config):
    ctrl = connect_control()
    try:
        queue = store.queue_stats(ctrl)
        failures = store.failure_stats(ctrl)
    finally:
        ctrl.close()
    if config.woreda:
        print(f"woreda scope: {', '.join(config.woreda)}")
    print("queue:")
    for state, count in sorted(queue.items()):
        print(f"  {state:<10} {count:>10,}")
    print("open failures by reason:")
    if not failures:
        print("  (none)")
    for reason, count in failures.items():
        print(f"  {reason:<26} {count:>10,}")


def cmd_failures(args, config):
    ctrl = connect_control()
    try:
        rows = store.open_failures(ctrl, args.limit, args.reason)
    finally:
        ctrl.close()

    if not rows:
        print("No open failures.")
        return

    fields = ["farmer_id", "partner_id", "land_id", "land_record_id", "reason_code",
              "reason", "identifier", "http_status", "record_state", "attempts",
              "last_failed_at"]
    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            writer.writerows({field: row[field] for field in fields} for row in rows)
        print(f"Wrote {len(rows):,} open failures to {args.csv}")
        return

    print(f"{'farmer_id':<14}{'partner':>8}{'  land_id':<28}{'reason':<26}detail")
    for row in rows:
        print(f"{str(row['farmer_id'] or '-'):<14}{row['partner_id'] or 0:>8}  "
              f"{str(row['land_id'] or '-'):<28}{row['reason_code']:<26}"
              f"{(row['reason'] or '')[:60]}")


def cmd_requeue(args, config):
    states = tuple(s.strip() for s in args.states.split(",") if s.strip())
    ctrl = connect_control()
    try:
        count = store.requeue(ctrl, states)
    finally:
        ctrl.close()
    print(f"Requeued {count:,} rows from {states}")


def main():
    parser = argparse.ArgumentParser(description="NRLAIS land API service")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="Create the control database and tables")

    p_enqueue = sub.add_parser("enqueue", help="Copy Odoo's pending land_ids into the queue")
    p_enqueue.add_argument("--dispatch", action="store_true",
                           help="Also send drain tasks to Celery (needs a broker)")

    p_run = sub.add_parser("run", help="Claim and process queued land_ids in this process")
    p_run.add_argument("--limit", type=int, default=1000, help="Max land_ids this run")

    p_preview = sub.add_parser("preview", help="Dry run: fetch and report, write nothing")
    p_preview.add_argument("--limit", type=int, default=50, help="Max land_ids to sample")

    sub.add_parser("approvals", help="Approve and settle this service's change requests")
    sub.add_parser("status", help="Queue and failure counts")
    sub.add_parser("analytics", help="Recompute the dashboard snapshot")

    p_failures = sub.add_parser("failures", help="Open failures with farmer/partner/land id")
    p_failures.add_argument("--limit", type=int, default=50)
    p_failures.add_argument("--reason", help="Filter by reason_code")
    p_failures.add_argument("--csv", help="Write to this CSV file instead of stdout")

    p_requeue = sub.add_parser("requeue", help="Reset terminal queue rows to pending")
    p_requeue.add_argument("--states", default="invalid,dead")

    args = parser.parse_args()
    config = get_config()
    _setup_logging(config)

    handlers = {
        "init-db": cmd_init_db, "enqueue": cmd_enqueue, "run": cmd_run,
        "preview": cmd_preview, "status": cmd_status, "failures": cmd_failures,
        "analytics": cmd_analytics, "approvals": cmd_approvals,
        "requeue": cmd_requeue,
    }
    try:
        handlers[args.command](args, config)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
