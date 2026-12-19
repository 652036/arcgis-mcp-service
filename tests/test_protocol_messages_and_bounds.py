from __future__ import annotations

import importlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import anyio
import jsonschema
from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult

from arcgis_pro_mcp import data_integrity, dataset_management, enterprise_gdb, tool_protocol
from arcgis_pro_mcp.tools import gp_raster


def _call_registered_tool(tool_name: str, arguments: dict[str, Any]) -> CallToolResult:
    server = importlib.import_module("arcgis_pro_mcp.server")
    tool = server.mcp._tool_manager.get_tool(tool_name)
    assert tool is not None, f"Tool {tool_name} is not registered"

    async def _run() -> Any:
        raw_result = await tool.fn_metadata.call_fn_with_arg_validation(
            tool.fn,
            tool.is_async,
            arguments,
            None,
        )
        return tool.fn_metadata.convert_result(raw_result)

    result = anyio.run(_run)
    assert isinstance(result, CallToolResult)
    return result


class ProtocolMessagesNormalizationTests(unittest.TestCase):
    def test_all_11_tools_validate_against_documented_output_schema(self) -> None:
        server = importlib.import_module("arcgis_pro_mcp.server")

        string_message_payloads: dict[str, dict[str, Any]] = {
            "arcgis_pro_gp_run_tool": {
                "ok": True,
                "tool_name": "analysis.Buffer",
                "messages": "Start Time: 12:00:00\n\nSucceeded at 12:00:01\r\n",
            },
            "arcgis_pro_gp_calculate_field": {
                "ok": True,
                "in_table": "C:/data/parcels.gdb/Parcels",
                "field_name": "STATUS",
                "expression_type": "ARCADE",
                "rows_targeted": 10,
                "count_verified": True,
                "messages": "Calculated 10 rows\nDone",
            },
            "arcgis_pro_gp_calculate_geometry": {
                "ok": True,
                "in_features": "C:/data/parcels.gdb/Parcels",
                "geometry_property": [["AREA_SQM", "AREA_GEODESIC"]],
                "rows_targeted": 10,
                "count_verified": True,
                "messages": "Geometry attributes updated",
            },
            "arcgis_pro_gp_delete_field": {
                "in_table": "C:/data/parcels.gdb/Parcels",
                "deleted_fields": ["TEMP_COL"],
                "verified": True,
                "messages": "",
            },
            "arcgis_pro_add_relate": {
                "relate_name": "Rel1",
                "cardinality": "ONE_TO_MANY",
                "messages": "Relate created\nActive in map",
                "persistent": False,
            },
            "arcgis_pro_remove_relate": {
                "relate_name": "Rel1",
                "removed": True,
                "messages": "Relate removed",
            },
        }

        dict_list_message_payloads: dict[str, dict[str, Any]] = {
            "arcgis_pro_current_map_run_analysis": {
                "ok": True,
                "tool": "analysis.Buffer",
                "messages": [
                    {"severity": 0, "text": "Start Time: 12:00:00"},
                    {"severity": 1, "text": "Warning: partial extent"},
                ],
            },
            "arcgis_pro_network_solve_route": {
                "ok": True,
                "travel_mode": "Driving Time",
                "messages": [
                    {"severity": "Informative", "message": "Route solved"},
                    {"severity": "Warning", "message": "Stop 2 snapped 12m"},
                ],
            },
            "arcgis_pro_network_solve_service_area": {
                "ok": True,
                "travel_mode": "Driving Time",
                "messages": [{"severity": "Informative", "message": "Service area polygons built"}],
            },
            "arcgis_pro_network_solve_closest_facility": {
                "ok": True,
                "travel_mode": "Driving Time",
                "messages": [{"severity": "Informative", "message": "Closest facility solved"}],
            },
            "arcgis_pro_network_solve_od_cost_matrix": {
                "ok": True,
                "travel_mode": "Driving Time",
                "messages": [{"severity": "Warning", "message": "1 origin unlocated"}],
            },
        }

        for tool_name, payload in string_message_payloads.items():
            with self.subTest(string_tool=tool_name):
                tool = server.mcp._tool_manager.get_tool(tool_name)
                self.assertIsNotNone(tool)
                converted = tool.fn_metadata.convert_result(dict(payload))
                self.assertIsInstance(converted, CallToolResult)
                self.assertFalse(converted.isError)
                sc = converted.structuredContent
                self.assertIsInstance(sc, dict)
                jsonschema.validate(instance=sc, schema=tool.output_schema)
                self.assertIsInstance(sc["messages"], list)
                self.assertTrue(all(isinstance(m, str) for m in sc["messages"]))
                self.assertNotIn("message_details", sc)
                self.assertEqual(json.loads(converted.content[0].text), sc)

        for tool_name, payload in dict_list_message_payloads.items():
            with self.subTest(dict_list_tool=tool_name):
                tool = server.mcp._tool_manager.get_tool(tool_name)
                self.assertIsNotNone(tool)
                converted = tool.fn_metadata.convert_result(dict(payload))
                self.assertIsInstance(converted, CallToolResult)
                self.assertFalse(converted.isError)
                sc = converted.structuredContent
                self.assertIsInstance(sc, dict)
                jsonschema.validate(instance=sc, schema=tool.output_schema)
                self.assertIsInstance(sc["messages"], list)
                self.assertEqual(len(sc["messages"]), len(payload["messages"]))
                self.assertTrue(all(isinstance(m, str) and m for m in sc["messages"]))
                self.assertEqual(sc["message_details"], payload["messages"])
                self.assertEqual(json.loads(converted.content[0].text), sc)

    def test_messages_normalization_redacts_secrets_and_preserves_fast_path(self) -> None:
        server = importlib.import_module("arcgis_pro_mcp.server")
        tool = server.mcp._tool_manager.get_tool("arcgis_pro_gp_run_tool")
        self.assertIsNotNone(tool)

        # Secret redaction in string messages
        str_res = tool.fn_metadata.convert_result(
            {"ok": True, "messages": "Connected with password=supersecret\nBearer abc123token"}
        )
        self.assertEqual(len(str_res.structuredContent["messages"]), 2)
        for line in str_res.structuredContent["messages"]:
            self.assertNotIn("supersecret", line)
            self.assertNotIn("abc123token", line)
            self.assertIn("[REDACTED]", line)

        # Secret redaction in dict messages and preserved message_details
        dict_res = tool.fn_metadata.convert_result(
            {
                "ok": True,
                "messages": [{"severity": "Warning", "message": "token=topsecret999 failed"}],
            }
        )
        self.assertNotIn("topsecret999", dict_res.structuredContent["messages"][0])
        self.assertIn("[REDACTED]", dict_res.structuredContent["messages"][0])
        self.assertNotIn("topsecret999", dict_res.structuredContent["message_details"][0]["message"])
        self.assertIn("[REDACTED]", dict_res.structuredContent["message_details"][0]["message"])

        # Fast path: absent messages or already list[str] returns the exact same dict without copying
        no_msg = {"ok": True, "count": 1}
        self.assertIs(tool_protocol._normalize_structured_messages(no_msg), no_msg)

        already_normalized = {"ok": True, "messages": ["a", "b"]}
        self.assertIs(
            tool_protocol._normalize_structured_messages(already_normalized),
            already_normalized,
        )

    def test_end_to_end_gp_run_tool_normalizes_string_messages(self) -> None:
        server = importlib.import_module("arcgis_pro_mcp.server")
        with (
            patch.object(server, "_arcpy", return_value=object()),
            patch.object(server.gp_generic, "run_tool", return_value="Step 1\n\nStep 2"),
        ):
            result = _call_registered_tool(
                "arcgis_pro_gp_run_tool",
                {"tool_name": "analysis.Buffer", "parameters": {}},
            )
        self.assertFalse(result.isError)
        self.assertEqual(result.structuredContent["messages"], ["Step 1", "Step 2"])
        tool = server.mcp._tool_manager.get_tool("arcgis_pro_gp_run_tool")
        jsonschema.validate(instance=result.structuredContent, schema=tool.output_schema)


class StructuredErrorPayloadTests(unittest.TestCase):
    def test_is_structured_error_payload_handles_null_and_empty_error(self) -> None:
        self.assertFalse(tool_protocol._is_structured_error_payload({"execution_status": "SUCCEEDED", "error": None}))
        self.assertFalse(tool_protocol._is_structured_error_payload({"ok": True, "error": ""}))
        self.assertTrue(tool_protocol._is_structured_error_payload({"execution_status": "FAILED", "error": "boom"}))
        self.assertTrue(tool_protocol._is_structured_error_payload({"error": {"code": "E_CLIP"}}))
        self.assertTrue(tool_protocol._is_structured_error_payload({"ok": False, "error": None}))

    def test_checked_raster_tools_return_is_error_false_on_passing_runs(self) -> None:
        server = importlib.import_module("arcgis_pro_mcp.server")
        local_mcp = FastMCP("checked-raster-error-test")
        for fn in (
            gp_raster.arcgis_pro_analysis_result_status,
            gp_raster.arcgis_pro_gp_clip_raster_checked,
        ):
            spec = fn.__arcgis_tool_spec__
            tool_protocol.register_structured_tool(local_mcp, fn, name=spec[0], description=spec[1])

        passing_payload = {
            "run_id": "run-001",
            "execution_status": "SUCCEEDED",
            "qualified": True,
            "error": None,
            "checks": [],
        }
        failing_payload = {
            "run_id": "run-002",
            "execution_status": "FAILED",
            "qualified": False,
            "error": "clip failed: invalid extent",
            "checks": [],
        }
        failing_obj_payload = {
            "run_id": "run-003",
            "execution_status": "FAILED",
            "qualified": False,
            "error": {"code": "E_EXTENT", "detail": "outside grid"},
            "checks": [],
        }

        async def _call(tool_name: str, args: dict[str, Any]) -> CallToolResult:
            tool = local_mcp._tool_manager.get_tool(tool_name)
            assert tool is not None
            raw = await tool.fn_metadata.call_fn_with_arg_validation(tool.fn, tool.is_async, args, None)
            return tool.fn_metadata.convert_result(raw)

        with patch.object(server.raster_checked, "result_status", return_value=passing_payload):
            ok_res = anyio.run(_call, "arcgis_pro_analysis_result_status", {"run_id": "run-001"})
        self.assertFalse(ok_res.isError)
        self.assertIsNone(ok_res.structuredContent["error"])

        with patch.object(server.raster_checked, "result_status", return_value=failing_payload):
            err_res = anyio.run(_call, "arcgis_pro_analysis_result_status", {"run_id": "run-002"})
        self.assertTrue(err_res.isError)
        self.assertEqual(err_res.structuredContent["error"], "clip failed: invalid extent")

        with patch.object(server.raster_checked, "result_status", return_value=failing_obj_payload):
            err_obj_res = anyio.run(_call, "arcgis_pro_analysis_result_status", {"run_id": "run-003"})
        self.assertTrue(err_obj_res.isError)

        clip_args = {
            "run_id": "run-001",
            "source_asset": {"asset_id": "src"},
            "grid_asset": {"asset_id": "grid"},
            "clip_mode": "RECTANGLE",
            "minimum_coverage": 0.5,
        }
        with (
            patch.object(server, "_arcpy", return_value=object()),
            patch.object(server.raster_checked, "run_clip_checked", return_value=passing_payload),
        ):
            clip_ok = anyio.run(_call, "arcgis_pro_gp_clip_raster_checked", clip_args)
        self.assertFalse(clip_ok.isError)
        self.assertEqual(clip_ok.structuredContent["execution_status"], "SUCCEEDED")

        with (
            patch.object(server, "_arcpy", return_value=object()),
            patch.object(server.raster_checked, "run_clip_checked", return_value=failing_payload),
        ):
            clip_err = anyio.run(_call, "arcgis_pro_gp_clip_raster_checked", clip_args)
        self.assertTrue(clip_err.isError)


class GeodatabaseListBoundsTests(unittest.TestCase):
    def test_list_domains_caps_domains_and_coded_values(self) -> None:
        server = importlib.import_module("arcgis_pro_mcp.server")
        fake_domains = [
            SimpleNamespace(
                name=f"Dom_{i}",
                description=f"Domain {i}",
                type="TEXT",
                domainType="CODED",
                owner="",
                splitPolicy="DEFAULT",
                mergePolicy="DEFAULT",
                codedValues={f"C{j}": f"Label {j}" for j in range(15)},
                range=None,
            )
            for i in range(12)
        ]
        fake_arcpy = SimpleNamespace(
            Exists=lambda _p: True,
            da=SimpleNamespace(ListDomains=lambda _ws: fake_domains),
        )
        with tempfile.TemporaryDirectory() as raw_root:
            root = os.path.realpath(raw_root)
            with (
                patch.dict(os.environ, {"ARCGIS_PRO_MCP_INPUT_ROOTS": root}, clear=True),
                patch.object(server, "_arcpy", return_value=fake_arcpy),
            ):
                capped = json.loads(server.arcgis_pro_list_domains(root, max_items=5, max_coded_values=4))
                clamped_min = json.loads(server.arcgis_pro_list_domains(root, max_items=0, max_coded_values=0))
                full = json.loads(server.arcgis_pro_list_domains(root, max_items=50, max_coded_values=50))

                # Verify upper clamp to 2000 directly
                huge_domains = [
                    SimpleNamespace(
                        name=f"D{i}",
                        description="",
                        type="TEXT",
                        domainType="CODED",
                        owner="",
                        splitPolicy="DEFAULT",
                        mergePolicy="DEFAULT",
                        codedValues={},
                        range=None,
                    )
                    for i in range(2005)
                ]
                huge_arcpy = SimpleNamespace(
                    Exists=lambda _p: True,
                    da=SimpleNamespace(ListDomains=lambda _ws: huge_domains),
                )
                clamped_max = dataset_management.list_domains(huge_arcpy, root, max_items=5000)

        self.assertEqual(len(capped["domains"]), 5)
        self.assertEqual(capped["total_count"], 12)
        self.assertTrue(capped["truncated"])
        self.assertEqual(len(capped["domains"][0]["coded_values"]), 4)
        self.assertEqual(capped["domains"][0]["coded_value_count"], 15)
        self.assertTrue(capped["domains"][0]["coded_values_truncated"])

        self.assertEqual(len(clamped_min["domains"]), 1)
        self.assertTrue(clamped_min["truncated"])
        self.assertEqual(len(clamped_min["domains"][0]["coded_values"]), 1)
        self.assertTrue(clamped_min["domains"][0]["coded_values_truncated"])

        self.assertEqual(len(full["domains"]), 12)
        self.assertEqual(full["total_count"], 12)
        self.assertFalse(full["truncated"])
        self.assertEqual(len(full["domains"][0]["coded_values"]), 15)
        self.assertEqual(full["domains"][0]["coded_value_count"], 15)
        self.assertFalse(full["domains"][0]["coded_values_truncated"])

        self.assertEqual(len(clamped_max["domains"]), 2000)
        self.assertEqual(clamped_max["total_count"], 2005)
        self.assertTrue(clamped_max["truncated"])

    def test_list_subtypes_enforces_max_items_and_reports_truncation(self) -> None:
        server = importlib.import_module("arcgis_pro_mcp.server")
        fake_subtypes = {
            i: {"Name": f"Subtype_{i}", "Default": i == 0, "SubtypeField": "TYPE", "FieldValues": {}}
            for i in range(10)
        }
        fake_arcpy = SimpleNamespace(
            Exists=lambda _p: True,
            da=SimpleNamespace(ListSubtypes=lambda _path: fake_subtypes),
        )
        with tempfile.TemporaryDirectory() as raw_root:
            root = os.path.realpath(raw_root)
            dataset = str(Path(root) / "data.gdb" / "Parcels")
            with (
                patch.dict(os.environ, {"ARCGIS_PRO_MCP_INPUT_ROOTS": root}, clear=True),
                patch.object(server, "_arcpy", return_value=fake_arcpy),
            ):
                capped = json.loads(server.arcgis_pro_list_subtypes(dataset, max_items=3))
                clamped_min = json.loads(server.arcgis_pro_list_subtypes(dataset, max_items=-5))
                full = json.loads(server.arcgis_pro_list_subtypes(dataset, max_items=50))

        self.assertEqual(len(capped["subtypes"]), 3)
        self.assertEqual(capped["total_count"], 10)
        self.assertTrue(capped["truncated"])

        self.assertEqual(len(clamped_min["subtypes"]), 1)
        self.assertTrue(clamped_min["truncated"])

        self.assertEqual(len(full["subtypes"]), 10)
        self.assertEqual(full["total_count"], 10)
        self.assertFalse(full["truncated"])

    def test_list_attribute_rules_and_contingent_values_enforce_max_items(self) -> None:
        server = importlib.import_module("arcgis_pro_mcp.server")
        fake_rules = [
            SimpleNamespace(
                name=f"Rule_{i:02d}",
                type="CONSTRAINT",
                description="",
                fieldName="STATUS",
                scriptExpression="true",
                triggeringEvents=["INSERT"],
                isEditable=True,
                isEnabled=True,
                batch=False,
                excludeFromClientEvaluation=False,
                errorNumber=100 + i,
                errorMessage="err",
                severity=1,
                subtypeCode=None,
                tags=[],
                evaluationOrder=i,
            )
            for i in range(12)
        ]
        fake_cavs = [
            SimpleNamespace(
                id=i + 1,
                fieldGroupName="FG1",
                subtype=1,
                isRetired=False,
                values=[SimpleNamespace(name="F1", type="CODED_VALUE", code=i, range=None)],
            )
            for i in range(14)
        ]
        fake_arcpy = SimpleNamespace(
            Exists=lambda _p: True,
            Describe=lambda _p: SimpleNamespace(attributeRules=fake_rules),
            da=SimpleNamespace(ListContingentValues=lambda *_args: fake_cavs),
        )
        with tempfile.TemporaryDirectory() as raw_root:
            root = os.path.realpath(raw_root)
            dataset = str(Path(root) / "data.gdb" / "Assets")
            with (
                patch.dict(os.environ, {"ARCGIS_PRO_MCP_INPUT_ROOTS": root}, clear=True),
                patch.object(server, "_arcpy", return_value=fake_arcpy),
            ):
                rules_capped = json.loads(server.arcgis_pro_list_attribute_rules(dataset, max_items=4))
                rules_min = json.loads(server.arcgis_pro_list_attribute_rules(dataset, max_items=0))
                rules_full = json.loads(server.arcgis_pro_list_attribute_rules(dataset, max_items=100))

                cavs_capped = json.loads(server.arcgis_pro_list_contingent_values(dataset, max_items=5))
                cavs_min = json.loads(server.arcgis_pro_list_contingent_values(dataset, max_items=0))
                cavs_full = json.loads(server.arcgis_pro_list_contingent_values(dataset, max_items=100))

                # Also verify direct Python helper defaults and clamping
                direct_rules = data_integrity.list_attribute_rules(fake_arcpy, dataset, max_items=3)
                direct_cavs = data_integrity.list_contingent_values(fake_arcpy, dataset, max_items=2)

        self.assertEqual(rules_capped["rule_count"], 4)
        self.assertEqual(len(rules_capped["rules"]), 4)
        self.assertEqual(rules_capped["total_count"], 12)
        self.assertTrue(rules_capped["truncated"])
        self.assertEqual(rules_min["rule_count"], 1)
        self.assertTrue(rules_min["truncated"])
        self.assertEqual(rules_full["rule_count"], 12)
        self.assertEqual(rules_full["total_count"], 12)
        self.assertFalse(rules_full["truncated"])
        self.assertEqual(direct_rules["rule_count"], 3)
        self.assertTrue(direct_rules["truncated"])

        self.assertEqual(cavs_capped["contingent_value_count"], 5)
        self.assertEqual(len(cavs_capped["contingent_values"]), 5)
        self.assertEqual(cavs_capped["total_count"], 14)
        self.assertTrue(cavs_capped["truncated"])
        self.assertEqual(cavs_min["contingent_value_count"], 1)
        self.assertTrue(cavs_min["truncated"])
        self.assertEqual(cavs_full["contingent_value_count"], 14)
        self.assertEqual(cavs_full["total_count"], 14)
        self.assertFalse(cavs_full["truncated"])
        self.assertEqual(direct_cavs["contingent_value_count"], 2)
        self.assertTrue(direct_cavs["truncated"])

    def test_list_versions_enforces_max_items_and_reports_truncation(self) -> None:
        server = importlib.import_module("arcgis_pro_mcp.server")
        fake_versions = [
            SimpleNamespace(
                name=f"SDE.V{i}",
                parentVersionName="SDE.DEFAULT",
                access="PRIVATE",
                description=f"Version {i}",
                isOwner=True,
                created=None,
                lastModified=None,
                children=[],
                ancestors=[],
            )
            for i in range(15)
        ]
        fake_arcpy = SimpleNamespace(
            Exists=lambda _p: True,
            da=SimpleNamespace(ListVersions=lambda _ws: fake_versions),
        )
        with tempfile.TemporaryDirectory() as raw_root:
            root = os.path.realpath(raw_root)
            sde = Path(root) / "enterprise.sde"
            sde.write_text("", encoding="utf-8")
            with (
                patch.dict(os.environ, {"ARCGIS_PRO_MCP_INPUT_ROOTS": root}, clear=True),
                patch.object(server, "_arcpy", return_value=fake_arcpy),
            ):
                capped = json.loads(server.arcgis_pro_list_versions(str(sde), max_items=6))
                clamped_min = json.loads(server.arcgis_pro_list_versions(str(sde), max_items=0))
                full = json.loads(server.arcgis_pro_list_versions(str(sde), max_items=100))
                direct = enterprise_gdb.list_versions(fake_arcpy, str(sde), max_items=4)

        self.assertEqual(capped["version_count"], 6)
        self.assertEqual(len(capped["versions"]), 6)
        self.assertEqual(capped["total_count"], 15)
        self.assertTrue(capped["truncated"])

        self.assertEqual(clamped_min["version_count"], 1)
        self.assertTrue(clamped_min["truncated"])

        self.assertEqual(full["version_count"], 15)
        self.assertEqual(full["total_count"], 15)
        self.assertFalse(full["truncated"])

        self.assertEqual(direct["version_count"], 4)
        self.assertEqual(direct["total_count"], 15)
        self.assertTrue(direct["truncated"])


if __name__ == "__main__":
    unittest.main()
