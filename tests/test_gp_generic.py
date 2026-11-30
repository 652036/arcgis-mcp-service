from __future__ import annotations

import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from arcgis_pro_mcp import gp_generic


class _FakeResult:
    messageCount = 1

    def getMessage(self, index: int) -> str:
        return f"message-{index}; token=must-not-leak"


class _FakeManagement:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def CopyFeatures(self, **kwargs: object) -> _FakeResult:
        self.calls.append(kwargs)
        return _FakeResult()

    def Buffer(self, **kwargs: object) -> _FakeResult:
        self.calls.append(kwargs)
        return _FakeResult()

    def BuildPyramids(self, **kwargs: object) -> _FakeResult:
        self.calls.append(kwargs)
        return _FakeResult()


class _FakeArcpy:
    def __init__(self) -> None:
        self.management = _FakeManagement()
        self.CopyFeatures_management = self.management.CopyFeatures
        self.Buffer_analysis = self.management.Buffer
        self.BuildPyramids_management = self.management.BuildPyramids
        self.env_calls: list[dict[str, object]] = []
        self.existing: set[str] = set()

    def ListTools(self) -> list[str]:
        return ["CopyFeatures_management", "Buffer_analysis", "BuildPyramids_management"]

    def GetParameterInfo(self, name: str) -> list[SimpleNamespace]:
        inputs = ["in_features", "in_raster_dataset", "out_path", "out_name", "password"]
        return [SimpleNamespace(name=key, parameterType="Optional", direction="Input") for key in inputs] + [
            SimpleNamespace(name="out_feature_class", parameterType="Required", direction="Output")
        ]

    def Exists(self, path: str) -> bool:
        return path in self.existing

    @contextmanager
    def EnvManager(self, **kwargs: object):
        self.env_calls.append(kwargs)
        yield


class GenericGPTests(unittest.TestCase):
    def test_model_xpath_is_literal_but_model_files_remain_root_checked(self) -> None:
        arcpy = _FakeArcpy()
        native = MagicMock(return_value=_FakeResult())
        arcpy.GASetModelParameter_ga = native
        arcpy.ListTools = lambda: ["GASetModelParameter_ga"]
        arcpy.GetParameterInfo = lambda _name: [
            SimpleNamespace(name=name, parameterType="Required", direction=direction)
            for name, direction in (
                ("in_ga_model_source", "Input"), ("model_param_xpath", "Input"),
                ("in_param_value", "Input"), ("out_ga_model", "Output"),
            )
        ]
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside, patch.dict(
            os.environ, {"ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root, "ARCGIS_PRO_MCP_INPUT_ROOTS": root},
            clear=True,
        ):
            params = {
                "in_ga_model_source": str(Path(root) / "source.xml"),
                "model_param_xpath": "/model[@name='IDW']/value[@name='Power']",
                "in_param_value": "2", "out_ga_model": str(Path(root) / "result.xml"),
            }
            gp_generic.run_tool(arcpy, "ga.GASetModelParameter", params)
            self.assertEqual(native.call_args.kwargs["model_param_xpath"], params["model_param_xpath"])
            params["in_ga_model_source"] = str(Path(outside) / "source.xml")
            with self.assertRaises(RuntimeError):
                gp_generic.run_tool(arcpy, "GASetModelParameter_ga", params)
        self.assertEqual(native.call_count, 1)

    def test_generic_gp_can_be_explicitly_disabled(self) -> None:
        arcpy = _FakeArcpy()
        for value in ("0", "false", "NO", "off", "", "invalid"):
            with self.subTest(value=value), patch.dict(
                os.environ, {"ARCGIS_PRO_MCP_ENABLE_GENERIC_GP": value}, clear=True
            ):
                with self.assertRaisesRegex(RuntimeError, "通用 GP 已禁用"):
                    gp_generic.run_tool(arcpy, "management.CopyFeatures", {})
        self.assertEqual(arcpy.management.calls, [])

    def test_generic_gp_is_enabled_by_default_without_allowlist(self) -> None:
        arcpy = _FakeArcpy()
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, {"ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root}, clear=True
        ):
            self.assertTrue(gp_generic.generic_gp_enabled())
            for name in ("management.CopyFeatures", "CopyFeatures_management", "analysis.buffer"):
                gp_generic.run_tool(arcpy, name, {"out_feature_class": str(Path(root) / "result.shp")})
        self.assertEqual(len(arcpy.management.calls), 3)

    def test_legacy_allowlist_does_not_restrict_native_tool_names(self) -> None:
        arcpy = _FakeArcpy()
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {
            "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root,
            "ARCGIS_PRO_MCP_GENERIC_GP_ALLOWLIST": "unrelated.Tool",
        }, clear=True):
            gp_generic.run_tool(arcpy, "management.CopyFeatures", {
                "out_feature_class": str(Path(root) / "result.shp"),
            })
            self.assertEqual(gp_generic.generic_gp_allowlist(), [])
        self.assertEqual(len(arcpy.management.calls), 1)

    def test_only_registered_gp_tools_can_be_called(self) -> None:
        arcpy = _FakeArcpy()
        arcpy.management.Unregistered = MagicMock()
        arcpy.GetInstallInfo = MagicMock()
        for name in ("management.Unregistered", "GetInstallInfo", "os.system", "missing.Tool"):
            with self.subTest(name=name), patch.dict(os.environ, {}, clear=True):
                with self.assertRaisesRegex(RuntimeError, "未找到已注册的原生 GP 工具"):
                    gp_generic.run_tool(arcpy, name, {})
        arcpy.management.Unregistered.assert_not_called()
        arcpy.GetInstallInfo.assert_not_called()

    def test_missing_catalog_and_noncallable_tool_fail_before_execution(self) -> None:
        arcpy = _FakeArcpy()
        with patch.dict(os.environ, {}, clear=True), patch.object(arcpy, "ListTools", None):
            with self.assertRaisesRegex(RuntimeError, "缺少 ListTools"):
                gp_generic.run_tool(arcpy, "management.CopyFeatures", {})
        with patch.dict(os.environ, {}, clear=True), patch.object(arcpy, "CopyFeatures_management", None):
            with self.assertRaisesRegex(RuntimeError, "不可调用"):
                gp_generic.run_tool(arcpy, "management.CopyFeatures", {})
        self.assertEqual(arcpy.management.calls, [])

    def test_generic_gp_still_respects_read_only_deployment(self) -> None:
        arcpy = _FakeArcpy()
        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_WRITE": "0"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "ARCGIS_PRO_MCP_ALLOW_WRITE"):
                gp_generic.run_tool(arcpy, "management.CopyFeatures", {})
        self.assertEqual(arcpy.management.calls, [])

    def test_native_gp_fallback_preserves_parameter_order_and_optional_gaps(self) -> None:
        arcpy = _FakeArcpy()
        native = MagicMock(return_value=_FakeResult())
        arcpy.gp = SimpleNamespace(Abs_sa=native)
        arcpy.ListTools = lambda: ["Abs_sa"]
        arcpy.GetParameterInfo = MagicMock(return_value=[
            SimpleNamespace(name=name, parameterType=kind, direction="Output" if name == "out_raster" else "Input") for name, kind in (
                ("in_raster", "Required"), ("out_raster", "Required"),
                ("mode", "Optional"), ("scale", "Optional"), ("derived_result", "Derived"),
            )
        ])
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, {"ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root}, clear=True
        ):
            output = os.path.realpath(str(Path(root) / "abs.tif"))
            gp_generic.run_tool(arcpy, "sa.Abs", {"scale": 2, "out_raster": output, "in_raster": 3})
        native.assert_called_once_with(3, output, "#", 2)
        arcpy.GetParameterInfo.assert_called_once_with("Abs_sa")

    def test_native_gp_fallback_rejects_unknown_or_derived_parameters(self) -> None:
        arcpy = _FakeArcpy()
        native = MagicMock()
        arcpy.gp = SimpleNamespace(Abs_sa=native)
        arcpy.ListTools = lambda: ["Abs_sa"]
        arcpy.GetParameterInfo = MagicMock(return_value=[
            SimpleNamespace(name="out_raster", parameterType="Required", direction="Output"),
            SimpleNamespace(name="derived_result", parameterType="Derived", direction="Output"),
        ])
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, {"ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root}, clear=True
        ):
            for invalid in ("typo", "derived_result"):
                with self.subTest(invalid=invalid), self.assertRaisesRegex(RuntimeError, "原生 GP 参数无效"):
                    gp_generic.run_tool(arcpy, "Abs_sa", {"out_raster": str(Path(root) / "abs.tif"), invalid: 1})
        native.assert_not_called()

    def test_native_metadata_identifies_nonstandard_input_and_output_names(self) -> None:
        arcpy = _FakeArcpy()
        native = MagicMock(return_value=_FakeResult())
        arcpy.Clip_analysis = native
        arcpy.ListTools = lambda: ["Clip_analysis"]
        arcpy.GetParameterInfo = lambda name: [
            SimpleNamespace(name=key, parameterType="Required", direction=direction)
            for key, direction in (("clip_features", "Input"), ("target_features", "Input"), ("result", "Output"))
        ]
        with tempfile.TemporaryDirectory() as source_root, tempfile.TemporaryDirectory() as output_root, patch.dict(
            os.environ, {"ARCGIS_PRO_MCP_INPUT_ROOTS": source_root, "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": output_root}, clear=True
        ):
            source = os.path.realpath(str(Path(source_root) / "source.shp"))
            output = os.path.realpath(str(Path(output_root) / "result.shp"))
            gp_generic.run_tool(arcpy, "analysis.Clip", {"clip_features": source, "target_features": [source], "result": output})
            native.assert_called_once_with(clip_features=source, target_features=[source], result=output)
            native.reset_mock()
            with self.assertRaises(RuntimeError):
                gp_generic.run_tool(arcpy, "analysis.Clip", {"clip_features": output, "result": output})
            native.assert_not_called()

    def test_generic_gp_validates_paths_for_native_tool(self) -> None:
        arcpy = _FakeArcpy()
        with tempfile.TemporaryDirectory() as input_root, tempfile.TemporaryDirectory() as output_root:
            in_features = str(Path(input_root) / "roads.shp")
            out_features = str(Path(output_root) / "buffered.gdb" / "roads")
            with patch.dict(
                os.environ,
                {
                    "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                    "ARCGIS_PRO_MCP_ENABLE_GENERIC_GP": "1",
                    "ARCGIS_PRO_MCP_INPUT_ROOTS": input_root,
                    "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": output_root,
                },
                clear=True,
            ):
                message = gp_generic.run_tool(
                    arcpy,
                    "management.CopyFeatures",
                    {
                        "in_features": in_features,
                        "out_feature_class": out_features,
                    },
                )
        self.assertEqual(message, "message-0; token=[REDACTED]")
        self.assertEqual(arcpy.management.calls[0]["in_features"], os.path.realpath(in_features))
        self.assertEqual(arcpy.management.calls[0]["out_feature_class"], os.path.realpath(out_features))
        self.assertEqual(arcpy.env_calls, [{"overwriteOutput": False}])

    def test_generic_gp_refuses_existing_or_ambiguous_outputs(self) -> None:
        arcpy = _FakeArcpy()
        with tempfile.TemporaryDirectory() as output_root, patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_ENABLE_GENERIC_GP": "1",
                "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": output_root,
            },
            clear=True,
        ):
            output = os.path.realpath(str(Path(output_root) / "copy.shp"))
            arcpy.existing.add(output)
            with self.assertRaisesRegex(RuntimeError, "拒绝覆盖已有输出"):
                gp_generic.run_tool(
                    arcpy,
                    "management.CopyFeatures",
                    {"in_features": output, "out_feature_class": output},
                )
            with self.assertRaisesRegex(RuntimeError, "输出容器与名称分离"):
                gp_generic.run_tool(
                    arcpy,
                    "management.CopyFeatures",
                    {"out_path": output_root, "out_name": "copy"},
                )
        self.assertEqual(arcpy.management.calls, [])

    def test_generic_gp_rejects_inline_secret_parameters(self) -> None:
        arcpy = _FakeArcpy()
        with tempfile.TemporaryDirectory() as output_root:
            output = str(Path(output_root) / "buffered.shp")
            with patch.dict(
                os.environ,
                {
                    "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                    "ARCGIS_PRO_MCP_ENABLE_GENERIC_GP": "1",
                    "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": output_root,
                },
                clear=True,
            ):
                with self.assertRaisesRegex(RuntimeError, "不允许内联敏感字符串参数"):
                    gp_generic.run_tool(
                        arcpy,
                        "analysis.Buffer",
                        {"password": "secret", "out_feature_class": output},
                    )

    def test_generic_gp_rejects_destructive_or_code_execution_tools(self) -> None:
        arcpy = _FakeArcpy()
        blocked = [
            "management.Delete",
            "DeleteRows_management",
            "management.TruncateTable",
            "management.CalculateField",
            "CalculateValue_management",
            "RasterCalculator_sa",
            "ia.RasterCalculator",
            "custom.RunScript",
        ]
        with patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_ENABLE_GENERIC_GP": "1",
            },
            clear=True,
        ):
            for tool_name in blocked:
                with self.subTest(tool_name=tool_name):
                    with self.assertRaisesRegex(RuntimeError, "永久拒绝"):
                        gp_generic.run_tool(arcpy, tool_name, {})

    def test_generic_gp_rejects_in_place_tool(self) -> None:
        arcpy = _FakeArcpy()
        with tempfile.TemporaryDirectory() as input_root, tempfile.TemporaryDirectory() as output_root:
            raster = str(Path(input_root) / "surface.tif")
            with patch.dict(
                os.environ,
                {
                    "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                    "ARCGIS_PRO_MCP_ENABLE_GENERIC_GP": "1",
                    "ARCGIS_PRO_MCP_INPUT_ROOTS": input_root,
                    "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": output_root,
                },
                clear=True,
            ):
                with self.assertRaisesRegex(RuntimeError, "就地修改或无输出"):
                    gp_generic.run_tool(
                        arcpy,
                        "management.BuildPyramids",
                        {"in_raster_dataset": raster},
                    )
        self.assertEqual(arcpy.management.calls, [])

    def test_generic_gp_requires_configured_output_root(self) -> None:
        arcpy = _FakeArcpy()
        with tempfile.TemporaryDirectory() as output_root:
            output = str(Path(output_root) / "copied.shp")
            with patch.dict(
                os.environ,
                {
                    "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                    "ARCGIS_PRO_MCP_ENABLE_GENERIC_GP": "1",
                },
                clear=True,
            ):
                with self.assertRaisesRegex(RuntimeError, "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT"):
                    gp_generic.run_tool(
                        arcpy,
                        "management.CopyFeatures",
                        {"in_features": output, "out_feature_class": output},
                    )
        self.assertEqual(arcpy.management.calls, [])

    def test_generic_gp_rejects_expanded_inline_secret_parameters(self) -> None:
        secret_keys = (
            "passwd",
            "db_pwd",
            "portal_credential",
            "service_api_key",
            "signing_private_key",
            "access_key",
            "authorization",
        )
        arcpy = _FakeArcpy()
        arcpy.GetParameterInfo = lambda _name: [
            SimpleNamespace(name=key, parameterType="Optional", direction="Input")
            for key in secret_keys
        ] + [
            SimpleNamespace(name="out_feature_class", parameterType="Required", direction="Output")
        ]
        with tempfile.TemporaryDirectory() as output_root, patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_ENABLE_GENERIC_GP": "1",
                "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": output_root,
            },
            clear=True,
        ):
            output = str(Path(output_root) / "buffered.shp")
            for key in secret_keys:
                with self.subTest(key=key):
                    with self.assertRaisesRegex(RuntimeError, "不允许内联敏感字符串参数"):
                        gp_generic.run_tool(
                            arcpy,
                            "analysis.Buffer",
                            {key: "top-secret-value", "out_feature_class": output},
                        )
        self.assertEqual(arcpy.management.calls, [])

    def test_generic_gp_rejects_expanded_output_container_aliases(self) -> None:
        container_keys = (
            "output_workspace",
            "output_folder",
            "out_location",
            "output_location",
            "target_folder",
            "destination_workspace",
        )
        arcpy = _FakeArcpy()
        arcpy.GetParameterInfo = lambda _name: [
            SimpleNamespace(name=key, parameterType="Optional", direction="Output")
            for key in container_keys
        ]
        with tempfile.TemporaryDirectory() as output_root, patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_ENABLE_GENERIC_GP": "1",
                "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": output_root,
            },
            clear=True,
        ):
            for key in container_keys:
                with self.subTest(key=key):
                    with self.assertRaisesRegex(RuntimeError, "输出容器与名称分离"):
                        gp_generic.run_tool(
                            arcpy,
                            "management.CopyFeatures",
                            {key: output_root},
                        )
        self.assertEqual(arcpy.management.calls, [])

    def test_list_toolboxes_and_tools_redact_error_secrets(self) -> None:
        arcpy = _FakeArcpy()
        arcpy.ListToolboxes = MagicMock(side_effect=RuntimeError("DB_PASSWORD=super_secret_1"))
        arcpy.ListTools = MagicMock(side_effect=RuntimeError("PORTAL_TOKEN=super_secret_2"))
        with self.assertRaises(RuntimeError) as ctx1:
            gp_generic.list_toolboxes(arcpy)
        self.assertNotIn("super_secret_1", str(ctx1.exception))
        self.assertIn("[REDACTED]", str(ctx1.exception))
        with self.assertRaises(RuntimeError) as ctx2:
            gp_generic.list_tools_in_toolbox(arcpy, "management")
        self.assertNotIn("super_secret_2", str(ctx2.exception))
        self.assertIn("[REDACTED]", str(ctx2.exception))

    def test_dataset_typed_inputs_reject_bare_names_and_opaque_valuetables_en_and_zh(self) -> None:
        for feat_dt, vt_dt, comp_dt, out_dt in (
            ("Feature Layer", "Value Table", "Composite Geodataset", "Feature Class"),
            ("要素图层", "值表", "复合地理数据集", "要素类"),
        ):
            with self.subTest(feat_dt=feat_dt):
                arcpy = _FakeArcpy()
                native = MagicMock(return_value=_FakeResult())
                arcpy.Intersect_analysis = native
                arcpy.ListTools = lambda: ["Intersect_analysis"]
                arcpy.GetParameterInfo = lambda _name, f=feat_dt, v=vt_dt, c=comp_dt, o=out_dt: [
                    SimpleNamespace(name="primary", parameterType="Optional", direction="Input", datatype=f),
                    SimpleNamespace(name="in_features", parameterType="Optional", direction="Input", datatype=v),
                    SimpleNamespace(name="in_raster_or_constant", parameterType="Optional", direction="Input", datatype=c),
                    SimpleNamespace(name="out_feature_class", parameterType="Required", direction="Output", datatype=o),
                ]
                with tempfile.TemporaryDirectory() as root, patch.dict(
                    os.environ,
                    {
                        "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                        "ARCGIS_PRO_MCP_INPUT_ROOTS": root,
                        "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root,
                    },
                    clear=True,
                ):
                    out_fc = str(Path(root) / "out.shp")
                    src_fc = str(Path(root) / "src.shp")
                    # Bare catalog name on dataset-typed Input is rejected.
                    for bad in ("roads", "in_memory\\temp_fc", "memory/temp_fc"):
                        with self.assertRaises(RuntimeError):
                            gp_generic.run_tool(
                                arcpy,
                                "analysis.Intersect",
                                {"primary": bad, "out_feature_class": out_fc},
                            )
                    # Opaque ValueTable string is rejected.
                    with self.assertRaisesRegex(RuntimeError, "不透明多值/值表字符串"):
                        gp_generic.run_tool(
                            arcpy,
                            "analysis.Intersect",
                            {"in_features": f"{src_fc} 1; bare_layer 2", "out_feature_class": out_fc},
                        )
                    # Bare non-numeric name on Composite Geodataset is rejected.
                    with self.assertRaises(RuntimeError):
                        gp_generic.run_tool(
                            arcpy,
                            "analysis.Intersect",
                            {"in_raster_or_constant": "bare_raster", "out_feature_class": out_fc},
                        )
                    # Structured ValueTable with validated paths + numeric constant succeeds.
                    gp_generic.run_tool(
                        arcpy,
                        "analysis.Intersect",
                        {
                            "primary": src_fc,
                            "in_features": [[src_fc, 1]],
                            "in_raster_or_constant": "3.5",
                            "out_feature_class": out_fc,
                        },
                    )
                    self.assertEqual(native.call_count, 1)

    def test_all_output_parameters_must_resolve_under_gp_output_root(self) -> None:
        arcpy = _FakeArcpy()
        native = MagicMock(return_value=_FakeResult())
        arcpy.DualOut_analysis = native
        arcpy.ListTools = lambda: ["DualOut_analysis"]
        arcpy.GetParameterInfo = lambda _name: [
            SimpleNamespace(name="in_features", parameterType="Required", direction="Input", datatype="Feature Layer"),
            SimpleNamespace(name="out_primary", parameterType="Required", direction="Output", datatype="Feature Class"),
            SimpleNamespace(name="out_secondary", parameterType="Required", direction="Output", datatype="Table"),
            SimpleNamespace(name="out_optional", parameterType="Optional", direction="Output", datatype="Table"),
        ]
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside, patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_INPUT_ROOTS": root,
                "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root,
            },
            clear=True,
        ):
            src = str(Path(root) / "src.shp")
            out1 = str(Path(root) / "out1.shp")
            out2 = str(Path(root) / "out2.dbf")
            out_outside = str(Path(outside) / "escape.dbf")

            # Missing second Required output fails closed.
            with self.assertRaisesRegex(RuntimeError, "缺失输出参数.*out_secondary"):
                gp_generic.run_tool(
                    arcpy, "analysis.DualOut", {"in_features": src, "out_primary": out1}
                )
            # Bare name or outside path on optional output fails closed even when primary is valid.
            for bad_opt in ("bare_table", "in_memory\\tbl", out_outside):
                with self.assertRaises(RuntimeError):
                    gp_generic.run_tool(
                        arcpy,
                        "analysis.DualOut",
                        {
                            "in_features": src,
                            "out_primary": out1,
                            "out_secondary": out2,
                            "out_optional": bad_opt,
                        },
                    )
            # Existing second output refuses overwrite.
            arcpy.existing.add(os.path.realpath(out2))
            with self.assertRaisesRegex(RuntimeError, "拒绝覆盖已有输出"):
                gp_generic.run_tool(
                    arcpy,
                    "analysis.DualOut",
                    {"in_features": src, "out_primary": out1, "out_secondary": out2},
                )
            native.assert_not_called()

    def test_gp_common_helpers_fail_closed_when_api_missing(self) -> None:
        from arcgis_pro_mcp import _gp_common

        empty_arcpy = SimpleNamespace()
        with self.assertRaisesRegex(RuntimeError, "不支持 Exists"):
            _gp_common.require_exists(empty_arcpy, "C:/data/a.shp", "dataset_path")
        with self.assertRaisesRegex(RuntimeError, "不支持 TestSchemaLock"):
            _gp_common.require_schema_lock(empty_arcpy, "C:/data/a.shp")

    def test_gp_get_count_returns_str_count_and_count_int(self) -> None:
        import json

        from arcgis_pro_mcp import server
        from arcgis_pro_mcp.tools import gp_core

        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, {"ARCGIS_PRO_MCP_INPUT_ROOTS": root}, clear=True
        ):
            dataset = str(Path(root) / "roads.shp")
            fake_arcpy = SimpleNamespace(
                management=SimpleNamespace(
                    GetCount=lambda _p: SimpleNamespace(getOutput=lambda _i: "1607017")
                )
            )
            with patch.object(server, "_arcpy", return_value=fake_arcpy):
                payload = json.loads(gp_core.arcgis_pro_gp_get_count(dataset))
            self.assertEqual(payload["count"], "1607017")
            self.assertEqual(payload["count_int"], 1607017)

            fake_non_int = SimpleNamespace(
                management=SimpleNamespace(
                    GetCount=lambda _p: SimpleNamespace(getOutput=lambda _i: "N/A")
                )
            )
            with patch.object(server, "_arcpy", return_value=fake_non_int):
                payload2 = json.loads(gp_core.arcgis_pro_gp_get_count(dataset))
            self.assertEqual(payload2["count"], "N/A")
            self.assertNotIn("count_int", payload2)
