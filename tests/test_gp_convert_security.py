from __future__ import annotations

import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from arcgis_pro_mcp import gp_convert


class _FakeArcpy:
    def __init__(self, *, existing: set[str] | None = None, validated_name: str | None = None) -> None:
        self.table_to_table = MagicMock(return_value=SimpleNamespace(getOutput=lambda _i: ""))
        self.conversion = SimpleNamespace(TableToTable=self.table_to_table)
        self.env_calls: list[dict[str, object]] = []
        self.existing = {os.path.normcase(os.path.realpath(p)) for p in (existing or set())}
        self._validated_name = validated_name

    def Exists(self, path: str) -> bool:
        return os.path.normcase(os.path.realpath(path)) in self.existing

    def ValidateTableName(self, name: str, _workspace: str) -> str:
        return self._validated_name if self._validated_name is not None else name

    @contextmanager
    def EnvManager(self, **kwargs: object):
        self.env_calls.append(kwargs)
        yield


class GpConvertSecurityTests(unittest.TestCase):
    def _env(self, root: str) -> dict[str, str]:
        return {
            "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
            "ARCGIS_PRO_MCP_INPUT_ROOTS": root,
            "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root,
        }

    def test_table_to_table_rejects_traversal_absolute_semicolon_and_sde_before_arcpy(self) -> None:
        arcpy = _FakeArcpy()
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, self._env(root), clear=True):
            in_rows = str(Path(root) / "input.dbf")
            out_dir = str(Path(root) / "out")
            bad_names = [
                r"..\..\outside.dbf",
                "../outside.dbf",
                r"C:\outside\evil.dbf",
                "/outside/evil.dbf",
                "sub/nested.dbf",
                r"sub\nested.dbf",
                "good.dbf;C:\\evil\\b.dbf",
                "good.dbf:ads",
                "bad\n.dbf",
                "bad\x00.dbf",
                "NUL",
                "   ",
            ]
            for bad_name in bad_names:
                with self.subTest(out_name=bad_name):
                    with self.assertRaises(RuntimeError):
                        gp_convert.run_table_to_table(arcpy, in_rows, out_dir, bad_name)

            # Writing into an .sde connection container via out_path + out_name must also fail before ArcPy.
            with self.assertRaisesRegex(RuntimeError, r"\.sde/\.ags"):
                gp_convert.run_table_to_table(
                    arcpy,
                    in_rows,
                    str(Path(root) / "prod.sde"),
                    "dbo_HackTable",
                )

            # Semicolon injection in input/output paths must also fail before ArcPy.
            with self.assertRaises(RuntimeError):
                gp_convert.run_table_to_table(
                    arcpy,
                    rf"{in_rows};C:\Windows\System32\secret.dbf",
                    out_dir,
                    "ok.dbf",
                )
            with self.assertRaises(RuntimeError):
                gp_convert.run_table_to_table(
                    arcpy,
                    in_rows,
                    rf"{out_dir};C:\evil",
                    "ok.dbf",
                )
        arcpy.table_to_table.assert_not_called()

    def test_import_csv_to_table_rejects_traversal_absolute_and_semicolon_before_arcpy(self) -> None:
        arcpy = _FakeArcpy()
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, self._env(root), clear=True):
            in_csv = str(Path(root) / "records.csv")
            out_dir = str(Path(root) / "out")
            for bad_name in (
                r"..\outside.dbf",
                r"..\..\outside.dbf",
                r"C:\evil\outside.dbf",
                "good.dbf;evil.dbf",
                "records:stream.dbf",
                "bad\r\n.dbf",
            ):
                with self.subTest(out_name=bad_name):
                    with self.assertRaises(RuntimeError):
                        gp_convert.run_import_csv_to_table(arcpy, in_csv, out_dir, bad_name)
        arcpy.table_to_table.assert_not_called()

    def test_valid_table_to_table_and_import_csv_succeed_with_overwrite_disabled(self) -> None:
        arcpy = _FakeArcpy()
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, self._env(root), clear=True):
            real_root = Path(root).resolve()
            in_rows = str(real_root / "input.dbf")
            in_csv = str(real_root / "records.csv")
            out_dir = str(real_root / "out")

            result1 = gp_convert.run_table_to_table(arcpy, in_rows, out_dir, "copied.dbf")
            result2 = gp_convert.run_import_csv_to_table(arcpy, in_csv, out_dir, "imported")

            self.assertEqual(result1, os.path.realpath(os.path.join(out_dir, "copied.dbf")))
            self.assertEqual(result2, os.path.realpath(os.path.join(out_dir, "imported.dbf")))
            self.assertEqual(arcpy.table_to_table.call_count, 2)
            self.assertEqual(arcpy.env_calls, [{"overwriteOutput": False}, {"overwriteOutput": False}])
            arcpy.table_to_table.assert_any_call(
                os.path.realpath(in_rows), os.path.realpath(out_dir), "copied.dbf"
            )
            arcpy.table_to_table.assert_any_call(
                os.path.realpath(in_csv), os.path.realpath(out_dir), "imported"
            )

    def test_table_to_table_and_import_csv_refuse_existing_target_including_default_dbf(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, self._env(root), clear=True):
            real_root = Path(root).resolve()
            in_rows = str(real_root / "input.dbf")
            in_csv = str(real_root / "records.csv")
            out_dir = real_root / "out"
            out_dir.mkdir()
            existing_dbf = out_dir / "taken.dbf"
            existing_dbf.write_bytes(b"dbf")
            normalized_dbf = out_dir / "bad_name.dbf"
            normalized_dbf.write_bytes(b"dbf")

            arcpy = _FakeArcpy()
            with self.assertRaisesRegex(RuntimeError, "拒绝覆盖"):
                gp_convert.run_table_to_table(arcpy, in_rows, str(out_dir), "taken")
            with self.assertRaisesRegex(RuntimeError, "拒绝覆盖"):
                gp_convert.run_import_csv_to_table(arcpy, in_csv, str(out_dir), "taken.dbf")

            arcpy_norm = _FakeArcpy(validated_name="bad_name")
            with self.assertRaisesRegex(RuntimeError, "拒绝覆盖"):
                gp_convert.run_table_to_table(arcpy_norm, in_rows, str(out_dir), "bad-name")

            arcpy_no_env = SimpleNamespace(conversion=SimpleNamespace(TableToTable=MagicMock()))
            with self.assertRaisesRegex(RuntimeError, "EnvManager"):
                gp_convert.run_table_to_table(arcpy_no_env, in_rows, str(out_dir), "fresh.dbf")
            arcpy.table_to_table.assert_not_called()
            arcpy_norm.table_to_table.assert_not_called()
            arcpy_no_env.conversion.TableToTable.assert_not_called()


if __name__ == "__main__":
    unittest.main()
