"""Reads and writes against the registry (Gen2 Farmer Registry).

Reads come from the registry's read-only view; writes go to its Partner API as
change requests (registry_api.py). Every column and status value comes from the
mapping (mapping.yaml). Nothing here knows about Celery or the queue.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import registry_api
from db import cursor

_logger = logging.getLogger(__name__)


def quote(identifier):
    return '"%s"' % str(identifier).replace('"', '""')


def _pending_predicate(mapping, alias=""):
    """SQL for 'this row still needs enrichment', per pending_statuses."""
    prefix = f"{alias}." if alias else ""
    column = f"{prefix}{quote(mapping.status_column)}"
    clauses, params = [], []
    if mapping.includes_null_status:
        clauses.append(f"{column} IS NULL")
    named = mapping.named_pending_statuses
    if named:
        clauses.append(f"{column} = ANY(%s)")
        params.append(named)
    if not clauses:
        raise RuntimeError("mapping: land.pending_statuses is empty - nothing would be enriched")
    return "(" + " OR ".join(clauses) + ")", params


def pending_land_ids(conn, mapping, include_invalid=True, limit=0, woredas=None):
    """[(land_id, priority)] - one row per distinct land_id.

    priority 0 when at least one of its land records was never attempted
    (status IS NULL), 1 when they are all retries of an already-failed status,
    so untouched records are always looked up first. `woredas` narrows the scan
    to those woredas; empty means every woreda.
    """
    predicate, params = _pending_predicate(mapping, alias="l")
    if not include_invalid and mapping.includes_null_status:
        predicate = f"l.{quote(mapping.status_column)} IS NULL"
        params = []

    scope, scope_params = woreda_predicate(mapping, woredas)
    if scope:
        predicate = f"{predicate} AND {scope}"
        params = params + scope_params

    land_id = f"l.{quote(mapping.land_id_value_column)}"
    sql = f"""
        SELECT btrim({land_id}) AS land_id,
               min(CASE WHEN l.{quote(mapping.status_column)} IS NULL THEN 0 ELSE 1 END) AS priority,
               count(*) AS record_count,
               min({woreda_label_sql(mapping)}) AS woreda
        FROM {quote(mapping.land_table)} l
        WHERE {land_id} IS NOT NULL
          AND btrim({land_id}) <> ''
          AND {predicate}
        GROUP BY btrim({land_id})
        ORDER BY priority, min(l.{quote(mapping.land_id_column)})
    """
    if limit:
        sql += " LIMIT %s"
        params = params + [int(limit)]
    with cursor(conn) as cur:
        cur.execute(sql, params)
        return [(row["land_id"], row["priority"], row["woreda"]) for row in cur.fetchall()]


def _woreda_entries(mapping, land_alias="l"):
    """The woreda level of a row's geo hierarchy, as a FROM clause.

    The column holds {"hierarchy": [...]} or a bare array of levels.
    """
    spec = mapping.woreda
    column = f"{land_alias}.{quote(spec.hierarchy_column)}"
    return (f"FROM jsonb_array_elements(CASE "
            f"WHEN jsonb_typeof({column} -> 'hierarchy') = 'array' THEN {column} -> 'hierarchy' "
            f"WHEN jsonb_typeof({column}) = 'array' THEN {column} ELSE '[]'::jsonb END) w "
            f"WHERE lower(w ->> 'level_mnemonic') = '{spec.level}'")


def woreda_label_sql(mapping, land_alias="l"):
    """SQL expression naming a row's woreda, for display and filtering.

    Always available, whether or not LAND_SVC_WOREDA is set - operators need to
    see which woreda a land id came from even when nothing is scoped.
    """
    label = mapping.woreda.match_columns[0]
    return f"(SELECT w ->> '{label}' {_woreda_entries(mapping, land_alias)} LIMIT 1)"


def woreda_predicate(mapping, woredas, land_alias="l"):
    """(sql, params) restricting to the configured woredas - '' when unscoped."""
    if not woredas:
        return "", []
    spec = mapping.woreda
    match = " OR ".join(f"w ->> '{col}' = ANY(%s)" for col in spec.match_columns)
    sql = f"EXISTS (SELECT 1 {_woreda_entries(mapping, land_alias)} AND ({match}))"
    return sql, [list(woredas) for _ in spec.match_columns]


def records_for_land_id(conn, mapping, land_id, woredas=None):
    """The still-pending land records carrying this land_id, with their farmer.

    Scoped by woreda too: a land_id shared across woredas must not drag in
    records outside the configured scope.
    """
    predicate, params = _pending_predicate(mapping, alias="l")
    scope, scope_params = woreda_predicate(mapping, woredas)
    if scope:
        predicate = f"{predicate} AND {scope}"
        params = params + scope_params
    sql = f"""
        SELECT l.{quote(mapping.land_id_column)} AS id,
               l.{quote(mapping.land_partner_column)} AS partner_id,
               l.{quote(mapping.farmer_id_column)} AS farmer_id,
               l.{quote(mapping.status_column)} AS status,
               {woreda_label_sql(mapping)} AS woreda
        FROM {quote(mapping.land_table)} l
        WHERE btrim(l.{quote(mapping.land_id_value_column)}) = %s
          AND {predicate}
        ORDER BY l.{quote(mapping.land_id_column)}
    """
    with cursor(conn) as cur:
        cur.execute(sql, [land_id] + params)
        return cur.fetchall()


def status_fields(mapping, status):
    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return {mapping.status_column: status, mapping.checked_at_column: now}


def _send(config, mapping, records, fields):
    """One change request per farmer. Returns (change_requests, errors):

      change_requests  [(change_request_id, [record ids it changes])]
      errors           {record id: exception} for what the registry did not take
    """
    by_farmer = {}
    for record in records:
        by_farmer.setdefault(record["partner_id"], []).append(record["id"])
    change_requests, errors = [], {}
    for farmer_id, record_ids in by_farmer.items():
        try:
            if not farmer_id:
                raise registry_api.Refused("land has no farmer to change")
            rows = [{"internal_record_id": record_id, **fields} for record_id in record_ids]
            change_requests.append((
                registry_api.send_land_update(config, mapping.land_section_id, farmer_id, rows),
                record_ids,
            ))
        except (registry_api.Unavailable, registry_api.Refused) as exc:
            errors.update(dict.fromkeys(record_ids, exc))
    return change_requests, errors


def write_valid(config, mapping, records, land_fields):
    """Send a matched parcel's values for its land records.

    Absent values are not sent: an absent data point must never blank a field
    that was filled in by hand or by an earlier run.
    """
    areas = {f.column: _number(land_fields[f.column]) for f in mapping.land_fields
             if f.transform == "area" and f.column in land_fields}
    return _send(config, mapping, records,
                 {**land_fields, **areas, **status_fields(mapping, mapping.valid_status)})


def _number(text):
    value = float(text)
    return int(value) if value.is_integer() else value


def write_invalid(config, mapping, records):
    """Mark the records invalid, unless the registry already says so."""
    return _send(config, mapping,
                 [r for r in records if r["status"] != mapping.invalid_status],
                 status_fields(mapping, mapping.invalid_status))
