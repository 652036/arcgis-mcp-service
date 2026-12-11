from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from arcgis_pro_mcp import _gp_common, paths


def _create_dir_alias(alias: Path, target: Path) -> None:
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(alias), str(target)],
            check=True,
            capture_output=True,
        )
    else:
        os.symlink(target, alias, target_is_directory=True)


def _remove_dir_alias(alias: Path) -> None:
    if not os.path.lexists(alias):
        return
    if os.name == "nt":
        os.rmdir(alias)
    else:
        os.unlink(alias)


class ProjectPathValidationTests(unittest.TestCase):
    def test_gp_io_resolves_the_required_output_root_once(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, {"ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root}, clear=True,
        ):
            source = str(Path(root) / "source.shp")
            target = str(Path(root) / "target.shp")
            expected = (os.path.realpath(source), os.path.realpath(target))
            with patch.object(paths.os.path, "realpath", wraps=os.path.realpath) as realpath:
                self.assertEqual(_gp_common.gp_io(source, target), expected)
            self.assertEqual([call.args[0] for call in realpath.call_args_list], [source, root, target])

    def test_gp_output_does_not_create_catalog_directories_inside_gdb(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, {"ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root}, clear=True,
        ):
            geodatabase = Path(root) / "data.GDB"
            geodatabase.mkdir()
            output = geodatabase / "FeatureDataset" / "roads"
            self.assertEqual(
                paths.validate_gp_output_path(str(output), "output"),
                os.path.realpath(str(output)),
            )
            self.assertFalse((geodatabase / "FeatureDataset").exists())

    def test_gp_output_does_not_create_members_below_database_files(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, {"ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root}, clear=True,
        ):
            for suffix in (".geodatabase", ".gpkg", ".sqlite", ".mdb"):
                with self.subTest(suffix=suffix):
                    database = Path(root) / ("data" + suffix)
                    database.touch()
                    output = database / "roads"
                    self.assertEqual(
                        paths.validate_gp_output_path(str(output), "output"),
                        os.path.realpath(str(output)),
                    )
                    self.assertTrue(database.is_file())

    def test_gp_output_blocks_external_connection_members_but_allows_sde_file_itself(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, {"ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root}, clear=True,
        ):
            sde_file = Path(root) / "prod.sde"
            self.assertEqual(
                paths.validate_gp_output_path(str(sde_file), "output"),
                os.path.realpath(str(sde_file)),
            )
            for blocked in (
                sde_file / "dbo.HackTable",
                sde_file / "FeatureDataset" / "dbo.HackFC",
                Path(root) / "PUB.SDE" / "roads",
                Path(root) / "server.ags" / "MapService",
            ):
                with self.subTest(blocked=str(blocked)):
                    with self.assertRaisesRegex(RuntimeError, r"\.sde/\.ags"):
                        paths.validate_gp_output_path(str(blocked), "output")

    def test_gp_output_still_creates_ordinary_parent_directories(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, {"ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root}, clear=True,
        ):
            output = Path(root) / "rasters" / "new" / "result.tif"
            paths.validate_gp_output_path(str(output), "output")
            self.assertTrue(output.parent.is_dir())

    def test_write_gate_is_enabled_by_default_and_can_be_disabled(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(paths.writes_allowed())
            paths.require_allow_write()

        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_WRITE": "0"}, clear=True):
            self.assertFalse(paths.writes_allowed())
            with self.assertRaisesRegex(RuntimeError, "ALLOW_WRITE"):
                paths.require_allow_write()

    def test_other_high_impact_gates_remain_disabled_by_default(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(paths.destructive_allowed())
            self.assertFalse(paths.cim_write_allowed())
            self.assertFalse(paths.publish_allowed())
            self.assertFalse(paths.enterprise_write_allowed())

    def test_path_under_root_is_case_insensitive(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            project_dir = Path(root) / "Projects"
            project_path = project_dir / "Demo.aprx"
            self.assertTrue(paths.path_under_root(str(project_path).upper(), str(project_dir).lower()))

    def test_validate_project_path_uses_project_roots(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            project_path = Path(root) / "demo.aprx"
            project_path.touch()
            with patch.dict(
                os.environ,
                {"ARCGIS_PRO_MCP_PROJECT_ROOTS": root},
                clear=True,
            ):
                self.assertEqual(
                    paths.validate_project_path(str(project_path)),
                    os.path.realpath(str(project_path)),
                )

    def test_validate_project_path_falls_back_to_input_roots(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            project_path = Path(root) / "demo.aprx"
            project_path.touch()
            with patch.dict(
                os.environ,
                {"ARCGIS_PRO_MCP_INPUT_ROOTS": root},
                clear=True,
            ):
                self.assertEqual(
                    paths.validate_project_path(str(project_path)),
                    os.path.realpath(str(project_path)),
                )

    def test_validate_project_path_requires_absolute_path(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "必须为绝对路径"):
                paths.validate_project_path("demo.aprx")

    def test_validate_project_path_accepts_current_token(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(paths.validate_project_path("CURRENT"), "CURRENT")
            self.assertEqual(paths.validate_project_path(" current "), "CURRENT")
            self.assertTrue(paths.is_current_project_token('"CURRENT"'))

    def test_output_name_rejects_path_traversal_and_windows_devices(self) -> None:
        self.assertEqual(paths.validate_output_name("roads.shp", "name"), "roads.shp")
        for value in (
            "../escape",
            r"..\escape",
            r"C:\escape",
            "nested/name",
            "name:stream",
            "NUL",
            "LPT1.txt",
            "trailing.",
        ):
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                paths.validate_output_name(value, "name")

    def test_new_export_output_rejects_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            output = Path(root, "existing.pdf")
            output.write_bytes(b"keep me")
            with patch.dict(
                os.environ,
                {"ARCGIS_PRO_MCP_EXPORT_ROOT": root},
                clear=True,
            ):
                with self.assertRaisesRegex(RuntimeError, "拒绝隐式覆盖"):
                    paths.validate_new_output_in_export_root(str(output), "output_path")
            self.assertEqual(output.read_bytes(), b"keep me")

    def test_export_output_requires_configured_root(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {}, clear=True):
            output = Path(root, "result.pdf")
            with self.assertRaisesRegex(RuntimeError, "需要配置绝对路径"):
                paths.validate_output_in_export_root(str(output), "output_path")

    def test_semicolon_multivalue_and_control_chars_are_rejected_everywhere(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_INPUT_ROOTS": root,
                "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root,
                "ARCGIS_PRO_MCP_EXPORT_ROOT": root,
                "ARCGIS_PRO_MCP_PROJECT_ROOTS": root,
            },
            clear=True,
        ):
            good = Path(root) / "a.shp"
            bad_inputs = [
                rf"{good};C:\Windows\System32\secret.shp",
                f"{good}\x00.shp",
                f"{good}\r\nC:\\evil.shp",
                f"{good}\t.shp",
                f"{good}\x7f.shp",
            ]
            for payload in bad_inputs:
                with self.subTest(payload=payload):
                    self.assertFalse(paths.path_under_root(payload, root))
                    with self.assertRaises(RuntimeError):
                        paths.validate_input_path_optional(payload, "in_features")
                    with self.assertRaises(RuntimeError):
                        paths.validate_gp_output_path(payload, "out_features", create_parent=False)
                    with self.assertRaises(RuntimeError):
                        paths.validate_output_in_export_root(payload, "export_path")
                    with self.assertRaises(RuntimeError):
                        paths.validate_project_path(payload)

            for bad_name in ("a.dbf;b.dbf", "a\x00.dbf", "a\n.dbf", "a\r.dbf", "a\x7f.dbf"):
                with self.subTest(bad_name=bad_name):
                    with self.assertRaises(RuntimeError):
                        paths.validate_output_name(bad_name, "out_name")

            self.assertEqual(paths.validate_project_path("CURRENT:1234"), "CURRENT")
            for bad_current in (r"CURRENT;C:\evil.aprx", "CURRENT\n", "CURRENT:1234;evil", "CURRENT:1234\r"):
                with self.subTest(bad_current=bad_current):
                    with self.assertRaises(RuntimeError):
                        paths.validate_project_path(bad_current)

    def test_ntfs_ads_and_device_paths_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_INPUT_ROOTS": root,
                "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root,
                "ARCGIS_PRO_MCP_EXPORT_ROOT": root,
                "ARCGIS_PRO_MCP_PROJECT_ROOTS": root,
            },
            clear=True,
        ):
            ads_targets = [
                f"{Path(root) / 'file.tif'}:hidden",
                f"{Path(root) / 'file.tif'}::$DATA",
                f"{Path(root) / 'dir:stream' / 'file.shp'}",
                rf"\\?\{Path(root) / 'file.tif'}",
                rf"\\.\{Path(root) / 'file.tif'}",
            ]
            for target in ads_targets:
                with self.subTest(target=target):
                    self.assertFalse(paths.path_under_root(target, root))
                    with self.assertRaises(RuntimeError):
                        paths.validate_input_path_optional(target, "in_path")
                    with self.assertRaises(RuntimeError):
                        paths.validate_gp_output_path(target, "out_path", create_parent=False)
                    with self.assertRaises(RuntimeError):
                        paths.validate_output_in_export_root(target, "export_path")
                    with self.assertRaises(RuntimeError):
                        paths.validate_project_path(target)

    def test_unc_paths_rejected_without_explicit_roots_and_restricted_with_roots(self) -> None:
        unc_targets = [
            r"\\attacker\share\evil.shp",
            "//attacker/share/evil.shp",
        ]
        with patch.dict(os.environ, {}, clear=True):
            for unc in unc_targets:
                with self.subTest(unc=unc):
                    with self.assertRaisesRegex(RuntimeError, "UNC"):
                        paths.validate_input_path_optional(unc, "in_path")
                    with self.assertRaisesRegex(RuntimeError, "UNC"):
                        paths.validate_gp_output_path(unc, "out_path", create_parent=False)
                    with self.assertRaisesRegex(RuntimeError, "UNC"):
                        paths.validate_project_path(unc)

        with patch.dict(
            os.environ,
            {"ARCGIS_PRO_MCP_INPUT_ROOTS": r"\\fileserver\gis_share"},
            clear=True,
        ):
            # Different UNC share must be rejected immediately without network resolution.
            with self.assertRaisesRegex(RuntimeError, "ARCGIS_PRO_MCP_INPUT_ROOTS"):
                paths.validate_input_path_optional(r"\\attacker\share\evil.shp", "in_path")
            with patch("arcgis_pro_mcp.paths.os.path.realpath", side_effect=os.path.normpath):
                allowed = paths.validate_input_path_optional(
                    r"\\fileserver\gis_share\roads.shp", "in_path"
                )
            self.assertEqual(allowed, os.path.normpath(r"\\fileserver\gis_share\roads.shp"))

    def test_gp_output_blocks_junction_or_symlink_alias_into_sde_and_ags(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, {"ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root}, clear=True,
        ):
            for conn_name in ("prod.sde", "server.ags"):
                conn_dir = Path(root) / conn_name
                conn_dir.mkdir()
                alias_dir = Path(root) / f"alias_{conn_name.replace('.', '_')}"
                _create_dir_alias(alias_dir, conn_dir)
                try:
                    with self.subTest(conn_name=conn_name):
                        with self.assertRaisesRegex(RuntimeError, r"\.sde/\.ags"):
                            paths.validate_gp_output_path(
                                str(alias_dir / "dbo.HackTable"),
                                "output",
                                create_parent=False,
                            )
                finally:
                    _remove_dir_alias(alias_dir)

    def test_ambiguous_win32_trailing_dot_and_space_components_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_INPUT_ROOTS": root,
                "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root,
                "ARCGIS_PRO_MCP_EXPORT_ROOT": root,
                "ARCGIS_PRO_MCP_PROJECT_ROOTS": root,
            },
            clear=True,
        ):
            bad_targets = [
                str(Path(root) / "foo.sde." / "dbo.Table"),
                str(Path(root) / "foo.sde."),
                str(Path(root) / "folder " / "roads.shp"),
                str(Path(root) / "folder "),
                f'"{Path(root) / "folder "}"',
                str(Path(root) / "table."),
                str(Path(root) / "..." / "roads.shp"),
            ]
            for target in bad_targets:
                with self.subTest(target=target):
                    self.assertFalse(paths.path_under_root(target, root))
                    with self.assertRaises(RuntimeError):
                        paths.validate_input_path_optional(target, "in_path")
                    with self.assertRaises(RuntimeError):
                        paths.validate_gp_output_path(target, "out_path", create_parent=False)
                    with self.assertRaises(RuntimeError):
                        paths.validate_output_in_export_root(target, "export_path")
                    with self.assertRaises(RuntimeError):
                        paths.validate_project_path(target)

            with self.assertRaises(RuntimeError):
                paths.validate_output_name("folder ", "name")

            # Legitimate dot segments and hidden dot-prefixed folders remain valid.
            hidden_target = Path(root) / ".hidden" / "sub" / ".." / "roads.shp"
            expected = os.path.realpath(str(Path(root) / ".hidden" / "roads.shp"))
            self.assertEqual(
                paths.validate_input_path_optional(str(hidden_target), "in_path"),
                expected,
            )

    def test_validators_return_canonical_realpath_across_aliases_and_posix_unc(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            real_dir = Path(root) / "real_dir"
            real_dir.mkdir()
            alias_dir = Path(root) / "alias_dir"
            _create_dir_alias(alias_dir, real_dir)
            try:
                with patch.dict(
                    os.environ,
                    {
                        "ARCGIS_PRO_MCP_INPUT_ROOTS": root,
                        "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root,
                        "ARCGIS_PRO_MCP_EXPORT_ROOT": root,
                        "ARCGIS_PRO_MCP_PROJECT_ROOTS": root,
                    },
                    clear=True,
                ):
                    alias_file = alias_dir / "item.shp"
                    expected_file = os.path.realpath(str(real_dir / "item.shp"))
                    self.assertEqual(
                        paths.validate_input_path_optional(str(alias_file), "in_path"),
                        expected_file,
                    )
                    self.assertEqual(
                        paths.validate_gp_output_path(str(alias_file), "out_path", create_parent=False),
                        expected_file,
                    )
                    self.assertEqual(
                        paths.validate_output_in_export_root(str(alias_file), "export_path"),
                        expected_file,
                    )
                    self.assertEqual(
                        paths.validate_new_output_in_export_root(str(alias_file), "export_path"),
                        expected_file,
                    )
                    alias_aprx = alias_dir / "demo.aprx"
                    expected_aprx = os.path.realpath(str(real_dir / "demo.aprx"))
                    self.assertEqual(paths.validate_project_path(str(alias_aprx)), expected_aprx)
                    self.assertEqual(paths.validate_project_path("CURRENT"), "CURRENT")
                    self.assertEqual(paths.validate_project_path("CURRENT:4242"), "CURRENT")
            finally:
                _remove_dir_alias(alias_dir)

        # POSIX/Linux CI UNC compatibility (no os.path.realpath call on UNC when os.name != "nt").
        with patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_INPUT_ROOTS": r"\\fileserver\gis_share",
                "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": r"\\fileserver\gis_share",
            },
            clear=True,
        ), patch.object(paths.os, "name", "posix"):
            allowed = paths.validate_input_path_optional(
                r"\\fileserver\gis_share\sub\..\roads.shp", "in_path"
            )
            self.assertEqual(allowed, r"\\fileserver\gis_share\roads.shp")
            with self.assertRaisesRegex(RuntimeError, r"\.sde/\.ags"):
                paths.validate_gp_output_path(
                    r"\\fileserver\gis_share\prod.sde\dbo.HackTable",
                    "out_path",
                    create_parent=False,
                )

    def test_realpath_cache_hits_and_invalidates_on_symlink_file_creation_and_env_change(self) -> None:
        paths.clear_path_cache()
        with tempfile.TemporaryDirectory() as raw_root, tempfile.TemporaryDirectory() as raw_outside:
            root = Path(raw_root)
            outside = Path(raw_outside)
            dir_a = root / "dir_a"
            dir_b = root / "dir_b"
            dir_a.mkdir()
            dir_b.mkdir()
            file_a = dir_a / "roads.shp"
            file_a.touch()

            with patch.dict(
                os.environ,
                {"ARCGIS_PRO_MCP_INPUT_ROOTS": str(root)},
                clear=True,
            ):
                # 1. Repeated calls under the same root reuse cached realpath results.
                with patch.object(paths.os.path, "realpath", wraps=os.path.realpath) as realpath:
                    first = paths.validate_input_path_optional(str(file_a), "in_path")
                    second = paths.validate_input_path_optional(str(file_a), "in_path")
                    third = paths.validate_input_path_optional(str(dir_b / "future.shp"), "in_path")
                self.assertEqual(first, os.path.realpath(str(file_a)))
                self.assertEqual(second, first)
                self.assertEqual(third, os.path.realpath(str(dir_b / "future.shp")))
                # root, file_a, and dir_b/future.shp are each resolved once (not repeated on 2nd/3rd calls).
                self.assertEqual(
                    [call.args[0] for call in realpath.call_args_list],
                    [str(root), str(file_a), str(dir_b / "future.shp")],
                )

                # 2. Creating a previously non-existent directory alias under dir_b invalidates the cached path.
                future_alias = dir_b / "future_dir"
                future_item = future_alias / "future.shp"
                third_alias = paths.validate_input_path_optional(str(future_item), "in_path")
                self.assertEqual(third_alias, os.path.realpath(str(future_item)))
                _create_dir_alias(future_alias, outside)
                try:
                    with self.assertRaisesRegex(RuntimeError, "ARCGIS_PRO_MCP_INPUT_ROOTS"):
                        paths.validate_input_path_optional(str(future_item), "in_path")
                finally:
                    _remove_dir_alias(future_alias)

                # 3. Retargeting a directory symlink immediately invalidates the cached realpath.
                alias = root / "alias"
                _create_dir_alias(alias, dir_a)
                try:
                    resolved_a = paths.validate_input_path_optional(str(alias / "roads.shp"), "in_path")
                    self.assertEqual(resolved_a, os.path.realpath(str(dir_a / "roads.shp")))
                    _remove_dir_alias(alias)
                    _create_dir_alias(alias, outside)
                    with self.assertRaisesRegex(RuntimeError, "ARCGIS_PRO_MCP_INPUT_ROOTS"):
                        paths.validate_input_path_optional(str(alias / "roads.shp"), "in_path")
                finally:
                    _remove_dir_alias(alias)

            # 4. Changing configured root env var immediately reflects the new root.
            with patch.dict(
                os.environ,
                {"ARCGIS_PRO_MCP_INPUT_ROOTS": str(outside)},
                clear=True,
            ):
                with self.assertRaisesRegex(RuntimeError, "ARCGIS_PRO_MCP_INPUT_ROOTS"):
                    paths.validate_input_path_optional(str(file_a), "in_path")

        # 5. Cache size stays bounded by _REALPATH_CACHE_MAXSIZE.
        paths.clear_path_cache()
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            for idx in range(paths._REALPATH_CACHE_MAXSIZE + 25):
                paths._cached_realpath(str(root / f"item_{idx}.shp"))
            self.assertLessEqual(len(paths._REALPATH_CACHE), paths._REALPATH_CACHE_MAXSIZE)

    def test_realpath_cache_handles_short_paths_and_skips_reparse_points(self) -> None:
        paths.clear_path_cache()
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            file_a = root / "roads.shp"
            file_a.touch()

            real_realpath = os.path.realpath
            real_root = real_realpath(raw_root)

            def _short_path_realpath(p: str) -> str:
                return real_realpath(p).replace(real_root, real_root + "_LONGNAME")

            # Simulated Windows 8.3 short-path expansion (no symlinks/reparse points, same drive) is cached.
            with patch.dict(
                os.environ,
                {"ARCGIS_PRO_MCP_INPUT_ROOTS": str(root)},
                clear=True,
            ), patch.object(paths.os.path, "realpath", side_effect=_short_path_realpath) as rp:
                first = paths.validate_input_path_optional(str(file_a), "in_path")
                second = paths.validate_input_path_optional(str(file_a), "in_path")
            self.assertEqual(first, second)
            self.assertEqual([call.args[0] for call in rp.call_args_list], [str(root), str(file_a)])

            # Non-symlink reparse point (e.g. Windows junction) is never cached.
            paths.clear_path_cache()
            with patch.dict(
                os.environ,
                {"ARCGIS_PRO_MCP_INPUT_ROOTS": str(root)},
                clear=True,
            ), patch.object(paths, "_is_reparse_point_stat", return_value=True), patch.object(
                paths.os.path, "realpath", side_effect=_short_path_realpath
            ) as rp_junction:
                paths.validate_input_path_optional(str(file_a), "in_path")
                paths.validate_input_path_optional(str(file_a), "in_path")
            self.assertEqual(len(rp_junction.call_args_list), 4)
