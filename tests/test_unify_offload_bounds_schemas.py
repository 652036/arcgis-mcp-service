from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import threading
import time
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, TextContent

from arcgis_pro_mcp import pro_attach, pro_host, tool_protocol
from arcgis_pro_mcp.tools import (
    cartography_publishing,
    core_window,
    enterprise_utility_sdk,
    gp_raster,
    project_map,
)


def _find_empty_array_items(schema: Any, path: str = "") -> list[str]:
    hits: list[str] = []
    if isinstance(schema, dict):
        if schema.get("type") == "array" and schema.get("items") == {}:
            hits.append(path)
        for key, value in schema.items():
            child_path = f"{path}.{key}" if path else key
            hits.extend(_find_empty_array_items(value, child_path))
    elif isinstance(schema, list):
        for index, value in enumerate(schema):
            hits.extend(_find_empty_array_items(value, f"{path}[{index}]"))
    return hits


class UnifyOffloadBoundsSchemasTests(unittest.TestCase):
    def test_offload_markers_cover_all_sdk_and_loopback_window_tools_only(self) -> None:
        server = importlib.import_module("arcgis_pro_mcp.server")

        sdk_tools = [
            name
            for name in sorted(server.mcp._tool_manager._tools)
            if name.startswith("arcgis_pro_sdk_")
        ]
        self.assertEqual(len(sdk_tools), 22)

        loopback_window_tools = (
            "arcgis_pro_server_capabilities",
            "arcgis_pro_window_status",
            "arcgis_pro_list_windows",
            "arcgis_pro_select_window",
            "arcgis_pro_detach_window",
            "arcgis_pro_window_job_submit",
            "arcgis_pro_window_job_status",
            "arcgis_pro_window_job_cancel",
            "arcgis_pro_window_wait_for_change",
        )

        non_arcpy_disk_tools = (
            "arcgis_pro_get_artifact_digest",
            "arcgis_pro_list_projects",
            "arcgis_pro_analysis_asset_info",
            "arcgis_pro_analysis_result_status",
        )

        for name in (*sdk_tools, *loopback_window_tools, *non_arcpy_disk_tools):
            with self.subTest(tool=name):
                registered = server.mcp._tool_manager.get_tool(name)
                self.assertIsNotNone(registered)
                raw_fn = getattr(registered.fn, "__arcgis_raw_fn__", registered.fn)
                self.assertTrue(getattr(raw_fn, "__arcgis_always_offload__", False))
                self.assertTrue(getattr(registered.fn, "__arcgis_always_offload__", False))

        # File-mode in-process ArcPy tools must stay on the server thread.
        for name in (
            "arcgis_pro_environment_info",
            "arcgis_pro_project_summary",
            "arcgis_pro_list_fields",
            "arcgis_pro_save_project",
            "arcgis_pro_da_insert_features",
        ):
            with self.subTest(in_process_tool=name):
                registered = server.mcp._tool_manager.get_tool(name)
                self.assertIsNotNone(registered)
                raw_fn = getattr(registered.fn, "__arcgis_raw_fn__", registered.fn)
                self.assertFalse(getattr(raw_fn, "__arcgis_always_offload__", False))

    def test_concurrency_heartbeats_continue_during_window_and_sdk_offloaded_calls(self) -> None:
        server = importlib.import_module("arcgis_pro_mcp.server")
        local_mcp = FastMCP("offload-heartbeat-test")
        for fn in (
            core_window.arcgis_pro_server_capabilities,
            core_window.arcgis_pro_window_wait_for_change,
            core_window.arcgis_pro_detach_window,
            enterprise_utility_sdk.arcgis_pro_sdk_wait_events,
            enterprise_utility_sdk.arcgis_pro_sdk_bridge_status,
        ):
            spec = fn.__arcgis_tool_spec__
            tool_protocol.register_structured_tool(local_mcp, fn, name=spec[0], description=spec[1])

        with patch.object(pro_attach, "in_pro_host", return_value=False):
            self.assertEqual(pro_attach.install_stdio_proxy(local_mcp), 5)

        async def _assert_offloaded_with_heartbeats(
            tool_name: str,
            args: dict[str, Any],
            entered: threading.Event,
            release: threading.Event,
            worker_threads: list[int],
        ) -> None:
            loop_thread = threading.get_ident()
            ticks = 0

            async def heartbeat() -> None:
                nonlocal ticks
                while not release.is_set():
                    ticks += 1
                    await anyio.sleep(0.01)

            async def call_and_release() -> None:
                async with anyio.create_task_group() as inner:
                    async def driver() -> None:
                        for _ in range(200):
                            if entered.is_set():
                                break
                            await anyio.sleep(0.005)
                        self.assertTrue(entered.is_set(), f"{tool_name} never entered blocking call")
                        # Let heartbeat accumulate several ticks while worker thread is blocked.
                        await anyio.sleep(0.06)
                        release.set()

                    inner.start_soon(driver)
                    await local_mcp.call_tool(tool_name, args)

            async with anyio.create_task_group() as tg:
                tg.start_soon(heartbeat)
                await call_and_release()

            self.assertGreaterEqual(ticks, 3, f"Event loop stalled during {tool_name} (ticks={ticks})")
            self.assertTrue(worker_threads)
            self.assertNotEqual(worker_threads[0], loop_thread)

        # 1. arcgis_pro_window_wait_for_change
        entered = threading.Event()
        release = threading.Event()
        threads: list[int] = []

        def fake_wait_window(after_revision: int, timeout_ms: int) -> dict[str, Any]:
            threads.append(threading.get_ident())
            entered.set()
            release.wait(2.0)
            return {"ok": True, "revision": after_revision + 1}

        with patch.object(pro_attach, "wait_for_window_change", side_effect=fake_wait_window):
            anyio.run(
                _assert_offloaded_with_heartbeats,
                "arcgis_pro_window_wait_for_change",
                {"after_revision": 1, "timeout_ms": 500},
                entered,
                release,
                threads,
            )

        # 2. arcgis_pro_detach_window
        entered = threading.Event()
        release = threading.Event()
        threads = []

        def fake_detach() -> str:
            threads.append(threading.get_ident())
            entered.set()
            release.wait(2.0)
            return json.dumps({"ok": True, "detached": True})

        with patch.object(server, "_detach_selected_window", side_effect=fake_detach):
            anyio.run(
                _assert_offloaded_with_heartbeats,
                "arcgis_pro_detach_window",
                {"process_id": 0},
                entered,
                release,
                threads,
            )

        # 3. arcgis_pro_sdk_wait_events
        entered = threading.Event()
        release = threading.Event()
        threads = []

        def fake_sdk_wait(sdk_session_ref: str, after: int = 0, limit: int = 128, wait_ms: int = 30000) -> dict[str, Any]:
            del sdk_session_ref, limit, wait_ms
            threads.append(threading.get_ident())
            entered.set()
            release.wait(2.0)
            return {"ok": True, "events": [], "after": after}

        with patch.object(server.sdk_bridge, "wait_events", side_effect=fake_sdk_wait):
            anyio.run(
                _assert_offloaded_with_heartbeats,
                "arcgis_pro_sdk_wait_events",
                {"sdk_session_ref": "sess-1", "after": 0, "wait_ms": 500},
                entered,
                release,
                threads,
            )

        # 4. arcgis_pro_sdk_bridge_status
        entered = threading.Event()
        release = threading.Event()
        threads = []

        def fake_bridge_status(process_id: int = 0) -> dict[str, Any]:
            del process_id
            threads.append(threading.get_ident())
            entered.set()
            release.wait(2.0)
            return {"ok": True, "attached": False}

        with patch.object(server.sdk_bridge, "bridge_status", side_effect=fake_bridge_status):
            anyio.run(
                _assert_offloaded_with_heartbeats,
                "arcgis_pro_sdk_bridge_status",
                {"process_id": 0},
                entered,
                release,
                threads,
            )

        # 5. arcgis_pro_server_capabilities
        entered = threading.Event()
        release = threading.Event()
        threads = []

        def fake_window_status_fields(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            threads.append(threading.get_ident())
            entered.set()
            release.wait(2.0)
            return {"window_host_attached": False, "host_ready": False}

        with patch.object(server, "_window_status_fields", side_effect=fake_window_status_fields):
            anyio.run(
                _assert_offloaded_with_heartbeats,
                "arcgis_pro_server_capabilities",
                {"compact": True},
                entered,
                release,
                threads,
            )

    def test_concurrency_heartbeats_continue_during_non_arcpy_disk_offloaded_calls(self) -> None:
        server = importlib.import_module("arcgis_pro_mcp.server")
        local_mcp = FastMCP("offload-disk-heartbeat-test")
        for fn in (
            cartography_publishing.arcgis_pro_get_artifact_digest,
            project_map.arcgis_pro_list_projects,
            gp_raster.arcgis_pro_analysis_asset_info,
            gp_raster.arcgis_pro_analysis_result_status,
        ):
            spec = fn.__arcgis_tool_spec__
            tool_protocol.register_structured_tool(local_mcp, fn, name=spec[0], description=spec[1])

        with patch.object(pro_attach, "in_pro_host", return_value=False):
            self.assertEqual(pro_attach.install_stdio_proxy(local_mcp), 4)

        async def _assert_offloaded_with_heartbeats(
            tool_name: str,
            args: dict[str, Any],
            entered: threading.Event,
            release: threading.Event,
            worker_threads: list[int],
        ) -> None:
            loop_thread = threading.get_ident()
            ticks = 0

            async def heartbeat() -> None:
                nonlocal ticks
                while not release.is_set():
                    ticks += 1
                    await anyio.sleep(0.01)

            async def call_and_release() -> None:
                async with anyio.create_task_group() as inner:
                    async def driver() -> None:
                        for _ in range(200):
                            if entered.is_set():
                                break
                            await anyio.sleep(0.005)
                        self.assertTrue(entered.is_set(), f"{tool_name} never entered blocking call")
                        await anyio.sleep(0.06)
                        release.set()

                    inner.start_soon(driver)
                    await local_mcp.call_tool(tool_name, args)

            async with anyio.create_task_group() as tg:
                tg.start_soon(heartbeat)
                await call_and_release()

            self.assertGreaterEqual(ticks, 3, f"Event loop stalled during {tool_name} (ticks={ticks})")
            self.assertTrue(worker_threads)
            self.assertNotEqual(worker_threads[0], loop_thread)

        # 1. arcgis_pro_get_artifact_digest
        entered = threading.Event()
        release = threading.Event()
        threads: list[int] = []

        def fake_artifact_digest(artifact_path: str) -> dict[str, Any]:
            threads.append(threading.get_ident())
            entered.set()
            release.wait(2.0)
            return {"path": artifact_path, "sha256": "0" * 64, "size_bytes": 128}

        with patch.object(server.publishing, "artifact_digest", side_effect=fake_artifact_digest):
            anyio.run(
                _assert_offloaded_with_heartbeats,
                "arcgis_pro_get_artifact_digest",
                {"artifact_path": "C:/exports/demo.sd"},
                entered,
                release,
                threads,
            )

        # 2. arcgis_pro_list_projects
        entered = threading.Event()
        release = threading.Event()
        threads = []

        def fake_scandir(_root: str) -> Any:
            threads.append(threading.get_ident())
            entered.set()
            release.wait(2.0)
            return nullcontext(iter(()))

        with (
            patch.object(server, "project_roots", return_value=["C:/projects"]),
            patch.object(project_map, "scandir", side_effect=fake_scandir),
        ):
            anyio.run(
                _assert_offloaded_with_heartbeats,
                "arcgis_pro_list_projects",
                {"max_items": 10, "max_scan_entries": 100},
                entered,
                release,
                threads,
            )

        # 3. arcgis_pro_analysis_asset_info
        entered = threading.Event()
        release = threading.Event()
        threads = []

        def fake_asset_info(
            dataset_path: str, role: str, identity_basis: str, vector_layer: str = ""
        ) -> dict[str, Any]:
            threads.append(threading.get_ident())
            entered.set()
            release.wait(2.0)
            return {
                "asset_id": "sha256:" + ("a" * 64),
                "path": dataset_path,
                "role": role,
                "identity_basis": identity_basis,
                "vector_layer": vector_layer,
            }

        with patch.object(server.raster_checked, "asset_info", side_effect=fake_asset_info):
            anyio.run(
                _assert_offloaded_with_heartbeats,
                "arcgis_pro_analysis_asset_info",
                {
                    "dataset_path": "C:/inputs/dem.tif",
                    "role": "CONTINUOUS",
                    "identity_basis": "elevation-dem",
                },
                entered,
                release,
                threads,
            )

        # 4. arcgis_pro_analysis_result_status
        entered = threading.Event()
        release = threading.Event()
        threads = []

        def fake_result_status(run_id: str) -> dict[str, Any]:
            threads.append(threading.get_ident())
            entered.set()
            release.wait(2.0)
            return {"run_id": run_id, "eligible_for_downstream": True, "checks": []}

        with patch.object(server.raster_checked, "result_status", side_effect=fake_result_status):
            anyio.run(
                _assert_offloaded_with_heartbeats,
                "arcgis_pro_analysis_result_status",
                {"run_id": "11111111-1111-4111-8111-111111111111"},
                entered,
                release,
                threads,
            )

    def test_all_22_sdk_tools_have_always_offload_predicate_after_proxy_install(self) -> None:
        server = importlib.import_module("arcgis_pro_mcp.server")
        local_mcp = FastMCP("sdk-22-proxy-test")
        sdk_specs = [
            spec
            for spec in (
                getattr(value, "__arcgis_tool_spec__", None) and (value, value.__arcgis_tool_spec__)
                for value in vars(enterprise_utility_sdk).values()
            )
            if spec is not None and spec[1][0].startswith("arcgis_pro_sdk_")
        ]
        self.assertEqual(len(sdk_specs), 22)
        for fn, (name, desc) in sdk_specs:
            tool_protocol.register_structured_tool(local_mcp, fn, name=name, description=desc)

        with patch.object(pro_attach, "in_pro_host", return_value=False):
            self.assertEqual(pro_attach.install_stdio_proxy(local_mcp), 22)

        for _, (name, _) in sdk_specs:
            with self.subTest(sdk_tool=name):
                registered = local_mcp._tool_manager.get_tool(name)
                self.assertIsNotNone(registered)
                predicate = getattr(registered.fn, "__arcgis_should_offload__", None)
                self.assertTrue(callable(predicate))
                self.assertTrue(predicate({}))

        del server

    def test_project_summary_max_broken_list_zero_and_item_caps(self) -> None:
        server = importlib.import_module("arcgis_pro_mcp.server")

        fake_project = SimpleNamespace(
            listMaps=lambda: [SimpleNamespace(name=f"Map{i}") for i in range(15)],
            listLayouts=lambda: [SimpleNamespace(name=f"Layout{i}") for i in range(12)],
            listReports=lambda: [SimpleNamespace(name=f"Report{i}") for i in range(8)],
            listBrokenDataSources=lambda: [
                SimpleNamespace(name=f"Broken{i}", longName=f"G\\Broken{i}", dataSource=f"C:/missing/{i}.shp")
                for i in range(120)
            ],
        )

        with patch.object(server, "_open_project", return_value=(object(), fake_project, "demo.aprx")):
            raw = server.arcgis_pro_project_summary("demo.aprx", max_broken_list=0, max_items=5)
            data = json.loads(raw)

        self.assertEqual(data["broken_data_source_total"], 120)
        self.assertEqual(data["broken_data_sources_sample"], [])
        self.assertTrue(data["broken_data_sources_truncated"])

        self.assertEqual(data["map_count"], 15)
        self.assertEqual(data["layout_count"], 12)
        self.assertEqual(data["report_count"], 8)
        self.assertEqual(len(data["maps"]), 5)
        self.assertEqual(len(data["layouts"]), 5)
        self.assertEqual(len(data["reports"]), 5)
        self.assertTrue(data["maps_truncated"])
        self.assertTrue(data["layouts_truncated"])
        self.assertTrue(data["reports_truncated"])
        self.assertEqual(data["total_count"], 35)
        self.assertTrue(data["truncated"])

        with patch.object(server, "_open_project", return_value=(object(), fake_project, "demo.aprx")):
            untruncated = json.loads(
                server.arcgis_pro_project_summary("demo.aprx", max_broken_list=200, max_items=50)
            )
        self.assertEqual(len(untruncated["broken_data_sources_sample"]), 120)
        self.assertFalse(untruncated["broken_data_sources_truncated"])
        self.assertFalse(untruncated["maps_truncated"])
        self.assertFalse(untruncated["layouts_truncated"])
        self.assertFalse(untruncated["reports_truncated"])
        self.assertFalse(untruncated["truncated"])

    def test_list_broken_sources_and_list_fields_enforce_max_items(self) -> None:
        server = importlib.import_module("arcgis_pro_mcp.server")

        fake_project = SimpleNamespace(
            listBrokenDataSources=lambda: [
                SimpleNamespace(name=f"B{i}", longName=f"B{i}", dataSource=f"C:/data/{i}.shp")
                for i in range(25)
            ]
        )
        with patch.object(server, "_open_project", return_value=(object(), fake_project, "demo.aprx")):
            capped = json.loads(server.arcgis_pro_list_broken_sources("demo.aprx", max_items=10))
            full = json.loads(server.arcgis_pro_list_broken_sources("demo.aprx", max_items=50))
            clamped_min = json.loads(server.arcgis_pro_list_broken_sources("demo.aprx", max_items=0))

        self.assertEqual(capped["broken_count"], 10)
        self.assertEqual(len(capped["broken_sources"]), 10)
        self.assertEqual(capped["total_count"], 25)
        self.assertTrue(capped["truncated"])

        self.assertEqual(full["broken_count"], 25)
        self.assertEqual(full["total_count"], 25)
        self.assertFalse(full["truncated"])

        self.assertEqual(clamped_min["broken_count"], 1)
        self.assertTrue(clamped_min["truncated"])

        fake_fields = [
            SimpleNamespace(
                name=f"F{i}",
                type="String",
                aliasName=f"Field {i}",
                length=64,
                precision=0,
                scale=0,
                isNullable=True,
                editable=True,
                required=False,
                domain="",
            )
            for i in range(30)
        ]
        fake_arcpy = SimpleNamespace(ListFields=lambda _path: fake_fields)
        with (
            patch.object(server, "_arcpy", return_value=fake_arcpy),
            patch.object(server, "validate_input_path_optional", side_effect=lambda p, _label: p),
        ):
            capped_fields = json.loads(server.arcgis_pro_list_fields("C:/data/roads.shp", max_items=7))
            all_fields = json.loads(server.arcgis_pro_list_fields("C:/data/roads.shp", max_items=100))

        self.assertEqual(capped_fields["field_count"], 7)
        self.assertEqual(len(capped_fields["fields"]), 7)
        self.assertEqual(capped_fields["total_count"], 30)
        self.assertTrue(capped_fields["truncated"])

        self.assertEqual(all_fields["field_count"], 30)
        self.assertEqual(all_fields["total_count"], 30)
        self.assertFalse(all_fields["truncated"])

    def test_all_registered_tools_have_zero_empty_array_item_schemas(self) -> None:
        server = importlib.import_module("arcgis_pro_mcp.server")

        async def _list_tools() -> list[Any]:
            return await server.mcp.list_tools()

        tools = asyncio.run(_list_tools())
        self.assertGreaterEqual(len(tools), 460)

        empty_hits: list[str] = []
        for tool in tools:
            empty_hits.extend(_find_empty_array_items(tool.inputSchema, tool.name))
        self.assertEqual(empty_hits, [])

        # Confirm the 3 previously untyped tools now compile via _STR_ANNOTATION_SCHEMAS with typed inner arrays.
        by_name = {tool.name: tool.inputSchema for tool in tools}
        rows_items = by_name["arcgis_pro_da_insert_features"]["properties"]["rows"]["items"]
        self.assertEqual(rows_items["type"], "array")
        self.assertIn("anyOf", rows_items["items"])

        nodata_items = by_name["arcgis_pro_raster_set_nodata"]["properties"]["nodata_values"]["items"]
        self.assertEqual(nodata_items["type"], "array")
        self.assertIn("anyOf", nodata_items["items"])

        mosaic_prop = by_name["arcgis_pro_create_mosaic_dataset"]["properties"]["product_band_definitions"]
        self.assertIn("anyOf", mosaic_prop)
        mosaic_inner = mosaic_prop["anyOf"][0]["items"]
        self.assertEqual(mosaic_inner["type"], "array")
        self.assertIn("anyOf", mosaic_inner["items"])

    def test_convert_structured_result_serializes_small_dict_once(self) -> None:
        server = importlib.import_module("arcgis_pro_mcp.server")
        tool = server.mcp._tool_manager.get_tool("arcgis_pro_tool_info")
        self.assertIsNotNone(tool)

        payload = {"ok": True, "count": 3, "items": ["a", "b", "c"]}
        real_dumps = tool_protocol.json.dumps
        call_count = 0

        def counting_dumps(*args: Any, **kwargs: Any) -> str:
            nonlocal call_count
            call_count += 1
            return real_dumps(*args, **kwargs)

        with patch.object(tool_protocol.json, "dumps", side_effect=counting_dumps):
            converted = tool.fn_metadata.convert_result(payload)

        self.assertEqual(call_count, 1)
        self.assertIsInstance(converted, CallToolResult)
        self.assertFalse(converted.isError)
        self.assertEqual(converted.structuredContent, payload)
        self.assertEqual(len(converted.content), 1)
        self.assertIsInstance(converted.content[0], TextContent)
        self.assertEqual(json.loads(converted.content[0].text), payload)

    def test_pro_host_active_view_snapshot_streaming_oid_digest_parity(self) -> None:
        cases = [
            [1],
            [5, 2, 9, 1, 100],
            [-3, 0, 42, 42, 7],
            list(range(2000, 0, -1)),
        ]
        for raw_oids in cases:
            expected_digest = hashlib.sha256(
                json.dumps(sorted(int(v) for v in raw_oids)).encode("utf-8")
            ).hexdigest()

            fake_layer = SimpleNamespace(
                name="Parcels",
                URI="CIMPATH=parcels.xml",
                getSelectionSet=lambda oids=raw_oids: list(oids),
            )
            fake_map = SimpleNamespace(name="MainMap", listLayers=lambda lyr=fake_layer: [lyr])
            fake_view = SimpleNamespace(name="MainView", map=fake_map, camera=SimpleNamespace())
            fake_project = SimpleNamespace(activeView=fake_view, activeMap=fake_map)

            with patch.object(pro_host.json, "dumps", side_effect=AssertionError("json.dumps must not be called")):
                snapshot = pro_host._active_view_snapshot(fake_project)

            self.assertIsNotNone(snapshot)
            self.assertEqual(len(snapshot["selections"]), 1)
            self.assertEqual(snapshot["selections"][0]["count"], len(raw_oids))
            self.assertEqual(snapshot["selections"][0]["oid_digest"], expected_digest)

        # Also verify empty list parity on helper directly.
        self.assertEqual(
            pro_host._hash_sorted_oids([]),
            hashlib.sha256(b"[]").hexdigest(),
        )
        time.sleep(0)


if __name__ == "__main__":
    unittest.main()
