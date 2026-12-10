"""Allowlisted geoprocessing tools that write new datasets (sandboxed under GP_OUTPUT_ROOT)."""
from __future__ import annotations

import os
from typing import Any

from arcgis_pro_mcp._gp_common import gp_io, overwrite_disabled, require_new_output
from arcgis_pro_mcp.paths import (
    require_allow_write,
    require_gp_output_root_mandatory,
    validate_gp_output_path,
    validate_input_path_optional,
)


def run_buffer(arcpy: Any, in_features: str, out_feature_class: str, buffer_distance_or_field: str) -> None:
    inf, out = gp_io(in_features, out_feature_class, 'in_features', 'out_feature_class', arcpy=arcpy)
    with overwrite_disabled(arcpy):
        arcpy.analysis.Buffer(inf, out, buffer_distance_or_field)

def run_clip(arcpy: Any, in_features: str, clip_features: str, out_feature_class: str) -> None:
    require_allow_write()
    require_gp_output_root_mandatory()
    inf = validate_input_path_optional(in_features, 'in_features')
    clipf = validate_input_path_optional(clip_features, 'clip_features')
    out = require_new_output(arcpy, validate_gp_output_path(out_feature_class, 'out_feature_class'), 'out_feature_class')
    with overwrite_disabled(arcpy):
        arcpy.analysis.Clip(inf, clipf, out)

def run_select(arcpy: Any, in_features: str, out_feature_class: str, where_clause: str) -> None:
    inf, out = gp_io(in_features, out_feature_class, 'in_features', 'out_feature_class', arcpy=arcpy)
    wc = (where_clause or '').strip()
    if len(wc) > 8000:
        raise RuntimeError('where_clause 过长')
    with overwrite_disabled(arcpy):
        arcpy.analysis.Select(inf, out, wc or None)

def run_copy_features(arcpy: Any, in_features: str, out_feature_class: str) -> None:
    inf, out = gp_io(in_features, out_feature_class, 'in_features', 'out_feature_class', arcpy=arcpy)
    with overwrite_disabled(arcpy):
        arcpy.management.CopyFeatures(inf, out)
_MAX_MULTI_INPUTS = 20
_MAX_SQL = 8000

def _sql(w: str) -> str | None:
    s = (w or '').strip()
    if len(s) > _MAX_SQL:
        raise RuntimeError('SQL/where 表达式过长')
    return s or None

def _validate_path_list(paths: list[str], label: str) -> list[str]:
    if not paths:
        raise RuntimeError(f'{label} 至少提供 1 个路径')
    if len(paths) > _MAX_MULTI_INPUTS:
        raise RuntimeError(f'{label} 最多 {_MAX_MULTI_INPUTS} 个路径')
    return [validate_input_path_optional(p, f'{label}_{i}') for i, p in enumerate(paths)]

def run_dissolve(arcpy: Any, in_features: str, out_feature_class: str, dissolve_field: str='') -> None:
    inf, out = gp_io(in_features, out_feature_class, 'in_features', 'out_feature_class', arcpy=arcpy)
    df = (dissolve_field or '').strip()
    dissolve = getattr(arcpy.management, 'Dissolve', None) or getattr(arcpy.analysis, 'Dissolve', None)
    if dissolve is None:
        raise RuntimeError('当前 ArcPy 没有 Dissolve')
    with overwrite_disabled(arcpy):
        if df:
            dissolve(inf, out, df)
        else:
            dissolve(inf, out)

def run_intersect(arcpy: Any, in_features: list[str], out_feature_class: str) -> None:
    require_allow_write()
    require_gp_output_root_mandatory()
    if len(in_features) < 2:
        raise RuntimeError('Intersect 至少需要 2 个输入要素类/图层路径')
    ins = _validate_path_list(in_features, 'intersect_in')
    out = require_new_output(arcpy, validate_gp_output_path(out_feature_class, 'out_feature_class'), 'out_feature_class')
    with overwrite_disabled(arcpy):
        arcpy.analysis.Intersect(ins, out)

def run_union(arcpy: Any, in_features: list[str], out_feature_class: str) -> None:
    require_allow_write()
    require_gp_output_root_mandatory()
    if len(in_features) < 2:
        raise RuntimeError('Union 至少需要 2 个输入')
    ins = _validate_path_list(in_features, 'union_in')
    out = require_new_output(arcpy, validate_gp_output_path(out_feature_class, 'out_feature_class'), 'out_feature_class')
    with overwrite_disabled(arcpy):
        arcpy.analysis.Union(ins, out)

def run_erase(arcpy: Any, in_features: str, erase_features: str, out_feature_class: str) -> None:
    require_allow_write()
    require_gp_output_root_mandatory()
    inf = validate_input_path_optional(in_features, 'in_features')
    erf = validate_input_path_optional(erase_features, 'erase_features')
    out = require_new_output(arcpy, validate_gp_output_path(out_feature_class, 'out_feature_class'), 'out_feature_class')
    with overwrite_disabled(arcpy):
        arcpy.analysis.Erase(inf, erf, out)

def run_spatial_join(arcpy: Any, target_features: str, join_features: str, out_feature_class: str) -> None:
    require_allow_write()
    require_gp_output_root_mandatory()
    targ = validate_input_path_optional(target_features, 'target_features')
    joinf = validate_input_path_optional(join_features, 'join_features')
    out = require_new_output(arcpy, validate_gp_output_path(out_feature_class, 'out_feature_class'), 'out_feature_class')
    with overwrite_disabled(arcpy):
        arcpy.analysis.SpatialJoin(targ, joinf, out)

def run_statistics(arcpy: Any, in_table: str, out_table: str, statistics_fields: str, case_field: str='') -> None:
    intable, outt = gp_io(in_table, out_table, 'in_table', 'out_table', arcpy=arcpy)
    sf = statistics_fields.strip()
    if not sf:
        raise RuntimeError('statistics_fields 不能为空（如 "POP SUM;AREA MEAN"）')
    cf = (case_field or '').strip()
    with overwrite_disabled(arcpy):
        if cf:
            arcpy.analysis.Statistics(intable, outt, sf, cf)
        else:
            arcpy.analysis.Statistics(intable, outt, sf)

def run_frequency(arcpy: Any, in_table: str, out_table: str, frequency_fields: str, summary_fields: str='') -> None:
    intable, outt = gp_io(in_table, out_table, 'in_table', 'out_table', arcpy=arcpy)
    ff = frequency_fields.strip()
    if not ff:
        raise RuntimeError('frequency_fields 不能为空')
    summ = (summary_fields or '').strip()
    with overwrite_disabled(arcpy):
        if summ:
            arcpy.analysis.Frequency(intable, outt, ff, summ)
        else:
            arcpy.analysis.Frequency(intable, outt, ff)

def run_table_select(arcpy: Any, in_table: str, out_table: str, where_clause: str='') -> None:
    intable, outt = gp_io(in_table, out_table, 'in_table', 'out_table', arcpy=arcpy)
    wc = _sql(where_clause)
    with overwrite_disabled(arcpy):
        arcpy.analysis.TableSelect(intable, outt, wc)

def run_merge(arcpy: Any, inputs: list[str], output: str) -> None:
    require_allow_write()
    require_gp_output_root_mandatory()
    if len(inputs) < 2:
        raise RuntimeError('Merge 至少需要 2 个输入')
    ins = _validate_path_list(inputs, 'merge_in')
    out = require_new_output(arcpy, validate_gp_output_path(output, 'output'), 'output')
    with overwrite_disabled(arcpy):
        arcpy.management.Merge(ins, out)

def run_project(arcpy: Any, in_dataset: str, out_dataset: str, out_wkid: int, transform_method: str='') -> None:
    inds, outd = gp_io(in_dataset, out_dataset, 'in_dataset', 'out_dataset', arcpy=arcpy)
    sr = arcpy.SpatialReference(int(out_wkid))
    tm = (transform_method or '').strip()
    with overwrite_disabled(arcpy):
        if tm:
            arcpy.management.Project(inds, outd, sr, tm)
        else:
            arcpy.management.Project(inds, outd, sr)

def run_export_features(arcpy: Any, in_features: str, out_path: str) -> None:
    inf, out = gp_io(in_features, out_path, 'in_features', 'out_path', arcpy=arcpy)
    exporter = getattr(arcpy.conversion, 'ExportFeatures', None) or getattr(arcpy.management, 'ExportFeatures', None) or getattr(arcpy.management, 'CopyFeatures', None)
    if exporter is None:
        raise RuntimeError('当前 ArcPy 没有 ExportFeatures/CopyFeatures')
    with overwrite_disabled(arcpy):
        exporter(inf, out)

def run_export_table(arcpy: Any, in_table: str, out_path: str) -> None:
    intable, out = gp_io(in_table, out_path, 'in_table', 'out_path', arcpy=arcpy)
    exporter = getattr(arcpy.conversion, 'ExportTable', None) or getattr(arcpy.management, 'ExportTable', None) or getattr(arcpy.conversion, 'TableToTable', None)
    if exporter is None:
        raise RuntimeError('当前 ArcPy 没有 ExportTable')
    with overwrite_disabled(arcpy):
        if exporter is getattr(arcpy.conversion, 'TableToTable', None):
            folder, name = os.path.split(out)
            exporter(intable, folder, name)
        else:
            exporter(intable, out)

def run_near(arcpy: Any, in_features: str, near_features: str) -> None:
    require_allow_write()
    inf = validate_input_path_optional(in_features, 'in_features')
    nf = validate_input_path_optional(near_features, 'near_features')
    arcpy.analysis.Near(inf, nf)

def run_generate_near_table(arcpy: Any, in_features: str, near_features: str, out_table: str) -> None:
    require_allow_write()
    require_gp_output_root_mandatory()
    inf = validate_input_path_optional(in_features, 'in_features')
    nf = validate_input_path_optional(near_features, 'near_features')
    out = require_new_output(arcpy, validate_gp_output_path(out_table, 'out_table'), 'out_table')
    with overwrite_disabled(arcpy):
        arcpy.analysis.GenerateNearTable(inf, nf, out)
