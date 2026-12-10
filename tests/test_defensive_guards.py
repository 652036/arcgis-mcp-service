from __future__ import annotations

import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from arcgis_pro_mcp import (
    _gp_common,
    arcade,
    data_integrity,
    gp_analysis,
    gp_convert,
    gp_create,
    gp_raster,
    gp_stats,
    gp_write,
    live_analysis,
    paths,
    project_io,
    raster_runtime,
    utility_network,
)


class _RecordingArcpy:
    def __init__(self, existing: set[str] | None = None) -> None:
        self.existing: set[str] = {os.path.normpath(p) for p in (existing or set())}
        self.env_calls: list[dict[str, object]] = []
        self.calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []
        self.analysis = self._ns("analysis")
        self.management = self._ns("management")
        self.conversion = self._ns("conversion")
        self.cartography = self._ns("cartography")
        self.ddd = self._ns("ddd")
        self.sa = self._ns("sa")
        self.stats = self._ns("stats")

    def _ns(self, prefix: str) -> SimpleNamespace:
        parent = self

        class _NS:
            def __getattr__(self, name: str):
                def _call(*args: object, **kwargs: object):
                    parent.calls.append((f"{prefix}.{name}", args, kwargs))
                    saved = SimpleNamespace(
                        save=lambda out: parent.existing.add(os.path.normpath(str(out))),
                        getOutput=lambda _i: "",
                    )
                    return saved

                return _call

        return _NS()  # type: ignore[return-value]

    @contextmanager
    def EnvManager(self, **kwargs: object):
        self.env_calls.append(dict(kwargs))
        yield

    def Exists(self, path: str) -> bool:
        return os.path.normpath(str(path)) in self.existing

    def SpatialReference(self, wkid: int) -> str:
        return f"SR:{wkid}"

    def GetMessageCount(self) -> int:
        return 0

    def GetMessage(self, _index: int) -> str:
        return ""

    def CheckExtension(self, _name: str) -> str:
        return "CheckedOut"


class OverwritePolicyTests(unittest.TestCase):
    def _env(self, root: str) -> dict[str, str]:
        return {
            "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
            "ARCGIS_PRO_MCP_INPUT_ROOTS": root,
            "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root,
        }

    def test_overwrite_disabled_requires_env_manager(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "EnvManager"):
            with _gp_common.overwrite_disabled(SimpleNamespace()):
                pass

    def test_gp_convert_enforces_non_overwrite_and_env_manager(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = os.path.realpath(raw_root)
            in_xlsx = str(Path(root, "book.xlsx"))
            in_kml = str(Path(root, "places.kml"))
            in_fc = str(Path(root, "roads.shp"))
            out_tbl = str(Path(root, "out.dbf"))
            out_dir = str(Path(root, "exports"))
            Path(out_dir).mkdir()
            Path(in_xlsx).touch()
            Path(in_kml).touch()
            Path(in_fc).touch()

            with patch.dict(os.environ, self._env(root), clear=True):
                arcpy = _RecordingArcpy()
                gp_convert.run_excel_to_table(arcpy, in_xlsx, out_tbl)
                self.assertEqual(arcpy.env_calls[-1], {"overwriteOutput": False})

                Path(out_tbl).touch()
                with self.assertRaisesRegex(RuntimeError, "已存在"):
                    gp_convert.run_excel_to_table(arcpy, in_xlsx, out_tbl)

                # KMLToLayer checks derived .gdb and .lyrx targets inside existing output_folder
                Path(out_dir, "places.lyrx").touch()
                with self.assertRaisesRegex(RuntimeError, "已存在"):
                    gp_convert.run_kml_to_layer(arcpy, in_kml, out_dir)

                # FeatureClassToShapefile checks derived .shp target inside existing output_folder
                Path(out_dir, "roads.shp").touch()
                with self.assertRaisesRegex(RuntimeError, "已存在"):
                    gp_convert.run_feature_class_to_shapefile(arcpy, [in_fc], out_dir)

    def test_gp_write_analysis_create_raster_stats_enforce_overwrite_policy(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = os.path.realpath(raw_root)
            src = str(Path(root, "in.shp"))
            src2 = str(Path(root, "clip.shp"))
            ras = str(Path(root, "dem.tif"))
            Path(src).touch()
            Path(src2).touch()
            Path(ras).touch()
            existing_out = str(Path(root, "exists.shp"))
            Path(existing_out).touch()
            existing_ras = str(Path(root, "exists.tif"))
            Path(existing_ras).touch()
            fresh_out = str(Path(root, "fresh.shp"))
            fresh_ras = str(Path(root, "fresh.tif"))
            gdb = str(Path(root, "out.gdb"))
            Path(gdb).mkdir()

            with patch.dict(os.environ, self._env(root), clear=True):
                arcpy = _RecordingArcpy(existing={src, src2, ras})

                # gp_write
                gp_write.run_buffer(arcpy, src, fresh_out, "10 Meters")
                self.assertEqual(arcpy.env_calls[-1], {"overwriteOutput": False})
                with self.assertRaisesRegex(RuntimeError, "已存在"):
                    gp_write.run_clip(arcpy, src, src2, existing_out)

                # gp_analysis
                gp_analysis.run_split_by_attributes(arcpy, src, gdb, ["TYPE"])
                self.assertEqual(arcpy.env_calls[-1], {"overwriteOutput": False})
                with self.assertRaisesRegex(RuntimeError, "已存在"):
                    gp_analysis.run_identity(arcpy, src, src2, existing_out)

                # gp_create
                Path(gdb, "existing_fc").touch()
                with self.assertRaisesRegex(RuntimeError, "已存在"):
                    gp_create.run_create_feature_class(arcpy, gdb, "existing_fc", "POINT")
                gp_create.run_create_table(arcpy, gdb, "new_tbl")
                self.assertEqual(arcpy.env_calls[-1], {"overwriteOutput": False})

                # gp_raster & raster_runtime
                gp_raster.run_slope(arcpy, ras, fresh_ras)
                self.assertEqual(arcpy.env_calls[-1], {"overwriteOutput": False})
                with self.assertRaisesRegex(RuntimeError, "已存在"):
                    gp_raster.run_nibble(arcpy, ras, ras, existing_ras)
                with self.assertRaisesRegex(RuntimeError, "已存在"):
                    gp_raster.run_mosaic_to_new_raster(arcpy, [ras], root, "exists.tif")
                with self.assertRaisesRegex(RuntimeError, "已存在"):
                    raster_runtime.run_fill(arcpy, ras, existing_ras)

                # gp_stats
                with self.assertRaisesRegex(RuntimeError, "已存在"):
                    gp_stats.run_hot_spots(arcpy, src, "VAL", existing_out)
                with self.assertRaisesRegex(RuntimeError, "已存在"):
                    gp_stats.run_ordinary_least_squares(
                        arcpy, src, "ID", fresh_out, "Y", ["X"], coefficient_output_table=existing_out
                    )
                with self.assertRaisesRegex(RuntimeError, "已存在"):
                    gp_stats.run_create_random_points(arcpy, gdb, "existing_fc", 10)


class WriteGateConsistencyTests(unittest.TestCase):
    def test_exports_and_reports_require_allow_write(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = os.path.realpath(raw_root)
            dataset = str(Path(root, "data.gdb", "assets"))
            env = {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "0",
                "ARCGIS_PRO_MCP_INPUT_ROOTS": root,
                "ARCGIS_PRO_MCP_EXPORT_ROOT": root,
                "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root,
            }
            arcpy = _RecordingArcpy(existing={dataset})
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(RuntimeError, "ALLOW_WRITE"):
                    project_io.export_mapx(SimpleNamespace(exportToMAPX=MagicMock()), str(Path(root, "m.mapx")))
                with self.assertRaisesRegex(RuntimeError, "ALLOW_WRITE"):
                    data_integrity.export_attribute_rules(arcpy, dataset, str(Path(root, "rules.csv")))
                with self.assertRaisesRegex(RuntimeError, "ALLOW_WRITE"):
                    data_integrity.export_contingent_values(
                        arcpy, dataset, str(Path(root, "g.csv")), str(Path(root, "v.csv"))
                    )
                with self.assertRaisesRegex(RuntimeError, "ALLOW_WRITE"):
                    utility_network.export_subnetwork(
                        arcpy, dataset, "Electric", "Medium", "Sub1", str(Path(root, "sub.json"))
                    )
                with self.assertRaisesRegex(RuntimeError, "ALLOW_WRITE"):
                    gp_stats.run_spatial_autocorrelation(arcpy, dataset, "VAL", generate_report=True)
                with self.assertRaisesRegex(RuntimeError, "ALLOW_WRITE"):
                    gp_stats.run_average_nearest_neighbor(arcpy, dataset, generate_report=True)

                # Read-only diagnostic calls without report generation still succeed
                gp_stats.run_spatial_autocorrelation(arcpy, dataset, "VAL", generate_report=False)
                gp_stats.run_average_nearest_neighbor(arcpy, dataset, generate_report=False)


class AttributeRuleExpressionValidationTests(unittest.TestCase):
    def test_valid_and_invalid_attribute_rule_expressions(self) -> None:
        for expr in (
            "$feature.PRESSURE > 0",
            "return $feature.SOURCE;",
            "return $feature.PRESSURE > 0;",
            "return IIf($feature.A > 0, Upper($feature.NAME), 'NONE');",
            "return 1;",
        ):
            self.assertEqual(arcade.validate_safe_attribute_rule_expression(expr), expr)

        for bad in (
            "var x = 1; return x;",
            "return FeatureSetByPortalItem(Portal('https://example.com'), 'id', 0);",
            "return $feature.A; return $feature.B;",
            "for (var i = 0; i < 3; i++) { return i; }",
            "return $feature.A\x00;",
        ):
            with self.subTest(expr=bad), self.assertRaises(RuntimeError):
                arcade.validate_safe_attribute_rule_expression(bad)

    def test_import_attribute_rules_validates_script_expression_column(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = os.path.realpath(raw_root)
            dataset = str(Path(root, "data.gdb", "assets"))
            rules_csv = Path(root, "rules.csv")
            env = {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE": "1",
                "ARCGIS_PRO_MCP_INPUT_ROOTS": root,
            }
            arcpy = SimpleNamespace(
                Exists=lambda p: os.path.normpath(p) == os.path.normpath(dataset),
                TestSchemaLock=lambda _p: True,
                Describe=lambda _p: SimpleNamespace(attributeRules=[]),
                management=SimpleNamespace(ImportAttributeRules=MagicMock()),
            )
            for header in ("SCRIPTEXPRESSION", "SCRIPT_EXPRESSION"):
                with self.subTest(header=header), patch.dict(os.environ, env, clear=True):
                    rules_csv.write_text(f"NAME,{header}\nGoodRule,return $feature.PRESSURE > 0;\n", encoding="utf-8")
                    self.assertEqual(data_integrity._csv_rule_names([str(rules_csv)]), ["GoodRule"])

                    rules_csv.write_text(f"NAME,{header}\nBadRule,var x = 1; return x;\n", encoding="utf-8")
                    with self.assertRaisesRegex(RuntimeError, "仅允许单一 Arcade 表达式"):
                        data_integrity.import_attribute_rules(
                            arcpy,
                            dataset,
                            [str(rules_csv)],
                            ["BadRule"],
                            expected_dataset=dataset,
                            confirmation=data_integrity.SCHEMA_MUTATION_CONFIRMATION,
                        )
            arcpy.management.ImportAttributeRules.assert_not_called()


class PathPolicyConsistencyTests(unittest.TestCase):
    def test_is_probably_path_covers_drive_relative_and_gis_suffixes(self) -> None:
        for sample in ("C:relative.shp", "layer.gpkg", "store.geodatabase", "coord.prj", "map.mapx", "cloud.lasd"):
            self.assertTrue(paths.is_probably_path(sample), sample)
        self.assertFalse(paths.is_probably_path("MAXOF"))
        self.assertFalse(paths.is_probably_path("4326"))

    def test_gp_stats_extent_and_out_name_validation(self) -> None:
        with tempfile.TemporaryDirectory() as raw_in, tempfile.TemporaryDirectory() as raw_out:
            in_root = os.path.realpath(raw_in)
            out_root = os.path.realpath(raw_out)
            outside = os.path.realpath(tempfile.gettempdir())
            arcpy = _RecordingArcpy()
            env = {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_INPUT_ROOTS": in_root,
                "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": out_root,
            }
            with patch.dict(os.environ, env, clear=True):
                # Valid numeric extent
                gp_stats.run_generate_tessellation(arcpy, str(Path(out_root, "hex1.shp")), "0 0 100 100")
                # Valid dataset path under INPUT_ROOTS
                ext_fc = str(Path(in_root, "boundary.shp"))
                gp_stats.run_generate_tessellation(arcpy, str(Path(out_root, "hex2.shp")), ext_fc)
                # Outside INPUT_ROOTS rejected
                with self.assertRaises(RuntimeError):
                    gp_stats.run_generate_tessellation(
                        arcpy, str(Path(out_root, "hex3.shp")), str(Path(outside, "other.shp"))
                    )
                # Semicolon rejected
                with self.assertRaises(RuntimeError):
                    gp_stats.run_generate_tessellation(
                        arcpy, str(Path(out_root, "hex4.shp")), f"{ext_fc};extra"
                    )
                # Invalid out_name in run_create_random_points rejected
                with self.assertRaises(RuntimeError):
                    gp_stats.run_create_random_points(arcpy, out_root, "CON", 5)

    def test_live_analysis_optional_path_scalars_and_environment(self) -> None:
        with tempfile.TemporaryDirectory() as raw_in, tempfile.TemporaryDirectory() as raw_out:
            in_root = os.path.realpath(raw_in)
            out_root = os.path.realpath(raw_out)
            env = {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_INPUT_ROOTS": in_root,
                "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": out_root,
            }
            wkt = 'GEOGCS["GCS_WGS_1984",DATUM["D_WGS_1984",SPHEROID["WGS_1984",6378137.0,298.257223563]]]'
            with patch.dict(os.environ, env, clear=True):
                # Valid WKT and numeric values pass
                self.assertEqual(
                    live_analysis._sanitize_scalar_parameter("out_coor_system", wkt, allow_optional_input_path=True),
                    wkt,
                )
                validated = live_analysis._validated_environment({"outputCoordinateSystem": wkt, "cellSize": "10"})
                self.assertEqual(validated["outputCoordinateSystem"], wkt)

                # Semicolon, drive-relative, outside-root paths, and dicts are rejected
                for bad in ("C:secret.prj", f"{in_root}/a.prj;{in_root}/b.prj", "/etc/passwd"):
                    with self.subTest(bad=bad), self.assertRaises(RuntimeError):
                        live_analysis._sanitize_scalar_parameter(
                            "out_coor_system", bad, allow_optional_input_path=True
                        )
                    with self.subTest(env_bad=bad), self.assertRaises(RuntimeError):
                        live_analysis._validated_environment({"extent": bad})
                with self.assertRaises(RuntimeError):
                    live_analysis._validated_environment({"extent": {"layer": "Roads"}})


if __name__ == "__main__":
    unittest.main()
