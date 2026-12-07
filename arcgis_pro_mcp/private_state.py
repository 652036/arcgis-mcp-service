"""Private, bounded state-file helpers for loopback bridge discovery."""
from __future__ import annotations

import ctypes
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

MAX_PRIVATE_STATE_BYTES = 16384
_HOST_STATE_DIR_ENV = 'ARCGIS_PRO_MCP_HOST_STATE_DIR'
_WINDOWS_ALLOWED_EXTRA_SIDS = ('S-1-5-18', 'S-1-5-32-544')
_WINDOWS_TRUSTED_ANCESTOR_OWNERS = ('S-1-5-18', 'S-1-5-32-544', 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464')
_WINDOWS_UNTRUSTED_BROAD_SIDS = ('S-1-1-0', 'S-1-5-11', 'S-1-5-32-545', 'S-1-5-32-546', 'S-1-5-4', 'S-1-5-7', 'S-1-5-2', 'S-1-15-2-1', 'S-1-15-2-2')
_WINDOWS_DIR_WRITE_MASK = 1343029590
_SE_DACL_PRESENT = 4
_SE_DACL_PROTECTED = 4096
_ACL_SIZE_INFORMATION = 2
_ACCESS_ALLOWED_ACE_TYPE = 0
_ACCESS_DENIED_ACE_TYPE = 1
_INHERIT_ONLY_ACE = 8
_WINDOWS_REPLACE_ATTEMPTS = 6
_WINDOWS_REPLACE_BASE_DELAY_SECONDS = 0.01
_DRIVE_PREFIX_RE = re.compile('^[A-Za-z]:')
_WIN32_CACHE: dict[str, Any] = {}
_CACHED_SID: tuple[int, str] | None = None
_TRUSTED_ROOTS_CACHE: tuple[tuple[str, ...], frozenset[str]] | None = None

def _win32() -> dict[str, Any]:
    if _WIN32_CACHE:
        return _WIN32_CACHE
    from ctypes import wintypes

    class _SidAttr(ctypes.Structure):
        _fields_ = [('Sid', ctypes.c_void_p), ('Attributes', wintypes.DWORD)]

    class _TokenUser(ctypes.Structure):
        _fields_ = [('User', _SidAttr)]

    class _AclSize(ctypes.Structure):
        _fields_ = [('AceCount', wintypes.DWORD), ('AclBytesInUse', wintypes.DWORD), ('AclBytesFree', wintypes.DWORD)]

    class _AceHdr(ctypes.Structure):
        _fields_ = [('AceType', ctypes.c_ubyte), ('AceFlags', ctypes.c_ubyte), ('AceSize', ctypes.c_ushort)]

    class _AllowAce(ctypes.Structure):
        _fields_ = [('Header', _AceHdr), ('Mask', wintypes.DWORD), ('SidStart', wintypes.DWORD)]

    class _FileTime(ctypes.Structure):
        _fields_ = [('dwLowDateTime', wintypes.DWORD), ('dwHighDateTime', wintypes.DWORD)]

    class _FileInfo(ctypes.Structure):
        _fields_ = [('dwFileAttributes', wintypes.DWORD), ('ftCreationTime', _FileTime), ('ftLastAccessTime', _FileTime), ('ftLastWriteTime', _FileTime), ('dwVolumeSerialNumber', wintypes.DWORD), ('nFileSizeHigh', wintypes.DWORD), ('nFileSizeLow', wintypes.DWORD), ('nNumberOfLinks', wintypes.DWORD), ('nFileIndexHigh', wintypes.DWORD), ('nFileIndexLow', wintypes.DWORD)]

    class _FileDisp(ctypes.Structure):
        _fields_ = [('DeleteFile', ctypes.c_ubyte)]
    adv, k32 = (ctypes.WinDLL('advapi32', use_last_error=True), ctypes.WinDLL('kernel32', use_last_error=True))
    vp, pvp, dw, pdw, bl, ci = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL, ctypes.c_int)
    for lib, specs in ((adv, (('OpenProcessToken', [wintypes.HANDLE, dw, ctypes.POINTER(wintypes.HANDLE)], bl), ('GetTokenInformation', [wintypes.HANDLE, ci, vp, dw, pdw], bl), ('ConvertSidToStringSidW', [vp, ctypes.POINTER(wintypes.LPWSTR)], bl), ('ConvertStringSecurityDescriptorToSecurityDescriptorW', [wintypes.LPCWSTR, dw, pvp, pdw], bl), ('ConvertStringSidToSidW', [wintypes.LPCWSTR, pvp], bl), ('GetSecurityDescriptorDacl', [vp, ctypes.POINTER(bl), pvp, ctypes.POINTER(bl)], bl), ('SetNamedSecurityInfoW', [wintypes.LPWSTR, ci, dw, vp, vp, vp, vp], dw), ('GetNamedSecurityInfoW', [wintypes.LPWSTR, ci, dw, pvp, pvp, pvp, pvp, pvp], dw), ('GetSecurityDescriptorControl', [vp, ctypes.POINTER(ctypes.c_ushort), pdw], bl), ('GetAclInformation', [vp, vp, dw, ci], bl), ('GetAce', [vp, dw, pvp], bl), ('IsValidSid', [vp], bl), ('EqualSid', [vp, vp], bl))), (k32, (('LocalFree', [wintypes.HLOCAL], wintypes.HLOCAL), ('CloseHandle', [wintypes.HANDLE], bl), ('CreateFileW', [wintypes.LPCWSTR, dw, dw, vp, dw, dw, wintypes.HANDLE], wintypes.HANDLE), ('GetFileInformationByHandle', [wintypes.HANDLE, ctypes.POINTER(_FileInfo)], bl), ('ReadFile', [wintypes.HANDLE, vp, dw, pdw, vp], bl), ('SetFileInformationByHandle', [wintypes.HANDLE, ci, vp, dw], bl)))):
        for name, argtypes, restype in specs:
            fn = getattr(lib, name)
            fn.argtypes, fn.restype = (argtypes, restype)
    sid_cache: dict[str, int] = {}

    def _sid_ptr(sid_text: str) -> ctypes.c_void_p | None:
        if (addr := sid_cache.get(sid_text)) is not None:
            return ctypes.c_void_p(addr)
        ptr = ctypes.c_void_p()
        if not adv.ConvertStringSidToSidW(sid_text, ctypes.byref(ptr)) or not ptr.value:
            return None
        sid_cache[sid_text] = int(ptr.value)
        return ptr
    _WIN32_CACHE.update({'adv': adv, 'k32': k32, 'wintypes': wintypes, 'sid_ptr': _sid_ptr, 'TokenUser': _TokenUser, 'AclSize': _AclSize, 'AceHdr': _AceHdr, 'AllowAce': _AllowAce, 'FileInfo': _FileInfo, 'FileDisp': _FileDisp, 'min_ace': ctypes.sizeof(_AllowAce), 'sid_off': _AllowAce.SidStart.offset, 'dacl_cache': {}})
    return _WIN32_CACHE

def _validate_override_dir_string(raw: str) -> Path:
    c = raw[1:-1] if len(raw) >= 2 and raw[0] == '"' and (raw[-1] == '"') else raw
    if ';' in c or any(ord(ch) < 32 or ord(ch) == 127 for ch in c):
        raise RuntimeError(f'{_HOST_STATE_DIR_ENV} 包含非法字符')
    if c.replace('/', '\\').startswith('\\\\'):
        raise RuntimeError(f'{_HOST_STATE_DIR_ENV} 不允许使用设备路径或 UNC 网络路径')
    rest = c[2:] if _DRIVE_PREFIX_RE.match(c) else c
    if ':' in rest:
        raise RuntimeError(f'{_HOST_STATE_DIR_ENV} 不允许包含 NTFS 备用数据流或非法冒号')
    if any(p and p not in {'.', '..'} and p.endswith((' ', '.')) for p in re.split('[\\\\/]', rest)):
        raise RuntimeError(f'{_HOST_STATE_DIR_ENV} 不能包含以空格或点号结尾的路径组件')
    if not os.path.isabs(c):
        raise RuntimeError(f'{_HOST_STATE_DIR_ENV} 必须为绝对路径')
    return Path(c)

def default_state_directory() -> Path:
    if (raw_env := os.environ.get(_HOST_STATE_DIR_ENV, '')).strip():
        candidate = _validate_override_dir_string(raw_env)
        if os.path.lexists(candidate):
            if _is_reparse_or_link(candidate) or not candidate.is_dir():
                raise RuntimeError(f'{_HOST_STATE_DIR_ENV} 必须是普通非符号链接目录')
            if not _permissions_are_private(candidate, directory=True):
                raise RuntimeError(f'{_HOST_STATE_DIR_ENV} 目录不具备当前用户私有权限')
        if not _ancestors_are_trusted(candidate):
            raise RuntimeError(f'{_HOST_STATE_DIR_ENV} 上级祖先目录不可信或存在不安全写权限')
        return candidate
    if os.name == 'nt':
        root = os.environ.get('LOCALAPPDATA', '').strip()
        if not root or not os.path.isabs(root):
            raise RuntimeError('LOCALAPPDATA 未配置为绝对路径，无法安全发布窗口宿主状态')
        return Path(root) / 'ArcGISProMcp' / 'window-host'
    runtime = os.environ.get('XDG_RUNTIME_DIR', '').strip()
    base = Path(runtime) if runtime and os.path.isabs(runtime) else Path(tempfile.gettempdir())
    return base / f"arcgis-pro-mcp-{getattr(os, 'getuid', lambda: 0)()}" / 'window-host'

def _stat_is_reparse_or_link(path: Path, info: os.stat_result) -> bool:
    attrs = int(getattr(info, 'st_file_attributes', 0) or 0)
    return stat.S_ISLNK(info.st_mode) or path.is_symlink() or bool(attrs & int(getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 1024)))

def is_reparse_or_link(path: Path) -> bool:
    try:
        return _stat_is_reparse_or_link(path, path.lstat())
    except OSError:
        return False
_is_reparse_or_link = is_reparse_or_link

def _current_windows_sid() -> str:
    global _CACHED_SID
    pid = os.getpid()
    if _CACHED_SID is not None and _CACHED_SID[0] == pid:
        return _CACHED_SID[1]
    w = _win32()
    adv, k32, wintypes = (w['adv'], w['k32'], w['wintypes'])
    token = wintypes.HANDLE()
    if not adv.OpenProcessToken(k32.GetCurrentProcess(), 8, ctypes.byref(token)):
        raise OSError(ctypes.get_last_error(), 'OpenProcessToken failed')
    try:
        size = wintypes.DWORD()
        adv.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        if not size.value:
            raise OSError(ctypes.get_last_error(), 'GetTokenInformation size failed')
        buf = ctypes.create_string_buffer(size.value)
        if not adv.GetTokenInformation(token, 1, buf, size, ctypes.byref(size)):
            raise OSError(ctypes.get_last_error(), 'GetTokenInformation failed')
        sid = ctypes.cast(buf, ctypes.POINTER(w['TokenUser'])).contents.User.Sid
        rendered = wintypes.LPWSTR()
        if not adv.ConvertSidToStringSidW(sid, ctypes.byref(rendered)):
            raise OSError(ctypes.get_last_error(), 'ConvertSidToStringSid failed')
        try:
            _CACHED_SID = (pid, str(rendered.value))
            return _CACHED_SID[1]
        finally:
            k32.LocalFree(rendered)
    finally:
        k32.CloseHandle(token)

def _set_windows_private_acl(path: Path, *, directory: bool=False) -> None:
    w = _win32()
    adv, wintypes = (w['adv'], w['wintypes'])
    sid = _current_windows_sid()
    owner = w['sid_ptr'](sid)
    if not owner:
        raise OSError(ctypes.get_last_error(), '无法创建当前 Windows 用户 SID')
    key = (sid, directory)
    if (dacl_addr := w['dacl_cache'].get(key)) is None:
        flags = 'OICI' if directory else ''
        sddl = f'D:P(A;{flags};FA;;;{sid})(A;{flags};FA;;;SY)(A;{flags};FA;;;BA)'
        desc = ctypes.c_void_p()
        if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(desc), None):
            raise OSError(ctypes.get_last_error(), '无法创建私有 Windows DACL')
        present, defaulted, dacl = (wintypes.BOOL(), wintypes.BOOL(), ctypes.c_void_p())
        if not adv.GetSecurityDescriptorDacl(desc, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)) or not present.value:
            w['k32'].LocalFree(desc)
            raise OSError(ctypes.get_last_error(), '无法读取私有 Windows DACL')
        dacl_addr = w['dacl_cache'][key] = (int(desc.value), int(dacl.value))
    if (status := adv.SetNamedSecurityInfoW(str(path), 1, 2147483653, owner, None, ctypes.c_void_p(dacl_addr[1]), None)):
        raise OSError(int(status), '无法设置私有 Windows DACL')

def _inspect_windows_dacl(path: Path, *, require_protected: bool) -> bool:
    if not hasattr(ctypes, 'WinDLL'):
        return False
    w = _win32()
    adv, k32, wintypes = (w['adv'], w['k32'], w['wintypes'])
    owner, dacl, desc = (ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p())
    if adv.GetNamedSecurityInfoW(str(path), 1, 5, ctypes.byref(owner), None, ctypes.byref(dacl), None, ctypes.byref(desc)):
        return False
    try:
        if not owner or not dacl or (not adv.IsValidSid(owner)):
            return False
        ctrl, rev = (ctypes.c_ushort(), wintypes.DWORD())
        if not adv.GetSecurityDescriptorControl(desc, ctypes.byref(ctrl), ctypes.byref(rev)):
            return False
        req_flags = _SE_DACL_PRESENT | _SE_DACL_PROTECTED if require_protected else _SE_DACL_PRESENT
        if ctrl.value & req_flags != req_flags:
            return False
        acl_info = w['AclSize']()
        if not adv.GetAclInformation(dacl, ctypes.byref(acl_info), ctypes.sizeof(acl_info), _ACL_SIZE_INFORMATION):
            return False
        min_ace, sid_off, AceHdr, AllowAce = (w['min_ace'], w['sid_off'], w['AceHdr'], w['AllowAce'])
        cur_sid = _current_windows_sid()
        if require_protected:
            allowed = [w['sid_ptr'](s) for s in (cur_sid, *_WINDOWS_ALLOWED_EXTRA_SIDS)]
            if any(p is None for p in allowed) or not adv.EqualSid(owner, allowed[0]) or acl_info.AceCount < 1:
                return False
            has_user = False
            for i in range(acl_info.AceCount):
                ace_ptr = ctypes.c_void_p()
                if not adv.GetAce(dacl, i, ctypes.byref(ace_ptr)) or not ace_ptr.value:
                    return False
                hdr = AceHdr.from_address(ace_ptr.value)
                if hdr.AceType == _ACCESS_DENIED_ACE_TYPE:
                    continue
                if hdr.AceType != _ACCESS_ALLOWED_ACE_TYPE or hdr.AceSize < min_ace:
                    return False
                trustee = ctypes.c_void_p(ace_ptr.value + sid_off)
                if not adv.IsValidSid(trustee) or not any(bool(adv.EqualSid(trustee, a)) for a in allowed):
                    return False
                if not hdr.AceFlags & _INHERIT_ONLY_ACE and bool(adv.EqualSid(trustee, allowed[0])):
                    has_user = True
            return has_user
        trusted = [p for s in (cur_sid, *_WINDOWS_TRUSTED_ANCESTOR_OWNERS) if (p := w['sid_ptr'](s))]
        if not any(bool(adv.EqualSid(owner, a)) for a in trusted):
            return False
        broad = [p for s in _WINDOWS_UNTRUSTED_BROAD_SIDS if (p := w['sid_ptr'](s))]
        for i in range(acl_info.AceCount):
            ace_ptr = ctypes.c_void_p()
            if not adv.GetAce(dacl, i, ctypes.byref(ace_ptr)) or not ace_ptr.value:
                return False
            hdr = AceHdr.from_address(ace_ptr.value)
            if hdr.AceType == _ACCESS_DENIED_ACE_TYPE or hdr.AceFlags & _INHERIT_ONLY_ACE:
                continue
            if hdr.AceType != _ACCESS_ALLOWED_ACE_TYPE or hdr.AceSize < min_ace:
                continue
            if not AllowAce.from_address(ace_ptr.value).Mask & _WINDOWS_DIR_WRITE_MASK:
                continue
            trustee = ctypes.c_void_p(ace_ptr.value + sid_off)
            if not adv.IsValidSid(trustee) or any(bool(adv.EqualSid(trustee, b)) for b in broad):
                return False
        return True
    finally:
        k32.LocalFree(desc)

def _windows_owner_and_dacl_are_private(path: Path) -> bool:
    return _inspect_windows_dacl(path, require_protected=True)

def _windows_ancestor_dir_is_safe(path: Path) -> bool:
    return _inspect_windows_dacl(path, require_protected=False)

def _posix_ancestor_dir_is_safe(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if _stat_is_reparse_or_link(path, info) or not stat.S_ISDIR(info.st_mode):
        return False
    uid = getattr(os, 'getuid', lambda: 0)()
    if info.st_uid not in (0, uid):
        return False
    if info.st_mode & 2 and (not info.st_mode & stat.S_ISVTX):
        return False
    return not (info.st_uid == 0 and info.st_mode & 16 and (not info.st_mode & stat.S_ISVTX))

def _standard_trusted_roots() -> frozenset[str]:
    global _TRUSTED_ROOTS_CACHE
    env_keys = ('LOCALAPPDATA', 'APPDATA', 'USERPROFILE', 'TEMP', 'TMP', 'SystemDrive') if os.name == 'nt' else ('XDG_RUNTIME_DIR', 'TMPDIR', 'TEMP', 'TMP')
    key = (tempfile.gettempdir(), *(os.environ.get(k, '') for k in env_keys))
    if _TRUSTED_ROOTS_CACHE is not None and _TRUSTED_ROOTS_CACHE[0] == key:
        return _TRUSTED_ROOTS_CACHE[1]
    candidates: list[str] = [key[0]]
    if os.name == 'nt':
        candidates.extend(c for v in key[1:6] if (c := v.strip().strip('"')) and os.path.isabs(c))
        if (sd := key[6].strip()):
            candidates.append(f'{sd}\\Users')
    elif (rt := key[1].strip().strip('"')) and os.path.isabs(rt):
        candidates.append(rt)
    roots: set[str] = set()
    for item in candidates:
        try:
            cand = Path(item)
            if os.path.lexists(cand) and (not _is_reparse_or_link(cand)):
                roots.add(os.path.normcase(os.path.realpath(item)))
        except OSError:
            continue
    _TRUSTED_ROOTS_CACHE = (key, frozenset(roots))
    return _TRUSTED_ROOTS_CACHE[1]

def _ancestors_are_trusted(directory: Path) -> bool:
    trusted_roots = _standard_trusted_roots()
    current, visited = (directory.parent, set())
    while current and current.parent != current:
        k = os.path.normcase(str(current))
        if k in visited:
            break
        visited.add(k)
        if os.path.lexists(current):
            if _is_reparse_or_link(current) or not current.is_dir():
                return False
            try:
                norm_cur = os.path.normcase(os.path.realpath(str(current)))
            except OSError:
                return False
            if norm_cur in trusted_roots:
                return True if os.name == 'nt' else _posix_ancestor_dir_is_safe(current)
            try:
                if not (_windows_ancestor_dir_is_safe(current) if os.name == 'nt' else _posix_ancestor_dir_is_safe(current)):
                    return False
            except OSError:
                return False
        current = current.parent
    return True

def _set_private_permissions(path: Path, *, directory: bool) -> None:
    try:
        os.chmod(path, 448 if directory else 384)
    except OSError:
        if os.name != 'nt':
            raise
    if os.name == 'nt':
        _set_windows_private_acl(path, directory=directory)

def _permissions_are_private(path: Path, *, directory: bool) -> bool:
    if os.name == 'nt':
        try:
            return _windows_owner_and_dacl_are_private(path)
        except OSError:
            return False
    try:
        info = path.stat()
        if hasattr(os, 'getuid') and info.st_uid != os.getuid():
            return False
        return (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode) and info.st_mode & 63 == 0
    except OSError:
        return False

def _prepare_private_directory(directory: Path) -> None:
    if not _ancestors_are_trusted(directory):
        raise RuntimeError('窗口宿主状态目录的上级祖先目录不可信或存在不安全写权限')
    existed = os.path.lexists(directory)
    if not existed:
        directory.mkdir(parents=True, exist_ok=True)
    if _is_reparse_or_link(directory) or not directory.is_dir():
        raise RuntimeError('窗口宿主状态目录不是可信普通目录')
    if not (existed and hasattr(ctypes, 'WinDLL') and _permissions_are_private(directory, directory=True)):
        _set_private_permissions(directory, directory=True)
        if not _permissions_are_private(directory, directory=True):
            raise RuntimeError('无法验证窗口宿主状态目录的当前用户私有权限')
prepare_private_directory = _prepare_private_directory

def create_private_staging_directory(*, prefix: str='arcgis-pro-mcp-stage-') -> Path:
    stage_dir = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        _prepare_private_directory(stage_dir)
    except Exception:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise
    return stage_dir

def secure_private_file(path: Path) -> None:
    if _is_reparse_or_link(path) or not path.is_file():
        raise RuntimeError('私有暂存文件不是可信普通文件')
    _set_private_permissions(path, directory=False)
    if not _permissions_are_private(path, directory=False):
        raise RuntimeError('无法验证私有暂存文件的当前用户私有权限')

def _stat_identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)

def _trusted_file_stat(path: Path, *, max_bytes: int=MAX_PRIVATE_STATE_BYTES, parent_verified: bool=False) -> os.stat_result | None:
    try:
        if not parent_verified and (not path.parent.is_dir() or _is_reparse_or_link(path.parent) or (not _ancestors_are_trusted(path.parent)) or (not _permissions_are_private(path.parent, directory=True))):
            return None
        before = path.lstat()
        if _stat_is_reparse_or_link(path, before) or not stat.S_ISREG(before.st_mode) or (not 2 <= before.st_size <= max_bytes):
            return None
        if not _permissions_are_private(path, directory=False):
            return None
        after = path.lstat()
        return after if (before.st_dev, before.st_ino) == (after.st_dev, after.st_ino) else None
    except OSError:
        return None

def private_file_is_trusted(path: Path, *, max_bytes: int=MAX_PRIVATE_STATE_BYTES) -> bool:
    return _trusted_file_stat(path, max_bytes=max_bytes) is not None

def _read_private_json_with_stat(path: Path, *, max_bytes: int=MAX_PRIVATE_STATE_BYTES) -> tuple[dict[str, Any], os.stat_result | None]:
    if (expected := _trusted_file_stat(path, max_bytes=max_bytes)) is None:
        return ({}, None)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0))
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or (expected.st_dev, expected.st_ino) != (opened.st_dev, opened.st_ino):
                return ({}, None)
            chunks, rem = ([], max_bytes + 1)
            while rem > 0 and (chunk := os.read(fd, rem)):
                chunks.append(chunk)
                rem -= len(chunk)
            raw = b''.join(chunks)
        finally:
            os.close(fd)
        if not 2 <= len(raw) <= max_bytes:
            return ({}, None)
        payload = json.loads(raw.decode('utf-8-sig'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return ({}, None)
    return (payload, opened) if isinstance(payload, dict) else ({}, None)

def read_private_json(path: Path, *, max_bytes: int=MAX_PRIVATE_STATE_BYTES) -> dict[str, Any]:
    return _read_private_json_with_stat(path, max_bytes=max_bytes)[0]

def _replace_with_retry(source: Path, destination: Path, *, attempts: int=_WINDOWS_REPLACE_ATTEMPTS, base_delay: float=_WINDOWS_REPLACE_BASE_DELAY_SECONDS) -> None:
    total = max(1, int(attempts))
    for attempt in range(total):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if os.name != 'nt' or attempt + 1 >= total:
                raise
            time.sleep(base_delay * (attempt + 1))

def write_private_json(path: Path, payload: dict[str, Any], *, temp_tag: str, max_bytes: int=MAX_PRIVATE_STATE_BYTES) -> None:
    _prepare_private_directory(path.parent)
    raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if len(raw) > max_bytes:
        raise RuntimeError('窗口宿主状态超过大小限制')
    safe_tag = ''.join(ch for ch in str(temp_tag) if ch.isalnum())[:64]
    if not safe_tag:
        raise RuntimeError('窗口宿主临时状态标识无效')
    temporary = path.with_name(f'.{path.name}.{safe_tag}.{secrets.token_hex(6)}.tmp')
    fd = -1
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 384)
        with os.fdopen(fd, 'wb', closefd=True) as stream:
            fd = -1
            stream.write(raw)
            stream.flush()
        _set_private_permissions(temporary, directory=False)
        if not _permissions_are_private(temporary, directory=False):
            raise RuntimeError('无法验证窗口宿主临时状态文件的私有权限')
        _replace_with_retry(temporary, path)
        if _trusted_file_stat(path, max_bytes=max_bytes, parent_verified=True) is None:
            _set_private_permissions(path, directory=False)
            if not private_file_is_trusted(path, max_bytes=max_bytes):
                raise RuntimeError('无法验证窗口宿主状态文件的当前用户私有权限')
    finally:
        if fd >= 0:
            os.close(fd)
        with suppress(OSError):
            temporary.unlink(missing_ok=True)

def _delete_verified_windows_file(path: Path, key: str, expected: str, *, max_bytes: int=MAX_PRIVATE_STATE_BYTES) -> None:
    w = _win32()
    k32, wintypes = (w['k32'], w['wintypes'])
    handle = k32.CreateFileW(str(path), 2147549184, 7, None, 3, 2097152, None)
    if not handle or handle == wintypes.HANDLE(-1).value:
        return
    try:
        info = w['FileInfo']()
        if not k32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            return
        if info.dwFileAttributes & (16 | int(getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 1024))):
            return
        if not 2 <= int(info.nFileSizeHigh) << 32 | int(info.nFileSizeLow) <= max_bytes:
            return
        buf, nread = (ctypes.create_string_buffer(max_bytes + 1), wintypes.DWORD())
        if not k32.ReadFile(handle, buf, max_bytes + 1, ctypes.byref(nread), None) or not 2 <= nread.value <= max_bytes:
            return
        try:
            payload = json.loads(buf.raw[:nread.value].decode('utf-8-sig'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if isinstance(payload, dict) and payload.get(key) == expected:
            disp = w['FileDisp'](DeleteFile=1)
            k32.SetFileInformationByHandle(handle, 4, ctypes.byref(disp), ctypes.sizeof(disp))
    finally:
        k32.CloseHandle(handle)

def remove_private_json_if(path: Path, key: str, expected: str) -> None:
    payload, verified = _read_private_json_with_stat(path)
    if verified is None or payload.get(key) != expected:
        return
    try:
        before = path.lstat()
    except OSError:
        return
    if _stat_is_reparse_or_link(path, before) or not stat.S_ISREG(before.st_mode) or _stat_identity(before) != _stat_identity(verified):
        return
    if os.name == 'nt' and hasattr(ctypes, 'WinDLL'):
        with suppress(OSError):
            _delete_verified_windows_file(path, key, expected)
        return
    with suppress(OSError):
        path.unlink(missing_ok=True)
