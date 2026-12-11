"""Bounded, single-call edit preflight and atomic dataset writes."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import re
import secrets
import threading
import time
from typing import Any

from arcgis_pro_mcp import da_write
from arcgis_pro_mcp.paths import (
    normalize_path,
    require_allow_destructive,
    require_allow_write,
    validate_input_path_optional,
)

_TOKEN_SECRET = secrets.token_bytes(32)
_TOKEN_TTL_SECONDS = 300
_CONSUMED_TOKENS_LOCK = threading.Lock()
_CONSUMED_TOKENS: dict[str, float] = {}
_MAX_OPERATIONS = 50
_MAX_PREFLIGHT_ROWS = 5000
_MAX_GEOMETRY_UPDATES = 1000
_MAX_GEOMETRY_TEXT_BYTES = 5000000
_OID_IN_CHUNK_SIZE = 500
_GEOMETRY_TOKENS = frozenset({'SHAPE@WKT', 'SHAPE@JSON'})
_WKT_HEADER_RE = re.compile('^\\s*(POINT|MULTIPOINT|LINESTRING|MULTILINESTRING|POLYGON|MULTIPOLYGON|GEOMETRYCOLLECTION)(?:\\s+(ZM|Z|M))?\\s*(EMPTY|\\(.*\\))\\s*$', re.IGNORECASE | re.DOTALL)
_WKT_FAMILY_MAP = {'point': 'point', 'multipoint': 'multipoint', 'linestring': 'polyline', 'multilinestring': 'polyline', 'polygon': 'polygon', 'multipolygon': 'polygon', 'geometrycollection': 'geometrycollection'}
_WKT_NUMBER_TOKEN_RE = re.compile('[+-]?(?:\\d+(?:\\.\\d*)?|\\.\\d+)(?:[eE][+-]?\\d+)?')
_WKT_BAD_WORD_RE = re.compile('\\b(?:nan|inf|infinity|empty)\\b', re.IGNORECASE)

def _prune_consumed_tokens_locked(now: float) -> None:
    expired = [jti for jti, exp in _CONSUMED_TOKENS.items() if exp <= now]
    for jti in expired:
        _CONSUMED_TOKENS.pop(jti, None)

def _is_token_consumed(jti: str, now: float) -> bool:
    with _CONSUMED_TOKENS_LOCK:
        _prune_consumed_tokens_locked(now)
        return jti in _CONSUMED_TOKENS

def _consume_token(jti: str, expires_at: float) -> None:
    expiry = float(expires_at)
    with _CONSUMED_TOKENS_LOCK:
        now = time.time()
        if expiry <= now:
            raise RuntimeError('edit_token 已过期，请重新执行 edit_preflight')
        _prune_consumed_tokens_locked(now)
        if jti in _CONSUMED_TOKENS:
            raise RuntimeError('edit_token 已被使用，请重新执行 edit_preflight')
        _CONSUMED_TOKENS[jti] = expiry

def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str).encode('utf-8')

def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode('ascii').rstrip('=')

def _b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))

def _sign(payload: dict[str, Any]) -> str:
    body = _canonical(payload)
    signature = hmac.new(_TOKEN_SECRET, body, hashlib.sha256).digest()
    return f'{_b64encode(body)}.{_b64encode(signature)}'

def _verify_token(token: str) -> dict[str, Any]:
    try:
        body_text, signature_text = token.split('.', 1)
        body = _b64decode(body_text)
        signature = _b64decode(signature_text)
        expected = hmac.new(_TOKEN_SECRET, body, hashlib.sha256).digest()
        if not hmac.compare_digest(signature, expected):
            raise RuntimeError('edit_token 签名无效')
        payload = json.loads(body.decode('utf-8'))
    except RuntimeError:
        raise
    except Exception as ex:
        raise RuntimeError('edit_token 格式无效') from ex
    if not isinstance(payload, dict):
        raise RuntimeError('edit_token 格式无效')
    jti = payload.get('jti')
    if not isinstance(jti, str) or not jti.strip():
        raise RuntimeError('edit_token 缺少有效 jti')
    now = time.time()
    if float(payload.get('expires_at', 0)) <= now:
        raise RuntimeError('edit_token 已过期，请重新执行 edit_preflight')
    if _is_token_consumed(jti, now):
        raise RuntimeError('edit_token 已被使用，请重新执行 edit_preflight')
    return payload

def _validated_operations(operations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not operations:
        raise RuntimeError('operations 不能为空')
    if len(operations) > _MAX_OPERATIONS:
        raise RuntimeError(f'单次编辑最多 {_MAX_OPERATIONS} 个 operation')
    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(operations):
        if not isinstance(raw, dict):
            raise RuntimeError(f'operations[{index}] 必须为对象')
        op = dict(raw)
        kind = str(op.get('kind') or '').strip().lower()
        if kind not in {'update', 'update_geometry', 'insert', 'delete'}:
            raise RuntimeError(f'operations[{index}].kind 须为 update/update_geometry/insert/delete')
        op['kind'] = kind
        if kind in {'update', 'delete'}:
            where = str(op.get('where_clause') or '').strip()
            if not where:
                raise RuntimeError(f'operations[{index}].where_clause 不能为空')
            op['where_clause'] = where
        if kind == 'update':
            updates = op.get('updates')
            if not isinstance(updates, dict) or not updates:
                raise RuntimeError(f'operations[{index}].updates 必须为非空对象')
        if kind == 'insert':
            if not isinstance(op.get('fields'), list) or not isinstance(op.get('rows'), list):
                raise RuntimeError(f'operations[{index}] 插入操作必须提供 fields 与 rows 数组')
            if not op['fields'] or not op['rows']:
                raise RuntimeError(f'operations[{index}] 插入操作 fields 与 rows 不能为空')
        if kind == 'update_geometry':
            token = str(op.get('geometry_token') or '').strip().upper()
            if token not in _GEOMETRY_TOKENS:
                raise RuntimeError(f'operations[{index}].geometry_token 须为 SHAPE@WKT 或 SHAPE@JSON')
            rows = op.get('rows')
            if not isinstance(rows, list) or not rows or len(rows) > _MAX_GEOMETRY_UPDATES:
                raise RuntimeError(f'operations[{index}].rows 必须为 1–{_MAX_GEOMETRY_UPDATES} 项数组')
            seen: set[int] = set()
            text_bytes = 0
            normalized_rows: list[dict[str, Any]] = []
            for row_index, row in enumerate(rows):
                if not isinstance(row, dict) or set(row) != {'oid', 'geometry'}:
                    raise RuntimeError(f'operations[{index}].rows[{row_index}] 只允许 oid 和 geometry')
                if isinstance(row['oid'], bool):
                    raise RuntimeError(f'operations[{index}].rows[{row_index}].oid 必须为整数')
                try:
                    oid = int(row['oid'])
                except (TypeError, ValueError) as ex:
                    raise RuntimeError(f'operations[{index}].rows[{row_index}].oid 必须为整数') from ex
                geometry = row['geometry']
                if not isinstance(geometry, str) or not geometry.strip():
                    raise RuntimeError(f'operations[{index}].rows[{row_index}].geometry 必须为非空字符串')
                if oid in seen:
                    raise RuntimeError(f'operations[{index}] 包含重复 oid={oid}')
                seen.add(oid)
                text_bytes += len(geometry.encode('utf-8'))
                normalized_rows.append({'oid': oid, 'geometry': geometry})
            if text_bytes > _MAX_GEOMETRY_TEXT_BYTES:
                raise RuntimeError(f'operations[{index}] geometry 总大小超过 {_MAX_GEOMETRY_TEXT_BYTES} bytes')
            op['geometry_token'] = token
            op['rows'] = normalized_rows
        normalized.append(op)
    return normalized

class _DatasetMetaCache:
    """Request-scoped cache for ArcPy dataset/workspace metadata within one preflight/apply call."""

    def __init__(self, arcpy: Any) -> None:
        self._arcpy = arcpy
        self._describes: dict[str, Any] = {}
        self._fields: dict[str, dict[str, Any]] = {}
        self._oid_fields: dict[str, str] = {}
        self._workspaces: dict[str, tuple[str, bool]] = {}
        self._geom_profiles: dict[str, dict[str, Any]] = {}

    def describe(self, path: str) -> Any:
        key = normalize_path(path)
        if key not in self._describes:
            self._describes[key] = self._arcpy.Describe(path)
        return self._describes[key]

    def fields(self, dataset: str) -> dict[str, Any]:
        key = normalize_path(dataset)
        if key not in self._fields:
            self._fields[key] = {field.name: field for field in self._arcpy.ListFields(dataset)}
        return self._fields[key]

    def oid_field(self, dataset: str) -> str:
        key = normalize_path(dataset)
        if key not in self._oid_fields:
            desc = self.describe(dataset)
            oid = str(getattr(desc, 'OIDFieldName', '') or '')
            if not oid:
                raise RuntimeError('数据集没有 OID 字段，无法建立稳定编辑预检')
            self._oid_fields[key] = oid
        return self._oid_fields[key]

    def workspace_for_dataset(self, dataset: str) -> tuple[str, bool]:
        key = normalize_path(dataset)
        if key not in self._workspaces:
            desc = self.describe(dataset)
            workspace = str(getattr(desc, 'path', '') or '')
            if not workspace:
                raise RuntimeError('无法确定数据集工作空间，不能启动原子编辑会话')
            for _ in range(4):
                workspace_desc = self.describe(workspace)
                if getattr(workspace_desc, 'workspaceType', None) is not None or str(getattr(workspace_desc, 'dataType', '')).lower() == 'workspace':
                    break
                parent = str(getattr(workspace_desc, 'path', '') or '')
                if not parent or normalize_path(parent) == normalize_path(workspace):
                    break
                workspace = parent
            self._workspaces[key] = (workspace, bool(getattr(desc, 'isVersioned', False)))
        return self._workspaces[key]

    def geometry_profile(self, dataset: str, fields: dict[str, Any] | None=None) -> dict[str, Any]:
        key = normalize_path(dataset)
        if key not in self._geom_profiles:
            resolved_fields = fields if fields is not None else self.fields(dataset)
            desc = self.describe(dataset)
            shape_type = str(getattr(desc, 'shapeType', '') or '').strip().lower()
            has_geometry_field = bool(shape_type) or any(str(getattr(field, 'type', '')).casefold() == 'geometry' for field in resolved_fields.values())
            has_z = getattr(desc, 'hasZ', None)
            has_m = getattr(desc, 'hasM', None)
            self._geom_profiles[key] = {'shape_type': shape_type, 'has_geometry_field': has_geometry_field, 'spatial_ref': getattr(desc, 'spatialReference', None), 'has_z': bool(has_z) if has_z is not None else None, 'has_m': bool(has_m) if has_m is not None else None}
        return self._geom_profiles[key]

def _oid_field(arcpy: Any, dataset: str, *, meta_cache: _DatasetMetaCache | None=None) -> str:
    if meta_cache is not None:
        return meta_cache.oid_field(dataset)
    desc = arcpy.Describe(dataset)
    oid = str(getattr(desc, 'OIDFieldName', '') or '')
    if not oid:
        raise RuntimeError('数据集没有 OID 字段，无法建立稳定编辑预检')
    return oid

def _oid_chunks(oids: list[int], chunk_size: int=_OID_IN_CHUNK_SIZE) -> list[list[int]]:
    return [oids[offset:offset + chunk_size] for offset in range(0, len(oids), chunk_size)]

def _selected_oids(arcpy: Any, dataset: str, where_clause: str, *, meta_cache: _DatasetMetaCache | None=None, selected_oids_cache: dict[tuple[str, str], list[int]] | None=None) -> list[int]:
    cache_key: tuple[str, str] | None = None
    if selected_oids_cache is not None:
        cache_key = (normalize_path(dataset), where_clause)
        cached = selected_oids_cache.get(cache_key)
        if cached is not None:
            return list(cached)
    oid = _oid_field(arcpy, dataset, meta_cache=meta_cache)
    values: list[int] = []
    with arcpy.da.SearchCursor(dataset, [oid], where_clause) as cursor:
        for row in cursor:
            if len(values) >= _MAX_PREFLIGHT_ROWS:
                raise RuntimeError(f'预检命中超过 {_MAX_PREFLIGHT_ROWS} 行，请缩小 where_clause')
            values.append(int(row[0]))
    values.sort()
    if selected_oids_cache is not None and cache_key is not None:
        selected_oids_cache[cache_key] = list(values)
    return values

def _oid_where_clause(arcpy: Any, dataset: str, oid_field: str, oids: list[int]) -> str:
    delimiter = getattr(arcpy, 'AddFieldDelimiters', None)
    field = delimiter(dataset, oid_field) if callable(delimiter) else oid_field
    return f"{field} IN ({','.join(str(value) for value in oids)})"

def _existing_target_oids(arcpy: Any, dataset: str, oids: list[int], *, meta_cache: _DatasetMetaCache | None=None) -> list[int]:
    if not oids:
        return []
    oid_field = _oid_field(arcpy, dataset, meta_cache=meta_cache)
    found: set[int] = set()
    for chunk in _oid_chunks(sorted(set(oids))):
        where = _oid_where_clause(arcpy, dataset, oid_field, chunk)
        with arcpy.da.SearchCursor(dataset, [oid_field], where) as cursor:
            for row in cursor:
                found.add(int(row[0]))
    return sorted(found)

def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))

def _sr_identity(sr: Any) -> tuple[int, str]:
    if sr is None:
        return (0, '')
    if isinstance(sr, dict):
        raw_wkid = sr.get('latestWkid') or sr.get('wkid') or 0
        try:
            wkid = int(raw_wkid) if not isinstance(raw_wkid, bool) else 0
        except (TypeError, ValueError):
            wkid = 0
        wkt = str(sr.get('wkt') or sr.get('wkt2') or '').strip()
        return (wkid if wkid > 0 else 0, wkt)
    raw_code = getattr(sr, 'factoryCode', 0) or 0
    try:
        wkid = int(raw_code) if not isinstance(raw_code, bool) else 0
    except (TypeError, ValueError):
        wkid = 0
    name = str(getattr(sr, 'name', '') or '').strip()
    if name.casefold() == 'unknown':
        name = ''
    export = getattr(sr, 'exportToString', None)
    wkt = ''
    if callable(export):
        try:
            exported = str(export() or '').strip()
            if exported and exported.casefold() != 'unknown':
                wkt = exported
        except Exception:
            wkt = ''
    return (wkid if wkid > 0 else 0, wkt or name)

def _sr_is_known(sr: Any) -> bool:
    wkid, text = _sr_identity(sr)
    return wkid > 0 or bool(text)

def _spatial_references_compatible(target_sr: Any, geom_sr: Any) -> bool:
    if not _sr_is_known(target_sr) or not _sr_is_known(geom_sr):
        return True
    target_wkid, target_text = _sr_identity(target_sr)
    geom_wkid, geom_text = _sr_identity(geom_sr)
    if target_wkid > 0 and geom_wkid > 0:
        return target_wkid == geom_wkid
    target_name = str(getattr(target_sr, 'name', '') or '').strip()
    geom_name = str(getattr(geom_sr, 'name', '') or '').strip() if not isinstance(geom_sr, dict) else ''
    if target_name and geom_name and (target_name.casefold() != 'unknown') and (geom_name.casefold() != 'unknown'):
        return target_name.casefold() == geom_name.casefold()
    if target_text and geom_text:
        return target_text.casefold() == geom_text.casefold()
    return False

def _dataset_geometry_profile(arcpy: Any, dataset: str, fields: dict[str, Any], *, meta_cache: _DatasetMetaCache | None=None) -> dict[str, Any]:
    if meta_cache is not None:
        return meta_cache.geometry_profile(dataset, fields)
    desc = arcpy.Describe(dataset)
    shape_type = str(getattr(desc, 'shapeType', '') or '').strip().lower()
    has_geometry_field = bool(shape_type) or any(str(getattr(field, 'type', '')).casefold() == 'geometry' for field in fields.values())
    has_z = getattr(desc, 'hasZ', None)
    has_m = getattr(desc, 'hasM', None)
    return {'shape_type': shape_type, 'has_geometry_field': has_geometry_field, 'spatial_ref': getattr(desc, 'spatialReference', None), 'has_z': bool(has_z) if has_z is not None else None, 'has_m': bool(has_m) if has_m is not None else None}

def _check_geometry_truncation(text: str, label: str) -> None:
    if '…' in text or '...' in text:
        raise RuntimeError(f"{label} 包含截断标记（'…' 或 '...'），禁止将截断后的几何写回数据集")

def _check_balanced_parens(text: str, label: str) -> None:
    depth = 0
    saw_open = False
    for ch in text:
        if ch == '(':
            depth += 1
            saw_open = True
        elif ch == ')':
            depth -= 1
            if depth < 0:
                raise RuntimeError(f'{label} WKT 括号不匹配')
    if not saw_open or depth != 0:
        raise RuntimeError(f'{label} WKT 括号不完整或缺失坐标')

def _precheck_wkt(text: str, profile: dict[str, Any], label: str) -> tuple[str, bool, bool]:
    match = _WKT_HEADER_RE.match(text)
    if not match:
        raise RuntimeError(f'{label} WKT 格式无效')
    geom_keyword = match.group(1).lower()
    zm_mod = (match.group(2) or '').upper()
    body = match.group(3).strip()
    if body.upper() == 'EMPTY' or _WKT_BAD_WORD_RE.search(body):
        raise RuntimeError(f'{label} 不允许空几何或非有限坐标（EMPTY/NaN/Inf）')
    _check_balanced_parens(body, label)
    numbers = _WKT_NUMBER_TOKEN_RE.findall(body)
    if len(numbers) < 2:
        raise RuntimeError(f'{label} WKT 缺少有效坐标')
    for token in numbers:
        if not math.isfinite(float(token)):
            raise RuntimeError(f'{label} WKT 包含非有限坐标')
    family = _WKT_FAMILY_MAP.get(geom_keyword, '')
    if not family or family == 'geometrycollection':
        raise RuntimeError(f'{label} 不支持 WKT 几何类型：{geom_keyword}')
    has_z = 'Z' in zm_mod
    has_m = 'M' in zm_mod
    inner = body.strip()
    if inner.startswith('(') and inner.endswith(')'):
        for tup in re.findall('[-+]?\\d+(?:\\.\\d+)?(?:[eE][-+]?\\d+)?(?:\\s+[-+]?\\d+(?:\\.\\d+)?(?:[eE][-+]?\\d+)?)+', inner):
            dims = len(tup.split())
            if geom_keyword == 'point' and (dims < 2 or dims > 4):
                raise RuntimeError(f'{label} POINT WKT 坐标维数无效')
            if dims >= 3 and (not has_z) and (not has_m):
                has_z = True
            if dims == 4:
                has_z = True
                has_m = True
    target_type = profile['shape_type']
    if target_type and family != target_type:
        raise RuntimeError(f'{label} 几何类型不匹配：目标数据集为 {target_type!r}，输入为 {family!r}')
    if profile['has_z'] is not None and has_z != profile['has_z']:
        raise RuntimeError(f"{label} Z 维不兼容：目标数据集 hasZ={profile['has_z']}，输入 hasZ={has_z}")
    if profile['has_m'] is not None and has_m != profile['has_m']:
        raise RuntimeError(f"{label} M 维不兼容：目标数据集 hasM={profile['has_m']}，输入 hasM={has_m}")
    return (family, has_z, has_m)

def _validate_coord_seq(coords: Any, label: str, *, min_len: int=2) -> list[int]:
    if not isinstance(coords, list) or len(coords) < min_len:
        raise RuntimeError(f'{label} Esri JSON 坐标序列无效或为空')
    dims: list[int] = []
    for point in coords:
        if not isinstance(point, list) or len(point) < 2 or len(point) > 4:
            raise RuntimeError(f'{label} Esri JSON 顶点坐标格式无效')
        if not all(_is_finite_number(coord) for coord in point):
            raise RuntimeError(f'{label} Esri JSON 顶点包含非有限数值')
        dims.append(len(point))
    return dims

def _precheck_esri_json(text: str, profile: dict[str, Any], label: str) -> tuple[dict[str, Any], str, bool, bool]:
    try:
        parsed = json.loads(text)
    except Exception as ex:
        raise RuntimeError(f'{label} Esri JSON 解析失败：{ex}') from ex
    if not isinstance(parsed, dict) or not parsed:
        raise RuntimeError(f'{label} Esri JSON 必须为非空 JSON 对象')
    sr = parsed.get('spatialReference')
    if sr is not None:
        if not isinstance(sr, dict) or not _sr_is_known(sr):
            raise RuntimeError(f'{label} Esri JSON spatialReference 无效或缺少合法 wkid/wkt')
        if not _spatial_references_compatible(profile['spatial_ref'], sr):
            raise RuntimeError(f'{label} 空间参考与目标数据集不兼容')
    has_z = bool(parsed.get('hasZ', False))
    has_m = bool(parsed.get('hasM', False))
    family = ''
    if 'x' in parsed and 'y' in parsed:
        if not _is_finite_number(parsed['x']) or not _is_finite_number(parsed['y']):
            raise RuntimeError(f'{label} Esri JSON 点坐标必须为有限数值')
        if parsed.get('z') is not None:
            if not _is_finite_number(parsed['z']):
                raise RuntimeError(f'{label} Esri JSON z 坐标必须为有限数值')
            has_z = True
        if parsed.get('m') is not None:
            if not _is_finite_number(parsed['m']):
                raise RuntimeError(f'{label} Esri JSON m 坐标必须为有限数值')
            has_m = True
        family = 'point'
    elif 'points' in parsed:
        dims = _validate_coord_seq(parsed['points'], label, min_len=1)
        if any(dim >= 3 for dim in dims) and (not has_m):
            has_z = True
        if any(dim == 4 for dim in dims):
            has_z = True
            has_m = True
        family = 'multipoint'
    elif 'paths' in parsed or 'curvePaths' in parsed:
        parts = parsed.get('paths') if 'paths' in parsed else parsed.get('curvePaths')
        if not isinstance(parts, list) or not parts:
            raise RuntimeError(f'{label} Esri JSON paths 不能为空')
        for part in parts:
            if 'paths' in parsed:
                dims = _validate_coord_seq(part, label, min_len=2)
            else:
                if not isinstance(part, list) or len(part) < 2:
                    raise RuntimeError(f'{label} Esri JSON curvePaths 序列无效')
                pts = [item for item in part if isinstance(item, list)]
                dims = _validate_coord_seq(pts, label, min_len=1)
            if any(dim >= 3 for dim in dims) and (not has_m):
                has_z = True
            if any(dim == 4 for dim in dims):
                has_z = True
                has_m = True
        family = 'polyline'
    elif 'rings' in parsed or 'curveRings' in parsed:
        parts = parsed.get('rings') if 'rings' in parsed else parsed.get('curveRings')
        if not isinstance(parts, list) or not parts:
            raise RuntimeError(f'{label} Esri JSON rings 不能为空')
        for part in parts:
            if 'rings' in parsed:
                dims = _validate_coord_seq(part, label, min_len=4)
            else:
                if not isinstance(part, list) or len(part) < 2:
                    raise RuntimeError(f'{label} Esri JSON curveRings 序列无效')
                pts = [item for item in part if isinstance(item, list)]
                dims = _validate_coord_seq(pts, label, min_len=1)
            if any(dim >= 3 for dim in dims) and (not has_m):
                has_z = True
            if any(dim == 4 for dim in dims):
                has_z = True
                has_m = True
        family = 'polygon'
    else:
        raise RuntimeError(f'{label} Esri JSON 缺少有效几何坐标结构')
    target_type = profile['shape_type']
    if target_type and family != target_type:
        raise RuntimeError(f'{label} 几何类型不匹配：目标数据集为 {target_type!r}，输入为 {family!r}')
    if profile['has_z'] is not None and has_z != profile['has_z']:
        raise RuntimeError(f"{label} Z 维不兼容：目标数据集 hasZ={profile['has_z']}，输入 hasZ={has_z}")
    if profile['has_m'] is not None and has_m != profile['has_m']:
        raise RuntimeError(f"{label} M 维不兼容：目标数据集 hasM={profile['has_m']}，输入 hasM={has_m}")
    return (parsed, family, has_z, has_m)

def _validate_parsed_geometry(geom: Any, profile: dict[str, Any], label: str) -> None:
    if geom is None:
        raise RuntimeError(f'{label} 解析几何结果为空')
    if bool(getattr(geom, 'isEmpty', False)):
        raise RuntimeError(f'{label} 不允许写入空几何')
    point_count = getattr(geom, 'pointCount', None)
    if point_count is not None and int(point_count) <= 0:
        raise RuntimeError(f'{label} 不允许写入零顶点空几何')
    part_count = getattr(geom, 'partCount', None)
    if part_count is not None and int(part_count) <= 0:
        raise RuntimeError(f'{label} 不允许写入零部件空几何')
    geom_type = str(getattr(geom, 'type', '') or '').strip().lower()
    first_point = getattr(geom, 'firstPoint', None)
    if geom_type == 'point' and first_point is None:
        raise RuntimeError(f'{label} 点几何缺少有效坐标')
    if first_point is not None:
        x_val = getattr(first_point, 'X', None)
        y_val = getattr(first_point, 'Y', None)
        if x_val is not None and y_val is not None:
            if not _is_finite_number(x_val) or not _is_finite_number(y_val):
                raise RuntimeError(f'{label} 几何包含非有限坐标')
        z_val = getattr(first_point, 'Z', None)
        if z_val is not None and (not _is_finite_number(z_val)):
            raise RuntimeError(f'{label} 几何包含非有限 Z 坐标')
    target_type = profile['shape_type']
    if target_type and geom_type and (geom_type != target_type):
        raise RuntimeError(f'{label} 解析后几何类型不匹配：目标为 {target_type!r}，解析为 {geom_type!r}')
    geom_sr = getattr(geom, 'spatialReference', None)
    if not _spatial_references_compatible(profile['spatial_ref'], geom_sr):
        raise RuntimeError(f'{label} 解析后空间参考与目标数据集不兼容')
    geom_has_z = getattr(geom, 'hasZ', None)
    if profile['has_z'] is not None and geom_has_z is not None:
        if bool(geom_has_z) != profile['has_z']:
            raise RuntimeError(f"{label} Z 维不兼容：目标 hasZ={profile['has_z']}，解析 hasZ={bool(geom_has_z)}")
    geom_has_m = getattr(geom, 'hasM', None)
    if profile['has_m'] is not None and geom_has_m is not None:
        if bool(geom_has_m) != profile['has_m']:
            raise RuntimeError(f"{label} M 维不兼容：目标 hasM={profile['has_m']}，解析 hasM={bool(geom_has_m)}")

def _geometry_object_digest(geom: Any, token: str) -> str:
    wkb = getattr(geom, 'WKB', None)
    if isinstance(wkb, (bytes, bytearray, memoryview)) and len(wkb) > 0:
        rep: Any = bytes(wkb).hex()
    else:
        json_text = getattr(geom, 'JSON', None)
        wkt_text = getattr(geom, 'WKT', None)
        rep = json_text if isinstance(json_text, str) and json_text else wkt_text if isinstance(wkt_text, str) and wkt_text else repr(geom)
    payload = {'token': token, 'type': str(getattr(geom, 'type', '') or '').lower(), 'hasZ': getattr(geom, 'hasZ', None), 'hasM': getattr(geom, 'hasM', None), 'sr': _sr_identity(getattr(geom, 'spatialReference', None)), 'rep': rep}
    return hashlib.sha256(_canonical(payload)).hexdigest()

def _sr_dict_for_json(sr: Any) -> dict[str, Any] | None:
    if not _sr_is_known(sr):
        return None
    wkid, text = _sr_identity(sr)
    if wkid > 0:
        return {'wkid': wkid}
    if text:
        return {'wkt': text}
    return None

def _validate_geometry_value(arcpy: Any, token: str, raw_value: Any, profile: dict[str, Any], label: str) -> tuple[Any, bool, str]:
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise RuntimeError(f'{label} 必须为非空 {token} 字符串')
    if not profile['has_geometry_field']:
        raise RuntimeError(f'{label} 目标数据集不是空间要素类，无法写入几何')
    text = raw_value.strip()
    _check_geometry_truncation(text, label)
    target_sr = profile['spatial_ref']
    if token == 'SHAPE@WKT':
        _precheck_wkt(text, profile, label)
        from_wkt = getattr(arcpy, 'FromWKT', None)
        if callable(from_wkt):
            try:
                if _sr_is_known(target_sr):
                    try:
                        geom = from_wkt(text, target_sr)
                    except TypeError:
                        geom = from_wkt(text)
                else:
                    geom = from_wkt(text)
            except Exception as ex:
                raise RuntimeError(f'{label} ArcPy FromWKT 校验失败：{ex}') from ex
            _validate_parsed_geometry(geom, profile, label)
            return (geom, True, _geometry_object_digest(geom, token))
        digest = hashlib.sha256(_canonical({'token': token, 'wkt': text})).hexdigest()
        return (text, False, digest)
    if token == 'SHAPE@JSON':
        parsed, _family, _has_z, _has_m = _precheck_esri_json(text, profile, label)
        as_shape = getattr(arcpy, 'AsShape', None)
        if callable(as_shape):
            shape_payload = dict(parsed)
            if 'spatialReference' not in shape_payload:
                sr_dict = _sr_dict_for_json(target_sr)
                if sr_dict is not None:
                    shape_payload['spatialReference'] = sr_dict
            try:
                geom = as_shape(shape_payload, True)
            except Exception as ex:
                raise RuntimeError(f'{label} ArcPy AsShape 校验失败：{ex}') from ex
            _validate_parsed_geometry(geom, profile, label)
            return (geom, True, _geometry_object_digest(geom, token))
        canonical_json = json.dumps(parsed, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        digest = hashlib.sha256(_canonical({'token': token, 'json': canonical_json})).hexdigest()
        return (canonical_json, False, digest)
    raise RuntimeError(f'{label} 不支持的几何 token：{token!r}')

def _operation_plan(arcpy: Any, dataset: str, operations: list[dict[str, Any]], *, fields: dict[str, Any] | None=None, meta_cache: _DatasetMetaCache | None=None, selected_oids_cache: dict[tuple[str, str], list[int]] | None=None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    if fields is None:
        fields = meta_cache.fields(dataset) if meta_cache is not None else {field.name: field for field in arcpy.ListFields(dataset)}
    if selected_oids_cache is None:
        selected_oids_cache = {}
    geom_profile: dict[str, Any] | None = None
    public_plan: list[dict[str, Any]] = []
    exec_plan: list[dict[str, Any]] = []

    def get_geom_profile() -> dict[str, Any]:
        nonlocal geom_profile
        if geom_profile is None:
            geom_profile = _dataset_geometry_profile(arcpy, dataset, fields, meta_cache=meta_cache)
        return geom_profile
    for index, op in enumerate(operations):
        kind = op['kind']
        item: dict[str, Any] = {'index': index, 'kind': kind}
        exec_item: dict[str, Any] = {'index': index, 'kind': kind}
        if kind in {'update', 'delete'}:
            oids = _selected_oids(arcpy, dataset, op['where_clause'], meta_cache=meta_cache, selected_oids_cache=selected_oids_cache)
            expected_count = op.get('expected_count')
            if expected_count is not None and int(expected_count) != len(oids):
                raise RuntimeError(f'operations[{index}] expected_count={expected_count}，实际命中 {len(oids)} 行')
            limit = int(op.get('max_rows', _MAX_PREFLIGHT_ROWS))
            if limit < len(oids):
                raise RuntimeError(f'operations[{index}] 命中 {len(oids)} 行，超过 max_rows={limit}；不会截断执行')
            item.update({'where_clause': op['where_clause'], 'affected_count': len(oids), 'oid_sample': oids[:50], 'oid_digest': hashlib.sha256(_canonical(oids)).hexdigest()})
            exec_item['target_oids'] = oids
            if kind == 'update':
                updates = op['updates']
                for field_name in updates:
                    field = fields.get(field_name)
                    if field is None:
                        raise RuntimeError(f'operations[{index}] 未知字段：{field_name}')
                    if getattr(field, 'type', '') in {'OID', 'Geometry', 'Raster'}:
                        raise RuntimeError(f'operations[{index}] 不允许更新字段：{field_name}')
                item['fields'] = sorted(updates)
        elif kind == 'insert':
            field_names = [str(value).strip() for value in op['fields']]
            if not field_names or any(not name for name in field_names):
                raise RuntimeError(f'operations[{index}] fields 无效')
            rows = op['rows']
            if len(rows) > _MAX_PREFLIGHT_ROWS:
                raise RuntimeError(f'operations[{index}] 插入超过 {_MAX_PREFLIGHT_ROWS} 行')
            geom_cols: dict[int, str] = {}
            for col_index, field_name in enumerate(field_names):
                upper = field_name.upper()
                if upper.startswith('SHAPE@'):
                    if upper not in _GEOMETRY_TOKENS:
                        raise RuntimeError(f'operations[{index}] 几何字段仅支持 SHAPE@WKT 或 SHAPE@JSON：{field_name}')
                    geom_cols[col_index] = upper
                    continue
                field = fields.get(field_name)
                if field is None:
                    raise RuntimeError(f'operations[{index}] 未知字段：{field_name}')
                if getattr(field, 'type', '') in {'OID', 'Geometry', 'Raster'}:
                    raise RuntimeError(f'operations[{index}] 不允许插入字段：{field_name}')
            type_map = {name: getattr(field, 'type', 'String') for name, field in fields.items()}
            profile = get_geom_profile() if geom_cols else None
            cursor_fields = list(field_names)
            prepared_rows: list[list[Any]] = []
            geometry_digests: list[tuple[int, int, str]] = []
            text_bytes = 0
            for row_index, raw_row in enumerate(rows):
                if not isinstance(raw_row, list) or len(raw_row) != len(field_names):
                    raise RuntimeError(f'operations[{index}].rows[{row_index}] 字段数不匹配：期望 {len(field_names)}，得到 {(len(raw_row) if isinstance(raw_row, list) else type(raw_row).__name__)}')
                parsed_row: list[Any] = []
                for col_index, raw_val in enumerate(raw_row):
                    if col_index in geom_cols:
                        if isinstance(raw_val, str):
                            text_bytes += len(raw_val.encode('utf-8'))
                            if text_bytes > _MAX_GEOMETRY_TEXT_BYTES:
                                raise RuntimeError(f'operations[{index}] geometry 总大小超过 {_MAX_GEOMETRY_TEXT_BYTES} bytes')
                        assert profile is not None
                        geom_val, use_shape_obj, digest = _validate_geometry_value(arcpy, geom_cols[col_index], raw_val, profile, f'operations[{index}].rows[{row_index}][{col_index}]')
                        if use_shape_obj:
                            cursor_fields[col_index] = 'SHAPE@'
                        parsed_row.append(geom_val)
                        geometry_digests.append((row_index, col_index, digest))
                    else:
                        parsed_row.append(da_write._parse_value(type_map.get(field_names[col_index], 'String'), raw_val))
                prepared_rows.append(parsed_row)
            item.update({'affected_count': len(rows), 'fields': field_names})
            if geometry_digests:
                item['geometry_digest'] = hashlib.sha256(_canonical(geometry_digests)).hexdigest()
            exec_item['cursor_fields'] = cursor_fields
            exec_item['prepared_rows'] = prepared_rows
        else:
            target_oids = sorted(row['oid'] for row in op['rows'])
            existing_oids = _existing_target_oids(arcpy, dataset, target_oids, meta_cache=meta_cache)
            if existing_oids != target_oids:
                missing = sorted(set(target_oids) - set(existing_oids))
                raise RuntimeError(f'operations[{index}] geometry 目标 OID 不存在：{missing[:50]}')
            expected_count = op.get('expected_count')
            if expected_count is not None and int(expected_count) != len(target_oids):
                raise RuntimeError(f'operations[{index}] expected_count={expected_count}，实际 geometry 目标 {len(target_oids)} 行')
            profile = get_geom_profile()
            token = op['geometry_token']
            prepared_geometries: dict[int, Any] = {}
            digests_by_oid: list[tuple[int, str]] = []
            use_shape_obj_any = False
            for row_index, row in enumerate(op['rows']):
                oid = int(row['oid'])
                geom_val, use_shape_obj, digest = _validate_geometry_value(arcpy, token, row['geometry'], profile, f'operations[{index}].rows[{row_index}]')
                use_shape_obj_any = use_shape_obj_any or use_shape_obj
                prepared_geometries[oid] = geom_val
                digests_by_oid.append((oid, digest))
            digests_by_oid.sort(key=lambda pair: pair[0])
            geometry_digest = hashlib.sha256(_canonical(digests_by_oid)).hexdigest()
            item.update({'affected_count': len(target_oids), 'fields': [token], 'oid_sample': target_oids[:50], 'oid_digest': hashlib.sha256(_canonical(target_oids)).hexdigest(), 'geometry_digest': geometry_digest})
            exec_item['target_oids'] = target_oids
            exec_item['prepared_geometries'] = prepared_geometries
            exec_item['cursor_geometry_field'] = 'SHAPE@' if use_shape_obj_any else token
        public_plan.append(item)
        exec_plan.append(exec_item)
    return (public_plan, exec_plan)

def _plan_state(plan: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{'index': item['index'], 'kind': item['kind'], 'affected_count': item['affected_count'], 'oid_digest': item.get('oid_digest', ''), 'geometry_digest': item.get('geometry_digest', '')} for item in plan]

def edit_preflight(arcpy: Any, dataset_path: str, operations: list[dict[str, Any]]) -> dict[str, Any]:
    dataset = validate_input_path_optional(dataset_path, 'dataset_path')
    normalized = _validated_operations(operations)
    meta_cache = _DatasetMetaCache(arcpy)
    plan, _exec_plan = _operation_plan(arcpy, dataset, normalized, meta_cache=meta_cache)
    issued_at = time.time()
    payload = {'jti': secrets.token_urlsafe(16), 'scope': 'dataset', 'dataset': normalize_path(dataset), 'operations_digest': hashlib.sha256(_canonical(normalized)).hexdigest(), 'plan': _plan_state(plan), 'issued_at': issued_at, 'expires_at': issued_at + _TOKEN_TTL_SECONDS}
    return {'ok': True, 'dataset_path': normalize_path(dataset), 'plan': plan, 'total_affected': sum(item['affected_count'] for item in plan), 'edit_token': _sign(payload), 'expires_at': payload['expires_at'], 'native_pro_undo': False, 'note': 'token 仅适用于同一 MCP/窗口宿主进程；CURRENT 原生 Undo/Redo 需要 SDK Add-in'}

def _workspace_for_dataset(arcpy: Any, dataset: str, *, meta_cache: _DatasetMetaCache | None=None) -> tuple[str, bool]:
    if meta_cache is not None:
        return meta_cache.workspace_for_dataset(dataset)
    desc = arcpy.Describe(dataset)
    workspace = str(getattr(desc, 'path', '') or '')
    if not workspace:
        raise RuntimeError('无法确定数据集工作空间，不能启动原子编辑会话')
    for _ in range(4):
        workspace_desc = arcpy.Describe(workspace)
        if getattr(workspace_desc, 'workspaceType', None) is not None or str(getattr(workspace_desc, 'dataType', '')).lower() == 'workspace':
            break
        parent = str(getattr(workspace_desc, 'path', '') or '')
        if not parent or normalize_path(parent) == normalize_path(workspace):
            break
        workspace = parent
    return (workspace, bool(getattr(desc, 'isVersioned', False)))

def _update_by_oids(arcpy: Any, dataset: str, updates: dict[str, Any], target_oids: list[int], *, meta_cache: _DatasetMetaCache | None=None) -> tuple[int, bool]:
    if not target_oids:
        return (0, False)
    oid_field = _oid_field(arcpy, dataset, meta_cache=meta_cache)
    update_fields = list(updates.keys())
    fields = meta_cache.fields(dataset) if meta_cache is not None else {f.name: f for f in arcpy.ListFields(dataset)}
    type_map = {name: field.type for name, field in fields.items()}
    for uf in update_fields:
        if uf not in type_map:
            raise RuntimeError(f'未知字段: {uf!r}')
        if type_map[uf] in {'OID', 'Geometry', 'Raster'}:
            raise RuntimeError(f'不支持更新 {type_map[uf]} 类型字段')
    parsed_updates = [da_write._parse_value(type_map[uf], updates[uf]) for uf in update_fields]
    target_set = set(target_oids)
    updated_oids: set[int] = set()
    for chunk in _oid_chunks(target_oids):
        where = _oid_where_clause(arcpy, dataset, oid_field, chunk)
        with arcpy.da.UpdateCursor(dataset, [oid_field, *update_fields], where) as cursor:
            for raw_row in cursor:
                row = list(raw_row)
                oid = int(row[0])
                if oid not in target_set:
                    raise RuntimeError(f'更新游标返回了未预检 OID={oid}；事务将回滚')
                if oid in updated_oids:
                    raise RuntimeError(f'更新游标重复命中 OID={oid}；事务将回滚')
                for offset, value in enumerate(parsed_updates, start=1):
                    row[offset] = value
                cursor.updateRow(row)
                updated_oids.add(oid)
    if sorted(updated_oids) != target_oids:
        raise RuntimeError(f'锁定 OID 更新集不匹配：预期 {len(target_oids)} 行，实际命中 {len(updated_oids)} 行；事务将回滚')
    return (len(updated_oids), False)

def _delete_by_oids(arcpy: Any, dataset: str, target_oids: list[int], *, meta_cache: _DatasetMetaCache | None=None) -> tuple[int, bool]:
    if not target_oids:
        return (0, False)
    oid_field = _oid_field(arcpy, dataset, meta_cache=meta_cache)
    target_set = set(target_oids)
    deleted_oids: set[int] = set()
    for chunk in _oid_chunks(target_oids):
        where = _oid_where_clause(arcpy, dataset, oid_field, chunk)
        with arcpy.da.UpdateCursor(dataset, [oid_field], where) as cursor:
            for raw_row in cursor:
                oid = int(raw_row[0])
                if oid not in target_set:
                    raise RuntimeError(f'删除游标返回了未预检 OID={oid}；事务将回滚')
                if oid in deleted_oids:
                    raise RuntimeError(f'删除游标重复命中 OID={oid}；事务将回滚')
                cursor.deleteRow()
                deleted_oids.add(oid)
    if sorted(deleted_oids) != target_oids:
        raise RuntimeError(f'锁定 OID 删除集不匹配：预期 {len(target_oids)} 行，实际删除 {len(deleted_oids)} 行；事务将回滚')
    return (len(deleted_oids), False)

def _insert_prepared_rows(arcpy: Any, dataset: str, exec_item: dict[str, Any]) -> tuple[int, bool]:
    cursor_fields = exec_item['cursor_fields']
    prepared_rows = exec_item['prepared_rows']
    inserted = 0
    with arcpy.da.InsertCursor(dataset, cursor_fields) as cursor:
        for row_values in prepared_rows:
            cursor.insertRow(row_values)
            inserted += 1
    return (inserted, False)

def _update_geometry(arcpy: Any, dataset: str, exec_item: dict[str, Any], *, meta_cache: _DatasetMetaCache | None=None) -> int:
    target_oids: list[int] = exec_item['target_oids']
    if not target_oids:
        return 0
    oid_field = _oid_field(arcpy, dataset, meta_cache=meta_cache)
    values: dict[int, Any] = exec_item['prepared_geometries']
    geom_field: str = exec_item['cursor_geometry_field']
    target_set = set(target_oids)
    updated_oids: set[int] = set()
    for chunk in _oid_chunks(target_oids):
        where = _oid_where_clause(arcpy, dataset, oid_field, chunk)
        with arcpy.da.UpdateCursor(dataset, [oid_field, geom_field], where) as cursor:
            for raw_row in cursor:
                row = list(raw_row)
                oid = int(row[0])
                if oid not in target_set:
                    raise RuntimeError(f'几何更新游标返回了未预检 OID={oid}；事务将回滚')
                if oid in updated_oids:
                    raise RuntimeError(f'几何更新游标重复命中 OID={oid}；事务将回滚')
                row[1] = values[oid]
                cursor.updateRow(row)
                updated_oids.add(oid)
    if sorted(updated_oids) != target_oids:
        raise RuntimeError(f'锁定 OID 几何更新集不匹配：预期 {len(target_oids)} 行，实际命中 {len(updated_oids)} 行；事务将回滚')
    return len(updated_oids)

def _execute_operation(arcpy: Any, dataset: str, operation: dict[str, Any], exec_item: dict[str, Any], *, meta_cache: _DatasetMetaCache | None=None) -> tuple[int, bool]:
    kind = operation['kind']
    if kind == 'update':
        return _update_by_oids(arcpy, dataset, operation['updates'], exec_item['target_oids'], meta_cache=meta_cache)
    if kind == 'insert':
        return _insert_prepared_rows(arcpy, dataset, exec_item)
    if kind == 'delete':
        return _delete_by_oids(arcpy, dataset, exec_item['target_oids'], meta_cache=meta_cache)
    return (_update_geometry(arcpy, dataset, exec_item, meta_cache=meta_cache), False)

def edit_apply(arcpy: Any, dataset_path: str, operations: list[dict[str, Any]], edit_token: str) -> dict[str, Any]:
    dataset = validate_input_path_optional(dataset_path, 'dataset_path')
    normalized = _validated_operations(operations)
    if any(op['kind'] == 'delete' for op in normalized):
        require_allow_destructive()
    else:
        require_allow_write()
    token_payload = _verify_token(edit_token)
    if token_payload.get('scope') != 'dataset':
        raise RuntimeError('edit_token 类型与单数据集请求不匹配')
    if normalize_path(dataset) != token_payload.get('dataset'):
        raise RuntimeError('edit_token 的数据集与当前请求不一致')
    digest = hashlib.sha256(_canonical(normalized)).hexdigest()
    if digest != token_payload.get('operations_digest'):
        raise RuntimeError('operations 已在预检后改变，请重新执行 edit_preflight')
    meta_cache = _DatasetMetaCache(arcpy)
    workspace, multiuser_mode = _workspace_for_dataset(arcpy, dataset, meta_cache=meta_cache)
    _consume_token(str(token_payload['jti']), float(token_payload['expires_at']))
    editor = arcpy.da.Editor(workspace)
    results: list[dict[str, Any]] = []
    committed = False
    editor.startEditing(False, multiuser_mode)
    operation_started = False
    try:
        editor.startOperation()
        operation_started = True
        plan, exec_plan = _operation_plan(arcpy, dataset, normalized, meta_cache=meta_cache, selected_oids_cache={})
        if _plan_state(plan) != token_payload.get('plan'):
            raise RuntimeError('目标行在预检后已发生漂移，事务将回滚；请重新预检；本次未写入')
        for index, op in enumerate(normalized):
            kind = op['kind']
            expected = int(plan[index]['affected_count'])
            changed, truncated = _execute_operation(arcpy, dataset, op, exec_plan[index], meta_cache=meta_cache)
            if truncated or changed != expected:
                raise RuntimeError(f'operations[{index}] 预期变更 {expected} 行，实际 {changed} 行；事务将回滚')
            results.append({'index': index, 'kind': kind, 'changed_count': changed})
        editor.stopOperation()
        operation_started = False
        editor.stopEditing(True)
        committed = True
    except BaseException:
        try:
            if operation_started:
                editor.abortOperation()
        finally:
            editor.stopEditing(False)
        raise
    return {'ok': True, 'dataset_path': normalize_path(dataset), 'committed': committed, 'operations': results, 'changed_count': sum(item['changed_count'] for item in results), 'native_pro_undo': False}

def _validated_workspace_operations(arcpy: Any, operations: list[dict[str, Any]], *, meta_cache: _DatasetMetaCache | None=None) -> tuple[str, bool, list[dict[str, Any]]]:
    if not operations or len(operations) > _MAX_OPERATIONS:
        raise RuntimeError(f'operations 必须为 1–{_MAX_OPERATIONS} 项数组')
    normalized: list[dict[str, Any]] = []
    workspace: str | None = None
    multiuser_mode = False
    for index, raw in enumerate(operations):
        if not isinstance(raw, dict):
            raise RuntimeError(f'operations[{index}] 必须为对象')
        dataset = validate_input_path_optional(str(raw.get('dataset_path') or ''), f'operations[{index}].dataset_path')
        operation = dict(raw)
        operation.pop('dataset_path', None)
        operation = _validated_operations([operation])[0]
        operation['dataset_path'] = normalize_path(dataset)
        current_workspace, versioned = _workspace_for_dataset(arcpy, dataset, meta_cache=meta_cache)
        current_workspace = normalize_path(current_workspace)
        if workspace is None:
            workspace = current_workspace
        elif workspace != current_workspace:
            raise RuntimeError(f'workspace edit 的所有数据集必须属于同一工作空间：{workspace!r} != {current_workspace!r}')
        multiuser_mode = multiuser_mode or versioned
        normalized.append(operation)
    assert workspace is not None
    return (workspace, multiuser_mode, normalized)

def _workspace_plans(arcpy: Any, operations: list[dict[str, Any]], *, meta_cache: _DatasetMetaCache | None=None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    plans: list[dict[str, Any]] = []
    exec_plans: list[dict[str, Any]] = []
    fields_by_dataset: dict[str, dict[str, Any]] = {}
    selected_oids_cache: dict[tuple[str, str], list[int]] = {}
    for operation in operations:
        dataset = operation['dataset_path']
        if meta_cache is not None:
            fields = meta_cache.fields(dataset)
        else:
            if dataset not in fields_by_dataset:
                fields_by_dataset[dataset] = {field.name: field for field in arcpy.ListFields(dataset)}
            fields = fields_by_dataset[dataset]
        payload = dict(operation)
        payload.pop('dataset_path', None)
        plan_list, exec_list = _operation_plan(arcpy, dataset, [payload], fields=fields, meta_cache=meta_cache, selected_oids_cache=selected_oids_cache)
        plan = plan_list[0]
        plans.append({'dataset_path': dataset, 'kind': plan['kind'], 'affected_count': plan['affected_count'], 'oid_digest': plan.get('oid_digest', ''), 'geometry_digest': plan.get('geometry_digest', ''), 'details': plan})
        exec_plans.append(exec_list[0])
    return (plans, exec_plans)

def _workspace_plan_state(plans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{'dataset_path': item['dataset_path'], 'kind': item['kind'], 'affected_count': item['affected_count'], 'oid_digest': item.get('oid_digest', ''), 'geometry_digest': item.get('geometry_digest', '')} for item in plans]

def workspace_edit_preflight(arcpy: Any, operations: list[dict[str, Any]]) -> dict[str, Any]:
    meta_cache = _DatasetMetaCache(arcpy)
    workspace, _multiuser_mode, normalized = _validated_workspace_operations(arcpy, operations, meta_cache=meta_cache)
    plans, _exec_plans = _workspace_plans(arcpy, normalized, meta_cache=meta_cache)
    issued_at = time.time()
    payload = {'jti': secrets.token_urlsafe(16), 'scope': 'workspace', 'workspace': workspace, 'operations_digest': hashlib.sha256(_canonical(normalized)).hexdigest(), 'plan': _workspace_plan_state(plans), 'issued_at': issued_at, 'expires_at': issued_at + _TOKEN_TTL_SECONDS}
    return {'ok': True, 'workspace': workspace, 'plan': plans, 'total_affected': sum(item['affected_count'] for item in plans), 'edit_token': _sign(payload), 'expires_at': payload['expires_at'], 'native_pro_undo': False}

def workspace_edit_apply(arcpy: Any, operations: list[dict[str, Any]], edit_token: str) -> dict[str, Any]:
    meta_cache = _DatasetMetaCache(arcpy)
    workspace, multiuser_mode, normalized = _validated_workspace_operations(arcpy, operations, meta_cache=meta_cache)
    if any(operation['kind'] == 'delete' for operation in normalized):
        require_allow_destructive()
    else:
        require_allow_write()
    token_payload = _verify_token(edit_token)
    if token_payload.get('scope') != 'workspace':
        raise RuntimeError('edit_token 类型与 workspace 请求不匹配')
    if token_payload.get('workspace') != workspace:
        raise RuntimeError('edit_token 的 workspace 与当前请求不一致')
    digest = hashlib.sha256(_canonical(normalized)).hexdigest()
    if digest != token_payload.get('operations_digest'):
        raise RuntimeError('workspace operations 已在预检后改变')
    _consume_token(str(token_payload['jti']), float(token_payload['expires_at']))
    editor = arcpy.da.Editor(workspace)
    results: list[dict[str, Any]] = []
    editor.startEditing(False, multiuser_mode)
    operation_started = False
    try:
        editor.startOperation()
        operation_started = True
        plans, exec_plans = _workspace_plans(arcpy, normalized, meta_cache=meta_cache)
        if _workspace_plan_state(plans) != token_payload.get('plan'):
            raise RuntimeError('workspace 目标行在预检后已发生漂移，事务将回滚；本次未写入')
        for index, operation in enumerate(normalized):
            dataset = operation['dataset_path']
            payload = dict(operation)
            payload.pop('dataset_path', None)
            expected = int(plans[index]['affected_count'])
            changed, truncated = _execute_operation(arcpy, dataset, payload, exec_plans[index], meta_cache=meta_cache)
            if truncated or changed != expected:
                raise RuntimeError(f'operations[{index}] 预期变更 {expected} 行，实际 {changed} 行；事务将回滚')
            results.append({'index': index, 'dataset_path': dataset, 'kind': payload['kind'], 'changed_count': changed})
        editor.stopOperation()
        operation_started = False
        editor.stopEditing(True)
    except BaseException:
        try:
            if operation_started:
                editor.abortOperation()
        finally:
            editor.stopEditing(False)
        raise
    return {'ok': True, 'workspace': workspace, 'committed': True, 'operations': results, 'changed_count': sum(item['changed_count'] for item in results), 'native_pro_undo': False}
