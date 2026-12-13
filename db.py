"""Connections and the control-plane schema.

Two databases, never mixed:

  connect_control()  this service's own DB - queue, failure ledger, run log.
  connect_odoo()     the registry DB - its read-only land view.

There is no transaction spanning both, so the design is at-least-once: a task
that dies between "wrote the Odoo record" and "marked the queue row" is
redelivered and simply redoes the same idempotent UPDATE.
"""

from __future__ import annotations

import json
import logging
import urllib.parse
from contextlib import contextmanager
from datetime import datetime, timezone

import psycopg2
import psycopg2.extras

from config import get_config

_logger = logging.getLogger(__name__)


SCHEMA_STATEMENTS = [
    # --- queue: one row per distinct land_id --------------------------------
    # A land_id is the unit of work because it is the unit of API cost: several
    # g2p_land_information rows can share one land_id and must not each pay for
    # their own lookup.
    """
    CREATE TABLE IF NOT EXISTS land_lookup_queue (
        id            bigserial PRIMARY KEY,
        land_id       text NOT NULL,
        state         text NOT NULL DEFAULT 'pending',
        priority      smallint NOT NULL DEFAULT 0,
        attempts      smallint NOT NULL DEFAULT 0,
        max_attempts  smallint NOT NULL DEFAULT 4,
        available_at  timestamp DEFAULT (now() AT TIME ZONE 'utc'),
        claimed_at    timestamp,
        matched_by    text,
        record_count  integer,
        error_kind    text,
        last_error    text,
        created_at    timestamp DEFAULT (now() AT TIME ZONE 'utc'),
        updated_at    timestamp DEFAULT (now() AT TIME ZONE 'utc')
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS land_lookup_queue_land_id_uniq "
    "ON land_lookup_queue (land_id)",
    # which woreda the land records behind this id belong to, captured at
    # enqueue time so the dashboard can show and filter by it without joining
    # back into the registry
    "ALTER TABLE land_lookup_queue ADD COLUMN IF NOT EXISTS woreda text",
    "CREATE INDEX IF NOT EXISTS land_lookup_queue_woreda_idx ON land_lookup_queue (woreda)",
    # priority 0 = never attempted in Odoo (integration_status IS NULL),
    # 1 = a previous run marked it invalid. Claims order by priority first.
    "CREATE INDEX IF NOT EXISTS land_lookup_queue_pending_idx "
    "ON land_lookup_queue (priority, available_at, id) WHERE state = 'pending'",
    "CREATE INDEX IF NOT EXISTS land_lookup_queue_claimed_idx "
    "ON land_lookup_queue (state, claimed_at) WHERE state = 'claimed'",
    "CREATE INDEX IF NOT EXISTS land_lookup_queue_state_idx ON land_lookup_queue (state)",

    # --- failure ledger: one row per FAILED LAND RECORD ----------------------
    # Keyed on the Odoo record, not the land_id, so a failure always carries the
    # farmer it belongs to. farmer_id/partner_id are denormalised copies taken
    # at failure time - the point of this table is to be readable on its own,
    # without a join back into the registry DB.
    """
    CREATE TABLE IF NOT EXISTS land_lookup_failure (
        id             bigserial PRIMARY KEY,
        land_record_id text NOT NULL,
        land_id        text,
        partner_id     text,
        farmer_id      text,
        reason_code    text NOT NULL,
        reason         text,
        identifier     text,
        http_status    integer,
        record_state   text,
        attempts       smallint NOT NULL DEFAULT 1,
        first_failed_at timestamp DEFAULT (now() AT TIME ZONE 'utc'),
        last_failed_at  timestamp DEFAULT (now() AT TIME ZONE 'utc'),
        resolved_at     timestamp
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS land_lookup_failure_record_uniq "
    "ON land_lookup_failure (land_record_id)",
    "CREATE INDEX IF NOT EXISTS land_lookup_failure_land_id_idx "
    "ON land_lookup_failure (land_id)",
    "CREATE INDEX IF NOT EXISTS land_lookup_failure_farmer_idx "
    "ON land_lookup_failure (farmer_id)",
    "ALTER TABLE land_lookup_failure ADD COLUMN IF NOT EXISTS woreda text",
    "CREATE INDEX IF NOT EXISTS land_lookup_failure_open_idx "
    "ON land_lookup_failure (reason_code, last_failed_at) WHERE resolved_at IS NULL",

    # --- change requests: one row per change request sent to the registry -----
    """
    CREATE TABLE IF NOT EXISTS land_change_request (
        change_request_id text PRIMARY KEY,
        queue_id          bigint NOT NULL,
        land_record_ids   text[] NOT NULL,
        status            text NOT NULL DEFAULT 'open',
        created_at        timestamp DEFAULT (now() AT TIME ZONE 'utc'),
        updated_at        timestamp DEFAULT (now() AT TIME ZONE 'utc')
    )
    """,
    "CREATE INDEX IF NOT EXISTS land_change_request_queue_idx ON land_change_request (queue_id)",

    # --- run log -------------------------------------------------------------
    """
    CREATE TABLE IF NOT EXISTS land_lookup_run_log (
        id         bigserial PRIMARY KEY,
        created_at timestamp DEFAULT (now() AT TIME ZONE 'utc'),
        kind       text,
        report     jsonb
    )
    """,

    # --- analytics snapshots -------------------------------------------------
    # The dashboard aggregates over ~1M queue rows. Doing that per page load is
    # seconds of work every 15s; instead Beat stores a snapshot and the UI reads
    # the newest one.
    """
    CREATE TABLE IF NOT EXISTS land_lookup_analytics (
        id          bigserial PRIMARY KEY,
        computed_at timestamp DEFAULT (now() AT TIME ZONE 'utc'),
        took_ms     integer,
        payload     jsonb NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS land_lookup_analytics_recent_idx "
    "ON land_lookup_analytics (computed_at DESC)",

    # --- open failures, newest first ----------------------------------------
    """
    CREATE OR REPLACE VIEW land_lookup_open_failures AS
    SELECT farmer_id, partner_id, land_id, land_record_id,
           reason_code, reason, identifier, http_status, record_state,
           attempts, first_failed_at, last_failed_at
    FROM land_lookup_failure
    WHERE resolved_at IS NULL
    ORDER BY last_failed_at DESC
    """,
]


def utcnow():
    """Naive UTC, matching the timestamp-without-timezone columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _connect(url, host, port, dbname, user, password):
    if url:
        conn = psycopg2.connect(url)
    else:
        conn = psycopg2.connect(
            host=host, port=port, dbname=dbname, user=user, password=password,
            connect_timeout=10,
        )
    conn.autocommit = False
    return conn


def connect_control():
    config = get_config()
    return _connect(
        config.control_database_url, config.control_pg_host, config.control_pg_port,
        config.control_pg_database, config.control_pg_user, config.control_pg_password,
    )


def connect_odoo():
    config = get_config()
    return _connect(
        config.odoo_database_url, config.odoo_pg_host, config.odoo_pg_port,
        config.odoo_pg_database, config.odoo_pg_user, config.odoo_pg_password,
    )


def control_dsn_parts():
    """(admin_url, dbname) for the control DB, used to CREATE DATABASE."""
    config = get_config()
    if config.control_database_url:
        parsed = urllib.parse.urlparse(config.control_database_url)
        dbname = (parsed.path or "").lstrip("/")
        return parsed._replace(path="/postgres").geturl(), dbname
    admin = (
        f"host={config.control_pg_host} port={config.control_pg_port} "
        f"dbname=postgres user={config.control_pg_user} "
        f"password={config.control_pg_password}"
    )
    return admin, config.control_pg_database


def ensure_control_database():
    """Create the control database if it does not exist yet.

    Without this a fresh deployment crash-loops until someone runs createdb.
    CREATE DATABASE cannot run inside a transaction, hence autocommit.
    """
    config = get_config()
    if not config.control_auto_create:
        return
    admin_url, dbname = control_dsn_parts()
    if not dbname:
        return
    try:
        connect_control().close()
        return  # already exists
    except psycopg2.OperationalError as exc:
        if "does not exist" not in str(exc):
            raise  # a real connection problem - surface it

    admin = psycopg2.connect(admin_url)
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute('CREATE DATABASE "%s"' % dbname.replace('"', '""'))
        _logger.info("Created control database %r", dbname)
    except psycopg2.errors.DuplicateDatabase:
        pass  # created concurrently by another role
    finally:
        admin.close()


@contextmanager
def cursor(conn, commit=False):
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        yield cur
        if commit:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


@contextmanager
def transaction(conn):
    """One unit of work: commit on success, roll back on any exception."""
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()


def ensure_schema(conn):
    with cursor(conn, commit=True) as cur:
        for statement in SCHEMA_STATEMENTS:
            cur.execute(statement)
    _logger.info("Control-plane schema ready")


def record_run(conn, kind, summary):
    with cursor(conn, commit=True) as cur:
        cur.execute(
            "INSERT INTO land_lookup_run_log (kind, report) VALUES (%s, %s)",
            (kind, json.dumps(summary, default=str)),
        )
