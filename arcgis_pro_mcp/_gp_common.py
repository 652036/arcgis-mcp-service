"""Shared geoprocessing validation, existence, schema-lock, and message helpers.

This module intentionally avoids importing ArcPy at module load time so callers
can inject ArcPy or fakes for unit testing outside ArcGIS Pro.
"""
from __future__ import annotations

import atexit
import http.client
import io
import os
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from collections.abc import Collection, Mapping
from contextlib import contextmanager, suppress
from typing import Any

from arcgis_pro_mcp.redaction import redact_text

_ARCPY_EXEC_LOCK = threading.RLock()


@contextmanager
def arcpy_execution_lock():
    """Serialize in-process ArcPy operations that mutate arcpy.env or shared COM state."""
    with _ARCPY_EXEC_LOCK:
        yield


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
    with arcpy_execution_lock(), manager(**params):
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


_STALE_KEEPALIVE_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    ConnectionResetError,
    BrokenPipeError,
)


class _PooledHTTPResponse:
    """Context-managed wrapper over http.client.HTTPResponse that returns clean sockets to the pool."""

    def __init__(
        self,
        pool: LoopbackHTTPConnectionPool,
        key: tuple[str, int],
        conn: http.client.HTTPConnection,
        resp: http.client.HTTPResponse,
        *,
        reusable: bool,
    ) -> None:
        self._pool = pool
        self._key = key
        self._conn = conn
        self._resp = resp
        self._closed = False
        self._drained = False
        self._reusable = reusable
        self.status = resp.status
        self.code = resp.status
        self.reason = resp.reason
        self.headers = resp.headers

    def read(self, amt: int | None = None) -> bytes:
        try:
            data = self._resp.read() if amt is None else self._resp.read(amt)
        except Exception:
            self._close_poisoned()
            raise
        if amt is None or self._resp.isclosed() or self._resp.length == 0:
            self._drained = True
        return data

    def _close_poisoned(self) -> None:
        if self._closed:
            return
        self._closed = True
        with suppress(Exception):
            self._resp.close()
        with suppress(Exception):
            self._conn.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        reusable = self._reusable and self._drained and not self._resp.will_close and self._conn.sock is not None
        with suppress(Exception):
            self._resp.close()
        if reusable:
            self._pool._release(self._key, self._conn)
        else:
            with suppress(Exception):
                self._conn.close()

    def __enter__(self) -> _PooledHTTPResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if exc_type is not None:
            self._close_poisoned()
        else:
            self.close()


class LoopbackHTTPConnectionPool:
    """Thread-safe stdlib HTTP/1.1 connection pool for loopback (127.0.0.1/localhost) endpoints."""

    def __init__(self, *, max_idle_per_host: int = 8, idle_ttl_seconds: float = 60.0) -> None:
        self._max_idle_per_host = max(1, int(max_idle_per_host))
        self._idle_ttl_seconds = max(1.0, float(idle_ttl_seconds))
        self._lock = threading.Lock()
        self._idle: dict[tuple[str, int], deque[tuple[http.client.HTTPConnection, float]]] = {}

    def _acquire(self, key: tuple[str, int], timeout: float) -> tuple[http.client.HTTPConnection, bool]:
        now = time.monotonic()
        with self._lock:
            bucket = self._idle.get(key)
            while bucket:
                conn, stored_at = bucket.pop()
                if now - stored_at > self._idle_ttl_seconds or conn.sock is None:
                    with suppress(Exception):
                        conn.close()
                    continue
                conn.timeout = timeout
                with suppress(Exception):
                    conn.sock.settimeout(timeout)
                return conn, True
        return http.client.HTTPConnection(key[0], key[1], timeout=timeout), False

    def _release(self, key: tuple[str, int], conn: http.client.HTTPConnection) -> None:
        if conn.sock is None:
            with suppress(Exception):
                conn.close()
            return
        now = time.monotonic()
        with self._lock:
            bucket = self._idle.setdefault(key, deque())
            if len(bucket) >= self._max_idle_per_host:
                old_conn, _ = bucket.popleft()
                with suppress(Exception):
                    old_conn.close()
            bucket.append((conn, now))

    def close_all(self) -> None:
        with self._lock:
            buckets = list(self._idle.values())
            self._idle.clear()
        for bucket in buckets:
            for conn, _ in bucket:
                with suppress(Exception):
                    conn.close()

    def request(
        self,
        *,
        host: str,
        port: int,
        method: str,
        target: str,
        url: str,
        headers: dict[str, str],
        body: bytes | None,
        timeout: float,
    ) -> _PooledHTTPResponse:
        key = (host, port)
        method_upper = (method or 'GET').upper()
        req_headers = dict(headers)
        allow_reuse = method_upper == 'GET' and not any(
            key.lower() == 'connection' and 'close' in value.lower() for key, value in req_headers.items()
        )
        if not allow_reuse:
            # Never borrow an idle socket for a potentially mutating call.
            # Once sent, an ambiguous failure must not cause a replay.
            req_headers = {key: value for key, value in req_headers.items() if key.lower() != 'connection'}
            req_headers['Connection'] = 'close'
        elif not any(key.lower() == 'connection' for key in req_headers):
            req_headers['Connection'] = 'keep-alive'
        attempt = 0
        while True:
            if allow_reuse:
                conn, reused = self._acquire(key, timeout)
            else:
                conn, reused = http.client.HTTPConnection(host, port, timeout=timeout), False
            try:
                conn.request(method_upper, target, body=body, headers=req_headers)
                resp = conn.getresponse()
            except TimeoutError:
                with suppress(Exception):
                    conn.close()
                raise
            except _STALE_KEEPALIVE_ERRORS as exc:
                with suppress(Exception):
                    conn.close()
                if reused and method_upper == 'GET' and attempt == 0:
                    attempt += 1
                    continue
                raise urllib.error.URLError(exc) from exc
            except (OSError, http.client.HTTPException) as exc:
                with suppress(Exception):
                    conn.close()
                raise urllib.error.URLError(exc) from exc

            status = int(resp.status)
            if 300 <= status < 400:
                try:
                    err_body = resp.read(65536)
                except Exception:
                    err_body = b''
                finally:
                    with suppress(Exception):
                        resp.close()
                    with suppress(Exception):
                        conn.close()
                raise urllib.error.HTTPError(
                    url,
                    status,
                    f'unexpected HTTP {status} redirect',
                    resp.headers,
                    io.BytesIO(err_body),
                )
            if status >= 400:
                try:
                    err_body = resp.read(8 * 1024 * 1024 + 1)
                except Exception:
                    err_body = b''
                finally:
                    reusable_err = allow_reuse and not resp.will_close and resp.isclosed() and conn.sock is not None
                    with suppress(Exception):
                        resp.close()
                    if reusable_err:
                        self._release(key, conn)
                    else:
                        with suppress(Exception):
                            conn.close()
                raise urllib.error.HTTPError(
                    url,
                    status,
                    resp.reason or f'HTTP {status}',
                    resp.headers,
                    io.BytesIO(err_body),
                )
            return _PooledHTTPResponse(self, key, conn, resp, reusable=allow_reuse)


_SHARED_LOOPBACK_POOL = LoopbackHTTPConnectionPool()
atexit.register(_SHARED_LOOPBACK_POOL.close_all)


class _PooledLoopbackOpener:
    """OpenerDirector-compatible wrapper routing loopback HTTP requests through LoopbackHTTPConnectionPool."""

    def __init__(self, pool: LoopbackHTTPConnectionPool | None = None) -> None:
        self._fallback = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirectHandler())
        self._pool = pool or _SHARED_LOOPBACK_POOL

    def __getattr__(self, name: str) -> Any:
        return getattr(self._fallback, name)

    def open(
        self,
        fullurl: Any,
        data: bytes | None = None,
        timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
    ) -> Any:
        if isinstance(fullurl, urllib.request.Request):
            url = fullurl.full_url
            method = fullurl.get_method()
            body = fullurl.data if data is None else data
            headers = dict(fullurl.header_items())
        elif isinstance(fullurl, str):
            url = fullurl
            method = 'POST' if data is not None else 'GET'
            body = data
            headers = {}
        else:
            return self._fallback.open(fullurl, data=data, timeout=timeout)
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != 'http' or parsed.hostname not in ('127.0.0.1', 'localhost'):
            return self._fallback.open(fullurl, data=data, timeout=timeout)
        port = parsed.port or 80
        target = parsed.path or '/'
        if parsed.query:
            target = f'{target}?{parsed.query}'
        effective_timeout = 30.0 if timeout is socket._GLOBAL_DEFAULT_TIMEOUT or timeout is None else float(timeout)
        return self._pool.request(
            host=parsed.hostname,
            port=port,
            method=method,
            target=target,
            url=url,
            headers=headers,
            body=body,
            timeout=effective_timeout,
        )


def make_loopback_no_redirect_opener() -> Any:
    return _PooledLoopbackOpener(_SHARED_LOOPBACK_POOL)
