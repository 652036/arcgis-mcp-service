from __future__ import annotations

import ctypes
import os
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from arcgis_pro_mcp import private_state
from arcgis_pro_mcp.private_state import (
    MAX_PRIVATE_STATE_BYTES,
    create_private_staging_directory,
    default_state_directory,
    prepare_private_directory,
    private_file_is_trusted,
    read_private_json,
    remove_private_json_if,
    write_private_json,
)


def _apply_windows_sddl(path: Path, sddl: str) -> None:
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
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
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(descriptor), None
    ):
        raise OSError(ctypes.get_last_error(), "ConvertStringSecurityDescriptor failed")
    try:
        present = wintypes.BOOL()
        defaulted = wintypes.BOOL()
        dacl = ctypes.c_void_p()
        if not advapi32.GetSecurityDescriptorDacl(
            descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)
        ) or not present.value:
            raise OSError(ctypes.get_last_error(), "GetSecurityDescriptorDacl failed")
        status = advapi32.SetNamedSecurityInfoW(
            str(path),
            1,
            0x00000004 | 0x80000000,
            None,
            None,
            dacl,
            None,
        )
        if status:
            raise OSError(int(status), "SetNamedSecurityInfoW failed")
    finally:
        kernel32.LocalFree(descriptor)


class PrivateStateTests(unittest.TestCase):
    def test_private_state_round_trip_and_identity_bound_removal(self) -> None:
        workspace = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(dir=workspace) as root:
            path = Path(root) / "private" / "state.json"
            payload = {"session_id": "session-a", "token": "secret", "port": 17865}
            write_private_json(path, payload, temp_tag="session-a")
            self.assertTrue(private_file_is_trusted(path))
            self.assertEqual(read_private_json(path), payload)

            remove_private_json_if(path, "session_id", "different")
            self.assertTrue(path.exists())
            remove_private_json_if(path, "session_id", "session-a")
            self.assertFalse(path.exists())

    def test_untrusted_and_oversized_files_fail_closed(self) -> None:
        workspace = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(dir=workspace) as root:
            path = Path(root) / "state.json"
            path.write_bytes(b"x" * (MAX_PRIVATE_STATE_BYTES + 1))
            self.assertEqual(read_private_json(path), {})

    @unittest.skipUnless(os.name == "nt", "Windows DACL ACE verification is Windows-only")
    def test_windows_dacl_ace_validation_rejects_broad_trustees(self) -> None:
        workspace = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(dir=workspace) as root:
            path = Path(root) / "private" / "state.json"
            payload = {"session_id": "session-acl", "token": "secret"}
            write_private_json(path, payload, temp_tag="session-acl")
            sid = private_state._current_windows_sid()

            # Current-user-only protected DACL (matching SDK Add-In DiscoveryFile.cs) passes.
            _apply_windows_sddl(path, f"D:P(A;;FA;;;{sid})")
            self.assertTrue(private_file_is_trusted(path))
            self.assertEqual(read_private_json(path), payload)

            # Protected DACL granting Everyone (WD) read access must fail closed.
            _apply_windows_sddl(path, f"D:P(A;;FA;;;{sid})(A;;FR;;;WD)")
            self.assertFalse(private_file_is_trusted(path))
            self.assertEqual(read_private_json(path), {})

            # Protected DACL granting BUILTIN\Users (BU) must fail closed.
            _apply_windows_sddl(path, f"D:P(A;;FA;;;{sid})(A;;FR;;;BU)")
            self.assertFalse(private_file_is_trusted(path))
            self.assertEqual(read_private_json(path), {})

            # Protected DACL missing current-user allow ACE must fail closed.
            _apply_windows_sddl(path, "D:P(A;;FA;;;SY)")
            self.assertFalse(private_file_is_trusted(path))
            self.assertEqual(read_private_json(path), {})

            # Restore private ACL so TemporaryDirectory cleanup always succeeds.
            _apply_windows_sddl(path, f"D:P(A;;FA;;;{sid})(A;;FA;;;SY)(A;;FA;;;BA)")

    def test_read_private_json_rejects_toctou_inode_swap(self) -> None:
        workspace = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(dir=workspace) as root:
            path = Path(root) / "private" / "state.json"
            write_private_json(path, {"session_id": "s1"}, temp_tag="s1")
            real_fstat = os.fstat

            def swapped_fstat(fd: int) -> SimpleNamespace:
                actual = real_fstat(fd)
                return SimpleNamespace(
                    st_mode=actual.st_mode,
                    st_dev=actual.st_dev,
                    st_ino=actual.st_ino + 1,
                )

            with patch.object(private_state.os, "fstat", side_effect=swapped_fstat):
                self.assertEqual(read_private_json(path), {})

    def test_write_private_json_tolerates_stale_tmp_and_retries_windows_replace(self) -> None:
        workspace = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(dir=workspace) as root:
            path = Path(root) / "private" / "state.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            stale = path.with_name(f".{path.name}.sessiona.tmp")
            stale.write_text("stale", encoding="utf-8")

            real_replace = os.replace
            attempts = {"count": 0}

            def flaky_replace(src: Path, dst: Path) -> None:
                attempts["count"] += 1
                if attempts["count"] <= 2:
                    raise PermissionError("sharing violation")
                real_replace(src, dst)

            is_windows = os.name == "nt"
            with ExitStack() as stack:
                stack.enter_context(patch.object(private_state.os, "replace", side_effect=flaky_replace))
                stack.enter_context(patch.object(private_state.os, "name", "nt"))
                sleep_mock = stack.enter_context(patch.object(private_state.time, "sleep"))
                if not is_windows:
                    stack.enter_context(patch.object(private_state, "_set_windows_private_acl"))
                    stack.enter_context(
                        patch.object(private_state, "_windows_owner_and_dacl_are_private", return_value=True)
                    )
                    stack.enter_context(
                        patch.object(private_state, "_windows_ancestor_dir_is_safe", return_value=True)
                    )
                write_private_json(path, {"session_id": "ok"}, temp_tag="session-a")

            self.assertEqual(attempts["count"], 3)
            self.assertEqual(sleep_mock.call_count, 2)
            self.assertEqual(read_private_json(path), {"session_id": "ok"})

    def test_default_state_directory_supports_and_validates_env_override(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            # Relative, UNC, device, and ambiguous paths must be rejected.
            for bad in (
                "relative/state",
                r"\\server\share\state",
                r"\\?\C:\state",
                str(Path(root) / "bad_dot."),
                str(Path(root) / "bad_space "),
                f"{root};other",
            ):
                with self.subTest(bad=bad), patch.dict(
                    os.environ, {"ARCGIS_PRO_MCP_HOST_STATE_DIR": bad}, clear=False
                ):
                    with self.assertRaises(RuntimeError):
                        default_state_directory()

            # Existing file (not directory) must be rejected.
            file_target = Path(root) / "not-a-dir"
            file_target.write_text("x", encoding="utf-8")
            with patch.dict(
                os.environ, {"ARCGIS_PRO_MCP_HOST_STATE_DIR": str(file_target)}, clear=False
            ):
                with self.assertRaises(RuntimeError):
                    default_state_directory()

            # Existing directory with non-private permissions must be rejected.
            broad_dir = Path(root) / "broad"
            broad_dir.mkdir()
            if os.name == "nt":
                sid = private_state._current_windows_sid()
                _apply_windows_sddl(broad_dir, f"D:P(A;;FA;;;{sid})(A;;FR;;;WD)")
            else:
                os.chmod(broad_dir, 0o755)
            try:
                with patch.dict(
                    os.environ, {"ARCGIS_PRO_MCP_HOST_STATE_DIR": str(broad_dir)}, clear=False
                ):
                    with self.assertRaises(RuntimeError):
                        default_state_directory()
            finally:
                if os.name == "nt":
                    sid = private_state._current_windows_sid()
                    _apply_windows_sddl(broad_dir, f"D:P(A;;FA;;;{sid})(A;;FA;;;SY)(A;;FA;;;BA)")

            # Existing private directory succeeds.
            good_dir = Path(root) / "custom-host-state"
            prepare_private_directory(good_dir)
            with patch.dict(
                os.environ, {"ARCGIS_PRO_MCP_HOST_STATE_DIR": str(good_dir)}, clear=False
            ):
                self.assertEqual(default_state_directory(), good_dir)

            # Not-yet-created directory under trusted parent succeeds.
            pending_dir = good_dir / "child-host-state"
            with patch.dict(
                os.environ, {"ARCGIS_PRO_MCP_HOST_STATE_DIR": str(pending_dir)}, clear=False
            ):
                self.assertEqual(default_state_directory(), pending_dir)

            # Junction/symlink override directory must be rejected.
            alias_dir = Path(root) / "alias-host-state"
            if os.name == "nt":
                subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(alias_dir), str(good_dir)],
                    check=True,
                    capture_output=True,
                )
            else:
                os.symlink(good_dir, alias_dir, target_is_directory=True)
            try:
                with patch.dict(
                    os.environ, {"ARCGIS_PRO_MCP_HOST_STATE_DIR": str(alias_dir)}, clear=False
                ):
                    with self.assertRaises(RuntimeError):
                        default_state_directory()
            finally:
                if os.name == "nt":
                    os.rmdir(alias_dir)
                else:
                    os.unlink(alias_dir)

    @unittest.skipUnless(os.name == "nt", "Windows ancestor DACL verification is Windows-only")
    def test_windows_ancestor_dacl_rejects_broad_writable_ancestor_and_allows_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            ancestor = Path(root) / "shared_ancestor"
            ancestor.mkdir()
            state_path = ancestor / "private" / "state.json"
            payload = {"session_id": "anc-1", "token": "secret"}
            write_private_json(state_path, payload, temp_tag="anc1")
            sid = private_state._current_windows_sid()
            try:
                # Ancestor granting read-execute only to Everyone remains trusted.
                _apply_windows_sddl(
                    ancestor,
                    f"D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;;FRFX;;;WD)",
                )
                self.assertTrue(private_file_is_trusted(state_path))
                self.assertEqual(read_private_json(state_path), payload)

                # Ancestor granting Full/Write to Everyone (WD) or Users (BU) must fail closed.
                for broad_ace in ("(A;;FA;;;WD)", "(A;;FW;;;BU)"):
                    with self.subTest(broad_ace=broad_ace):
                        _apply_windows_sddl(
                            ancestor,
                            f"D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA){broad_ace}",
                        )
                        self.assertFalse(private_file_is_trusted(state_path))
                        self.assertEqual(read_private_json(state_path), {})
                        with self.assertRaises(RuntimeError):
                            write_private_json(state_path, payload, temp_tag="anc2")
            finally:
                _apply_windows_sddl(
                    ancestor,
                    f"D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)",
                )

    def test_untrusted_ancestor_fails_closed_cross_platform_and_temp_staging_works(self) -> None:
        stage_dir = create_private_staging_directory(prefix="test-stage-")
        try:
            state_path = stage_dir / "state.json"
            write_private_json(state_path, {"session_id": "stage-ok"}, temp_tag="stageok")
            self.assertTrue(private_file_is_trusted(state_path))
            with patch.object(private_state, "_ancestors_are_trusted", return_value=False):
                self.assertFalse(private_file_is_trusted(state_path))
                self.assertEqual(read_private_json(state_path), {})
                with self.assertRaises(RuntimeError):
                    write_private_json(state_path, {"session_id": "stage-fail"}, temp_tag="stagefail")
        finally:
            if stage_dir.exists():
                import shutil

                shutil.rmtree(stage_dir, ignore_errors=True)

    def test_remove_private_json_if_aborts_on_replacement_race_and_ignores_missing(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            missing = Path(root) / "private" / "missing.json"
            remove_private_json_if(missing, "session_id", "none")

            path = Path(root) / "private" / "state.json"
            write_private_json(path, {"session_id": "old-session"}, temp_tag="old")
            old_payload, old_stat = private_state._read_private_json_with_stat(path)
            self.assertEqual(old_payload, {"session_id": "old-session"})
            self.assertIsNotNone(old_stat)

            # Simulate another process atomically replacing state.json before unlink runs.
            write_private_json(
                path,
                {"session_id": "new-session", "extra": "longer-payload-changes-size"},
                temp_tag="new",
            )
            with patch.object(
                private_state,
                "_read_private_json_with_stat",
                return_value=(old_payload, old_stat),
            ):
                remove_private_json_if(path, "session_id", "old-session")

            # Replacement file must survive untouched.
            self.assertTrue(path.exists())
            self.assertEqual(read_private_json(path).get("session_id"), "new-session")

            # Removing with the current matching session succeeds cleanly.
            remove_private_json_if(path, "session_id", "new-session")
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
