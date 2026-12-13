"""The declarative field mapping: parcel payload -> registry fields.

Loaded from mapping.yaml (LAND_SVC_MAPPING_FILE). Everything schema-shaped
lives there, so pointing the service at a differently-named registry is a
config change, not a code change.

The transforms are the only place that knows what a value means:

    text         as-is; blank treated as absent
    area         positive number as a plain decimal string
    area_unit    the field's `unit`, sent only when the area is usable
    geojson      geometry WKT -> GeoJSON geometry, [lng, lat] WGS84
    shape_type   geometry WKT -> POLYGON or MULTIPOLYGON
    coordinate   a single float degree value
    crosswalk    looked up in the field's `values`; unlisted values are not sent
    boolean      any truthy/falsy shape -> true/false
"""

from __future__ import annotations

import logging
import os

import yaml

_logger = logging.getLogger(__name__)

TRANSFORMS = ("text", "area", "area_unit", "geojson", "shape_type", "coordinate",
              "crosswalk", "boolean")

CENTROID_LAT = "$centroid.lat"
CENTROID_LNG = "$centroid.lng"


class Field:
    __slots__ = ("source", "column", "transform", "unit", "required", "values")

    def __init__(self, spec):
        self.source = spec["source"]
        self.column = spec["column"]
        self.transform = spec.get("transform", "text")
        self.unit = spec.get("unit")
        self.required = bool(spec.get("required"))
        self.values = {str(k).strip().lower(): v for k, v in (spec.get("values") or {}).items()}
        if self.transform not in TRANSFORMS:
            raise RuntimeError(
                f"mapping: unknown transform {self.transform!r} for column {self.column!r}; "
                f"expected one of {sorted(TRANSFORMS)}"
            )

    @property
    def is_geometry(self):
        return self.transform in ("geojson", "shape_type")

    @property
    def is_centroid(self):
        return self.source in (CENTROID_LAT, CENTROID_LNG)

    def __repr__(self):
        return f"Field({self.source} -> {self.column}, {self.transform})"


class WoredaSpec:
    """How to resolve a land record's woreda, for LAND_SVC_WOREDA scoping."""

    def __init__(self, data):
        data = data or {}
        self.hierarchy_column = data.get("hierarchy_column", "farmer_geo_code_hierarchy_json")
        self.level = (data.get("level") or "woreda").lower()
        self.match_columns = data.get("match_columns") or ["level_value_id", "level_value_mnemonic"]


class Mapping:
    def __init__(self, data):
        land = data.get("land") or {}

        self.land_table = _require(land, "table", "land")
        self.land_id_column = land.get("id_column", "id")
        self.land_id_value_column = _require(land, "land_id_column", "land")
        self.land_partner_column = _require(land, "partner_column", "land")
        self.status_column = _require(land, "status_column", "land")
        self.pending_statuses = land.get("pending_statuses", [None, "invalid"])
        self.valid_status = land.get("valid_status", "valid")
        self.invalid_status = land.get("invalid_status", "invalid")
        self.farmer_id_column = _require(land, "farmer_id_column", "land")
        self.checked_at_column = _require(land, "checked_at_column", "land")
        self.land_section_id = _require(land, "section_id", "land")

        self.woreda = WoredaSpec(data.get("woreda"))
        self.land_fields = [Field(spec) for spec in (data.get("land_fields") or [])]
        self.partner_fields = [Field(spec) for spec in (data.get("partner_fields") or [])]

        if not self.land_fields:
            raise RuntimeError("mapping: land_fields is empty - nothing would be written")
        # Splitting partner writes by whether they need the centroid keeps a
        # parcel with unusable geometry from blocking the fields that don't.
        self.partner_geo_fields = [f for f in self.partner_fields if f.is_centroid]
        self.partner_plain_fields = [f for f in self.partner_fields if not f.is_centroid]
        self.geometry_field = next((f for f in self.land_fields if f.is_geometry), None)

    @property
    def includes_null_status(self):
        return any(status is None for status in self.pending_statuses)

    @property
    def named_pending_statuses(self):
        return [status for status in self.pending_statuses if status is not None]

    def describe(self):
        return {
            "land_table": self.land_table,
            "land_fields": [f.column for f in self.land_fields],
            "partner_fields": [f.column for f in self.partner_fields],
            "pending_statuses": self.pending_statuses,
        }


def _require(section, key, name):
    value = section.get(key)
    if not value:
        raise RuntimeError(f"mapping: {name}.{key} is required")
    return value


def resolve(payload, path):
    """Dotted path into the payload; numeric segments index lists."""
    value = payload
    for segment in path.split("."):
        if value is None:
            return None
        if segment.isdigit():
            if not isinstance(value, (list, tuple)) or len(value) <= int(segment):
                return None
            value = value[int(segment)]
        else:
            if not isinstance(value, dict):
                return None
            # tolerate the camelCase spelling of any key alongside the flat one
            if segment in value:
                value = value[segment]
            else:
                value = next(
                    (v for k, v in value.items() if k.lower() == segment.lower()), None
                )
    return value


_MAPPING = None


def get_mapping(path=None):
    global _MAPPING
    if _MAPPING is None:
        path = path or os.getenv("LAND_SVC_MAPPING_FILE") or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "mapping.yaml"
        )
        with open(path, encoding="utf-8") as handle:
            _MAPPING = Mapping(yaml.safe_load(handle) or {})
        _logger.info("Loaded field mapping from %s: %s", path, _MAPPING.describe())
    return _MAPPING


def reset_mapping():
    """Test hook."""
    global _MAPPING
    _MAPPING = None
