"""Regression tests for follow-up performance optimizations (bounded DISTINCT and OID cursors,
selection fast paths, RootModel skip, and pro_host snapshot filtering).
"""
from __future__ import annotations

import datetime
import enum
import json
import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from mcp.types import CallToolResult
from pydantic import BaseModel, ValidationError

from arcgis_pro_mcp import da_read, pro_host, raster_advanced, server, tool_protocol
from arcgis_pro_mcp.tools import data_access, project_map


class _FailAfterNCursor:
    """Fake SearchCursor that fails if iterated past `max_allowed` rows."""

    def __init__(self, total_rows: int, max_allowed: int, events: list[str] | None = None) -> None:
        self._total_rows = total_rows
        self._max_allowed = max_allowed
        self._events = events
        self.yielded = 0
        self.closed = False

    def __enter__(self) -> _FailAfterNCursor:
        if self._events is not None:
            self._events.append("cursor_enter")
        return self

    def __exit__(self, *_exc: object) -> bool:
        self.closed = True
        if self._events is not None:
            self._events.append("cursor_exit")
        return False

    def __iter__(self):
        for i in range(self._total_rows):
            if self.yielded >= self._max_allowed:
                raise AssertionError(f"Cursor iterated past bound {self._max_allowed}")
            self.yielded += 1
            yield (i + 1,)


class DistinctScanBudgetTests(unittest.TestCase):
    def test_distinct_values_caps_source_rows_before_deduplication_by_default(self) -> None:
        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def __iter__(self):
                yield ("first",)
                for _ in range(49_998):
                    yield ("second",)
                yield ("third",)
                yield ("outside the scan budget",)

        search_cursor = MagicMock(return_value=Cursor())
        fake_arcpy = SimpleNamespace(
            ListFields=lambda _p: [SimpleNamespace(name="TYPE", type="String")],
            Describe=lambda _p: SimpleNamespace(workspaceType="LocalDatabase"),
            da=SimpleNamespace(SearchCursor=search_cursor),
        )

        dataset = r"C:\data\test.gdb\Roads"
        result = da_read.distinct_values(fake_arcpy, dataset, "TYPE", "ACTIVE = 1")

        search_cursor.assert_called_once_with(dataset, ["TYPE"], "ACTIVE = 1")
        self.assertEqual(result, ["first", "second", "third"])


class BoundedOidCursorTests(unittest.TestCase):
    def test_da_delete_selected_validates_expected_count_before_cursor(self) -> None:
        search_cursor = MagicMock(side_effect=AssertionError("SearchCursor should not be opened"))
        fake_arcpy = SimpleNamespace(da=SimpleNamespace(SearchCursor=search_cursor))
        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE": "1"}, clear=True), patch.object(
            server, "_arcpy", return_value=fake_arcpy
        ):
            with self.assertRaisesRegex(RuntimeError, "不能小于 0"):
                data_access.arcgis_pro_da_delete_selected(r"C:\test.gdb\Roads", "1=1", max_rows_deleted=10, expected_count=-1)
            with self.assertRaisesRegex(RuntimeError, "超过 max_rows_deleted"):
                data_access.arcgis_pro_da_delete_selected(r"C:\test.gdb\Roads", "1=1", max_rows_deleted=10, expected_count=11)
        search_cursor.assert_not_called()

    def test_da_delete_selected_bounds_precount_cursor_to_expected_plus_one(self) -> None:
        cursor = _FailAfterNCursor(total_rows=1000, max_allowed=4)
        fake_arcpy = SimpleNamespace(da=SimpleNamespace(SearchCursor=MagicMock(return_value=cursor)))
        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE": "1"}, clear=True), patch.object(
            server, "_arcpy", return_value=fake_arcpy
        ), patch.object(server, "validate_input_path_optional", side_effect=lambda p, _n: p):
            with self.assertRaisesRegex(RuntimeError, "至少 4 行"):
                data_access.arcgis_pro_da_delete_selected(r"C:\test.gdb\Roads", "1=1", max_rows_deleted=10, expected_count=3)
        self.assertEqual(cursor.yielded, 4)
        self.assertTrue(cursor.closed)

    def test_da_delete_selected_closes_cursor_before_delete(self) -> None:
        events: list[str] = []
        cursor = _FailAfterNCursor(total_rows=2, max_allowed=3, events=events)
        fake_arcpy = SimpleNamespace(da=SimpleNamespace(SearchCursor=MagicMock(return_value=cursor)))

        def fake_delete(_arcpy, _path, _where, _max_rows):
            events.append("delete_selected")
            return 2, False

        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE": "1"}, clear=True), patch.object(
            server, "_arcpy", return_value=fake_arcpy
        ), patch.object(server, "validate_input_path_optional", side_effect=lambda p, _n: p), patch.object(
            server.da_write, "delete_selected", side_effect=fake_delete
        ):
            payload = json.loads(
                data_access.arcgis_pro_da_delete_selected(r"C:\test.gdb\Roads", "OBJECTID IN (1,2)", max_rows_deleted=10, expected_count=2)
            )

        self.assertEqual(events, ["cursor_enter", "cursor_exit", "delete_selected"])
        self.assertEqual(payload["rows_deleted"], 2)

    def test_raster_advanced_matching_oid_count_bounds_precheck_and_postcheck(self) -> None:
        pre_cursor = _FailAfterNCursor(total_rows=500, max_allowed=3)
        fake_arcpy_pre = SimpleNamespace(da=SimpleNamespace(SearchCursor=MagicMock(return_value=pre_cursor)))
        self.assertEqual(raster_advanced._matching_oid_count(fake_arcpy_pre, "md", "1=1", max_count=3), 3)
        self.assertEqual(pre_cursor.yielded, 3)

        # Full remove_rasters_from_mosaic_dataset: pre-check passes with 2 rows (bound 3),
        # post-check stops after 1 remaining row (bound 1) and raises.
        cursors = [
            _FailAfterNCursor(total_rows=2, max_allowed=3),
            _FailAfterNCursor(total_rows=500, max_allowed=1),
        ]
        idx = {"i": 0}

        def fake_search_cursor(*_args, **_kwargs):
            c = cursors[idx["i"]]
            idx["i"] += 1
            return c

        mosaic_path = r"C:\test.gdb\Mosaic"
        where_clause = "OBJECTID IN (1,2)"
        fake_arcpy = SimpleNamespace(
            Exists=lambda _p: True,
            da=SimpleNamespace(SearchCursor=fake_search_cursor),
            management=SimpleNamespace(
                GetCount=lambda _p: SimpleNamespace(getOutput=lambda _i: "2"),
                RemoveRastersFromMosaicDataset=MagicMock(),
            ),
        )
        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE": "1"}, clear=True), patch.object(
            raster_advanced, "_input", return_value=mosaic_path
        ):
            with self.assertRaisesRegex(RuntimeError, "仍命中 1 项"):
                raster_advanced.remove_rasters_from_mosaic_dataset(
                    fake_arcpy,
                    mosaic_path,
                    where_clause=where_clause,
                    expected_item_count=2,
                    confirm_mosaic_dataset=mosaic_path,
                    confirm_where_clause=where_clause,
                )
        self.assertEqual(cursors[0].yielded, 2)
        self.assertEqual(cursors[1].yielded, 1)


class SelectionAndRefreshFastPathTests(unittest.TestCase):
    def test_partial_selection_clear_refreshes_previously_updated_layers(self) -> None:
        roads_selection = {1}
        roads = SimpleNamespace(name="Roads", isFeatureLayer=True, getSelectionSet=lambda: roads_selection)
        parcels = SimpleNamespace(name="Parcels", isFeatureLayer=True, getSelectionSet=lambda: {2})

        def clear_selection(layer, *_args):
            if layer is parcels:
                raise RuntimeError("selection edit failed")
            roads_selection.clear()

        fake_arcpy = SimpleNamespace(
            management=SimpleNamespace(SelectLayerByAttribute=clear_selection),
            RefreshLayer=MagicMock(),
        )
        fake_map = SimpleNamespace(listLayers=lambda: [roads, parcels])
        with patch.object(
            project_map, "open_map", return_value=(fake_arcpy, object(), "project.aprx", fake_map)
        ), self.assertRaisesRegex(RuntimeError, "Parcels.*selection edit failed"):
            project_map.arcgis_pro_clear_map_selection("CURRENT", "Map")

        self.assertEqual(roads_selection, set())
        fake_arcpy.RefreshLayer.assert_called_once_with(["Roads"])

    def test_layer_has_no_selection_skips_describe_when_selection_set_non_empty(self) -> None:
        describe = MagicMock(side_effect=AssertionError("Describe should not be called"))
        fake_arcpy = SimpleNamespace(da=SimpleNamespace(Describe=describe))
        lyr = SimpleNamespace(getSelectionSet=lambda: {1, 2})

        self.assertIs(project_map._layer_has_no_selection(fake_arcpy, lyr), False)
        describe.assert_not_called()

    def test_layer_has_no_selection_falls_back_to_describe_for_empty_selection_set(self) -> None:
        lyr_none = SimpleNamespace(name="NoneSel", getSelectionSet=lambda: set())
        lyr_empty_fid = SimpleNamespace(name="EmptyFid", getSelectionSet=lambda: set())
        fake_arcpy = SimpleNamespace(
            da=SimpleNamespace(Describe=lambda layer: {"FIDSet": None if layer.name == "NoneSel" else []})
        )

        self.assertIs(project_map._layer_has_no_selection(fake_arcpy, lyr_none), True)
        self.assertIs(project_map._layer_has_no_selection(fake_arcpy, lyr_empty_fid), False)

    def test_refresh_layers_after_window_change_batches_and_falls_back_on_type_error(self) -> None:
        calls: list[object] = []

        def refresh_with_type_error(arg):
            calls.append(arg)
            if isinstance(arg, list):
                raise TypeError("expected str, not list")

        fake_arcpy = SimpleNamespace(RefreshLayer=refresh_with_type_error)
        layers = [SimpleNamespace(name="Roads"), SimpleNamespace(name="Parcels")]

        server._refresh_layers_after_window_change(fake_arcpy, "CURRENT", layers)

        self.assertEqual(calls, [["Roads", "Parcels"], "Roads", "Parcels"])


class ToolProtocolFastPathTests(unittest.TestCase):
    def test_json_native_pre_redacted_dict_skips_root_model_round_trip(self) -> None:
        shared_model = tool_protocol._shared_output_model()
        metadata = SimpleNamespace(output_schema={"type": "object"}, output_model=shared_model)
        coerced = tool_protocol._coerce_structured_result(
            tool_protocol._PreRedactedPayload({"ok": True, "count": 3, "items": ["a", 1, None, True]}, json_native=True)
        )
        self.assertIsInstance(coerced, dict)
        self.assertIs(type(coerced), tool_protocol._JsonNativePreRedactedDict)

        with patch.object(shared_model, "model_validate", side_effect=AssertionError("should skip model_validate")):
            converted = tool_protocol._convert_structured_result(metadata, coerced)
            self.assertIsInstance(converted, CallToolResult)
            self.assertEqual(converted.structuredContent, {"ok": True, "count": 3, "items": ["a", 1, None, True]})
            self.assertEqual(type(converted.structuredContent), dict)
            self.assertEqual(json.loads(converted.content[0].text), converted.structuredContent)

            # Error CallToolResult with JSON-native structuredContent also skips model_validate.
            err_result = tool_protocol._error_call_tool_result({"ok": False, "error": "boom"})
            self.assertIsInstance(err_result, CallToolResult)
            returned = tool_protocol._convert_structured_result(metadata, err_result)
            self.assertIs(returned, err_result)

    def test_non_json_native_and_custom_model_still_use_model_validate(self) -> None:
        shared_model = tool_protocol._shared_output_model()
        shared_meta = SimpleNamespace(output_schema={"type": "object"}, output_model=shared_model)

        non_native_cases = [
            {"ok": True, "ts": datetime.datetime(2026, 1, 1, 12, 0, 0)},
            {"ok": True, "path": Path("/tmp/demo")},
            {"ok": True, "tags": {"a", "b"}},
            {"ok": True, "coords": (1, 2)},
        ]
        for payload in non_native_cases:
            with patch.object(shared_model, "model_validate", wraps=shared_model.model_validate) as spy:
                converted = tool_protocol._convert_structured_result(shared_meta, payload)
                self.assertEqual(spy.call_count, 1)
                self.assertIsInstance(converted, CallToolResult)
                self.assertIsInstance(converted.structuredContent, dict)

        with patch.object(shared_model, "model_validate", wraps=shared_model.model_validate) as spy:
            with self.assertRaises(ValidationError):
                tool_protocol._convert_structured_result(shared_meta, {1: "non-str-key"})
            self.assertEqual(spy.call_count, 1)

        class _CustomModel(BaseModel):
            ok: bool
            value: int

        custom_meta = SimpleNamespace(output_schema={"type": "object"}, output_model=_CustomModel)
        coerced = tool_protocol._coerce_structured_result(
            tool_protocol._PreRedactedPayload({"ok": True, "value": 7}, json_native=True)
        )
        with patch.object(_CustomModel, "model_validate", wraps=_CustomModel.model_validate) as spy:
            converted = tool_protocol._convert_structured_result(custom_meta, coerced)
            self.assertEqual(spy.call_count, 1)
            self.assertIsInstance(converted, CallToolResult)
            self.assertEqual(converted.structuredContent, {"ok": True, "value": 7})

    def test_non_finite_floats_normalize_to_null_and_valid_json(self) -> None:
        shared_model = tool_protocol._shared_output_model()
        shared_meta = SimpleNamespace(output_schema={"type": "object"}, output_model=shared_model)

        def strict_loads(text: str) -> Any:
            def _reject_constant(constant: str) -> Any:
                raise ValueError(f"Invalid JSON constant: {constant}")

            return json.loads(text, parse_constant=_reject_constant)

        # 1. Pre-redacted fast path via server._json_dumps inside structured tool
        token = tool_protocol._IN_STRUCTURED_TOOL.set(True)
        try:
            pre = server._json_dumps({"ok": True, "nan": float("nan"), "pos_inf": float("inf"), "neg_inf": float("-inf"), "finite": 1.5})
        finally:
            tool_protocol._IN_STRUCTURED_TOOL.reset(token)
        coerced = tool_protocol._coerce_structured_result(pre)
        self.assertIs(type(coerced), tool_protocol._JsonNativePreRedactedDict)
        with patch.object(shared_model, "model_validate", side_effect=AssertionError("should stay on fast path")):
            converted = tool_protocol._convert_structured_result(shared_meta, coerced)
        self.assertEqual(
            converted.structuredContent,
            {"ok": True, "nan": None, "pos_inf": None, "neg_inf": None, "finite": 1.5},
        )
        self.assertEqual(strict_loads(converted.content[0].text), converted.structuredContent)

        # 2. Raw dict with non-finite floats falls back to model_validate -> None
        raw_payload = {"ok": True, "mean": float("nan"), "max": float("inf")}
        with patch.object(shared_model, "model_validate", wraps=shared_model.model_validate) as spy:
            converted_raw = tool_protocol._convert_structured_result(shared_meta, raw_payload)
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(converted_raw.structuredContent, {"ok": True, "mean": None, "max": None})
        self.assertEqual(strict_loads(converted_raw.content[0].text), converted_raw.structuredContent)

        # 3. Error payload with non-finite float or datetime normalizes cleanly
        err_result = tool_protocol._error_call_tool_result(
            {"ok": False, "error": "boom", "metric": float("nan"), "ts": datetime.datetime(2026, 1, 1, 0, 0, 0)}
        )
        self.assertTrue(err_result.isError)
        self.assertEqual(err_result.structuredContent["metric"], None)
        self.assertEqual(err_result.structuredContent["ts"], "2026-01-01T00:00:00")
        self.assertEqual(strict_loads(err_result.content[0].text), err_result.structuredContent)

    def test_primitive_subclasses_are_redacted_and_normalized_in_json_dumps(self) -> None:
        class _SecretText(str, enum.Enum):
            CONN = "password=supersecret"

        class _Code(int, enum.Enum):
            OK = 200

        class _TaggedFloat(float):
            pass

        shared_model = tool_protocol._shared_output_model()
        shared_meta = SimpleNamespace(output_schema={"type": "object"}, output_model=shared_model)

        token = tool_protocol._IN_STRUCTURED_TOOL.set(True)
        try:
            pre = server._json_dumps(
                {
                    "ok": True,
                    "secret": _SecretText.CONN,
                    "code": _Code.OK,
                    "score": _TaggedFloat(3.5),
                    "bad": _TaggedFloat("nan"),
                }
            )
        finally:
            tool_protocol._IN_STRUCTURED_TOOL.reset(token)

        coerced = tool_protocol._coerce_structured_result(pre)
        converted = tool_protocol._convert_structured_result(shared_meta, coerced)
        sc = converted.structuredContent
        self.assertNotIn("supersecret", sc["secret"])
        self.assertIn("[REDACTED]", sc["secret"])
        self.assertIs(type(sc["secret"]), str)
        self.assertIs(type(sc["code"]), int)
        self.assertEqual(sc["code"], 200)
        self.assertIs(type(sc["score"]), float)
        self.assertEqual(sc["score"], 3.5)
        self.assertIsNone(sc["bad"])
        self.assertEqual(json.loads(converted.content[0].text), sc)


class ProHostSnapshotAndPolicyTests(unittest.TestCase):
    def test_active_view_snapshot_skips_non_feature_layers(self) -> None:
        non_feature_calls: list[str] = []

        def unexpected_selection(name: str):
            def _fn():
                non_feature_calls.append(name)
                return {1}
            return _fn

        group_lyr = SimpleNamespace(name="Group", isGroupLayer=True, isFeatureLayer=False, getSelectionSet=unexpected_selection("Group"))
        raster_lyr = SimpleNamespace(name="DEM", isGroupLayer=False, isRasterLayer=True, isFeatureLayer=False, getSelectionSet=unexpected_selection("DEM"))
        basemap_lyr = SimpleNamespace(name="Topo", isGroupLayer=False, isBasemapLayer=True, isFeatureLayer=False, getSelectionSet=unexpected_selection("Topo"))
        non_feat_lyr = SimpleNamespace(name="TableLike", isGroupLayer=False, isFeatureLayer=False, getSelectionSet=unexpected_selection("TableLike"))
        no_getter_lyr = SimpleNamespace(name="NoGetter", isGroupLayer=False, isFeatureLayer=True)
        feat_lyr = SimpleNamespace(name="Roads", URI="CIMPATH=roads", isGroupLayer=False, isFeatureLayer=True, getSelectionSet=lambda: {5, 2})

        fake_map = SimpleNamespace(name="Map", listLayers=lambda: [group_lyr, raster_lyr, basemap_lyr, non_feat_lyr, no_getter_lyr, feat_lyr])
        fake_view = SimpleNamespace(map=fake_map, name="MapView", camera=None)
        fake_aprx = SimpleNamespace(filePath=r"C:\live.aprx", activeMap=fake_map, activeView=fake_view)

        snapshot = pro_host._active_view_snapshot(fake_aprx)

        self.assertIsNotNone(snapshot)
        assert snapshot is not None
        self.assertEqual(non_feature_calls, [])
        self.assertEqual(len(snapshot["selections"]), 1)
        self.assertEqual(snapshot["selections"][0]["name"], "Roads")
        self.assertEqual(snapshot["selections"][0]["count"], 2)

    def test_read_only_vs_mutating_tool_policy_gate(self) -> None:
        self.assertTrue(tool_protocol.tool_policy("arcgis_pro_describe")["read_only"])
        self.assertFalse(tool_protocol.tool_policy("arcgis_pro_clear_map_selection")["read_only"])


if __name__ == "__main__":
    unittest.main()
