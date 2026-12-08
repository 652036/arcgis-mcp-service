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
        self.analysis = SimpleNamespace(Buffer=self.management.Buffer)
        self.ga = SimpleNamespace()
        self.sa = SimpleNamespace()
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
        arcpy.ga.GASetModelParameter = native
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

    def test_generic_gp_is_enabled_by_default_for_approved_tools(self) -> None:
        arcpy = _FakeArcpy()
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_INPUT_ROOTS": root,
                "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root,
            },
            clear=True,
        ):
            self.assertTrue(gp_generic.generic_gp_enabled())
            source = str(Path(root) / "source.shp")
            output = str(Path(root) / "result.shp")
            for name in ("management.CopyFeatures", "CopyFeatures_management"):
                gp_generic.run_tool(
                    arcpy,
                    name,
                    {"in_features": source, "out_feature_class": output},
                )
            gp_generic.run_tool(
                arcpy,
                "analysis.buffer",
                {
                    "in_features": source,
                    "out_feature_class": output,
                    "buffer_distance_or_field": "10 Meters",
                },
            )
        self.assertEqual(len(arcpy.management.calls), 3)

    def test_legacy_allowlist_does_not_restrict_native_tool_names(self) -> None:
        arcpy = _FakeArcpy()
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {
            "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root,
            "ARCGIS_PRO_MCP_GENERIC_GP_ALLOWLIST": "unrelated.Tool",
        }, clear=True):
            gp_generic.run_tool(arcpy, "management.CopyFeatures", {
                "in_features": str(Path(root) / "source.shp"),
                "out_feature_class": str(Path(root) / "result.shp"),
            })
            self.assertEqual(gp_generic.generic_gp_allowlist(), [])
        self.assertEqual(len(arcpy.management.calls), 1)

    def test_only_manifest_approved_gp_tools_can_be_called(self) -> None:
        arcpy = _FakeArcpy()
        arcpy.management.Unregistered = MagicMock()
        arcpy.GetInstallInfo = MagicMock()
        for name in ("management.Unregistered", "GetInstallInfo", "os.system", "missing.Tool"):
            with self.subTest(name=name), patch.dict(os.environ, {}, clear=True):
                with self.assertRaisesRegex(RuntimeError, "内置审核清单"):
                    gp_generic.run_tool(arcpy, name, {})
        arcpy.management.Unregistered.assert_not_called()
        arcpy.GetInstallInfo.assert_not_called()

    def test_untrusted_catalog_entries_never_reach_metadata_or_generated_callables(self) -> None:
        arcpy = _FakeArcpy()
        script_tool = MagicMock()
        model_tool = MagicMock()
        arcpy.ExportFeatures_custom = script_tool
        arcpy.Summarize_model = model_tool
        arcpy.ListTools = MagicMock(return_value=["ExportFeatures_custom", "Summarize_model"])
        arcpy.GetParameterInfo = MagicMock(return_value=[
            SimpleNamespace(
                name="out_feature_class",
                parameterType="Required",
                direction="Output",
                datatype="Feature Class",
            )
        ])
        with tempfile.TemporaryDirectory() as output_root, patch.dict(
            os.environ, {"ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": output_root}, clear=True
        ):
            declared_output = str(Path(output_root) / "result.shp")
            for name in ("custom.ExportFeatures", "model.Summarize"):
                with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, "内置审核清单"):
                    gp_generic.run_tool(arcpy, name, {"out_feature_class": declared_output})
        arcpy.ListTools.assert_not_called()
        arcpy.GetParameterInfo.assert_not_called()
        script_tool.assert_not_called()
        model_tool.assert_not_called()

    def test_approved_tool_uses_canonical_module_not_generated_alias(self) -> None:
        arcpy = _FakeArcpy()
        generated_alias = MagicMock()
        arcpy.CopyFeatures_management = generated_alias
        arcpy.ListTools = MagicMock(return_value=["CopyFeatures_management"])
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, {"ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root}, clear=True
        ):
            gp_generic.run_tool(
                arcpy,
                "CopyFeatures_management",
                {
                    "in_features": str(Path(root) / "source.shp"),
                    "out_feature_class": str(Path(root) / "result.shp"),
                },
            )
        generated_alias.assert_not_called()
        arcpy.ListTools.assert_not_called()
        self.assertEqual(len(arcpy.management.calls), 1)

    def test_missing_canonical_callable_fails_before_execution(self) -> None:
        arcpy = _FakeArcpy()
        with patch.dict(os.environ, {}, clear=True), patch.object(arcpy.management, "CopyFeatures", None):
            with self.assertRaisesRegex(RuntimeError, "内置 GP 工具不可调用"):
                gp_generic.run_tool(arcpy, "management.CopyFeatures", {})
        self.assertEqual(arcpy.management.calls, [])

    def test_generic_gp_still_respects_read_only_deployment(self) -> None:
        arcpy = _FakeArcpy()
        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_WRITE": "0"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "ARCGIS_PRO_MCP_ALLOW_WRITE"):
                gp_generic.run_tool(arcpy, "management.CopyFeatures", {})
        self.assertEqual(arcpy.management.calls, [])

    def test_map_algebra_contract_saves_to_approved_output(self) -> None:
        arcpy = _FakeArcpy()
        raster_result = SimpleNamespace(save=MagicMock())
        native = MagicMock(return_value=raster_result)
        arcpy.sa.Abs = native
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, {"ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root}, clear=True
        ):
            output = os.path.realpath(str(Path(root) / "abs.tif"))
            gp_generic.run_tool(
                arcpy,
                "sa.Abs",
                {"out_raster": output, "in_raster_or_constant": 3},
            )
        native.assert_called_once_with(in_raster_or_constant=3)
        raster_result.save.assert_called_once_with(output)

    def test_manifest_contract_rejects_unknown_or_derived_parameters(self) -> None:
        arcpy = _FakeArcpy()
        native = MagicMock()
        arcpy.sa.Abs = native
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ, {"ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root}, clear=True
        ):
            for invalid in ("typo", "derived_result"):
                with self.subTest(invalid=invalid), self.assertRaisesRegex(RuntimeError, "原生 GP 参数无效"):
                    gp_generic.run_tool(arcpy, "Abs_sa", {"out_raster": str(Path(root) / "abs.tif"), invalid: 1})
        native.assert_not_called()

    def test_manifest_contract_identifies_input_and_output_names(self) -> None:
        arcpy = _FakeArcpy()
        native = MagicMock(return_value=_FakeResult())
        arcpy.analysis.Clip = native
        with tempfile.TemporaryDirectory() as source_root, tempfile.TemporaryDirectory() as output_root, patch.dict(
            os.environ, {"ARCGIS_PRO_MCP_INPUT_ROOTS": source_root, "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": output_root}, clear=True
        ):
            source = os.path.realpath(str(Path(source_root) / "source.shp"))
            output = os.path.realpath(str(Path(output_root) / "result.shp"))
            gp_generic.run_tool(
                arcpy,
                "analysis.Clip",
                {"in_features": source, "clip_features": source, "out_feature_class": output},
            )
            native.assert_called_once_with(
                in_features=source,
                clip_features=source,
                out_feature_class=output,
            )
            native.reset_mock()
            with self.assertRaises(RuntimeError):
                gp_generic.run_tool(
                    arcpy,
                    "analysis.Clip",
                    {"in_features": output, "clip_features": source, "out_feature_class": output},
                )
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
            with self.assertRaisesRegex(RuntimeError, "原生 GP 参数无效"):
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
                with self.assertRaisesRegex(RuntimeError, "原生 GP 参数无效"):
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
                with self.assertRaisesRegex(RuntimeError, "内置审核清单"):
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
        with patch.dict(os.environ, {}, clear=True):
            for key in secret_keys:
                with self.subTest(key=key):
                    with self.assertRaisesRegex(RuntimeError, "不允许内联敏感字符串参数"):
                        gp_generic._sanitize_parameter_value(key, "top-secret-value", "input")

    def test_generic_gp_rejects_expanded_output_container_aliases(self) -> None:
        container_keys = (
            "output_workspace",
            "output_folder",
            "out_location",
            "output_location",
            "target_folder",
            "destination_workspace",
        )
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
                        gp_generic._controlled_output_targets(
                            {key: output_root},
                            [
                                SimpleNamespace(
                                    name=key,
                                    parameterType="Optional",
                                    direction="Output",
                                    datatype="Workspace",
                                )
                            ],
                        )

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
        for feat_dt, vt_dt, comp_dt in (
            ("Feature Layer", "Value Table", "Composite Geodataset"),
            ("要素图层", "值表", "复合地理数据集"),
        ):
            with self.subTest(feat_dt=feat_dt):
                primary = SimpleNamespace(
                    name="primary",
                    parameterType="Optional",
                    direction="Input",
                    datatype=feat_dt,
                )
                value_table = SimpleNamespace(
                    name="in_features",
                    parameterType="Optional",
                    direction="Input",
                    datatype=vt_dt,
                )
                raster_or_constant = SimpleNamespace(
                    name="in_raster_or_constant",
                    parameterType="Optional",
                    direction="Input",
                    datatype=comp_dt,
                )
                with tempfile.TemporaryDirectory() as root, patch.dict(
                    os.environ,
                    {
                        "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                        "ARCGIS_PRO_MCP_INPUT_ROOTS": root,
                        "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root,
                    },
                    clear=True,
                ):
                    src_fc = str(Path(root) / "src.shp")
                    # Bare catalog name on dataset-typed Input is rejected.
                    for bad in ("roads", "in_memory\\temp_fc", "memory/temp_fc"):
                        with self.assertRaises(RuntimeError):
                            gp_generic._sanitize_parameter_value("primary", bad, "input", primary)
                    # Opaque ValueTable string is rejected.
                    with self.assertRaisesRegex(RuntimeError, "不透明多值/值表字符串"):
                        gp_generic._sanitize_parameter_value(
                            "in_features",
                            f"{src_fc} 1; bare_layer 2",
                            "input",
                            value_table,
                        )
                    # Bare non-numeric name on Composite Geodataset is rejected.
                    with self.assertRaises(RuntimeError):
                        gp_generic._sanitize_parameter_value(
                            "in_raster_or_constant",
                            "bare_raster",
                            "input",
                            raster_or_constant,
                        )
                    # Structured ValueTable with validated paths + numeric constant succeeds.
                    self.assertEqual(
                        gp_generic._sanitize_parameter_value(
                            "in_features", [[src_fc, 1]], "input", value_table
                        ),
                        [[os.path.realpath(src_fc), 1]],
                    )
                    self.assertEqual(
                        gp_generic._sanitize_parameter_value(
                            "in_raster_or_constant",
                            "3.5",
                            "input",
                            raster_or_constant,
                        ),
                        "3.5",
                    )

    def test_all_output_parameters_must_resolve_under_gp_output_root(self) -> None:
        output_parameters = [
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
                gp_generic._controlled_output_targets({"in_features": src, "out_primary": out1}, output_parameters)
            # Bare name or outside path on optional output fails closed even when primary is valid.
            for bad_opt in ("bare_table", "in_memory\\tbl", out_outside):
                with self.assertRaises(RuntimeError):
                    gp_generic._controlled_output_targets(
                        {
                            "in_features": src,
                            "out_primary": out1,
                            "out_secondary": out2,
                            "out_optional": bad_opt,
                        },
                        output_parameters,
                    )
            self.assertEqual(
                gp_generic._controlled_output_targets(
                    {"in_features": src, "out_primary": out1, "out_secondary": out2},
                    output_parameters,
                ),
                [os.path.realpath(out1), os.path.realpath(out2)],
            )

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
