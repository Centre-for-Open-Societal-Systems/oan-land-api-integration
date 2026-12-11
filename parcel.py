"""Applying the declared mapping to one parcel payload.

Which data points are read comes from mapping.yaml; this module only knows how
to turn a raw value into a column value. Nothing here names a registry column.

Geometry arrives as WKT in one of two conventions - Adindan UTM 37N meters or
WGS84 degrees - and is sent as a WGS84 GeoJSON geometry, every part of a
MultiPolygon kept.
"""

from __future__ import annotations

import logging
from decimal import Decimal, InvalidOperation

from pyproj import Transformer
from shapely import wkt
from shapely.geometry import mapping as geojson
from shapely.ops import transform as reproject

import store
from mapping import CENTROID_LAT, CENTROID_LNG, resolve

_logger = logging.getLogger(__name__)

adindan_to_wgs84 = Transformer.from_crs("EPSG:20137", "EPSG:4326", always_xy=True)


def to_wgs84(geometry_wkt):
    """WKT polygon (UTM meters or WGS84 degrees) -> shapely geometry, WGS84."""
    geom = wkt.loads(geometry_wkt)
    if geom.is_empty or geom.geom_type not in ("Polygon", "MultiPolygon"):
        raise ValueError(f"unusable geometry: {geom.geom_type}")
    if max(abs(v) for v in geom.bounds) > 180:  # UTM meters
        geom = reproject(adindan_to_wgs84.transform, geom)
    if not geom.is_valid:
        geom = geom.buffer(0)  # repair self-touching rings
        if geom.is_empty or geom.geom_type not in ("Polygon", "MultiPolygon"):
            raise ValueError("invalid geometry could not be repaired")
    return geom


def _rounded(value):
    if isinstance(value, (list, tuple)):
        return [_rounded(v) for v in value]
    return round(float(value), 7)  # ~1 cm


# --- transforms -----------------------------------------------------------

def _text(value, field):
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _area(value, field):
    try:
        value = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return format(value.normalize(), "f") if value.is_finite() and value > 0 else None


def _area_unit(value, field):
    return field.unit if _area(value, field) else None


def _crosswalk(value, field):
    return field.values.get(str(value or "").strip().lower())


def _coordinate(value, field):
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _boolean(value, field):
    if isinstance(value, bool):
        return value
    value = str(value or "").strip().lower()
    if value in ("yes", "true", "1", "y"):
        return True
    if value in ("no", "false", "0", "n"):
        return False
    return None


TRANSFORMS = {
    "text": _text,
    "area": _area,
    "area_unit": _area_unit,
    "coordinate": _coordinate,
    "crosswalk": _crosswalk,
    "boolean": _boolean,
    # 'geojson' and 'shape_type' are handled up front: the geometry is parsed
    # once, and its centroid feeds the $centroid.* sources.
}


def build_writes(parcel, mapping):
    """Registry values for one matched parcel.

    Returns (land_fields, partner_fields, warnings):
      land_fields     {column: value} for mapping.land_fields
      partner_fields  {column: value} for mapping.partner_fields
      warnings        [(reason_code, reason)] for what could not be filled in
    Columns with no value are left out.

    A warning never blocks the write: the parcel exists, so the record is still
    valid; the gap is recorded in the failure ledger as 'valid_partial'.
    """
    warnings = []
    geom = lat = lng = None

    geometry_field = mapping.geometry_field
    if geometry_field is not None:
        raw = resolve(parcel, geometry_field.source)
        if not raw:
            if geometry_field.required:
                warnings.append((store.REASON_NO_GEOMETRY,
                                 f"parcel has no {geometry_field.source}"))
        else:
            try:
                geom = to_wgs84(raw)
                lat, lng = geom.centroid.y, geom.centroid.x
            except Exception as exc:
                warnings.append((store.REASON_GEOMETRY, f"{type(exc).__name__}: {exc}"))

    computed = {CENTROID_LAT: lat, CENTROID_LNG: lng}

    def value_for(field):
        if field.is_geometry:
            if geom is None:
                return None
            if field.transform == "shape_type":
                return geom.geom_type.upper()
            return {"type": geom.geom_type, "coordinates": _rounded(geojson(geom)["coordinates"])}
        raw = computed[field.source] if field.is_centroid else resolve(parcel, field.source)
        value = TRANSFORMS[field.transform](raw, field)
        if value is None and raw and field.transform == "crosswalk":
            warnings.append((store.REASON_UNMAPPED, f"{field.source}={raw!r} is not in the crosswalk"))
        return value

    def values_of(fields):
        values = ((field.column, value_for(field)) for field in fields)
        return {column: value for column, value in values if value is not None}

    return values_of(mapping.land_fields), values_of(mapping.partner_fields), warnings
