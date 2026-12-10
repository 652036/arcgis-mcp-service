"""Additional geoprocessing analysis tools: geometry conversions, overlays, repair."""
from __future__ import annotations

from typing import Any

from arcgis_pro_mcp._gp_common import gp_io, overwrite_disabled, require_new_output
from arcgis_pro_mcp.paths import (
    require_allow_write,
    require_gp_output_root_mandatory,
    validate_gp_output_path,
    validate_input_path_optional,
)

_MAX_SQL = 8000

def _sql(w: str) -> str | None:
    s = (w or '').strip()
    if len(s) > _MAX_SQL:
        raise RuntimeError('SQL/where 表达式过长')
    return s or None

def run_multiple_ring_buffer(arcpy: Any, in_features: str, out_feature_class: str, distances: list[float], buffer_unit: str='Meters', dissolve_option: str='ALL') -> None:
    inf, out = gp_io(in_features, out_feature_class, 'in_features', 'out_feature_class', arcpy=arcpy)
    if not distances:
        raise RuntimeError('distances 不能为空')
    with overwrite_disabled(arcpy):
        arcpy.analysis.MultipleRingBuffer(inf, out, distances, buffer_unit, '', dissolve_option)

def run_feature_to_point(arcpy: Any, in_features: str, out_feature_class: str, point_location: str='CENTROID') -> None:
    inf, out = gp_io(in_features, out_feature_class, 'in_features', 'out_feature_class', arcpy=arcpy)
    pl = point_location.strip().upper()
    if pl not in ('CENTROID', 'INSIDE'):
        raise RuntimeError('point_location 须为 CENTROID 或 INSIDE')
    with overwrite_disabled(arcpy):
        arcpy.management.FeatureToPoint(inf, out, pl)

def run_feature_to_line(arcpy: Any, in_features: str, out_feature_class: str) -> None:
    inf, out = gp_io(in_features, out_feature_class, 'in_features', 'out_feature_class', arcpy=arcpy)
    with overwrite_disabled(arcpy):
        arcpy.management.FeatureToLine(inf, out)

def run_points_to_line(arcpy: Any, in_features: str, out_feature_class: str, line_field: str='', sort_field: str='') -> None:
    inf, out = gp_io(in_features, out_feature_class, 'in_features', 'out_feature_class', arcpy=arcpy)
    lf = (line_field or '').strip()
    sf = (sort_field or '').strip()
    with overwrite_disabled(arcpy):
        arcpy.management.PointsToLine(inf, out, lf or None, sf or None)

def run_polygon_to_line(arcpy: Any, in_features: str, out_feature_class: str, neighbor_option: str='IDENTIFY_NEIGHBORS') -> None:
    inf, out = gp_io(in_features, out_feature_class, 'in_features', 'out_feature_class', arcpy=arcpy)
    with overwrite_disabled(arcpy):
        arcpy.management.PolygonToLine(inf, out, neighbor_option.strip().upper())

def run_minimum_bounding_geometry(arcpy: Any, in_features: str, out_feature_class: str, geometry_type: str='ENVELOPE', group_option: str='NONE') -> None:
    inf, out = gp_io(in_features, out_feature_class, 'in_features', 'out_feature_class', arcpy=arcpy)
    gt = geometry_type.strip().upper()
    valid_gt = {'RECTANGLE_BY_AREA', 'RECTANGLE_BY_WIDTH', 'CONVEX_HULL', 'CIRCLE', 'ENVELOPE'}
    if gt not in valid_gt:
        raise RuntimeError(f'geometry_type 须为 {sorted(valid_gt)}')
    with overwrite_disabled(arcpy):
        arcpy.management.MinimumBoundingGeometry(inf, out, gt, group_option.strip().upper())

def run_convex_hull(arcpy: Any, in_features: str, out_feature_class: str, group_option: str='ALL') -> None:
    inf, out = gp_io(in_features, out_feature_class, 'in_features', 'out_feature_class', arcpy=arcpy)
    with overwrite_disabled(arcpy):
        arcpy.management.MinimumBoundingGeometry(inf, out, 'CONVEX_HULL', group_option.strip().upper())

def run_split_by_attributes(arcpy: Any, in_table: str, target_workspace: str, split_fields: list[str]) -> None:
    inf, tw = gp_io(in_table, target_workspace, 'in_table', 'target_workspace', arcpy=arcpy, allow_existing_output=True)
    if not split_fields:
        raise RuntimeError('split_fields 不能为空')
    with overwrite_disabled(arcpy):
        arcpy.analysis.SplitByAttributes(inf, tw, split_fields)

def run_identity(arcpy: Any, in_features: str, identity_features: str, out_feature_class: str) -> None:
    require_allow_write()
    require_gp_output_root_mandatory()
    inf = validate_input_path_optional(in_features, 'in_features')
    idf = validate_input_path_optional(identity_features, 'identity_features')
    out = require_new_output(arcpy, validate_gp_output_path(out_feature_class, 'out_feature_class'), 'out_feature_class')
    with overwrite_disabled(arcpy):
        arcpy.analysis.Identity(inf, idf, out)

def run_symmetrical_difference(arcpy: Any, in_features: str, update_features: str, out_feature_class: str) -> None:
    require_allow_write()
    require_gp_output_root_mandatory()
    inf = validate_input_path_optional(in_features, 'in_features')
    uf = validate_input_path_optional(update_features, 'update_features')
    out = require_new_output(arcpy, validate_gp_output_path(out_feature_class, 'out_feature_class'), 'out_feature_class')
    with overwrite_disabled(arcpy):
        arcpy.analysis.SymDiff(inf, uf, out)

def run_count_overlapping_features(arcpy: Any, in_features: str, out_feature_class: str) -> None:
    inf, out = gp_io(in_features, out_feature_class, 'in_features', 'out_feature_class', arcpy=arcpy)
    with overwrite_disabled(arcpy):
        arcpy.analysis.CountOverlappingFeatures(inf, out)

def run_repair_geometry(arcpy: Any, in_features: str) -> None:
    require_allow_write()
    inf = validate_input_path_optional(in_features, 'in_features')
    arcpy.management.RepairGeometry(inf, 'KEEP_NULL')

def run_check_geometry(arcpy: Any, in_features: str, out_table: str) -> None:
    inf, out = gp_io(in_features, out_table, 'in_features', 'out_table', arcpy=arcpy)
    with overwrite_disabled(arcpy):
        arcpy.management.CheckGeometry(inf, out)

def run_eliminate(arcpy: Any, in_features: str, out_feature_class: str, condition: str='AREA', part_area: float=0.0, part_area_percent: float=0.0, part_option: str='CONTAINED_ONLY') -> None:
    inf, out = gp_io(in_features, out_feature_class, 'in_features', 'out_feature_class', arcpy=arcpy)
    cond = condition.strip().upper()
    valid_cond = {'AREA', 'PERCENT', 'AREA_OR_PERCENT'}
    if cond not in valid_cond:
        raise RuntimeError(f'condition 须为 {sorted(valid_cond)}')
    po = part_option.strip().upper()
    if po not in ('CONTAINED_ONLY', 'ANY'):
        raise RuntimeError('part_option 须为 CONTAINED_ONLY 或 ANY')
    pa = float(part_area or 0.0)
    pap = float(part_area_percent or 0.0)
    if cond in ('AREA', 'AREA_OR_PERCENT') and pa <= 0.0:
        raise RuntimeError('condition=AREA/AREA_OR_PERCENT 时 part_area 必须 > 0')
    if cond in ('PERCENT', 'AREA_OR_PERCENT') and pap <= 0.0:
        raise RuntimeError('condition=PERCENT/AREA_OR_PERCENT 时 part_area_percent 必须 > 0')
    with overwrite_disabled(arcpy):
        arcpy.management.EliminatePolygonPart(inf, out, cond, pa, pap, po)

def run_multipart_to_singlepart(arcpy: Any, in_features: str, out_feature_class: str) -> None:
    inf, out = gp_io(in_features, out_feature_class, 'in_features', 'out_feature_class', arcpy=arcpy)
    with overwrite_disabled(arcpy):
        arcpy.management.MultipartToSinglepart(inf, out)

def run_aggregate_polygons(arcpy: Any, in_features: str, out_feature_class: str, aggregation_distance: str) -> None:
    inf, out = gp_io(in_features, out_feature_class, 'in_features', 'out_feature_class', arcpy=arcpy)
    ad = aggregation_distance.strip()
    if not ad:
        raise RuntimeError('aggregation_distance 不能为空（如 "100 Meters"）')
    with overwrite_disabled(arcpy):
        arcpy.cartography.AggregatePolygons(inf, out, ad)
