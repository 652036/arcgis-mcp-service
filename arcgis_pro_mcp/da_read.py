"""Read-only arcpy.da SearchCursor helpers."""

from __future__ import annotations

from typing import Any

_MAX_WHERE = 8000
_MAX_ORDER_BY = 2000
_MAX_CELL = 2000
_SKIP_TYPES = frozenset({"Geometry", "Raster"})


class SampledRows(list[dict[str, Any]]):
    """Row list that carries top-level cell/geometry truncation metadata."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        *,
        truncated_fields: list[str] | None = None,
        truncated_row_count: int = 0,
    ) -> None:
        super().__init__(rows)
        unique_fields = sorted(set(truncated_fields or ()))
        self.truncated_fields: list[str] = unique_fields
        self.truncated_row_count: int = int(truncated_row_count)
        self.has_truncated_cells: bool = bool(unique_fields)
        self.wkt_truncated: bool = "SHAPE@WKT" in unique_fields
        self.geometry_truncated: bool = any(
            field.upper().startswith("SHAPE@") for field in unique_fields
        )

    def truncation_metadata(self) -> dict[str, Any]:
        return {
            "has_truncated_cells": self.has_truncated_cells,
            "wkt_truncated": self.wkt_truncated,
            "geometry_truncated": self.geometry_truncated,
            "truncated_row_count": self.truncated_row_count,
            "truncated_fields": list(self.truncated_fields),
        }


def truncation_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Return top-level truncation metadata for a row collection."""
    if isinstance(rows, SampledRows):
        return rows.truncation_metadata()
    fields: set[str] = set()
    truncated_rows = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        row_fields = row.get("truncated_fields") or row.get("_truncated_fields") or []
        if isinstance(row_fields, list) and row_fields:
            truncated_rows += 1
            fields.update(str(name) for name in row_fields)
    sorted_fields = sorted(fields)
    return {
        "has_truncated_cells": bool(sorted_fields),
        "wkt_truncated": "SHAPE@WKT" in sorted_fields,
        "geometry_truncated": any(
            field.upper().startswith("SHAPE@") for field in sorted_fields
        ),
        "truncated_row_count": truncated_rows,
        "truncated_fields": sorted_fields,
    }


def _meta_key(existing_fields: set[str], name: str) -> str:
    return f"_{name}" if name in existing_fields else name


def _format_row(
    cursor_fields: list[str],
    row: Any,
    existing_fields: set[str],
) -> tuple[dict[str, Any], list[str]]:
    d: dict[str, Any] = {}
    row_truncated_fields: list[str] = []
    for j, name in enumerate(cursor_fields):
        val = row[j]
        if val is None:
            d[name] = None
        elif isinstance(val, (int, float, bool)):
            d[name] = val
        else:
            s = str(val)
            if len(s) <= _MAX_CELL:
                d[name] = s
            else:
                d[name] = s[:_MAX_CELL] + "…"
                row_truncated_fields.append(name)
    if row_truncated_fields:
        d[_meta_key(existing_fields, "truncated_fields")] = row_truncated_fields
        d[_meta_key(existing_fields, "has_truncated_cells")] = True
        if "SHAPE@WKT" in row_truncated_fields:
            d[_meta_key(existing_fields, "wkt_truncated")] = True
        if any(field.upper().startswith("SHAPE@") for field in row_truncated_fields):
            d[_meta_key(existing_fields, "geometry_truncated")] = True
    return d, row_truncated_fields


def _validate_and_map_fields(
    arcpy: Any,
    dataset_path: str,
    fields: list[str],
) -> dict[str, str]:
    types = {f.name: f.type for f in arcpy.ListFields(dataset_path)}
    missing = [x for x in fields if x not in types]
    if missing:
        raise RuntimeError(f"未知字段：{missing}；可用字段示例：{sorted(types)[:40]}...")
    return types


def table_sample(
    arcpy: Any,
    dataset_path: str,
    fields: list[str],
    where_clause: str = "",
    max_rows: int = 50,
    include_shape_wkt: bool = False,
    include_shape_json: bool = False,
) -> SampledRows:
    if not fields:
        raise RuntimeError("fields 不能为空，且不允许使用 *")
    w = (where_clause or "").strip()
    if len(w) > _MAX_WHERE:
        raise RuntimeError("where_clause 过长")
    cap = max(1, min(int(max_rows), 500))
    fnames = [f.strip() for f in fields if f.strip()]
    if not fnames:
        raise RuntimeError("fields 无效")
    for f in fnames:
        if f.upper().startswith("SHAPE@"):
            raise RuntimeError("几何请使用参数 include_shape_wkt=true，勿在 fields 中传入 SHAPE@*")
    types = _validate_and_map_fields(arcpy, dataset_path, fnames)
    cursor_fields: list[str] = []
    for f in fnames:
        t = types.get(f, "")
        if t in _SKIP_TYPES:
            raise RuntimeError(f"字段 {f!r} 类型 {t} 不允许在此工具中读取")
        cursor_fields.append(f)
    if include_shape_wkt:
        cursor_fields.append("SHAPE@WKT")
    if include_shape_json:
        cursor_fields.append("SHAPE@JSON")
    existing_fields = set(cursor_fields)
    rows_out: list[dict[str, Any]] = []
    all_truncated_fields: set[str] = set()
    truncated_row_count = 0
    with arcpy.da.SearchCursor(dataset_path, cursor_fields, w or None) as cur:  # type: ignore[attr-defined]
        for i, row in enumerate(cur):
            if i >= cap:
                break
            d, row_truncated = _format_row(cursor_fields, row, existing_fields)
            if row_truncated:
                truncated_row_count += 1
                all_truncated_fields.update(row_truncated)
            rows_out.append(d)
    return SampledRows(
        rows_out,
        truncated_fields=sorted(all_truncated_fields),
        truncated_row_count=truncated_row_count,
    )


def query_rows(
    arcpy: Any,
    dataset_path: str,
    fields: list[str],
    where_clause: str = "",
    order_by: str = "",
    max_rows: int = 100,
    offset: int = 0,
    include_shape_wkt: bool = False,
    include_shape_json: bool = False,
) -> SampledRows:
    if not fields:
        raise RuntimeError("fields 不能为空，且不允许使用 *")
    w = (where_clause or "").strip()
    if len(w) > _MAX_WHERE:
        raise RuntimeError("where_clause 过长")
    ob = (order_by or "").strip()
    if len(ob) > _MAX_ORDER_BY:
        raise RuntimeError("order_by 过长")
    if any(ch in ob for ch in ("\r", "\n", ";")):
        raise RuntimeError("order_by 不能包含换行或分号")
    cap = max(1, min(int(max_rows), 1000))
    skip = max(0, min(int(offset), 1_000_000))
    fnames = [f.strip() for f in fields if f.strip()]
    if not fnames:
        raise RuntimeError("fields 无效")
    for f in fnames:
        if f.upper().startswith("SHAPE@"):
            raise RuntimeError("几何请使用参数 include_shape_wkt=true，勿在 fields 中传入 SHAPE@*")
    types = _validate_and_map_fields(arcpy, dataset_path, fnames)
    cursor_fields: list[str] = []
    for f in fnames:
        t = types.get(f, "")
        if t in _SKIP_TYPES:
            raise RuntimeError(f"字段 {f!r} 类型 {t} 不允许在此工具中读取")
        cursor_fields.append(f)
    if include_shape_wkt:
        cursor_fields.append("SHAPE@WKT")
    if include_shape_json:
        cursor_fields.append("SHAPE@JSON")
    existing_fields = set(cursor_fields)
    sql_clause = (None, f"ORDER BY {ob}") if ob else None
    rows_out: list[dict[str, Any]] = []
    all_truncated_fields: set[str] = set()
    truncated_row_count = 0
    with arcpy.da.SearchCursor(  # type: ignore[attr-defined]
        dataset_path,
        cursor_fields,
        w or None,
        sql_clause=sql_clause,
    ) as cur:
        for i, row in enumerate(cur):
            if i < skip:
                continue
            d, row_truncated = _format_row(cursor_fields, row, existing_fields)
            if row_truncated:
                truncated_row_count += 1
                all_truncated_fields.update(row_truncated)
            rows_out.append(d)
            if len(rows_out) >= cap:
                break
    return SampledRows(
        rows_out,
        truncated_fields=sorted(all_truncated_fields),
        truncated_row_count=truncated_row_count,
    )


def distinct_values(
    arcpy: Any,
    dataset_path: str,
    field_name: str,
    where_clause: str = "",
    max_values: int = 100,
    max_rows_scanned: int = 50_000,
) -> list[Any]:
    fn = field_name.strip()
    if not fn:
        raise RuntimeError("field_name 不能为空")
    w = (where_clause or "").strip()
    if len(w) > _MAX_WHERE:
        raise RuntimeError("where_clause 过长")
    mv = max(1, min(int(max_values), 1000))
    mscan = max(1, min(int(max_rows_scanned), 500_000))
    types = _validate_and_map_fields(arcpy, dataset_path, [fn])
    if types.get(fn) in _SKIP_TYPES:
        raise RuntimeError("不支持对几何/栅格字段做 distinct")
    seen: set[Any] = set()
    ordered: list[Any] = []
    scanned = 0
    with arcpy.da.SearchCursor(dataset_path, [fn], w or None) as cur:  # type: ignore[attr-defined]
        for row in cur:
            scanned += 1
            if scanned > mscan:
                break
            v = row[0]
            if v in seen:
                continue
            seen.add(v)
            ordered.append(v)
            if len(ordered) >= mv:
                break
    return ordered
