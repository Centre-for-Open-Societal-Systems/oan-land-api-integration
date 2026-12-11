"""The mapping file must actually drive the writes, not decorate them.

Runs the same pipeline twice against the same seeded registry: once with the
shipped mapping.yaml, once with an alternate mapping that drops data points and
renames the status values. Nothing but the YAML differs.
"""

import os
import tempfile

import seed
from common import ENV, STUB_URL, cli, q

ALT_MAPPING = """
land:
  table: oan_land_enrichment_candidates
  id_column: land_internal_record_id
  land_id_column: land_id
  partner_column: farmer_internal_record_id
  farmer_id_column: farmer_id
  status_column: nrlais_status
  checked_at_column: nrlais_checked_at
  pending_statuses: [null, invalid]
  valid_status: ENRICHED           # not the default 'valid'
  invalid_status: NOT_FOUND        # not the default 'invalid'
  section_id: farmer_lands

land_fields:
  - source: geometryWkt
    column: shape_coordinates_json
    transform: geojson
    required: true
  - source: parcelArea
    column: land_size
    transform: area
  # landUse is deliberately NOT mapped here

"""


def run_with(mapping_path=None):
    seed.recreate_databases()
    seed.seed_registry()
    env_backup = dict(ENV)
    if mapping_path:
        ENV["LAND_SVC_MAPPING_FILE"] = mapping_path
    else:
        ENV.pop("LAND_SVC_MAPPING_FILE", None)
    try:
        cli("init-db")
        cli("enqueue")
        cli("run", "--limit", "100")
        land = {r["id"]: r for r in q("odoo_test",
                "SELECT * FROM g2p_land_information ORDER BY id")}
        return land
    finally:
        ENV.clear()
        ENV.update(env_backup)


print("--- shipped mapping.yaml ---")
land = run_with()
assert land[1]["integration_status"] == "valid"
assert float(land[1]["total_land_area"]) == 1.25          # as-is, m2
assert land[1]["current_land_use"] == "AGRICULTURAL"      # landUse crosswalk
assert land[4]["integration_status"] == "invalid"
print("OK  area, landUse written, statuses valid/invalid")

print("--- alternate mapping ---")
alt = os.path.join(tempfile.gettempdir(), "land_api_alt_mapping.yaml")
with open(alt, "w", encoding="utf-8") as handle:
    handle.write(ALT_MAPPING)
land = run_with(alt)

assert land[1]["integration_status"] == "ENRICHED", land[1]
assert land[4]["integration_status"] == "NOT_FOUND", land[4]
print("OK  status values came from the YAML")

assert land[1]["current_land_use"] is None, "unmapped data point must not be written"
assert land[1]["polygon_data"].startswith('{"type": "Polygon"'), "mapped data point still written"
print("OK  dropping landUse from the YAML dropped the write")

# a valid row whose only warning source is unmapped no longer reports it
failures = {int(f["land_record_id"]): f["reason_code"] for f in q("land_api_service_db",
            "SELECT land_record_id, reason_code FROM land_lookup_failure")}
assert failures[4] == "not_found" and failures[8] == "geometry_error", failures
print("OK  failure ledger unaffected by the remapping")

print("\nmapping e2e passed")
