from __future__ import annotations

import ast
import importlib
import inspect
import json
import sys
import types
import unittest
from pathlib import Path
from typing import Any, get_origin


class _CompatTool:
    """Small mcp<2 Tool contract used only when the global environment has mcp 2.x."""

    def __init__(
        self,
        fn: Any,
        *,
        name: str,
        title: str | None,
        description: str | None,
        annotations: Any,
        icons: Any,
        meta: dict[str, Any] | None,
        structured_output: bool,
    ) -> None:
        self.fn = fn
        self.name = name
        self.title = title
        self.description = description
        self.annotations = annotations
        self.icons = icons
        self.meta = meta
        self.structured_output = structured_output
        self.parameters = {"type": "object", "properties": {}}
        return_type = inspect.signature(fn).return_annotation
        is_mapping = return_type is dict or get_origin(return_type) is dict
        self.output_schema = (
            {"type": "object", "additionalProperties": True}
            if is_mapping
            else {"type": "string"}
        )

    @classmethod
    def from_function(
        cls,
        fn: Any,
        *,
        name: str,
        title: str | None = None,
        description: str | None = None,
        annotations: Any = None,
        icons: Any = None,
        meta: dict[str, Any] | None = None,
        structured_output: bool = False,
        **kwargs: Any,
    ) -> _CompatTool:
        del kwargs
        return cls(
            fn,
            name=name,
            title=title,
            description=description,
            annotations=annotations,
            icons=icons,
            meta=meta,
            structured_output=structured_output,
        )


class _CompatToolManager:
    def __init__(self) -> None:
        self._tools: dict[str, _CompatTool] = {}

    def list_tools(self) -> list[_CompatTool]:
        return list(self._tools.values())

    def get_tool(self, name: str) -> _CompatTool | None:
        return self._tools.get(name)


class _CompatFastMCP:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        self._tool_manager = _CompatToolManager()

    def tool(
        self,
        *,
        name: str,
        description: str = "",
        **kwargs: Any,
    ) -> Any:
        del kwargs

        def register(fn: Any) -> Any:
            self._tool_manager._tools[name] = _CompatTool.from_function(
                fn,
                name=name,
                description=description,
            )
            return fn

        return register


def _declared_tool_names(server_path: str) -> list[str]:
    server_file = Path(server_path)
    source_files = [server_file]
    tools_dir = server_file.parent / "tools"
    if tools_dir.is_dir():
        source_files.extend(
            sorted(p for p in tools_dir.glob("*.py") if not p.name.startswith("_"))
        )
    names: list[str] = []
    for path in source_files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                is_mcp_tool = (
                    isinstance(decorator.func, ast.Attribute)
                    and decorator.func.attr == "tool"
                )
                is_domain_tool = (
                    isinstance(decorator.func, ast.Name)
                    and decorator.func.id == "tool"
                )
                if not (is_mcp_tool or is_domain_tool):
                    continue
                for keyword in decorator.keywords:
                    if keyword.arg == "name" and isinstance(keyword.value, ast.Constant):
                        names.append(str(keyword.value.value))
    return names


def _annotation_bool(annotation: Any, snake_name: str, alias_name: str) -> bool | None:
    value = getattr(annotation, snake_name, None)
    if value is None:
        value = getattr(annotation, alias_name, None)
    return value


class ToolProtocolTests(unittest.TestCase):
    def test_structured_result_coercion_wraps_every_return_shape(self) -> None:
        from arcgis_pro_mcp.tool_protocol import _coerce_structured_result

        self.assertEqual(_coerce_structured_result(None), {"ok": True})
        self.assertEqual(_coerce_structured_result([1, 2]), {"ok": True, "result": [1, 2]})
        self.assertEqual(_coerce_structured_result(False), {"ok": True, "result": False})
        self.assertEqual(_coerce_structured_result(7), {"ok": True, "result": 7})

    def test_high_risk_tool_policy_matches_runtime_gates(self) -> None:
        from arcgis_pro_mcp.tool_protocol import tool_policy

        for name in (
            "arcgis_pro_gp_calculate_field",
            "arcgis_pro_gp_calculate_geometry",
            "arcgis_pro_gp_delete_field",
            "arcgis_pro_remove_join",
            "arcgis_pro_release_project",
            "arcgis_pro_reload_project",
        ):
            with self.subTest(name=name):
                policy = tool_policy(name)
                self.assertTrue(policy["destructive"])
                self.assertIn("ARCGIS_PRO_MCP_ALLOW_WRITE", policy["gates"])
                self.assertIn("ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE", policy["gates"])

        for name in (
            "arcgis_pro_set_label_font",
            "arcgis_pro_update_label_expression",
            "arcgis_pro_upsert_label_class",
        ):
            with self.subTest(name=name):
                self.assertIn("ARCGIS_PRO_MCP_ALLOW_CIM_WRITE", tool_policy(name)["gates"])

        for name in (
            "arcgis_pro_edit_preflight",
            "arcgis_pro_edit_geometry_preflight",
            "arcgis_pro_edit_workspace_preflight",
            "arcgis_pro_connection_repair_preflight",
        ):
            with self.subTest(name=name):
                policy = tool_policy(name)
                self.assertTrue(policy["read_only"])
                self.assertNotIn("ARCGIS_PRO_MCP_ALLOW_WRITE", policy["gates"])
                self.assertNotIn("ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE", policy["gates"])

        generic_gates = set(tool_policy("arcgis_pro_gp_run_tool")["gates"])
        self.assertTrue(
            {
                "ARCGIS_PRO_MCP_ALLOW_WRITE",
                "ARCGIS_PRO_MCP_ENABLE_GENERIC_GP",
                "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT",
            }.issubset(generic_gates)
        )
        self.assertNotIn("ARCGIS_PRO_MCP_GENERIC_GP_ALLOWLIST", generic_gates)
        self.assertIn(
            "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT",
            tool_policy("arcgis_pro_current_map_run_analysis")["gates"],
        )

        for name in (
            "arcgis_pro_get_artifact_digest",
            "arcgis_pro_create_sharing_draft",
            "arcgis_pro_stage_service_definition",
            "arcgis_pro_publish_service_definition",
        ):
            with self.subTest(name=name):
                self.assertIn("ARCGIS_PRO_MCP_EXPORT_ROOT", tool_policy(name)["gates"])

        import_document = tool_policy("arcgis_pro_import_document")
        self.assertIn(
            {"when": "log_files=true", "gate": "ARCGIS_PRO_MCP_EXPORT_ROOT"},
            import_document["conditional_gates"],
        )
        for name in ("arcgis_pro_reconcile_versions", "arcgis_pro_post_version"):
            with self.subTest(name=name):
                self.assertIn(
                    {
                        "when": "out_log_path is provided",
                        "gate": "ARCGIS_PRO_MCP_EXPORT_ROOT",
                    },
                    tool_policy(name)["conditional_gates"],
                )

        add_rasters = tool_policy("arcgis_pro_add_rasters_to_mosaic_dataset")
        self.assertIn(
            {
                "when": "duplicate_items_action=OVERWRITE_DUPLICATES",
                "gate": "ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE",
            },
            add_rasters["conditional_gates"],
        )
        db_connection = tool_policy("arcgis_pro_create_db_connection")
        self.assertTrue(db_connection["open_world"])
        self.assertIn("ARCGIS_PRO_MCP_DB_INSTANCE_ALLOWLIST", db_connection["gates"])

        for name in (
            "arcgis_pro_gp_count_overlapping_features",
            "arcgis_pro_gp_check_geometry",
        ):
            with self.subTest(name=name):
                gates = set(tool_policy(name)["gates"])
                self.assertIn("ARCGIS_PRO_MCP_ALLOW_WRITE", gates)
                self.assertIn("ARCGIS_PRO_MCP_GP_OUTPUT_ROOT", gates)

        detach = tool_policy("arcgis_pro_detach_window")
        self.assertFalse(detach["destructive"])
        self.assertIn("ARCGIS_PRO_MCP_ALLOW_WRITE", detach["gates"])

        for name in (
            "arcgis_pro_export_active_view_image",
            "arcgis_pro_export_bookmarks",
            "arcgis_pro_export_chart",
            "arcgis_pro_export_map_series_pdf",
            "arcgis_pro_export_map_to_image",
            "arcgis_pro_export_mapx",
            "arcgis_pro_export_report_pdf",
            "arcgis_pro_export_topology_errors",
            "arcgis_pro_gp_export_features",
            "arcgis_pro_gp_export_table",
            "arcgis_pro_paste_layer_properties",
            "arcgis_pro_save_layer_file",
            "arcgis_pro_upsert_definition_query",
        ):
            with self.subTest(name=name):
                self.assertIn("ARCGIS_PRO_MCP_ALLOW_WRITE", tool_policy(name)["gates"])

    def test_every_registered_tool_has_structured_discovery_metadata(self) -> None:
        """Import the real registry, with a narrow mcp<2 shim only on mcp 2.x hosts."""
        previous_fastmcp = sys.modules.get("mcp.server.fastmcp")
        previous_server = sys.modules.pop("arcgis_pro_mcp.server", None)
        shim_installed = False
        try:
            try:
                importlib.import_module("mcp.server.fastmcp")
            except ModuleNotFoundError:
                shim = types.ModuleType("mcp.server.fastmcp")
                shim.FastMCP = _CompatFastMCP
                sys.modules["mcp.server.fastmcp"] = shim
                shim_installed = True

            server = importlib.import_module("arcgis_pro_mcp.server")
            tools = list(server.mcp._tool_manager.list_tools())
            registered_names = [tool.name for tool in tools]
            declared_names = _declared_tool_names(server.__file__)

            self.assertGreater(len(tools), 300)
            self.assertEqual(len(registered_names), len(set(registered_names)))
            self.assertEqual(set(registered_names), set(declared_names))

            for tool in tools:
                with self.subTest(tool=tool.name):
                    self.assertTrue((tool.title or "").strip())
                    self.assertTrue((tool.description or "").strip())
                    self.assertEqual(tool.output_schema.get("type"), "object")
                    self.assertIsNotNone(tool.annotations)
                    self.assertIsInstance(
                        _annotation_bool(tool.annotations, "read_only_hint", "readOnlyHint"),
                        bool,
                    )
                    self.assertIsInstance(
                        _annotation_bool(tool.annotations, "destructive_hint", "destructiveHint"),
                        bool,
                    )
                    self.assertIsInstance(
                        _annotation_bool(tool.annotations, "idempotent_hint", "idempotentHint"),
                        bool,
                    )
                    self.assertIsInstance(
                        _annotation_bool(tool.annotations, "open_world_hint", "openWorldHint"),
                        bool,
                    )
                    arcgis_meta = (tool.meta or {}).get("arcgisPro")
                    self.assertIsInstance(arcgis_meta, dict)
                    self.assertIsInstance(arcgis_meta.get("requiresCurrent"), bool)
                    self.assertIsInstance(arcgis_meta.get("requiresSdkBridge"), bool)
                    self.assertIsInstance(arcgis_meta.get("gates"), list)

            by_name = {tool.name: tool for tool in tools}
            self.assertTrue(by_name["arcgis_pro_active_view_info"].meta["arcgisPro"]["requiresCurrent"])
            self.assertTrue(by_name["arcgis_pro_window_job_submit"].meta["arcgisPro"]["requiresCurrent"])
            self.assertTrue(by_name["arcgis_pro_select_window"].meta["arcgisPro"]["requiresCurrent"])
            self.assertTrue(by_name["arcgis_pro_detach_window"].meta["arcgisPro"]["requiresCurrent"])
            self.assertFalse(by_name["arcgis_pro_window_status"].meta["arcgisPro"]["requiresCurrent"])
            self.assertFalse(by_name["arcgis_pro_list_windows"].meta["arcgisPro"]["requiresCurrent"])
            self.assertFalse(by_name["arcgis_pro_list_maps"].meta["arcgisPro"]["requiresCurrent"])
            self.assertFalse(
                by_name["arcgis_pro_sdk_bridge_status"].meta["arcgisPro"]["requiresSdkBridge"]
            )
            self.assertTrue(
                by_name["arcgis_pro_sdk_edit_undo"].meta["arcgisPro"]["requiresSdkBridge"]
            )
            self.assertTrue(
                _annotation_bool(
                    by_name["arcgis_pro_sdk_context"].annotations,
                    "read_only_hint",
                    "readOnlyHint",
                )
            )
            sdk_delete = by_name["arcgis_pro_sdk_delete_selected_features"]
            self.assertTrue(
                _annotation_bool(
                    sdk_delete.annotations,
                    "destructive_hint",
                    "destructiveHint",
                )
            )
            self.assertEqual(
                set(sdk_delete.meta["arcgisPro"]["gates"]),
                {
                    "ARCGIS_PRO_MCP_ALLOW_WRITE",
                    "ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE",
                    "ARCGIS_PRO_MCP_SDK_ALLOW_FEATURE_EDITS",
                },
            )

            add_rule = by_name["arcgis_pro_add_attribute_rule"]
            self.assertTrue(
                _annotation_bool(
                    add_rule.annotations,
                    "destructive_hint",
                    "destructiveHint",
                )
            )
            self.assertEqual(
                set(add_rule.meta["arcgisPro"]["gates"]),
                {
                    "ARCGIS_PRO_MCP_ALLOW_WRITE",
                    "ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE",
                },
            )
            self.assertIn(
                "ARCGIS_PRO_MCP_INPUT_ROOTS",
                by_name["arcgis_pro_import_contingent_values"].meta["arcgisPro"]["gates"],
            )
            export_rule_gates = by_name["arcgis_pro_export_attribute_rules"].meta[
                "arcgisPro"
            ]["gates"]
            self.assertEqual(
                export_rule_gates,
                ["ARCGIS_PRO_MCP_ALLOW_WRITE", "ARCGIS_PRO_MCP_EXPORT_ROOT"],
            )

            list_maps_annotations = by_name["arcgis_pro_list_maps"].annotations
            self.assertTrue(
                _annotation_bool(list_maps_annotations, "read_only_hint", "readOnlyHint")
            )
            remove_annotations = by_name["arcgis_pro_remove_layer"].annotations
            self.assertTrue(
                _annotation_bool(remove_annotations, "destructive_hint", "destructiveHint")
            )

            direct = server.arcgis_pro_tool_info("arcgis_pro_environment_info")
            self.assertIsInstance(direct, str)
            self.assertEqual(json.loads(direct)["tool_count"], 1)

            registered_tool_info = by_name["arcgis_pro_tool_info"].fn(
                name="arcgis_pro_environment_info"
            )
            self.assertIsInstance(registered_tool_info, dict)
            self.assertEqual(registered_tool_info["tool_count"], 1)
            self.assertEqual(
                registered_tool_info["tools"][0]["output_schema"]["type"],
                "object",
            )
        finally:
            sys.modules.pop("arcgis_pro_mcp.server", None)
            pkg = sys.modules.get("arcgis_pro_mcp")
            if shim_installed:
                sys.modules.pop("mcp.server.fastmcp", None)
            if previous_fastmcp is not None:
                sys.modules["mcp.server.fastmcp"] = previous_fastmcp
            if previous_server is not None:
                sys.modules["arcgis_pro_mcp.server"] = previous_server
                if pkg is not None:
                    pkg.server = previous_server  # type: ignore[attr-defined]
            elif pkg is not None and hasattr(pkg, "server"):
                delattr(pkg, "server")

    def test_all_460_tools_strict_mcp_contract_compliance(self) -> None:
        from arcgis_pro_mcp import server, tool_protocol

        tools = list(server.mcp._tool_manager.list_tools())
        self.assertEqual(len(tools), 460)
        for tool in tools:
            with self.subTest(tool=tool.name):
                self.assertNotEqual(
                    tool.description,
                    tool_protocol.generated_description(tool.name),
                    f"Tool {tool.name} still uses boilerplate generated_description",
                )
                params = tool.parameters
                self.assertEqual(params.get("type"), "object")
                self.assertIs(params.get("additionalProperties"), False)
                for param_name, schema in params.get("properties", {}).items():
                    self.assertTrue(
                        isinstance(schema.get("description"), str) and schema["description"].strip(),
                        f"{tool.name}.{param_name} missing non-empty description",
                    )
                    self.assertTrue(
                        "type" in schema or "anyOf" in schema,
                        f"{tool.name}.{param_name} missing concrete JSON Schema type/anyOf: {schema}",
                    )
                out_schema = tool.output_schema
                self.assertEqual(out_schema.get("type"), "object")
                self.assertIs(out_schema.get("additionalProperties"), True)
                self.assertTrue((out_schema.get("description") or "").strip())
                out_props = out_schema.get("properties", {})
                for key in ("ok", "status", "reason", "messages"):
                    self.assertIn(key, out_props)

    def test_unknown_arguments_rejected_over_mcp_and_stdio(self) -> None:
        import asyncio

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def _run() -> None:
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "arcgis_pro_mcp"],
            )
            async with stdio_client(params) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    self.assertEqual(len(listed.tools), 460)
                    for item in listed.tools:
                        self.assertIs(item.inputSchema.get("additionalProperties"), False)

                    bad_call = await session.call_tool(
                        "arcgis_pro_server_capabilities",
                        {"compact": True, "bogus_extra_param": 123},
                    )
                    self.assertTrue(bad_call.isError)
                    self.assertTrue(
                        any("bogus_extra_param" in getattr(block, "text", "") for block in bad_call.content)
                    )

                    caps_call = await session.call_tool("arcgis_pro_server_capabilities", {})
                    self.assertFalse(caps_call.isError)
                    caps_wire = json.dumps(caps_call.model_dump(mode="json"), ensure_ascii=False).encode("utf-8")
                    self.assertLess(len(caps_wire), 32_768)
                    self.assertTrue(caps_call.structuredContent["compact"])

                    info_call = await session.call_tool("arcgis_pro_tool_info", {})
                    self.assertFalse(info_call.isError)
                    info_wire = json.dumps(info_call.model_dump(mode="json"), ensure_ascii=False).encode("utf-8")
                    self.assertLess(len(info_wire), 32_768)
                    self.assertEqual(info_call.structuredContent["total_count"], 460)
                    self.assertEqual(info_call.structuredContent["tool_count"], 50)
                    self.assertTrue(info_call.structuredContent["has_more"])
                    self.assertNotIn("input_schema", info_call.structuredContent["tools"][0])

        asyncio.run(_run())

    def test_five_error_returning_tools_signal_is_error_over_mcp(self) -> None:
        import asyncio
        import importlib
        from types import SimpleNamespace
        from unittest.mock import patch

        from mcp.server.fastmcp.exceptions import ToolError
        from mcp.types import CallToolResult

        server = importlib.import_module("arcgis_pro_mcp.server")

        broken_layer = SimpleNamespace(
            name="BrokenLayer",
            longName="BrokenLayer",
            URI="lyr://broken",
            isGroupLayer=False,
            isRasterLayer=False,
            isFeatureLayer=True,
            isBroken=True,
            supports=lambda cap: cap != "SYMBOLOGY",
            listLabelClasses=lambda: (_ for _ in ()).throw(RuntimeError("label boom")),
            listDefinitionQueries=lambda: (_ for _ in ()).throw(RuntimeError("dq boom")),
        )
        fake_map = SimpleNamespace(name="Map", URI="map://1", listLayers=lambda: [broken_layer])
        fake_project = SimpleNamespace(
            listMaps=lambda: [fake_map],
            listBrokenDataSources=lambda: (_ for _ in ()).throw(RuntimeError("broken list boom")),
        )
        fake_arcpy = SimpleNamespace(Describe=lambda _lyr: (_ for _ in ()).throw(RuntimeError("describe boom")))

        async def _call(tool_name: str, args: dict[str, Any]) -> Any:
            return await server.mcp.call_tool(tool_name, args)

        with patch.object(server, "_open_project", return_value=(fake_arcpy, fake_project, "demo.aprx")):
            for tool_name, args in (
                ("arcgis_pro_list_layer_renderers", {"aprx_path": "demo.aprx", "map_name": "Map", "layer_name": "BrokenLayer"}),
                ("arcgis_pro_list_label_classes", {"aprx_path": "demo.aprx", "map_name": "Map", "layer_name": "BrokenLayer"}),
                ("arcgis_pro_get_layer_extent", {"aprx_path": "demo.aprx", "map_name": "Map", "layer_name": "BrokenLayer"}),
                (
                    "arcgis_pro_list_definition_queries",
                    {"aprx_path": "demo.aprx", "map_name": "Map", "member_name": "BrokenLayer"},
                ),
            ):
                with self.subTest(tool=tool_name):
                    res = asyncio.run(_call(tool_name, args))
                    self.assertIsInstance(res, CallToolResult)
                    self.assertTrue(res.isError)
                    self.assertIsInstance(res.structuredContent, dict)
                    self.assertFalse(res.structuredContent["ok"])
                    self.assertEqual(res.structuredContent["status"], "broken_source")

            with self.assertRaisesRegex(ToolError, "broken list boom"):
                asyncio.run(_call("arcgis_pro_list_broken_sources", {"aprx_path": "demo.aprx"}))

    def test_large_result_convert_compacts_text_and_preserves_structured_content(self) -> None:
        import importlib

        from mcp.types import CallToolResult

        server = importlib.import_module("arcgis_pro_mcp.server")

        tool = server.mcp._tool_manager.get_tool("arcgis_pro_tool_info")
        self.assertIsNotNone(tool)
        large_payload = {"ok": True, "count": 500, "items": [{"idx": i, "blob": "x" * 60} for i in range(500)]}
        converted = tool.fn_metadata.convert_result(large_payload)
        self.assertIsInstance(converted, CallToolResult)
        self.assertFalse(converted.isError)
        self.assertEqual(converted.structuredContent["count"], 500)
        self.assertEqual(len(converted.structuredContent["items"]), 500)
        self.assertLess(len(converted.content[0].text.encode("utf-8")), 1024)

    def test_current_proxy_offloads_without_stalling_event_loop(self) -> None:
        import asyncio
        import threading
        from unittest.mock import patch

        from mcp.server.fastmcp import FastMCP

        from arcgis_pro_mcp import pro_attach, tool_protocol

        local_mcp = FastMCP("offload-test")
        entered = threading.Event()
        release = threading.Event()
        thread_ids: list[int] = []

        def project_tool(aprx_path: str) -> dict[str, Any]:
            raise AssertionError(f"CURRENT must not execute locally: {aprx_path}")

        def host_call(*args: Any) -> str:
            thread_ids.append(threading.get_ident())
            entered.set()
            if not release.wait(2):
                raise AssertionError("event loop did not run while waiting on the window host")
            return '{"ok": true}'

        tool_protocol.register_structured_tool(local_mcp, project_tool)
        health = {"ok": True, "ready": True}
        with (
            patch.object(pro_attach, "in_pro_host", return_value=False),
            patch.object(pro_attach, "host_health", return_value=health),
            patch.object(pro_attach, "_cached_confirmed_snapshot", return_value=None),
            patch.object(pro_attach, "host_call", side_effect=host_call),
        ):
            self.assertEqual(pro_attach.install_stdio_proxy(local_mcp), 1)

            async def run() -> None:
                pending = asyncio.create_task(local_mcp.call_tool("project_tool", {"aprx_path": "CURRENT"}))
                try:
                    for _ in range(200):
                        if entered.is_set():
                            break
                        await asyncio.sleep(0.005)
                    self.assertTrue(entered.is_set())
                    self.assertFalse(pending.done())
                    self.assertEqual(len(await local_mcp.list_tools()), 1)
                    self.assertNotEqual(thread_ids, [threading.get_ident()])
                finally:
                    release.set()
                    await pending

            asyncio.run(run())

    def test_cached_file_project_save_and_copy_stay_on_server_thread(self) -> None:
        import asyncio
        import os
        import tempfile
        import threading
        from types import SimpleNamespace
        from unittest.mock import patch

        from mcp.server.fastmcp import FastMCP

        from arcgis_pro_mcp import pro_attach, server, tool_protocol

        owner_thread = threading.get_ident()
        calls: list[str] = []

        class FakeProject:
            def __init__(self, _path: str) -> None:
                self.check_thread()
                calls.append("open")

            def check_thread(self) -> None:
                if threading.get_ident() != owner_thread:
                    raise AssertionError("ArcPy project touched outside its owning server thread")

            def save(self) -> None:
                self.check_thread()
                calls.append("save")

            def saveACopy(self, _out_path: str) -> None:
                self.check_thread()
                calls.append("copy")

        local_mcp = FastMCP("project-owner-test")
        for fn in (server.arcgis_pro_save_project, server.arcgis_pro_save_project_copy):
            tool_protocol.register_structured_tool(local_mcp, fn, name=fn.__name__)

        with (
            tempfile.TemporaryDirectory() as root,
            patch.object(pro_attach, "in_pro_host", return_value=False),
            patch.object(server, "_arcpy", return_value=SimpleNamespace(mp=SimpleNamespace(ArcGISProject=FakeProject))),
            patch.dict(os.environ, clear=True),
        ):
            self.assertEqual(pro_attach.install_stdio_proxy(local_mcp), 2)
            os.environ.update({
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_PROJECT_ROOTS": root,
                "ARCGIS_PRO_MCP_EXPORT_ROOT": root,
            })
            aprx = Path(root) / "mock.aprx"
            aprx.touch()
            server.clear_project_cache()
            try:
                async def run() -> None:
                    await asyncio.gather(
                        local_mcp.call_tool("arcgis_pro_save_project", {"aprx_path": str(aprx)}),
                        local_mcp.call_tool(
                            "arcgis_pro_save_project_copy",
                            {"aprx_path": str(aprx), "output_aprx_path": str(Path(root) / "mock-copy.aprx")},
                        ),
                    )

                asyncio.run(run())
                self.assertEqual(server.project_cache_stats()["size"], 1)
            finally:
                server.clear_project_cache()
        self.assertEqual(calls, ["open", "save", "copy"])

    def test_twelve_tools_return_preredacted_payload_inside_structured_context(self) -> None:
        import importlib
        from types import SimpleNamespace
        from unittest.mock import patch

        from arcgis_pro_mcp import tool_protocol

        server = importlib.import_module("arcgis_pro_mcp.server")

        fake_sr = SimpleNamespace(name="WGS84", factoryCode=4326, type="Geographic", exportToString=lambda: "GEOGCS[]")
        fake_ext = SimpleNamespace(XMin=0.0, YMin=0.0, XMax=1.0, YMax=1.0, spatialReference=fake_sr)
        fake_cam = SimpleNamespace(scale=1000.0, heading=0.0, pitch=0.0, roll=0.0, mode="2D", getExtent=lambda: fake_ext)
        fake_lyr = SimpleNamespace(
            name="Roads",
            longName="Roads",
            URI="lyr://1",
            isGroupLayer=False,
            isFeatureLayer=True,
            isRasterLayer=False,
            visible=True,
            dataSource="C:/data/roads.shp",
        )
        fake_tbl = SimpleNamespace(name="Attr", isVisible=True, dataSource="C:/data/attr.dbf")
        fake_bkmk = SimpleNamespace(name="B1", description="desc", hasThumbnail=False, map=None, mapFrame=None)
        fake_map = SimpleNamespace(
            name="Map",
            URI="map://1",
            listLayers=lambda: [fake_lyr],
            listTables=lambda: [fake_tbl],
            listBookmarks=lambda: [fake_bkmk],
            spatialReference=fake_sr,
            defaultCamera=fake_cam,
        )
        fake_mf = SimpleNamespace(name="MF1", type="MAPFRAME_ELEMENT", map=fake_map, camera=fake_cam)
        fake_lyt = SimpleNamespace(name="Layout", URI="lyt://1", listElements=lambda _et=None: [fake_mf])
        fake_rep = SimpleNamespace(name="Report1")
        fake_project = SimpleNamespace(
            listMaps=lambda: [fake_map],
            listLayouts=lambda: [fake_lyt],
            listReports=lambda: [fake_rep],
            listBrokenDataSources=lambda: [],
        )

        calls = [
            (server.arcgis_pro_list_maps, ("demo.aprx",)),
            (server.arcgis_pro_project_summary, ("demo.aprx",)),
            (server.arcgis_pro_list_layers, ("demo.aprx", "Map")),
            (server.arcgis_pro_list_tables, ("demo.aprx", "Map")),
            (server.arcgis_pro_map_spatial_reference, ("demo.aprx", "Map")),
            (server.arcgis_pro_map_camera, ("demo.aprx", "Map")),
            (server.arcgis_pro_list_bookmarks, ("demo.aprx", "Map")),
            (server.arcgis_pro_layer_properties, ("demo.aprx", "Map", "Roads")),
            (server.arcgis_pro_list_layouts, ("demo.aprx",)),
            (server.arcgis_pro_list_reports, ("demo.aprx",)),
            (server.arcgis_pro_list_layout_elements, ("demo.aprx", "Layout")),
            (server.arcgis_pro_mapframe_extent, ("demo.aprx", "Layout", "MF1")),
        ]
        token = tool_protocol._IN_STRUCTURED_TOOL.set(True)
        try:
            with patch.object(server, "_open_project", return_value=(object(), fake_project, "demo.aprx")):
                for fn, args in calls:
                    with self.subTest(tool=fn.__name__):
                        result = fn(*args)
                        self.assertIsInstance(result, tool_protocol._PreRedactedPayload)
        finally:
            tool_protocol._IN_STRUCTURED_TOOL.reset(token)


if __name__ == "__main__":
    unittest.main()
