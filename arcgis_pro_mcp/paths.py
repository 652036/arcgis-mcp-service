"""Path validation and write-policy gates for ArcGIS Pro MCP."""
from __future__ import annotations

import ntpath
import os
import re
import stat
import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from arcgis_pro_mcp import session_refs

_REALPATH_CACHE_MAXSIZE = 512
_REALPATH_CACHE_LOCK = threading.RLock()
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)


@dataclass(frozen=True)
class _RealpathCacheEntry:
    canonical: str
    realpath_fn: Any
    deepest_existing: str
    deepest_sig: tuple[int, int, int, int, int]
    first_missing: str | None
    symlink_checks: tuple[tuple[str, tuple[int, int, int, int, int]], ...]


_REALPATH_CACHE: OrderedDict[tuple[str, str, int], _RealpathCacheEntry] = OrderedDict()


def clear_path_cache() -> None:
    """Clear the bounded realpath cache."""
    with _REALPATH_CACHE_LOCK:
        _REALPATH_CACHE.clear()


def _lstat_signature(path: str) -> tuple[int, int, int, int, int] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_mode)


def _is_reparse_point_stat(st: os.stat_result) -> bool:
    return bool(getattr(st, 'st_file_attributes', 0) & _FILE_ATTRIBUTE_REPARSE_POINT)


def _deepest_existing_ancestor(path: str) -> tuple[str | None, tuple[int, int, int, int, int] | None, str | None]:
    current = path
    first_missing: str | None = None
    while True:
        sig = _lstat_signature(current)
        if sig is not None:
            return (current, sig, first_missing)
        parent = os.path.dirname(current)
        if not parent or parent == current:
            return (None, None, None)
        first_missing = current
        current = parent


def _collect_link_checks(path: str) -> tuple[tuple[tuple[str, tuple[int, int, int, int, int]], ...], bool]:
    checks: list[tuple[str, tuple[int, int, int, int, int]]] = []
    has_non_symlink_reparse = False
    isjunction = getattr(os.path, 'isjunction', None)
    current = path
    while True:
        try:
            st = os.lstat(current)
        except OSError:
            st = None
        if st is not None:
            if stat.S_ISLNK(st.st_mode):
                checks.append((current, (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_mode)))
            elif _is_reparse_point_stat(st) or (callable(isjunction) and isjunction(current)):
                has_non_symlink_reparse = True
        parent = os.path.dirname(current)
        if not parent or parent == current:
            break
        current = parent
    return (tuple(checks), has_non_symlink_reparse)


def _entry_is_fresh(entry: _RealpathCacheEntry, realpath_fn: Any) -> bool:
    if entry.realpath_fn is not realpath_fn:
        return False
    if _lstat_signature(entry.deepest_existing) != entry.deepest_sig:
        return False
    if entry.first_missing is not None and os.path.lexists(entry.first_missing):
        return False
    for sym_path, expected_sig in entry.symlink_checks:
        if _lstat_signature(sym_path) != expected_sig:
            return False
    return True


def _cached_realpath(path: str) -> str:
    expanded = os.path.expanduser(path)
    realpath_fn = os.path.realpath
    if not os.path.isabs(expanded):
        return realpath_fn(expanded)
    key = (os.name, expanded, id(realpath_fn))
    with _REALPATH_CACHE_LOCK:
        entry = _REALPATH_CACHE.get(key)
        if entry is not None:
            if _entry_is_fresh(entry, realpath_fn):
                _REALPATH_CACHE.move_to_end(key)
                return entry.canonical
            _REALPATH_CACHE.pop(key, None)
    canonical = realpath_fn(expanded)
    norm_expanded = os.path.normpath(expanded)
    deepest, deepest_sig, first_missing = _deepest_existing_ancestor(norm_expanded)
    if deepest is None or deepest_sig is None:
        return canonical
    symlink_checks: tuple[tuple[str, tuple[int, int, int, int, int]], ...] = ()
    if os.path.normcase(canonical) != os.path.normcase(norm_expanded):
        if os.path.splitdrive(norm_expanded)[0].lower() != os.path.splitdrive(canonical)[0].lower():
            return canonical
        symlink_checks, has_non_symlink_reparse = _collect_link_checks(norm_expanded)
        if has_non_symlink_reparse:
            # Windows junctions or mount points may change target in place; skip caching to avoid staleness.
            return canonical
    new_entry = _RealpathCacheEntry(
        canonical=canonical,
        realpath_fn=realpath_fn,
        deepest_existing=deepest,
        deepest_sig=deepest_sig,
        first_missing=first_missing,
        symlink_checks=symlink_checks,
    )
    with _REALPATH_CACHE_LOCK:
        _REALPATH_CACHE[key] = new_entry
        _REALPATH_CACHE.move_to_end(key)
        while len(_REALPATH_CACHE) > _REALPATH_CACHE_MAXSIZE:
            _REALPATH_CACHE.popitem(last=False)
    return canonical

_PROJECT_ROOT_ENV = 'ARCGIS_PRO_MCP_PROJECT_ROOTS'
_INPUT_ROOT_ENV = 'ARCGIS_PRO_MCP_INPUT_ROOTS'
_INLINE_DB_PASSWORD_ENV = 'ARCGIS_PRO_MCP_ALLOW_INLINE_DB_PASSWORD'
_DESTRUCTIVE_ENV = 'ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE'
_CIM_WRITE_ENV = 'ARCGIS_PRO_MCP_ALLOW_CIM_WRITE'
_PUBLISH_ENV = 'ARCGIS_PRO_MCP_ALLOW_PUBLISH'
_PUBLIC_SHARE_ENV = 'ARCGIS_PRO_MCP_ALLOW_PUBLIC_SHARE'
_PUBLISH_OVERWRITE_ENV = 'ARCGIS_PRO_MCP_ALLOW_PUBLISH_OVERWRITE'
_ENTERPRISE_WRITE_ENV = 'ARCGIS_PRO_MCP_ALLOW_ENTERPRISE_WRITE'
_ABS_DRIVE_RE = re.compile('^[A-Za-z]:[\\\\/]')
_DRIVE_PREFIX_RE = re.compile('^[A-Za-z]:')
_WINDOWS_RESERVED_NAME_RE = re.compile('^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\\..*)?$', re.IGNORECASE)
_EXTERNAL_CONNECTION_SUFFIXES = frozenset({'.sde', '.ags'})
_CATALOG_CONTAINER_SUFFIXES = frozenset({'.gdb', '.geodatabase', '.mdb', '.gpkg', '.sqlite'})
_PROBABLE_PATH_SUFFIXES = ('.aprx', '.gdb', '.geodatabase', '.gpkg', '.sqlite', '.sde', '.ags', '.shp', '.dbf', '.prj', '.tif', '.tiff', '.img', '.lyr', '.lyrx', '.mapx', '.pagx', '.rptx', '.las', '.lasd', '.zlas', '.csv', '.xlsx', '.xls', '.json', '.geojson', '.kml', '.kmz', '.pdf', '.png', '.jpg', '.jpeg')

def _env_enabled(name: str, *, default: bool=False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ('1', 'true', 'yes', 'on')

def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)

def _is_device_path(value: str) -> bool:
    cleaned = value.strip().strip('"').replace('/', '\\')
    return cleaned.startswith(('\\\\?\\', '\\\\.\\', '\\??\\'))

def _is_unc_path(value: str) -> bool:
    cleaned = value.strip().strip('"')
    if cleaned.startswith('\\\\'):
        return True
    norm = cleaned.replace('/', '\\')
    return norm.startswith('\\\\') and (not norm.startswith('\\\\\\'))

def _unc_server_share(value: str) -> tuple[str, str] | None:
    cleaned = value.strip().strip('"')
    if not _is_unc_path(cleaned):
        return None
    parts = [p for p in cleaned.replace('/', '\\').lstrip('\\').split('\\') if p]
    return (parts[0].lower(), parts[1].lower()) if len(parts) >= 2 else None

def _ensure_unc_root_slash(path: str) -> str:
    drive, tail = ntpath.splitdrive(path)
    return drive + '\\' if drive.startswith('\\\\') and (not tail) else path

def _has_ntfs_ads(value: str) -> bool:
    cleaned = value.strip().strip('"')
    rest = cleaned[2:] if _DRIVE_PREFIX_RE.match(cleaned) else cleaned
    return ':' in rest

def _path_components(path: str) -> list[str]:
    cleaned = path.strip().strip('"')
    if _is_unc_path(cleaned):
        parts = [p for p in cleaned.replace('/', '\\').lstrip('\\').split('\\') if p]
        return parts[2:] if len(parts) > 2 else []
    rest = cleaned[2:] if _DRIVE_PREFIX_RE.match(cleaned) else cleaned
    return [p for p in re.split('[\\\\/]', rest) if p]

def _has_ambiguous_win32_component(value: str) -> bool:
    candidates = [value]
    stripped = value.strip().strip('"')
    if len(value) >= 2 and value[0] == '"' and (value[-1] == '"'):
        candidates[0] = value[1:-1]
    if stripped != candidates[0]:
        candidates.append(stripped)
    for candidate in candidates:
        if _is_unc_path(candidate):
            parts = candidate.replace('/', '\\').lstrip('\\').split('\\')
        else:
            rest = candidate[2:] if _DRIVE_PREFIX_RE.match(candidate) else candidate
            parts = re.split('[\\\\/]', rest)
        for part in parts:
            if part and part not in {'.', '..'} and part.endswith((' ', '.')):
                return True
    return False

def _canonicalize_path(path: str) -> str:
    if _is_unc_path(path):
        if os.name == 'nt':
            return _cached_realpath(path)
        return ntpath.normpath(path.strip().strip('"'))
    return _cached_realpath(path)

def _has_external_connection_ancestor(path: str) -> bool:
    return any(os.path.splitext(ancestor)[1].lower() in _EXTERNAL_CONNECTION_SUFFIXES for ancestor in _path_components(path)[:-1])

def _validate_path_string(raw: Any, label: str) -> str:
    if not isinstance(raw, str):
        raise RuntimeError(f'{label} 必须为字符串')
    if ';' in raw:
        raise RuntimeError(f'{label} 不能包含分号（;），禁止多值路径')
    if _has_control_chars(raw):
        raise RuntimeError(f'{label} 不能包含控制字符')
    cleaned = raw.strip().strip('"')
    if not cleaned:
        raise RuntimeError(f'{label} 必须为绝对路径')
    if _is_device_path(cleaned):
        raise RuntimeError(f'{label} 禁止使用 Windows 设备路径前缀')
    if _has_ntfs_ads(cleaned):
        raise RuntimeError(f'{label} 禁止包含 NTFS 备用数据流或非法冒号')
    if _has_ambiguous_win32_component(raw):
        raise RuntimeError(f'{label} 禁止包含以空格或点号结尾的歧义 Windows 路径组件')
    if _is_unc_path(cleaned) and os.name != 'nt':
        return ntpath.normpath(cleaned)
    return os.path.normpath(cleaned)

def normalize_path(p: str) -> str:
    return os.path.normpath(p.strip().strip('"'))

def require_absolute(path: str, label: str) -> None:
    if not (os.path.isabs(path) or _is_unc_path(path)):
        raise RuntimeError(f'{label} 必须为绝对路径')

def validate_output_name(value: str, label: str, *, maximum: int=255) -> str:
    if not isinstance(value, str):
        raise RuntimeError(f'{label} 必须为字符串')
    if ';' in value:
        raise RuntimeError(f'{label} 不能包含分号（;）')
    if _has_control_chars(value) or value.endswith((' ', '.')):
        raise RuntimeError(f'{label} 含 Windows 不支持的字符')
    name = value.strip()
    if not name or len(name) > maximum or name in {'.', '..'}:
        raise RuntimeError(f'{label} 必须为有效的单一名称')
    if name.endswith((' ', '.')):
        raise RuntimeError(f'{label} 含 Windows 不支持的字符')
    if any(ch in name for ch in ('/', '\\', ':', '*', '?', '"', '<', '>', '|', ';')):
        raise RuntimeError(f'{label} 只能是 basename，不能包含路径或通配符')
    if _WINDOWS_RESERVED_NAME_RE.fullmatch(name):
        raise RuntimeError(f'{label} 不能使用 Windows 保留设备名')
    return name

def _is_clean_root_or_path(value: str) -> bool:
    return isinstance(value, str) and bool(value.strip()) and (';' not in value) and (not _has_control_chars(value)) and (not _is_device_path(value)) and (not _has_ntfs_ads(value)) and (not _has_ambiguous_win32_component(value))

def _path_under_root_with_real(path: str, path_real: str | None, root: str) -> tuple[bool, str | None]:
    if not _is_clean_root_or_path(path) or not _is_clean_root_or_path(root):
        return (False, path_real)
    path_is_unc = _is_unc_path(path)
    if path_is_unc != _is_unc_path(root):
        return (False, path_real)
    if path_is_unc:
        p_share, r_share = (_unc_server_share(path), _unc_server_share(root))
        if p_share is None or r_share is None or p_share != r_share:
            return (False, path_real)
        root_real = _canonicalize_path(root)
        if path_real is None:
            path_real = _canonicalize_path(path)
        if not root_real:
            return (False, path_real)
        root_cmp = _ensure_unc_root_slash(ntpath.normcase(ntpath.normpath(root_real)).lower())
        path_cmp = _ensure_unc_root_slash(ntpath.normcase(ntpath.normpath(path_real)).lower())
        try:
            return (ntpath.commonpath([path_cmp, root_cmp]) == root_cmp, path_real)
        except ValueError:
            return (False, path_real)
    root_real = _cached_realpath(root)
    if path_real is None:
        path_real = _cached_realpath(path)
    if not root_real:
        return (False, path_real)
    root_cmp = _ensure_unc_root_slash(os.path.normcase(root_real).lower())
    path_cmp = _ensure_unc_root_slash(os.path.normcase(path_real).lower())
    try:
        return (os.path.commonpath([path_cmp, root_cmp]) == root_cmp, path_real)
    except ValueError:
        return (False, path_real)

def path_under_root(path: str, root: str) -> bool:
    return _path_under_root_with_real(path, None, root)[0]

def is_probably_path(value: str) -> bool:
    s = (value or '').strip().strip('"')
    if not s or s in {'#', 'CURRENT', 'in_memory', 'memory'}:
        return False
    if os.path.isabs(s) or _ABS_DRIVE_RE.match(s) or _DRIVE_PREFIX_RE.match(s) or any(sep in s for sep in (os.sep, '/', '\\')):
        return True
    return s.lower().endswith(_PROBABLE_PATH_SUFFIXES)

def _roots_from_env(var_name: str) -> list[str]:
    raw = os.environ.get(var_name, '').strip()
    return [x.strip().strip('"') for x in raw.split(os.pathsep) if x.strip()] if raw else []

def project_roots() -> list[str]:
    return _roots_from_env(_PROJECT_ROOT_ENV) or _roots_from_env(_INPUT_ROOT_ENV)

def _finalize_canonical(canonical: str, label: str) -> str:
    if _has_ambiguous_win32_component(canonical):
        raise RuntimeError(f'{label} 解析结果包含歧义 Windows 路径组件')
    return canonical

def validate_output_in_export_root(output_path: str, label: str) -> str:
    p = _validate_path_string(output_path, label)
    require_absolute(p, label)
    root_raw = os.environ.get('ARCGIS_PRO_MCP_EXPORT_ROOT', '').strip().strip('"')
    if not root_raw:
        raise RuntimeError(f'{label} 需要配置绝对路径 ARCGIS_PRO_MCP_EXPORT_ROOT')
    root = _validate_path_string(root_raw, 'ARCGIS_PRO_MCP_EXPORT_ROOT')
    require_absolute(root, 'ARCGIS_PRO_MCP_EXPORT_ROOT')
    ok, canonical = _path_under_root_with_real(p, None, root)
    if not ok:
        raise RuntimeError(f'{label} 必须位于 ARCGIS_PRO_MCP_EXPORT_ROOT 内：{_canonicalize_path(root)}')
    return _finalize_canonical(canonical or _canonicalize_path(p), label)

def validate_new_output_in_export_root(output_path: str, label: str) -> str:
    lexical = _validate_path_string(output_path, label)
    path = validate_output_in_export_root(output_path, label)
    if os.path.lexists(lexical) or os.path.lexists(path):
        raise RuntimeError(f'{label} 已存在；此工具拒绝隐式覆盖：{path}')
    return path

def validate_gp_output_path(output_path: str, label: str, *, create_parent: bool=True) -> str:
    p = _validate_path_string(output_path, label)
    require_absolute(p, label)
    if _has_external_connection_ancestor(p):
        raise RuntimeError(f'{label} 禁止通过普通 GP 输出写入 .sde/.ags 外部连接内部子项')
    root_raw = os.environ.get('ARCGIS_PRO_MCP_GP_OUTPUT_ROOT', '').strip().strip('"')
    canonical: str | None = None
    if not root_raw:
        if _is_unc_path(output_path) or _is_unc_path(p):
            raise RuntimeError(f'{label} 未配置 ARCGIS_PRO_MCP_GP_OUTPUT_ROOT 时禁止使用 UNC 网络路径')
    else:
        root = _validate_path_string(root_raw, 'ARCGIS_PRO_MCP_GP_OUTPUT_ROOT')
        ok, canonical = _path_under_root_with_real(p, None, root)
        if not ok:
            raise RuntimeError(f'{label} 必须位于 ARCGIS_PRO_MCP_GP_OUTPUT_ROOT 内：{_canonicalize_path(root)}')
    canonical = _finalize_canonical(canonical or _canonicalize_path(p), label)
    if _has_external_connection_ancestor(canonical):
        raise RuntimeError(f'{label} 禁止通过普通 GP 输出写入 .sde/.ags 外部连接内部子项')
    parent = os.path.dirname(canonical)
    if parent and create_parent:
        ancestor = parent
        while ancestor:
            if os.path.splitext(ancestor)[1].lower() in _CATALOG_CONTAINER_SUFFIXES:
                parent = os.path.dirname(ancestor)
            next_ancestor = os.path.dirname(ancestor)
            if next_ancestor == ancestor:
                break
            ancestor = next_ancestor
        os.makedirs(parent, exist_ok=True)
    return canonical

def require_gp_output_root_mandatory(*, resolve: bool=True) -> str:
    root_raw = os.environ.get('ARCGIS_PRO_MCP_GP_OUTPUT_ROOT', '').strip().strip('"')
    if not root_raw:
        raise RuntimeError('写入型地理处理必须设置环境变量 ARCGIS_PRO_MCP_GP_OUTPUT_ROOT（绝对路径），且输出要素类路径须位于该目录下。')
    root = _validate_path_string(root_raw, 'ARCGIS_PRO_MCP_GP_OUTPUT_ROOT')
    require_absolute(root, 'ARCGIS_PRO_MCP_GP_OUTPUT_ROOT')
    return _canonicalize_path(root) if resolve else root

def _validate_under_roots(raw_path: str, p: str, label: str, roots: list[str], env_desc: str, unc_msg: str) -> str:
    if not roots:
        if _is_unc_path(raw_path) or _is_unc_path(p):
            raise RuntimeError(unc_msg)
        return _finalize_canonical(_canonicalize_path(p), label)
    path_real: str | None = None
    for r in roots:
        ok, path_real = _path_under_root_with_real(p, path_real, r)
        if ok:
            return _finalize_canonical(path_real or _canonicalize_path(p), label)
    raise RuntimeError(f'{label} 必须位于 {env_desc} 中的某一目录下（使用 {os.pathsep!r} 分隔多个根路径）')

def validate_input_path_optional(input_path: Any, label: str) -> Any:
    if session_refs.is_reference(input_path):
        return session_refs.resolve(input_path)
    if not isinstance(input_path, str):
        raise RuntimeError(f'{label} 必须为绝对路径或有效的临时对象引用')
    p = _validate_path_string(input_path, label)
    require_absolute(p, label)
    return _validate_under_roots(input_path, p, label, _roots_from_env(_INPUT_ROOT_ENV), _INPUT_ROOT_ENV, f'{label} 未配置 {_INPUT_ROOT_ENV} 时禁止使用 UNC 网络路径')

def is_current_project_token(project_path: str) -> bool:
    if not isinstance(project_path, str) or ';' in project_path or _has_control_chars(project_path):
        return False
    token = project_path.strip().strip('"').upper()
    if token == 'CURRENT':
        return True
    if token.startswith('CURRENT:'):
        suffix = token.removeprefix('CURRENT:')
        if not suffix.isascii() or not suffix.isdecimal() or (not 0 < int(suffix) <= 4294967295):
            raise RuntimeError('窗口目标须为 CURRENT 或 CURRENT:进程号')
        return True
    return False

def validate_project_path(project_path: str, label: str='aprx_path') -> str:
    if is_current_project_token(project_path):
        return 'CURRENT'
    p = _validate_path_string(project_path, label)
    require_absolute(p, label)
    proj_roots = _roots_from_env(_PROJECT_ROOT_ENV)
    roots = proj_roots or _roots_from_env(_INPUT_ROOT_ENV)
    source_env = _PROJECT_ROOT_ENV if proj_roots else _INPUT_ROOT_ENV
    return _validate_under_roots(project_path, p, label, roots, source_env, f'{label} 未配置 {_PROJECT_ROOT_ENV}/{_INPUT_ROOT_ENV} 时禁止使用 UNC 网络路径')

def writes_allowed() -> bool:
    return _env_enabled('ARCGIS_PRO_MCP_ALLOW_WRITE', default=True)

def require_allow_write() -> None:
    if not writes_allowed():
        raise RuntimeError('写入类操作已禁用：ARCGIS_PRO_MCP_ALLOW_WRITE 被显式设为关闭。删除该环境变量或设置为 1 以启用：保存工程、修改图层、按属性/位置选择、地图框缩放到书签、添加/移除图层、写入型 GP、Join 与布局文本等。')

def inline_db_password_allowed() -> bool:
    return _env_enabled(_INLINE_DB_PASSWORD_ENV)

def destructive_allowed() -> bool:
    return _env_enabled(_DESTRUCTIVE_ENV)

def require_allow_destructive() -> None:
    require_allow_write()
    if not destructive_allowed():
        raise RuntimeError('破坏性操作已禁用。普通写入必须保持启用，且还必须设置 ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE=1，并提供工具要求的 expected_count/confirm_all。')

def cim_write_allowed() -> bool:
    return _env_enabled(_CIM_WRITE_ENV)

def require_allow_cim_write() -> None:
    require_allow_write()
    if not cim_write_allowed():
        raise RuntimeError('原始 CIM 写入已禁用。设置 ARCGIS_PRO_MCP_ALLOW_CIM_WRITE=1 后才能使用；优先使用受约束的语义化样式或布局工具。')

def publish_allowed() -> bool:
    return _env_enabled(_PUBLISH_ENV)

def require_allow_publish() -> None:
    require_allow_write()
    if not publish_allowed():
        raise RuntimeError('发布操作已禁用。设置 ARCGIS_PRO_MCP_ALLOW_PUBLISH=1，并配置 Portal/Server 目标白名单后才能发布。')

def public_share_allowed() -> bool:
    return _env_enabled(_PUBLIC_SHARE_ENV)

def require_allow_public_share() -> None:
    require_allow_publish()
    if not public_share_allowed():
        raise RuntimeError('公开共享已禁用。设置 ARCGIS_PRO_MCP_ALLOW_PUBLIC_SHARE=1 后才能向 EVERYONE 共享。')

def publish_overwrite_allowed() -> bool:
    return _env_enabled(_PUBLISH_OVERWRITE_ENV)

def require_allow_publish_overwrite() -> None:
    require_allow_publish()
    if not publish_overwrite_allowed():
        raise RuntimeError('覆盖发布已禁用。设置 ARCGIS_PRO_MCP_ALLOW_PUBLISH_OVERWRITE=1，并提供精确服务标识后才能覆盖。')

def enterprise_write_allowed() -> bool:
    return _env_enabled(_ENTERPRISE_WRITE_ENV)

def require_allow_enterprise_write() -> None:
    require_allow_write()
    if not enterprise_write_allowed():
        raise RuntimeError('企业级版本/协调/提交写入已禁用。设置 ARCGIS_PRO_MCP_ALLOW_ENTERPRISE_WRITE=1 后才能执行。')
