"""Shared geoprocessing validation, existence, schema-lock, and message helpers.

This module intentionally avoids importing ArcPy at module load time so callers
can inject ArcPy or fakes for unit testing outside ArcGIS Pro.
"""
from __future__ import annotations

import os
import urllib.error
import urllib.request
from collections.abc import Collection, Mapping
from contextlib import contextmanager, suppress
from typing import Any

from arcgis_pro_mcp.redaction import redact_text


def gp_messages(result_or_arcpy: Any) -> list[str]:
    if result_or_arcpy is None:
        return []
    messages: list[str] = []
    with suppress(Exception):
        if hasattr(result_or_arcpy, 'messageCount') and callable(getattr(result_or_arcpy, 'getMessage', None)):
            for index in range(int(result_or_arcpy.messageCount)):
                messages.append(redact_text(result_or_arcpy.getMessage(index)))
            return messages
    try:
        get_count = getattr(result_or_arcpy, 'GetMessageCount', None)
        get_message = getattr(result_or_arcpy, 'GetMessage', None)
        if callable(get_count) and callable(get_message):
            for index in range(int(get_count())):
                messages.append(redact_text(get_message(index)))
            return messages
    except Exception:
        pass
    for attr in ('getMessages', 'GetMessages'):
        getter = getattr(result_or_arcpy, attr, None)
        if callable(getter):
            try:
                combined = str(getter())
            except Exception:
                combined = ''
            if combined:
                messages.append(redact_text(combined))
            break
    return messages

def required_text(value: Any, field_name: str, max_length: int | None=None, *, strict_str: bool=False) -> str:
    if strict_str and (not isinstance(value, str)):
        raise RuntimeError(f'{field_name} 必须为字符串')
    cleaned = (value if isinstance(value, str) else str(value or '')).strip()
    if not cleaned:
        raise RuntimeError(f'{field_name} 不能为空')
    if '\x00' in cleaned or (max_length is not None and len(cleaned) > max_length):
        raise RuntimeError(f'{field_name} 无效')
    return cleaned

def validated_enum(value: Any, allowed: Collection[str] | Mapping[str, str], field_name: str) -> str:
    normalized = str(value or '').strip().upper()
    if isinstance(allowed, Mapping):
        if normalized not in allowed:
            raise RuntimeError(f'{field_name} 须为 {sorted(allowed)}')
        return allowed[normalized]
    if normalized not in allowed:
        raise RuntimeError(f'{field_name} 须为 {sorted(allowed)}')
    return normalized

def arcpy_exists(arcpy_mod: Any, path: Any, *, require_api: bool=False, missing_api_message: str='当前 ArcPy 不支持 Exists，无法核验数据集', fallback_os_exists: bool=False) -> bool:
    checker = getattr(arcpy_mod, 'Exists', None)
    if callable(checker):
        try:
            if bool(checker(path)):
                return True
        except Exception:
            if not fallback_os_exists:
                raise
    elif require_api:
        raise RuntimeError(missing_api_message)
    return fallback_os_exists and isinstance(path, str) and os.path.exists(path)

def require_exists(arcpy_mod: Any, path: Any, label: str='dataset_path', *, require_api: bool=True, missing_api_message: str='当前 ArcPy 不支持 Exists，无法核验数据集', fallback_os_exists: bool=False) -> None:
    checker = getattr(arcpy_mod, 'Exists', None)
    if not callable(checker):
        if fallback_os_exists:
            if isinstance(path, str) and os.path.exists(path):
                return
            raise RuntimeError(f'{label} 不存在：{path}')
        if require_api:
            raise RuntimeError(missing_api_message)
        return
    if not arcpy_exists(arcpy_mod, path, require_api=require_api, missing_api_message=missing_api_message, fallback_os_exists=fallback_os_exists):
        raise RuntimeError(f'{label} 不存在：{path}')

def require_schema_lock(arcpy_mod: Any, path: str, *, require_api: bool=True) -> None:
    tester = getattr(arcpy_mod, 'TestSchemaLock', None)
    if not callable(tester):
        if require_api:
            raise RuntimeError('当前 ArcPy 不支持 TestSchemaLock，拒绝方案变更')
        return
    if not bool(tester(path)):
        raise RuntimeError(f'无法获取方案锁：{path}')

def management_tool(arcpy_mod: Any, name: str, *, prefix: str='当前 ArcPy 不支持') -> Any:
    tool = getattr(getattr(arcpy_mod, 'management', None), name, None)
    if not callable(tool):
        raise RuntimeError(f'{prefix} arcpy.management.{name}')
    return tool

@contextmanager
def overwrite_disabled(arcpy_mod: Any, **env_kwargs: Any):
    manager = getattr(arcpy_mod, 'EnvManager', None)
    if not callable(manager):
        raise RuntimeError('当前 ArcPy 缺少 EnvManager，无法强制 overwriteOutput=False')
    params = dict(env_kwargs)
    params['overwriteOutput'] = False
    with manager(**params):
        yield

def output_target_exists(arcpy_mod: Any, path: str) -> bool:
    if arcpy_mod is not None:
        exists = getattr(arcpy_mod, 'Exists', None)
        if callable(exists):
            with suppress(Exception):
                if bool(exists(path)):
                    return True
    return isinstance(path, str) and bool(path) and os.path.lexists(path)

def require_new_output(arcpy_mod: Any, path: str, label: str='output') -> str:
    if output_target_exists(arcpy_mod, path):
        raise RuntimeError(f'{label} 已存在，拒绝覆盖：{path}')
    return path

def gp_io(in_path: Any, out_path: str, in_label: str='in_features', out_label: str='out_feature_class', *, arcpy: Any=None, allow_existing_output: bool=False) -> tuple[Any, str]:
    from arcgis_pro_mcp.paths import (
        require_allow_write,
        require_gp_output_root_mandatory,
        validate_gp_output_path,
        validate_input_path_optional,
    )
    require_allow_write()
    # The output validator resolves the root when it compares the output path.
    require_gp_output_root_mandatory(resolve=False)
    in_val = validate_input_path_optional(in_path, in_label)
    out_val = validate_gp_output_path(out_path, out_label)
    if not allow_existing_output:
        require_new_output(arcpy, out_val, out_label)
    return (in_val, out_val)

def sql_clause(where_clause: str, *, limit: int=8000) -> str | None:
    s = (where_clause or '').strip()
    if len(s) > limit:
        raise RuntimeError('SQL/where 表达式过长')
    return s or None

def pid_is_alive(pid: int) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == 'nt':
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL('kernel32', use_last_error=True)
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
            k32.GetExitCodeProcess.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            handle = k32.OpenProcess(4096, False, pid)
            if not handle:
                return ctypes.get_last_error() == 5
            try:
                code = wintypes.DWORD()
                if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return True
                return int(code.value) == 259
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False

class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        raise urllib.error.HTTPError(req.full_url, code, f"unexpected HTTP {code} redirect", headers, fp)


def make_loopback_no_redirect_opener() -> Any:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirectHandler())
