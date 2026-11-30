"""Import/export conversion tools: CSV, Excel, JSON, KML, Shapefile."""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Any

from arcgis_pro_mcp.paths import (
    require_allow_write,
    require_gp_output_root_mandatory,
    validate_gp_output_path,
    validate_input_path_optional,
    validate_output_name,
)

_GDB_CONTAINER_EXTENSIONS = frozenset({".gdb", ".geodatabase", ".mdb", ".gpkg", ".sqlite"})


@contextmanager
def _overwrite_disabled(arcpy: Any):
    manager = getattr(arcpy, "EnvManager", None)
    if not callable(manager):
        raise RuntimeError("当前 ArcPy 缺少 EnvManager，无法强制 overwriteOutput=False")
    with manager(overwriteOutput=False):
        yield


def _is_geodatabase_workspace(workspace_path: str) -> bool:
    return os.path.splitext(workspace_path)[1].lower() in _GDB_CONTAINER_EXTENSIONS


def _target_exists(arcpy: Any, path: str) -> bool:
    exists = getattr(arcpy, "Exists", None)
    if callable(exists):
        try:
            if bool(exists(path)):
                return True
        except Exception:  # noqa: BLE001
            pass
    return os.path.lexists(path)


def _prepare_table_target(arcpy: Any, out_path: str, out_name: str) -> tuple[str, str, str]:
    op = validate_gp_output_path(out_path, "out_path")
    on = validate_output_name(out_name, "out_name")
    is_gdb = _is_geodatabase_workspace(op)
    names_to_check: list[str] = [on]
    effective_name = on
    if not is_gdb and not os.path.splitext(on)[1]:
        effective_name = f"{on}.dbf"
        names_to_check.append(effective_name)
    validator = getattr(arcpy, "ValidateTableName", None)
    if callable(validator):
        try:
            native_name = validator(on, op)
        except Exception:  # noqa: BLE001
            native_name = None
        if isinstance(native_name, str) and native_name.strip():
            cleaned = validate_output_name(native_name, "out_name")
            if cleaned not in names_to_check:
                names_to_check.append(cleaned)
            if not is_gdb and not os.path.splitext(cleaned)[1]:
                dbf_name = f"{cleaned}.dbf"
                if dbf_name not in names_to_check:
                    names_to_check.append(dbf_name)
    validated_candidates: list[str] = []
    for candidate_name in names_to_check:
        validated = validate_gp_output_path(
            os.path.join(op, candidate_name), "output", create_parent=False
        )
        if validated not in validated_candidates:
            validated_candidates.append(validated)
    for candidate in validated_candidates:
        if _target_exists(arcpy, candidate):
            raise RuntimeError(f"输出表已存在，拒绝覆盖：{candidate}")
    target = validate_gp_output_path(
        os.path.join(op, effective_name), "output", create_parent=False
    )
    return op, on, target


def _run_table_to_table_checked(arcpy: Any, inf: str, op: str, on: str, target: str) -> str:
    with _overwrite_disabled(arcpy):
        result = arcpy.conversion.TableToTable(inf, op, on)
    get_output = getattr(result, "getOutput", None)
    if callable(get_output):
        try:
            actual = get_output(0)
        except Exception:  # noqa: BLE001
            actual = None
        if isinstance(actual, str) and actual.strip():
            return validate_gp_output_path(actual, "output", create_parent=False)
    return target


def run_table_to_table(arcpy: Any, in_rows: str, out_path: str, out_name: str) -> str:
    require_allow_write()
    require_gp_output_root_mandatory()
    inf = validate_input_path_optional(in_rows, "in_rows")
    op, on, target = _prepare_table_target(arcpy, out_path, out_name)
    return _run_table_to_table_checked(arcpy, inf, op, on, target)


def run_import_csv_to_table(arcpy: Any, in_csv: str, out_path: str, out_name: str) -> str:
    """Import a delimited text file (CSV/TXT/TAB) into a geodatabase/dbf table."""
    require_allow_write()
    require_gp_output_root_mandatory()
    inf = validate_input_path_optional(in_csv, "in_csv")
    if not inf.lower().endswith((".csv", ".txt", ".tab")):
        raise RuntimeError("in_csv 应为分隔文本文件（.csv/.txt/.tab）")
    op, on, target = _prepare_table_target(arcpy, out_path, out_name)
    return _run_table_to_table_checked(arcpy, inf, op, on, target)


def run_excel_to_table(arcpy: Any, input_excel: str, out_table: str, sheet: str = "") -> None:
    require_allow_write()
    require_gp_output_root_mandatory()
    inf = validate_input_path_optional(input_excel, "input_excel")
    out = validate_gp_output_path(out_table, "out_table")
    sh = (sheet or "").strip()
    if sh:
        arcpy.conversion.ExcelToTable(inf, out, sh)
    else:
        arcpy.conversion.ExcelToTable(inf, out)


def run_table_to_excel(arcpy: Any, in_table: str, output_excel: str) -> None:
    require_allow_write()
    require_gp_output_root_mandatory()
    inf = validate_input_path_optional(in_table, "in_table")
    out = validate_gp_output_path(output_excel, "output_excel")
    arcpy.conversion.TableToExcel(inf, out)


def run_xy_table_to_point(
    arcpy: Any,
    in_table: str,
    out_feature_class: str,
    x_field: str,
    y_field: str,
    spatial_reference_wkid: int = 4326,
) -> None:
    require_allow_write()
    require_gp_output_root_mandatory()
    inf = validate_input_path_optional(in_table, "in_table")
    out = validate_gp_output_path(out_feature_class, "out_feature_class")
    xf = x_field.strip()
    yf = y_field.strip()
    if not xf or not yf:
        raise RuntimeError("x_field 和 y_field 不能为空")
    sr = arcpy.SpatialReference(int(spatial_reference_wkid))
    arcpy.management.XYTableToPoint(inf, out, xf, yf, coordinate_system=sr)


def run_json_to_features(arcpy: Any, in_json_file: str, out_features: str) -> None:
    require_allow_write()
    require_gp_output_root_mandatory()
    inf = validate_input_path_optional(in_json_file, "in_json_file")
    out = validate_gp_output_path(out_features, "out_features")
    arcpy.conversion.JSONToFeatures(inf, out)


def run_features_to_json(
    arcpy: Any,
    in_features: str,
    out_json_file: str,
    format_json: bool = True,
    include_z_values: bool = False,
    include_m_values: bool = False,
) -> None:
    require_allow_write()
    require_gp_output_root_mandatory()
    inf = validate_input_path_optional(in_features, "in_features")
    out = validate_gp_output_path(out_json_file, "out_json_file")
    arcpy.conversion.FeaturesToJSON(
        inf, out,
        format_json="FORMATTED" if format_json else "NOT_FORMATTED",
        include_z_values="Z_VALUES" if include_z_values else "NO_Z_VALUES",
        include_m_values="M_VALUES" if include_m_values else "NO_M_VALUES",
    )


def run_kml_to_layer(arcpy: Any, in_kml_file: str, output_folder: str) -> None:
    require_allow_write()
    require_gp_output_root_mandatory()
    inf = validate_input_path_optional(in_kml_file, "in_kml_file")
    out = validate_gp_output_path(output_folder, "output_folder")
    arcpy.conversion.KMLToLayer(inf, out)


def run_feature_class_to_shapefile(
    arcpy: Any,
    input_features: list[str],
    output_folder: str,
) -> None:
    require_allow_write()
    require_gp_output_root_mandatory()
    if not input_features:
        raise RuntimeError("input_features 不能为空")
    ins = [validate_input_path_optional(p, f"input_{i}") for i, p in enumerate(input_features)]
    out = validate_gp_output_path(output_folder, "output_folder")
    arcpy.conversion.FeatureClassToShapefile(ins, out)
