"""Follows this service's change requests in the registry until they settle.

    approve()  nrlais-approver decides the AWE tasks for our own change requests
    track()    APPROVED -> queue row 'valid'; rejected by an officer -> 'rejected'

The approver only ever approves. A task it cannot vouch for is left open for the
officers on the same stage.
"""

from __future__ import annotations

import logging

import registry_api
import store
from mapping import get_mapping

_logger = logging.getLogger(__name__)

# keys the registry adds to a row, besides the fields this service sends
_REGISTRY_KEYS = {"internal_record_id", "edit_action", "documents", "area_in_hectare"}


def objection(config, mapping, change_request, record_ids):
    """Why this change request must be left to an officer, or None to approve."""
    if change_request.get("source_partner_id") != config.partner_sender_id:
        return f"source is {change_request.get('source_partner_id')!r}, not this service"
    if change_request.get("section_id") != mapping.land_section_id:
        return f"section {change_request.get('section_id')!r} is not one this service writes"
    allowed = _REGISTRY_KEYS | {f.column for f in mapping.land_fields}
    allowed |= {mapping.status_column, mapping.checked_at_column}
    rows = change_request.get("change_payload") or []
    if not rows:
        return "no change payload"
    for row in rows:
        if row.get("edit_action") != "UPDATE":
            return f"{row.get('edit_action')} rows are left to officers"
        if row.get("internal_record_id") not in record_ids:
            return f"land {row.get('internal_record_id')} is not one this service sent"
        if set(row) - allowed:
            return f"changes fields this service does not write: {sorted(set(row) - allowed)}"
    return None


def approve(ctrl, config):
    mapping = get_mapping(config.mapping_file)
    ours = {row["change_request_id"]: row for row in store.open_change_requests(ctrl)}
    counts = {"approved": 0, "left": 0}
    for task in registry_api.open_tasks(config):
        change_request_id = str(task.get("artifact_id"))
        if task.get("artifact_type") != "registry.change_request":
            continue
        reason = "not a change request this service is waiting on"
        if change_request_id in ours:
            try:
                reason = objection(config, mapping,
                                   registry_api.change_request(config, change_request_id),
                                   ours[change_request_id]["land_record_ids"])
            except (registry_api.Unavailable, registry_api.Refused) as exc:
                reason = f"change request unreadable: {exc}"
        if reason:
            _logger.info("Change request %s left for an officer: %s", change_request_id, reason)
            counts["left"] += 1
        else:
            registry_api.approve_task(config, task["id"],
                                      "NRLAIS approver: values from NRLAIS, checks passed")
            counts["approved"] += 1
    return counts


def track(ctrl, config):
    counts = {}
    for row in store.open_change_requests(ctrl):
        try:
            status = registry_api.change_request(config, row["change_request_id"]).get("approval_status")
        except (registry_api.Unavailable, registry_api.Refused) as exc:
            _logger.warning("Change request %s unreadable: %s", row["change_request_id"], exc)
            status = "unreadable"
        if status in ("APPROVED", "REJECTED", "CANCELLED"):
            store.settle_change_request(ctrl, row, status)
        counts[str(status).lower()] = counts.get(str(status).lower(), 0) + 1
    return counts


def run(ctrl, config):
    """Approve what is open, then settle what is decided."""
    summary = {}
    if config.approver_enabled:
        try:
            summary["approver"] = approve(ctrl, config)
        except (registry_api.Unavailable, registry_api.Refused) as exc:
            _logger.warning("Approver: %s", exc)  # tracking must still run
    summary["tracked"] = track(ctrl, config)
    return summary
