"""Read-only arcpy.da SearchCursor helpers."""
from __future__ import annotations

import itertools
from collections.abc import Iterable
from typing import Any

_MAX_WHERE = 8000
_MAX_ORDER_BY = 2000
_MAX_CELL = 2000
_OID_IN_CHUNK_SIZE = 500
_SKIP_TYPES = frozenset({'Geometry', 'Raster'})

class SampledRows(list[dict[str, Any]]):

    def __init__(self, rows: list[dict[str, Any]], *, truncated_fields: list[str] | None=None, truncated_row_count: int=0) -> None:
        super().__init__(rows)
        unique_fields = sorted(set(truncated_fields or ()))
        self.truncated_fields: list[str] = unique_fields
        self.truncated_row_count: int = int(truncated_row_count)
        self.has_truncated_cells: bool = bool(unique_fields)
        self.wkt_truncated: bool = 'SHAPE@WKT' in unique_fields
        self.geometry_truncated: bool = any(field.upper().startswith('SHAPE@') for field in unique_fields)

    def truncation_metadata(self) -> dict[str, Any]:
        return {'has_truncated_cells': self.has_truncated_cells, 'wkt_truncated': self.wkt_truncated, 'geometry_truncated': self.geometry_truncated, 'truncated_row_count': self.truncated_row_count, 'truncated_fields': list(self.truncated_fields)}

def truncation_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    if isinstance(rows, SampledRows):
        return rows.truncation_metadata()
    fields: set[str] = set()
    truncated_rows = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        row_fields = row.get('truncated_fields') or row.get('_truncated_fields') or []
        if isinstance(row_fields, list) and row_fields:
            truncated_rows += 1
            fields.update(str(name) for name in row_fields)
    sorted_fields = sorted(fields)
    return {'has_truncated_cells': bool(sorted_fields), 'wkt_truncated': 'SHAPE@WKT' in sorted_fields, 'geometry_truncated': any(field.upper().startswith('SHAPE@') for field in sorted_fields), 'truncated_row_count': truncated_rows, 'truncated_fields': sorted_fields}

def _meta_key(existing_fields: set[str], name: str) -> str:
    return f'_{name}' if name in existing_fields else name

def _format_row(cursor_fields: list[str], row: Any, existing_fields: set[str]) -> tuple[dict[str, Any], list[str]]:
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
                d[name] = s[:_MAX_CELL] + '…'
                row_truncated_fields.append(name)
    if row_truncated_fields:
        d[_meta_key(existing_fields, 'truncated_fields')] = row_truncated_fields
        d[_meta_key(existing_fields, 'has_truncated_cells')] = True
        if 'SHAPE@WKT' in row_truncated_fields:
            d[_meta_key(existing_fields, 'wkt_truncated')] = True
        if any(field.upper().startswith('SHAPE@') for field in row_truncated_fields):
            d[_meta_key(existing_fields, 'geometry_truncated')] = True
    return (d, row_truncated_fields)

def _validate_and_map_fields(arcpy: Any, dataset_path: str, fields: list[str]) -> dict[str, str]:
    types = {f.name: f.type for f in arcpy.ListFields(dataset_path)}
    missing = [x for x in fields if x not in types]
    if missing:
        raise RuntimeError(f'未知字段：{missing}；可用字段示例：{sorted(types)[:40]}...')
    return types

def table_sample(arcpy: Any, dataset_path: str, fields: list[str], where_clause: str='', max_rows: int=50, include_shape_wkt: bool=False, include_shape_json: bool=False) -> SampledRows:
    if not fields:
        raise RuntimeError('fields 不能为空，且不允许使用 *')
    w = (where_clause or '').strip()
    if len(w) > _MAX_WHERE:
        raise RuntimeError('where_clause 过长')
    cap = max(1, min(int(max_rows), 500))
    fnames = [f.strip() for f in fields if f.strip()]
    if not fnames:
        raise RuntimeError('fields 无效')
    for f in fnames:
        if f.upper().startswith('SHAPE@'):
            raise RuntimeError('几何请使用参数 include_shape_wkt=true，勿在 fields 中传入 SHAPE@*')
    types = _validate_and_map_fields(arcpy, dataset_path, fnames)
    cursor_fields: list[str] = []
    for f in fnames:
        t = types.get(f, '')
        if t in _SKIP_TYPES:
            raise RuntimeError(f'字段 {f!r} 类型 {t} 不允许在此工具中读取')
        cursor_fields.append(f)
    if include_shape_wkt:
        cursor_fields.append('SHAPE@WKT')
    if include_shape_json:
        cursor_fields.append('SHAPE@JSON')
    existing_fields = set(cursor_fields)
    rows_out: list[dict[str, Any]] = []
    all_truncated_fields: set[str] = set()
    truncated_row_count = 0
    with arcpy.da.SearchCursor(dataset_path, cursor_fields, w or None) as cur:
        for i, row in enumerate(cur):
            if i >= cap:
                break
            d, row_truncated = _format_row(cursor_fields, row, existing_fields)
            if row_truncated:
                truncated_row_count += 1
                all_truncated_fields.update(row_truncated)
            rows_out.append(d)
    return SampledRows(rows_out, truncated_fields=sorted(all_truncated_fields), truncated_row_count=truncated_row_count)

def _find_oid_field(types: dict[str, str]) -> str | None:
    for name, field_type in types.items():
        if str(field_type).upper() == 'OID':
            return name
    return None

def _delimit_field(arcpy: Any, dataset_path: str, field_name: str) -> str:
    delimiter = getattr(arcpy, 'AddFieldDelimiters', None)
    return delimiter(dataset_path, field_name) if callable(delimiter) else field_name

def _oid_where_clause(arcpy: Any, dataset_path: str, oid_field: str, oids: list[int]) -> str:
    field = _delimit_field(arcpy, dataset_path, oid_field)
    return f"{field} IN ({','.join(str(value) for value in oids)})"

def _is_sqlite_geodatabase_path(path: str) -> bool:
    lower = path.replace('\\', '/').rstrip('/').lower()
    return lower.endswith('.geodatabase') or '.geodatabase/' in lower

def _detect_sql_pagination_dialect(arcpy: Any, dataset_path: str) -> str | None:
    describe = getattr(arcpy, 'Describe', None)
    if not callable(describe):
        return None
    current_path = dataset_path
    seen_paths: set[str] = set()
    for _ in range(3):
        if not current_path or current_path in seen_paths:
            break
        seen_paths.add(current_path)
        try:
            desc = describe(current_path)
        except Exception:
            return None
        ws_type = str(getattr(desc, 'workspaceType', '') or '')
        ws_prog_id = str(getattr(desc, 'workspaceFactoryProgID', '') or '')
        catalog_path = str(getattr(desc, 'catalogPath', '') or '')
        parent_path = str(getattr(desc, 'path', '') or '')
        if ws_type == 'RemoteDatabase':
            return 'ansi'
        if ws_type == 'LocalDatabase':
            if (
                'sqlite' in ws_prog_id.lower()
                or _is_sqlite_geodatabase_path(current_path)
                or _is_sqlite_geodatabase_path(catalog_path)
            ):
                return 'sqlite'
            return None
        if ws_type:
            return None
        if not parent_path or parent_path == current_path:
            break
        current_path = parent_path
    return None

def _supports_sql_distinct(arcpy: Any, dataset_path: str) -> bool:
    describe = getattr(arcpy, 'Describe', None)
    if not callable(describe):
        return False
    current_path = dataset_path
    seen_paths: set[str] = set()
    for _ in range(3):
        if not current_path or current_path in seen_paths:
            break
        seen_paths.add(current_path)
        try:
            desc = describe(current_path)
        except Exception:
            return False
        ws_type = str(getattr(desc, 'workspaceType', '') or '')
        parent_path = str(getattr(desc, 'path', '') or '')
        if ws_type in ('LocalDatabase', 'RemoteDatabase'):
            return True
        if ws_type:
            return False
        if not parent_path or parent_path == current_path:
            break
        current_path = parent_path
    return False

def _build_sql_pagination_clause(
    dialect: str,
    order_by: str,
    skip: int,
    cap: int,
) -> tuple[None, str]:
    if dialect == 'sqlite':
        return (None, f'ORDER BY {order_by} LIMIT {cap} OFFSET {skip}')
    return (None, f'ORDER BY {order_by} OFFSET {skip} ROWS FETCH NEXT {cap} ROWS ONLY')

def _collect_sampled_rows(cursor_fields: list[str], rows_iter: Iterable[Any], existing_fields: set[str]) -> SampledRows:
    rows_out: list[dict[str, Any]] = []
    all_truncated_fields: set[str] = set()
    truncated_row_count = 0
    for row in rows_iter:
        d, row_truncated = _format_row(cursor_fields, row, existing_fields)
        if row_truncated:
            truncated_row_count += 1
            all_truncated_fields.update(row_truncated)
        rows_out.append(d)
    return SampledRows(rows_out, truncated_fields=sorted(all_truncated_fields), truncated_row_count=truncated_row_count)

def _query_rows_single_pass(
    arcpy: Any,
    dataset_path: str,
    cursor_fields: list[str],
    where_clause: str | None,
    sql_clause: tuple[str | None, str | None] | None,
    skip: int,
    cap: int,
    existing_fields: set[str],
) -> SampledRows:
    with arcpy.da.SearchCursor(dataset_path, cursor_fields, where_clause, sql_clause=sql_clause) as cur:
        return _collect_sampled_rows(cursor_fields, itertools.islice(cur, skip, skip + cap), existing_fields)

def _query_rows_two_pass_oid(
    arcpy: Any,
    dataset_path: str,
    cursor_fields: list[str],
    oid_field: str,
    where_clause: str | None,
    sql_clause: tuple[str | None, str | None] | None,
    skip: int,
    cap: int,
    existing_fields: set[str],
) -> SampledRows | None:
    with arcpy.da.SearchCursor(dataset_path, [oid_field], where_clause, sql_clause=sql_clause) as cur:
        raw_oids = [row[0] for row in itertools.islice(cur, skip, skip + cap)]
    if not raw_oids:
        return SampledRows([])
    if any(isinstance(oid, bool) or not isinstance(oid, int) for oid in raw_oids):
        return None
    page_oids: list[int] = raw_oids
    if len(set(page_oids)) != len(page_oids):
        return None

    oid_in_cursor = oid_field in cursor_fields
    if oid_in_cursor:
        fetch_fields = cursor_fields
        oid_idx = cursor_fields.index(oid_field)
    else:
        fetch_fields = [oid_field, *cursor_fields]
        oid_idx = 0

    fetched_by_oid: dict[int, Any] = {}
    for start in range(0, len(page_oids), _OID_IN_CHUNK_SIZE):
        chunk = page_oids[start:start + _OID_IN_CHUNK_SIZE]
        oid_where = _oid_where_clause(arcpy, dataset_path, oid_field, chunk)
        if where_clause:
            oid_where = f'({where_clause}) AND ({oid_where})'
        with arcpy.da.SearchCursor(dataset_path, fetch_fields, oid_where) as cur:
            for row in cur:
                row_oid = row[oid_idx]
                if row_oid in fetched_by_oid:
                    return None
                fetched_by_oid[row_oid] = row if oid_in_cursor else row[1:]

    if fetched_by_oid.keys() != set(page_oids):
        return None
    ordered_rows = (fetched_by_oid[oid] for oid in page_oids)
    return _collect_sampled_rows(cursor_fields, ordered_rows, existing_fields)

def query_rows(arcpy: Any, dataset_path: str, fields: list[str], where_clause: str='', order_by: str='', max_rows: int=100, offset: int=0, include_shape_wkt: bool=False, include_shape_json: bool=False) -> SampledRows:
    if not fields:
        raise RuntimeError('fields 不能为空，且不允许使用 *')
    w = (where_clause or '').strip()
    if len(w) > _MAX_WHERE:
        raise RuntimeError('where_clause 过长')
    ob = (order_by or '').strip()
    if len(ob) > _MAX_ORDER_BY:
        raise RuntimeError('order_by 过长')
    if any(ch in ob for ch in ('\r', '\n', ';')):
        raise RuntimeError('order_by 不能包含换行或分号')
    cap = max(1, min(int(max_rows), 1000))
    skip = max(0, min(int(offset), 1000000))
    fnames = [f.strip() for f in fields if f.strip()]
    if not fnames:
        raise RuntimeError('fields 无效')
    for f in fnames:
        if f.upper().startswith('SHAPE@'):
            raise RuntimeError('几何请使用参数 include_shape_wkt=true，勿在 fields 中传入 SHAPE@*')
    types = _validate_and_map_fields(arcpy, dataset_path, fnames)
    cursor_fields: list[str] = []
    for f in fnames:
        t = types.get(f, '')
        if t in _SKIP_TYPES:
            raise RuntimeError(f'字段 {f!r} 类型 {t} 不允许在此工具中读取')
        cursor_fields.append(f)
    if include_shape_wkt:
        cursor_fields.append('SHAPE@WKT')
    if include_shape_json:
        cursor_fields.append('SHAPE@JSON')
    existing_fields = set(cursor_fields)
    where_arg = w or None
    sql_clause = (None, f'ORDER BY {ob}') if ob else None
    # Changing the SELECT or SQL suffix can change a cursor's implicit order.
    if skip > 0 and ob:
        dialect = _detect_sql_pagination_dialect(arcpy, dataset_path)
        if dialect is not None:
            paged_clause = _build_sql_pagination_clause(dialect, ob, skip, cap)
            try:
                with arcpy.da.SearchCursor(dataset_path, cursor_fields, where_arg, sql_clause=paged_clause) as cur:
                    return _collect_sampled_rows(cursor_fields, itertools.islice(cur, cap), existing_fields)
            except Exception:
                pass

        oid_field = _find_oid_field(types)
        if oid_field is not None and any(f != oid_field for f in cursor_fields):
            try:
                two_pass_rows = _query_rows_two_pass_oid(
                    arcpy, dataset_path, cursor_fields, oid_field, where_arg, sql_clause, skip, cap, existing_fields,
                )
            except Exception:
                # Some sources reject OID-only ordering or a synthesized IN predicate.
                pass
            else:
                if two_pass_rows is not None:
                    return two_pass_rows

    return _query_rows_single_pass(arcpy, dataset_path, cursor_fields, where_arg, sql_clause, skip, cap, existing_fields)

def distinct_values(arcpy: Any, dataset_path: str, field_name: str, where_clause: str='', max_values: int=100, max_rows_scanned: int=50000) -> list[Any]:
    fn = field_name.strip()
    if not fn:
        raise RuntimeError('field_name 不能为空')
    w = (where_clause or '').strip()
    if len(w) > _MAX_WHERE:
        raise RuntimeError('where_clause 过长')
    mv = max(1, min(int(max_values), 1000))
    mscan = max(1, min(int(max_rows_scanned), 500000))
    types = _validate_and_map_fields(arcpy, dataset_path, [fn])
    if types.get(fn) in _SKIP_TYPES:
        raise RuntimeError('不支持对几何/栅格字段做 distinct')
    where_arg = w or None
    if mscan >= 50000 and _supports_sql_distinct(arcpy, dataset_path):
        try:
            seen_distinct: set[Any] = set()
            ordered_distinct: list[Any] = []
            with arcpy.da.SearchCursor(dataset_path, [fn], where_arg, sql_clause=('DISTINCT', None)) as cur:
                for row in itertools.islice(cur, mv):
                    v = row[0]
                    if v in seen_distinct:
                        continue
                    seen_distinct.add(v)
                    ordered_distinct.append(v)
            return ordered_distinct
        except Exception:
            pass
    seen: set[Any] = set()
    ordered: list[Any] = []
    with arcpy.da.SearchCursor(dataset_path, [fn], where_arg) as cur:
        for row in itertools.islice(cur, mscan):
            v = row[0]
            if v in seen:
                continue
            seen.add(v)
            ordered.append(v)
            if len(ordered) >= mv:
                break
    return ordered
