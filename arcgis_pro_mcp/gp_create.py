"""Create data: feature classes, tables, GDBs, feature datasets, copy/rename/delete datasets."""
from __future__ import annotations

import os
import re
from typing import Any

from arcgis_pro_mcp._gp_common import overwrite_disabled, require_new_output
from arcgis_pro_mcp.paths import (
    require_allow_write,
    require_gp_output_root_mandatory,
    validate_gp_output_path,
    validate_input_path_optional,
    validate_output_name,
)

_GEOMETRY_TYPES = frozenset({'POINT', 'MULTIPOINT', 'POLYLINE', 'POLYGON'})
_FIELD_RE = re.compile('^[A-Za-z_][A-Za-z0-9_]{0,63}$')
_GDB_CONTAINER_EXTENSIONS = frozenset({'.gdb', '.geodatabase', '.mdb', '.gpkg', '.sqlite'})

def run_create_feature_class(arcpy: Any, out_path: str, out_name: str, geometry_type: str, spatial_reference_wkid: int | None=None) -> str:
    require_allow_write()
    require_gp_output_root_mandatory()
    op = validate_gp_output_path(out_path, 'out_path')
    on = validate_output_name(out_name, 'out_name')
    gt = geometry_type.strip().upper()
    if gt not in _GEOMETRY_TYPES:
        raise RuntimeError(f'geometry_type 须为 {sorted(_GEOMETRY_TYPES)}')
    target = validate_gp_output_path(os.path.join(op, on), 'output', create_parent=False)
    require_new_output(arcpy, target, 'output')
    if os.path.splitext(op)[1].lower() not in _GDB_CONTAINER_EXTENSIONS and not os.path.splitext(on)[1]:
        shp_target = validate_gp_output_path(os.path.join(op, f'{on}.shp'), 'output', create_parent=False)
        require_new_output(arcpy, shp_target, 'output')
    sr = None
    if spatial_reference_wkid is not None:
        sr = arcpy.SpatialReference(int(spatial_reference_wkid))
    with overwrite_disabled(arcpy):
        if sr:
            arcpy.management.CreateFeatureclass(op, on, gt, spatial_reference=sr)
        else:
            arcpy.management.CreateFeatureclass(op, on, gt)
    return target

def run_create_table(arcpy: Any, out_path: str, out_name: str) -> str:
    require_allow_write()
    require_gp_output_root_mandatory()
    op = validate_gp_output_path(out_path, 'out_path')
    on = validate_output_name(out_name, 'out_name')
    target = validate_gp_output_path(os.path.join(op, on), 'output', create_parent=False)
    require_new_output(arcpy, target, 'output')
    if os.path.splitext(op)[1].lower() not in _GDB_CONTAINER_EXTENSIONS and not os.path.splitext(on)[1]:
        dbf_target = validate_gp_output_path(os.path.join(op, f'{on}.dbf'), 'output', create_parent=False)
        require_new_output(arcpy, dbf_target, 'output')
    with overwrite_disabled(arcpy):
        arcpy.management.CreateTable(op, on)
    return target

def run_create_file_gdb(arcpy: Any, out_folder_path: str, out_name: str) -> str:
    require_allow_write()
    require_gp_output_root_mandatory()
    ofp = validate_gp_output_path(out_folder_path, 'out_folder_path')
    on = validate_output_name(out_name, 'out_name')
    if not on.lower().endswith('.gdb'):
        on += '.gdb'
    target = validate_gp_output_path(os.path.join(ofp, on), 'output', create_parent=False)
    require_new_output(arcpy, target, 'output')
    with overwrite_disabled(arcpy):
        arcpy.management.CreateFileGDB(ofp, on)
    return target

def run_create_feature_dataset(arcpy: Any, out_dataset_path: str, out_name: str, spatial_reference_wkid: int) -> str:
    require_allow_write()
    require_gp_output_root_mandatory()
    odp = validate_gp_output_path(out_dataset_path, 'out_dataset_path')
    on = validate_output_name(out_name, 'out_name')
    target = validate_gp_output_path(os.path.join(odp, on), 'output', create_parent=False)
    require_new_output(arcpy, target, 'output')
    sr = arcpy.SpatialReference(int(spatial_reference_wkid))
    with overwrite_disabled(arcpy):
        arcpy.management.CreateFeatureDataset(odp, on, sr)
    return target

def run_copy_feature_class(arcpy: Any, in_features: str, out_feature_class: str) -> None:
    require_allow_write()
    require_gp_output_root_mandatory()
    inf = validate_input_path_optional(in_features, 'in_features')
    out = require_new_output(arcpy, validate_gp_output_path(out_feature_class, 'out_feature_class'), 'out_feature_class')
    with overwrite_disabled(arcpy):
        arcpy.management.CopyFeatures(inf, out)

def run_rename_dataset(arcpy: Any, in_data: str, out_data: str) -> None:
    require_allow_write()
    ind = validate_input_path_optional(in_data, 'in_data')
    od = validate_output_name(out_data, 'out_data')
    arcpy.management.Rename(ind, od)

def run_delete_dataset(arcpy: Any, in_data: str) -> None:
    require_allow_write()
    ind = validate_input_path_optional(in_data, 'in_data')
    arcpy.management.Delete(ind)

def run_alter_field(arcpy: Any, in_table: str, field_name: str, new_field_name: str='', new_field_alias: str='') -> None:
    require_allow_write()
    p = validate_input_path_optional(in_table, 'in_table')
    fn = field_name.strip()
    if not fn:
        raise RuntimeError('field_name 不能为空')
    nfn = new_field_name.strip()
    nfa = new_field_alias.strip()
    if not nfn and (not nfa):
        raise RuntimeError('至少提供 new_field_name 或 new_field_alias')
    kwargs: dict[str, str] = {}
    if nfn:
        if not _FIELD_RE.match(nfn):
            raise RuntimeError('new_field_name 格式不合法')
        kwargs['new_field_name'] = nfn
    if nfa:
        kwargs['new_field_alias'] = nfa
    arcpy.management.AlterField(p, fn, **kwargs)
