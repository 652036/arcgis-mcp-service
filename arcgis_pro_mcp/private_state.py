"""Private, bounded state-file helpers for loopback bridge discovery.

Bearer discovery files are capabilities.  They therefore live in a dedicated
per-user directory, use atomic writes, reject reparse points, and are accepted
only when owned by the current user with a protected/private ACL (Windows) or
0600/0700-style permissions (POSIX).
"""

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
from pathlib import Path
from typing import Any

MAX_PRIVATE_STATE_BYTES = 16_384
_HOST_STATE_DIR_ENV = "ARCGIS_PRO_MCP_HOST_STATE_DIR"
_WINDOWS_ALLOWED_EXTRA_SIDS = ("S-1-5-18", "S-1-5-32-544")
_WINDOWS_TRUSTED_ANCESTOR_OWNERS = (
    "S-1-5-18",  # NT AUTHORITY\SYSTEM
    "S-1-5-32-544",  # BUILTIN\Administrators
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",  # TrustedInstaller
)
_WINDOWS_UNTRUSTED_BROAD_SIDS = (
    "S-1-1-0",  # Everyone
    "S-1-5-11",  # Authenticated Users
    "S-1-5-32-545",  # BUILTIN\Users
    "S-1-5-32-546",  # BUILTIN\Guests
    "S-1-5-4",  # Interactive
    "S-1-5-7",  # Anonymous Logon
    "S-1-5-2",  # Network
    "S-1-15-2-1",  # ALL APPLICATION PACKAGES
    "S-1-15-2-2",  # ALL RESTRICTED APPLICATION PACKAGES
)
_WINDOWS_DIR_WRITE_MASK = (
    0x00000002  # FILE_ADD_FILE
    | 0x00000004  # FILE_ADD_SUBDIRECTORY
    | 0x00000010  # FILE_WRITE_EA
    | 0x00000040  # FILE_DELETE_CHILD
    | 0x00000100  # FILE_WRITE_ATTRIBUTES
    | 0x00010000  # DELETE
    | 0x00040000  # WRITE_DAC
    | 0x00080000  # WRITE_OWNER
    | 0x10000000  # GENERIC_ALL
    | 0x40000000  # GENERIC_WRITE
)
_SE_DACL_PRESENT = 0x0004
_SE_DACL_PROTECTED = 0x1000
_ACL_SIZE_INFORMATION = 2
_ACCESS_ALLOWED_ACE_TYPE = 0
_ACCESS_DENIED_ACE_TYPE = 1
_INHERIT_ONLY_ACE = 0x08
_WINDOWS_REPLACE_ATTEMPTS = 6
_WINDOWS_REPLACE_BASE_DELAY_SECONDS = 0.01
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")


def _validate_override_dir_string(raw: str) -> Path:
    candidate = raw
    if len(candidate) >= 2 and candidate[0] == '"' and candidate[-1] == '"':
        candidate = candidate[1:-1]
    if ";" in candidate or any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate):
        raise RuntimeError(f"{_HOST_STATE_DIR_ENV} 包含非法字符")
    if candidate.startswith(("\\\\?\\", "\\\\.\\", "//?/", "//./", "\\\\", "//")):
        raise RuntimeError(f"{_HOST_STATE_DIR_ENV} 不允许使用设备路径或 UNC 网络路径")
    rest = candidate[2:] if _DRIVE_PREFIX_RE.match(candidate) else candidate
    if ":" in rest:
        raise RuntimeError(f"{_HOST_STATE_DIR_ENV} 不允许包含 NTFS 备用数据流或非法冒号")
    for part in re.split(r"[\\/]", rest):
        if not part or part in {".", ".."}:
            continue
        if part.endswith((" ", ".")):
            raise RuntimeError(f"{_HOST_STATE_DIR_ENV} 不能包含以空格或点号结尾的路径组件")
    if not os.path.isabs(candidate):
        raise RuntimeError(f"{_HOST_STATE_DIR_ENV} 必须为绝对路径")
    return Path(candidate)


def default_state_directory() -> Path:
    """Return the per-user window-host discovery directory."""

    raw_env = os.environ.get(_HOST_STATE_DIR_ENV, "")
    if raw_env.strip():
        candidate = _validate_override_dir_string(raw_env)
        if os.path.lexists(candidate):
            if _is_reparse_or_link(candidate) or not candidate.is_dir():
                raise RuntimeError(f"{_HOST_STATE_DIR_ENV} 必须是普通非符号链接目录")
            if not _permissions_are_private(candidate, directory=True):
                raise RuntimeError(f"{_HOST_STATE_DIR_ENV} 目录不具备当前用户私有权限")
        if not _ancestors_are_trusted(candidate):
            raise RuntimeError(f"{_HOST_STATE_DIR_ENV} 上级祖先目录不可信或存在不安全写权限")
        return candidate

    if os.name == "nt":
        root = os.environ.get("LOCALAPPDATA", "").strip()
        if not root or not os.path.isabs(root):
            raise RuntimeError("LOCALAPPDATA 未配置为绝对路径，无法安全发布窗口宿主状态")
        return Path(root) / "ArcGISProMcp" / "window-host"
    runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    base = Path(runtime) if runtime and os.path.isabs(runtime) else Path(tempfile.gettempdir())
    uid = getattr(os, "getuid", lambda: 0)()
    return base / f"arcgis-pro-mcp-{uid}" / "window-host"


def _stat_is_reparse_or_link(path: Path, info: os.stat_result) -> bool:
    attributes = int(getattr(info, "st_file_attributes", 0) or 0)
    reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    return stat.S_ISLNK(info.st_mode) or path.is_symlink() or bool(attributes & reparse_flag)


def is_reparse_or_link(path: Path) -> bool:
    """Return whether path is a symlink or Windows NTFS reparse point/junction."""

    try:
        info = path.lstat()
    except OSError:
        return False
    return _stat_is_reparse_or_link(path, info)


_is_reparse_or_link = is_reparse_or_link


def _current_windows_sid() -> str:
    import ctypes
    from ctypes import wintypes

    token_query = 0x0008
    token_user = 1
    token = wintypes.HANDLE()
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), token_query, ctypes.byref(token)):
        raise OSError(ctypes.get_last_error(), "OpenProcessToken failed")
    try:
        size = wintypes.DWORD()
        advapi32.GetTokenInformation(token, token_user, None, 0, ctypes.byref(size))
        if not size.value:
            raise OSError(ctypes.get_last_error(), "GetTokenInformation size failed")
        buffer = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(
            token,
            token_user,
            buffer,
            size,
            ctypes.byref(size),
        ):
            raise OSError(ctypes.get_last_error(), "GetTokenInformation failed")

        class _SidAndAttributes(ctypes.Structure):
            _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

        class _TokenUser(ctypes.Structure):
            _fields_ = [("User", _SidAndAttributes)]

        sid = ctypes.cast(buffer, ctypes.POINTER(_TokenUser)).contents.User.Sid
        rendered = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(rendered)):
            raise OSError(ctypes.get_last_error(), "ConvertSidToStringSid failed")
        try:
            return str(rendered.value)
        finally:
            kernel32.LocalFree(rendered)
    finally:
        kernel32.CloseHandle(token)


def _set_windows_private_acl(path: Path, *, directory: bool = False) -> None:
    from ctypes import wintypes

    sid = _current_windows_sid()
    # Protected DACL: current user plus LocalSystem and local Administrators.
    # For directories, inherit-to-children flags ensure newly created temp files
    # start with a private DACL before any secret bytes are written.
    flags = "OICI" if directory else ""
    sddl = f"D:P(A;{flags};FA;;;{sid})(A;{flags};FA;;;SY)(A;{flags};FA;;;BA)"
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi32.ConvertStringSidToSidW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.BOOL),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL
    advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    descriptor = ctypes.c_void_p()
    owner = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl,
        1,
        ctypes.byref(descriptor),
        None,
    ):
        raise OSError(ctypes.get_last_error(), "无法创建私有 Windows DACL")
    try:
        if not advapi32.ConvertStringSidToSidW(sid, ctypes.byref(owner)):
            raise OSError(ctypes.get_last_error(), "无法创建当前 Windows 用户 SID")
        present = wintypes.BOOL()
        defaulted = wintypes.BOOL()
        dacl = ctypes.c_void_p()
        if not advapi32.GetSecurityDescriptorDacl(
            descriptor,
            ctypes.byref(present),
            ctypes.byref(dacl),
            ctypes.byref(defaulted),
        ) or not present.value:
            raise OSError(ctypes.get_last_error(), "无法读取私有 Windows DACL")
        owner_information = 0x00000001
        dacl_information = 0x00000004
        protected_dacl_information = 0x80000000
        status = advapi32.SetNamedSecurityInfoW(
            str(path),
            1,
            owner_information | dacl_information | protected_dacl_information,
            owner,
            None,
            dacl,
            None,
        )
        if status:
            raise OSError(int(status), "无法设置私有 Windows DACL")
    finally:
        if owner:
            kernel32.LocalFree(owner)
        kernel32.LocalFree(descriptor)


def _windows_owner_and_dacl_are_private(path: Path) -> bool:
    import ctypes
    from ctypes import wintypes

    class _AclSizeInformation(ctypes.Structure):
        _fields_ = [
            ("AceCount", wintypes.DWORD),
            ("AclBytesInUse", wintypes.DWORD),
            ("AclBytesFree", wintypes.DWORD),
        ]

    class _AceHeader(ctypes.Structure):
        _fields_ = [
            ("AceType", ctypes.c_ubyte),
            ("AceFlags", ctypes.c_ubyte),
            ("AceSize", ctypes.c_ushort),
        ]

    class _AccessAllowedAce(ctypes.Structure):
        _fields_ = [
            ("Header", _AceHeader),
            ("Mask", wintypes.DWORD),
            ("SidStart", wintypes.DWORD),
        ]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.ConvertStringSidToSidW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
    advapi32.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ushort),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetSecurityDescriptorControl.restype = wintypes.BOOL
    advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_int,
    ]
    advapi32.GetAclInformation.restype = wintypes.BOOL
    advapi32.GetAce.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetAce.restype = wintypes.BOOL
    advapi32.IsValidSid.argtypes = [ctypes.c_void_p]
    advapi32.IsValidSid.restype = wintypes.BOOL
    advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    advapi32.EqualSid.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    owner = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    owner_information = 0x00000001
    dacl_information = 0x00000004
    status = advapi32.GetNamedSecurityInfoW(
        str(path),
        1,
        owner_information | dacl_information,
        ctypes.byref(owner),
        None,
        ctypes.byref(dacl),
        None,
        ctypes.byref(descriptor),
    )
    if status:
        return False
    allocated_sids: list[ctypes.c_void_p] = []
    try:
        if not owner or not dacl or not advapi32.IsValidSid(owner):
            return False
        control = ctypes.c_ushort()
        revision = wintypes.DWORD()
        if not advapi32.GetSecurityDescriptorControl(
            descriptor,
            ctypes.byref(control),
            ctypes.byref(revision),
        ):
            return False
        required_flags = _SE_DACL_PRESENT | _SE_DACL_PROTECTED
        if (control.value & required_flags) != required_flags:
            return False

        allowed_sid_strings = (_current_windows_sid(), *_WINDOWS_ALLOWED_EXTRA_SIDS)
        for sid_text in allowed_sid_strings:
            sid_ptr = ctypes.c_void_p()
            if not advapi32.ConvertStringSidToSidW(sid_text, ctypes.byref(sid_ptr)) or not sid_ptr:
                return False
            allocated_sids.append(sid_ptr)

        current_sid_ptr = allocated_sids[0]
        if not advapi32.EqualSid(owner, current_sid_ptr):
            return False

        acl_info = _AclSizeInformation()
        if not advapi32.GetAclInformation(
            dacl,
            ctypes.byref(acl_info),
            ctypes.sizeof(acl_info),
            _ACL_SIZE_INFORMATION,
        ):
            return False
        if acl_info.AceCount < 1:
            return False

        has_current_user_allow = False
        min_ace_size = ctypes.sizeof(_AccessAllowedAce)
        sid_offset = _AccessAllowedAce.SidStart.offset
        for index in range(acl_info.AceCount):
            ace_ptr = ctypes.c_void_p()
            if not advapi32.GetAce(dacl, index, ctypes.byref(ace_ptr)) or not ace_ptr.value:
                return False
            header = _AceHeader.from_address(ace_ptr.value)
            if header.AceType == _ACCESS_DENIED_ACE_TYPE:
                continue
            if header.AceType != _ACCESS_ALLOWED_ACE_TYPE or header.AceSize < min_ace_size:
                return False
            trustee_sid = ctypes.c_void_p(ace_ptr.value + sid_offset)
            if not advapi32.IsValidSid(trustee_sid):
                return False
            if not any(bool(advapi32.EqualSid(trustee_sid, allowed)) for allowed in allocated_sids):
                return False
            if not (header.AceFlags & _INHERIT_ONLY_ACE) and bool(
                advapi32.EqualSid(trustee_sid, current_sid_ptr)
            ):
                has_current_user_allow = True
        return has_current_user_allow
    finally:
        for sid_ptr in allocated_sids:
            kernel32.LocalFree(sid_ptr)
        kernel32.LocalFree(descriptor)


def _windows_ancestor_dir_is_safe(path: Path) -> bool:
    if not hasattr(ctypes, "WinDLL"):
        return False
    from ctypes import wintypes

    class _AclSizeInformation(ctypes.Structure):
        _fields_ = [
            ("AceCount", wintypes.DWORD),
            ("AclBytesInUse", wintypes.DWORD),
            ("AclBytesFree", wintypes.DWORD),
        ]

    class _AceHeader(ctypes.Structure):
        _fields_ = [
            ("AceType", ctypes.c_ubyte),
            ("AceFlags", ctypes.c_ubyte),
            ("AceSize", ctypes.c_ushort),
        ]

    class _AccessAllowedAce(ctypes.Structure):
        _fields_ = [
            ("Header", _AceHeader),
            ("Mask", wintypes.DWORD),
            ("SidStart", wintypes.DWORD),
        ]

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR,
        ctypes.c_int,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.ConvertStringSidToSidW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
    advapi32.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_ushort),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetSecurityDescriptorControl.restype = wintypes.BOOL
    advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_int,
    ]
    advapi32.GetAclInformation.restype = wintypes.BOOL
    advapi32.GetAce.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetAce.restype = wintypes.BOOL
    advapi32.IsValidSid.argtypes = [ctypes.c_void_p]
    advapi32.IsValidSid.restype = wintypes.BOOL
    advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    advapi32.EqualSid.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    owner = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    status = advapi32.GetNamedSecurityInfoW(
        str(path),
        1,
        0x00000001 | 0x00000004,
        ctypes.byref(owner),
        None,
        ctypes.byref(dacl),
        None,
        ctypes.byref(descriptor),
    )
    if status:
        return False

    allocated_sids: list[ctypes.c_void_p] = []
    try:
        if not owner or not dacl or not advapi32.IsValidSid(owner):
            return False
        control = ctypes.c_ushort()
        revision = wintypes.DWORD()
        if not advapi32.GetSecurityDescriptorControl(
            descriptor,
            ctypes.byref(control),
            ctypes.byref(revision),
        ):
            return False
        if not (control.value & _SE_DACL_PRESENT):
            return False

        trusted_owner_sids: list[ctypes.c_void_p] = []
        for sid_text in (_current_windows_sid(), *_WINDOWS_TRUSTED_ANCESTOR_OWNERS):
            sid_ptr = ctypes.c_void_p()
            if advapi32.ConvertStringSidToSidW(sid_text, ctypes.byref(sid_ptr)) and sid_ptr:
                allocated_sids.append(sid_ptr)
                trusted_owner_sids.append(sid_ptr)
        if not any(bool(advapi32.EqualSid(owner, allowed)) for allowed in trusted_owner_sids):
            return False

        untrusted_broad_sids: list[ctypes.c_void_p] = []
        for sid_text in _WINDOWS_UNTRUSTED_BROAD_SIDS:
            sid_ptr = ctypes.c_void_p()
            if advapi32.ConvertStringSidToSidW(sid_text, ctypes.byref(sid_ptr)) and sid_ptr:
                allocated_sids.append(sid_ptr)
                untrusted_broad_sids.append(sid_ptr)

        acl_info = _AclSizeInformation()
        if not advapi32.GetAclInformation(
            dacl,
            ctypes.byref(acl_info),
            ctypes.sizeof(acl_info),
            _ACL_SIZE_INFORMATION,
        ):
            return False

        min_ace_size = ctypes.sizeof(_AccessAllowedAce)
        sid_offset = _AccessAllowedAce.SidStart.offset
        for index in range(acl_info.AceCount):
            ace_ptr = ctypes.c_void_p()
            if not advapi32.GetAce(dacl, index, ctypes.byref(ace_ptr)) or not ace_ptr.value:
                return False
            header = _AceHeader.from_address(ace_ptr.value)
            if header.AceType == _ACCESS_DENIED_ACE_TYPE:
                continue
            if header.AceFlags & _INHERIT_ONLY_ACE:
                continue
            if header.AceType != _ACCESS_ALLOWED_ACE_TYPE or header.AceSize < min_ace_size:
                continue
            ace = _AccessAllowedAce.from_address(ace_ptr.value)
            if not (ace.Mask & _WINDOWS_DIR_WRITE_MASK):
                continue
            trustee_sid = ctypes.c_void_p(ace_ptr.value + sid_offset)
            if not advapi32.IsValidSid(trustee_sid):
                return False
            if any(bool(advapi32.EqualSid(trustee_sid, broad)) for broad in untrusted_broad_sids):
                return False
        return True
    finally:
        for sid_ptr in allocated_sids:
            kernel32.LocalFree(sid_ptr)
        kernel32.LocalFree(descriptor)


def _posix_ancestor_dir_is_safe(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    if _stat_is_reparse_or_link(path, info) or not stat.S_ISDIR(info.st_mode):
        return False
    uid = getattr(os, "getuid", lambda: 0)()
    if info.st_uid not in (0, uid):
        return False
    if (info.st_mode & 0o002) and not (info.st_mode & stat.S_ISVTX):
        return False
    if info.st_uid == 0 and (info.st_mode & 0o020) and not (info.st_mode & stat.S_ISVTX):
        return False
    return True


def _standard_trusted_roots() -> set[str]:
    roots: set[str] = set()
    candidates: list[str] = [tempfile.gettempdir()]
    if os.name == "nt":
        for env_name in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "TEMP", "TMP"):
            val = os.environ.get(env_name, "").strip().strip('"')
            if val and os.path.isabs(val):
                candidates.append(val)
        sys_drive = os.environ.get("SystemDrive", "").strip()
        if sys_drive:
            candidates.append(f"{sys_drive}\\Users")
    else:
        runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip().strip('"')
        if runtime and os.path.isabs(runtime):
            candidates.append(runtime)
    for item in candidates:
        try:
            candidate = Path(item)
            if os.path.lexists(candidate) and not _is_reparse_or_link(candidate):
                roots.add(os.path.normcase(os.path.realpath(item)))
        except OSError:
            continue
    return roots


def _ancestors_are_trusted(directory: Path) -> bool:
    """Verify existing ancestor directories above ``directory`` up to trusted roots."""

    trusted_roots = _standard_trusted_roots()
    current = directory.parent
    visited: set[str] = set()
    while current and current.parent != current:
        key = os.path.normcase(str(current))
        if key in visited:
            break
        visited.add(key)
        if os.path.lexists(current):
            if _is_reparse_or_link(current) or not current.is_dir():
                return False
            try:
                norm_current = os.path.normcase(os.path.realpath(str(current)))
            except OSError:
                return False
            if norm_current in trusted_roots:
                if os.name != "nt" and not _posix_ancestor_dir_is_safe(current):
                    return False
                break
            if os.name == "nt":
                try:
                    if not _windows_ancestor_dir_is_safe(current):
                        return False
                except OSError:
                    return False
            else:
                if not _posix_ancestor_dir_is_safe(current):
                    return False
        current = current.parent
    return True


def _set_private_permissions(path: Path, *, directory: bool) -> None:
    try:
        os.chmod(path, 0o700 if directory else 0o600)
    except OSError:
        if os.name != "nt":
            raise
    if os.name == "nt":
        _set_windows_private_acl(path, directory=directory)


def _permissions_are_private(path: Path, *, directory: bool) -> bool:
    if os.name == "nt":
        try:
            return _windows_owner_and_dacl_are_private(path)
        except OSError:
            return False
    try:
        info = path.stat()
        if hasattr(os, "getuid") and info.st_uid != os.getuid():
            return False
        required_type = stat.S_ISDIR if directory else stat.S_ISREG
        return required_type(info.st_mode) and info.st_mode & 0o077 == 0
    except OSError:
        return False


def _prepare_private_directory(directory: Path) -> None:
    if not _ancestors_are_trusted(directory):
        raise RuntimeError("窗口宿主状态目录的上级祖先目录不可信或存在不安全写权限")
    directory.mkdir(parents=True, exist_ok=True)
    if _is_reparse_or_link(directory) or not directory.is_dir():
        raise RuntimeError("窗口宿主状态目录不是可信普通目录")
    _set_private_permissions(directory, directory=True)
    if not _permissions_are_private(directory, directory=True):
        raise RuntimeError("无法验证窗口宿主状态目录的当前用户私有权限")


def prepare_private_directory(directory: Path) -> None:
    """Create (if needed) and verify a private-ACL, non-reparse directory."""

    _prepare_private_directory(directory)


def create_private_staging_directory(*, prefix: str = "arcgis-pro-mcp-stage-") -> Path:
    """Create a fresh isolated temporary directory hardened with a private ACL."""

    stage_dir = Path(tempfile.mkdtemp(prefix=prefix))
    try:
        _prepare_private_directory(stage_dir)
    except Exception:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise
    return stage_dir


def secure_private_file(path: Path) -> None:
    """Apply and verify private-ACL permissions on an existing regular file."""

    if _is_reparse_or_link(path) or not path.is_file():
        raise RuntimeError("私有暂存文件不是可信普通文件")
    _set_private_permissions(path, directory=False)
    if not _permissions_are_private(path, directory=False):
        raise RuntimeError("无法验证私有暂存文件的当前用户私有权限")


def _stat_identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)


def _trusted_file_stat(path: Path, *, max_bytes: int = MAX_PRIVATE_STATE_BYTES) -> os.stat_result | None:
    """Validate an existing state file and return its pre-open lstat identity."""

    try:
        if not path.parent.is_dir() or _is_reparse_or_link(path.parent):
            return None
        if not _ancestors_are_trusted(path.parent):
            return None
        if not _permissions_are_private(path.parent, directory=True):
            return None
        before = path.lstat()
        if _stat_is_reparse_or_link(path, before) or not stat.S_ISREG(before.st_mode):
            return None
        if before.st_size < 2 or before.st_size > max_bytes:
            return None
        if not _permissions_are_private(path, directory=False):
            return None
        after_acl = path.lstat()
        if (before.st_dev, before.st_ino) != (after_acl.st_dev, after_acl.st_ino):
            return None
        return after_acl
    except OSError:
        return None


def private_file_is_trusted(path: Path, *, max_bytes: int = MAX_PRIVATE_STATE_BYTES) -> bool:
    """Return whether an existing state file satisfies the local trust contract."""

    return _trusted_file_stat(path, max_bytes=max_bytes) is not None


def _read_private_json_with_stat(
    path: Path,
    *,
    max_bytes: int = MAX_PRIVATE_STATE_BYTES,
) -> tuple[dict[str, Any], os.stat_result | None]:
    expected = _trusted_file_stat(path, max_bytes=max_bytes)
    if expected is None:
        return {}, None
    try:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(path, flags)
        try:
            opened = os.fstat(descriptor)
            if not stat.S_ISREG(opened.st_mode):
                return {}, None
            if (expected.st_dev, expected.st_ino) != (opened.st_dev, opened.st_ino):
                return {}, None
            chunks: list[bytes] = []
            remaining = max_bytes + 1
            while remaining > 0:
                chunk = os.read(descriptor, remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
        finally:
            os.close(descriptor)
        if len(raw) < 2 or len(raw) > max_bytes:
            return {}, None
        payload = json.loads(raw.decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}, None
    if not isinstance(payload, dict):
        return {}, None
    return payload, opened


def read_private_json(path: Path, *, max_bytes: int = MAX_PRIVATE_STATE_BYTES) -> dict[str, Any]:
    """Read a trusted, bounded JSON object or return an empty object."""

    payload, _ = _read_private_json_with_stat(path, max_bytes=max_bytes)
    return payload


def _replace_with_retry(
    source: Path,
    destination: Path,
    *,
    attempts: int = _WINDOWS_REPLACE_ATTEMPTS,
    base_delay: float = _WINDOWS_REPLACE_BASE_DELAY_SECONDS,
) -> None:
    total = max(1, int(attempts))
    for attempt in range(total):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if os.name != "nt" or attempt + 1 >= total:
                raise
            time.sleep(base_delay * (attempt + 1))


def write_private_json(path: Path, payload: dict[str, Any], *, temp_tag: str, max_bytes: int = MAX_PRIVATE_STATE_BYTES) -> None:
    """Atomically publish a bounded JSON state object with private permissions."""

    _prepare_private_directory(path.parent)
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > max_bytes:
        raise RuntimeError("窗口宿主状态超过大小限制")
    safe_tag = "".join(ch for ch in str(temp_tag) if ch.isalnum())[:64]
    if not safe_tag:
        raise RuntimeError("窗口宿主临时状态标识无效")
    nonce = secrets.token_hex(6)
    temporary = path.with_name(f".{path.name}.{safe_tag}.{nonce}.tmp")
    descriptor = -1
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        descriptor = os.open(temporary, flags, 0o600)
        with os.fdopen(descriptor, "wb", closefd=True) as stream:
            descriptor = -1
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        _set_private_permissions(temporary, directory=False)
        if not _permissions_are_private(temporary, directory=False):
            raise RuntimeError("无法验证窗口宿主临时状态文件的私有权限")
        _replace_with_retry(temporary, path)
        _set_private_permissions(path, directory=False)
        if not private_file_is_trusted(path, max_bytes=max_bytes):
            raise RuntimeError("无法验证窗口宿主状态文件的当前用户私有权限")
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _delete_verified_windows_file(
    path: Path,
    key: str,
    expected: str,
    *,
    max_bytes: int = MAX_PRIVATE_STATE_BYTES,
) -> None:
    from ctypes import wintypes

    class _FileTime(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class _ByHandleFileInformation(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", _FileTime),
            ("ftLastAccessTime", _FileTime),
            ("ftLastWriteTime", _FileTime),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    class _FileDispositionInfo(ctypes.Structure):
        _fields_ = [("DeleteFile", ctypes.c_ubyte)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(_ByHandleFileInformation),
    ]
    kernel32.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.ReadFile.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    kernel32.ReadFile.restype = wintypes.BOOL
    kernel32.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.SetFileInformationByHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    generic_read = 0x80000000
    delete_access = 0x00010000
    share_all = 0x00000001 | 0x00000002 | 0x00000004
    open_existing = 3
    flag_open_reparse_point = 0x00200000
    invalid_handle = wintypes.HANDLE(-1).value
    file_attr_directory = 0x00000010
    file_attr_reparse = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
    file_disposition_info = 4

    handle = kernel32.CreateFileW(
        str(path),
        generic_read | delete_access,
        share_all,
        None,
        open_existing,
        flag_open_reparse_point,
        None,
    )
    if not handle or handle == invalid_handle:
        return
    try:
        info = _ByHandleFileInformation()
        if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
            return
        if info.dwFileAttributes & (file_attr_directory | file_attr_reparse):
            return
        file_size = (int(info.nFileSizeHigh) << 32) | int(info.nFileSizeLow)
        if file_size < 2 or file_size > max_bytes:
            return
        buf = ctypes.create_string_buffer(max_bytes + 1)
        read_bytes = wintypes.DWORD()
        if not kernel32.ReadFile(handle, buf, max_bytes + 1, ctypes.byref(read_bytes), None):
            return
        if read_bytes.value < 2 or read_bytes.value > max_bytes:
            return
        try:
            payload = json.loads(buf.raw[: read_bytes.value].decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(payload, dict) or payload.get(key) != expected:
            return
        disposition = _FileDispositionInfo(DeleteFile=1)
        kernel32.SetFileInformationByHandle(
            handle,
            file_disposition_info,
            ctypes.byref(disposition),
            ctypes.sizeof(disposition),
        )
    finally:
        kernel32.CloseHandle(handle)


def remove_private_json_if(path: Path, key: str, expected: str) -> None:
    """Remove only a trusted state file whose identity field still matches."""

    payload, verified_stat = _read_private_json_with_stat(path)
    if verified_stat is None or payload.get(key) != expected:
        return
    try:
        before_unlink = path.lstat()
    except OSError:
        return
    if _stat_is_reparse_or_link(path, before_unlink) or not stat.S_ISREG(before_unlink.st_mode):
        return
    if _stat_identity(before_unlink) != _stat_identity(verified_stat):
        return
    if os.name == "nt" and hasattr(ctypes, "WinDLL"):
        try:
            _delete_verified_windows_file(path, key, expected)
        except OSError:
            pass
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
