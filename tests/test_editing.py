from __future__ import annotations

import json
import os
import re
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import call, patch

from arcgis_pro_mcp import editing


class InsertCursor:
    def __init__(self, arcpy, dataset, fields):
        self.arcpy = arcpy
        self.dataset = dataset
        self.fields = fields

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def insertRow(self, values):
        rows = self.arcpy.rows[self.dataset]
        next_oid = max((row["OID"] for row in rows), default=0) + 1
        record = {"OID": next_oid}
        for field, value in zip(self.fields, values, strict=True):
            record[field] = value
        rows.append(record)
        return next_oid


class Cursor:
    def __init__(self, arcpy, dataset, fields, where, writable=False):
        self.arcpy = arcpy
        self.dataset = dataset
        self.fields = fields
        self.writable = writable
        rows = arcpy.rows[dataset]
        self.source = self._filter_rows(rows, where)
        self.index = 0
        self.current = None

    @staticmethod
    def _filter_rows(rows, where):
        text = str(where or "").strip()
        if not text:
            return list(rows)
        in_match = re.search(r"IN \(([^)]*)\)", text)
        if in_match:
            requested = {int(value) for value in in_match.group(1).split(",") if value.strip()}
            return [row for row in rows if row["OID"] in requested]
        eq_str = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*'([^']*)'", text)
        if eq_str:
            col, expected = eq_str.group(1), eq_str.group(2)
            return [row for row in rows if row.get(col) == expected]
        eq_num = re.fullmatch(r"(?:OID|OBJECTID)\s*=\s*(\d+)", text, re.IGNORECASE)
        if eq_num:
            target = int(eq_num.group(1))
            return [row for row in rows if row["OID"] == target]
        return list(rows)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def __iter__(self):
        return self

    def __next__(self):
        if self.index >= len(self.source):
            raise StopIteration
        self.current = self.source[self.index]
        self.index += 1
        return [self.current.get(self._key(field)) for field in self.fields]

    @staticmethod
    def _key(field):
        return "OID" if field in {"OID", "OID@"} else field

    def updateRow(self, values):
        for field, value in zip(self.fields, values, strict=True):
            self.current[self._key(field)] = value

    def deleteRow(self):
        self.arcpy.rows[self.dataset].remove(self.current)


class FakeEditor:
    def __init__(self, arcpy, workspace):
        self.arcpy = arcpy
        self.workspace = workspace
        self.calls = []
        arcpy.editors.append(self)

    def startEditing(self, with_undo, multiuser):
        self.calls.append(("startEditing", with_undo, multiuser))

    def startOperation(self):
        self.calls.append(("startOperation",))
        if self.arcpy.fail_start_operation:
            raise RuntimeError("startOperation failed")
        if callable(self.arcpy.on_start_operation):
            self.arcpy.on_start_operation()

    def stopOperation(self):
        self.calls.append(("stopOperation",))

    def abortOperation(self):
        self.calls.append(("abortOperation",))

    def stopEditing(self, save):
        self.calls.append(("stopEditing", save))


class FakeArcpy:
    def __init__(self, workspace, datasets, *, fail_start_operation=False):
        self.workspace = workspace
        self.rows = datasets
        self.editors = []
        self.fail_start_operation = fail_start_operation
        self.on_start_operation = None
        self.da = SimpleNamespace(
            SearchCursor=lambda dataset, fields, where=None: Cursor(
                self, dataset, fields, where
            ),
            UpdateCursor=lambda dataset, fields, where=None: Cursor(
                self, dataset, fields, where, True
            ),
            InsertCursor=lambda dataset, fields: InsertCursor(
                self, dataset, fields
            ),
            Editor=lambda workspace: FakeEditor(self, workspace),
        )

    def Describe(self, value):
        if value == self.workspace:
            return SimpleNamespace(workspaceType="LocalDatabase", dataType="Workspace")
        return SimpleNamespace(
            OIDFieldName="OID",
            path=self.workspace,
            isVersioned=False,
        )

    def ListFields(self, _dataset):
        return [
            SimpleNamespace(name="OID", type="OID"),
            SimpleNamespace(name="NAME", type="String", length=100),
            SimpleNamespace(name="SHAPE", type="Geometry"),
        ]

    @staticmethod
    def AddFieldDelimiters(_dataset, field):
        return field


class FakeGeometry:
    def __init__(
        self,
        *,
        geom_type: str,
        wkt: str = "",
        json_text: str = "",
        sr_wkid: int = 4326,
        has_z: bool = False,
        has_m: bool = False,
        point_count: int = 1,
        part_count: int = 1,
        is_empty: bool = False,
    ) -> None:
        self.type = geom_type
        self.WKT = wkt
        self.JSON = json_text
        self.WKB = f"{geom_type}:{sr_wkid}:{has_z}:{has_m}:{wkt or json_text}".encode()
        self.spatialReference = SimpleNamespace(
            factoryCode=sr_wkid,
            name=f"EPSG:{sr_wkid}" if sr_wkid else "Unknown",
            exportToString=lambda: f"WKID:{sr_wkid}" if sr_wkid else "",
        )
        self.hasZ = has_z
        self.hasM = has_m
        self.pointCount = point_count
        self.partCount = part_count
        self.isEmpty = is_empty
        self.firstPoint = None if is_empty else SimpleNamespace(X=1.0, Y=2.0, Z=3.0 if has_z else None)


class NativeGeometryFakeArcpy(FakeArcpy):
    """FakeArcpy implementing FromWKT / AsShape and spatial dataset metadata."""

    def __init__(
        self,
        workspace,
        datasets,
        *,
        shape_type: str = "Point",
        sr_wkid: int = 4326,
        has_z: bool = False,
        has_m: bool = False,
    ) -> None:
        super().__init__(workspace, datasets)
        self.shape_type = shape_type
        self.sr_wkid = sr_wkid
        self.has_z = has_z
        self.has_m = has_m
        self.from_wkt_calls: list[str] = []
        self.as_shape_calls: list[dict] = []

    def Describe(self, value):
        if value == self.workspace:
            return SimpleNamespace(workspaceType="LocalDatabase", dataType="Workspace")
        return SimpleNamespace(
            OIDFieldName="OID",
            path=self.workspace,
            isVersioned=False,
            shapeType=self.shape_type,
            hasZ=self.has_z,
            hasM=self.has_m,
            spatialReference=SimpleNamespace(
                factoryCode=self.sr_wkid,
                name=f"EPSG:{self.sr_wkid}",
                exportToString=lambda: f"WKID:{self.sr_wkid}",
            ),
        )

    def FromWKT(self, wkt: str, spatial_reference=None) -> FakeGeometry:
        self.from_wkt_calls.append(wkt)
        upper = wkt.strip().upper()
        if "INVALID" in upper:
            raise ValueError("invalid WKT data")
        geom_type = "point"
        if upper.startswith(("POLYGON", "MULTIPOLYGON")):
            geom_type = "polygon"
        elif upper.startswith(("LINESTRING", "MULTILINESTRING")):
            geom_type = "polyline"
        elif upper.startswith("MULTIPOINT"):
            geom_type = "multipoint"
        has_z = " ZM" in upper or " Z " in upper or " Z(" in upper
        has_m = " ZM" in upper or " M " in upper or " M(" in upper
        wkid = getattr(spatial_reference, "factoryCode", 0) or 0
        return FakeGeometry(
            geom_type=geom_type,
            wkt=wkt,
            sr_wkid=wkid,
            has_z=has_z,
            has_m=has_m,
        )

    def AsShape(self, payload: dict, esri_json: bool = False) -> FakeGeometry:
        assert esri_json is True
        self.as_shape_calls.append(dict(payload))
        sr = payload.get("spatialReference") or {}
        wkid = int(sr.get("wkid") or sr.get("latestWkid") or 0)
        if "x" in payload and "y" in payload:
            geom_type = "point"
        elif "rings" in payload:
            geom_type = "polygon"
        elif "paths" in payload:
            geom_type = "polyline"
        elif "points" in payload:
            geom_type = "multipoint"
        else:
            raise ValueError("invalid Esri JSON")
        has_z = bool(payload.get("hasZ")) or payload.get("z") is not None
        has_m = bool(payload.get("hasM")) or payload.get("m") is not None
        return FakeGeometry(
            geom_type=geom_type,
            json_text=json.dumps(payload, sort_keys=True),
            sr_wkid=wkid,
            has_z=has_z,
            has_m=has_m,
        )


class EditingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.temp.name)
        self.workspace = os.path.join(self.root, "data.gdb")
        self.first = os.path.join(self.workspace, "first")
        self.second = os.path.join(self.workspace, "second")
        self.arcpy = FakeArcpy(
            self.workspace,
            {
                self.first: [
                    {"OID": 1, "NAME": "A", "SHAPE@WKT": "POINT (0 0)"},
                    {"OID": 2, "NAME": "B", "SHAPE@WKT": "POINT (1 1)"},
                ],
                self.second: [
                    {"OID": 5, "NAME": "C", "SHAPE@WKT": "POINT (5 5)"},
                ],
            },
        )
        self.env = patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE": "1",
                "ARCGIS_PRO_MCP_INPUT_ROOTS": self.root,
            },
            clear=False,
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.temp.cleanup()

    def test_geometry_preflight_and_apply_are_oid_bound(self):
        operations = [{
            "kind": "update_geometry",
            "geometry_token": "SHAPE@WKT",
            "rows": [{"oid": 2, "geometry": "POINT (9 9)"}],
            "expected_count": 1,
        }]
        preflight = editing.edit_preflight(self.arcpy, self.first, operations)
        self.assertEqual(preflight["plan"][0]["oid_sample"], [2])
        result = editing.edit_apply(
            self.arcpy, self.first, operations, preflight["edit_token"]
        )
        self.assertTrue(result["committed"])
        self.assertEqual(self.arcpy.rows[self.first][1]["SHAPE@WKT"], "POINT (9 9)")
        self.assertIn(("stopEditing", True), self.arcpy.editors[-1].calls)

    def test_token_rejects_changed_operations(self):
        operations = [{
            "kind": "update_geometry",
            "geometry_token": "SHAPE@WKT",
            "rows": [{"oid": 1, "geometry": "POINT (2 2)"}],
        }]
        token = editing.edit_preflight(self.arcpy, self.first, operations)["edit_token"]
        operations[0]["rows"][0]["geometry"] = "POINT (3 3)"
        with self.assertRaisesRegex(RuntimeError, "预检后改变"):
            editing.edit_apply(self.arcpy, self.first, operations, token)

    def test_workspace_edit_commits_two_datasets_in_one_editor(self):
        operations = [
            {
                "dataset_path": self.first,
                "kind": "update_geometry",
                "geometry_token": "SHAPE@WKT",
                "rows": [{"oid": 1, "geometry": "POINT (2 2)"}],
            },
            {
                "dataset_path": self.second,
                "kind": "update_geometry",
                "geometry_token": "SHAPE@WKT",
                "rows": [{"oid": 5, "geometry": "POINT (6 6)"}],
            },
        ]
        preflight = editing.workspace_edit_preflight(self.arcpy, operations)
        result = editing.workspace_edit_apply(
            self.arcpy, operations, preflight["edit_token"]
        )
        self.assertEqual(result["changed_count"], 2)
        self.assertEqual(len(self.arcpy.editors), 1)

    def test_workspace_preflight_reuses_fields_within_each_dataset(self):
        operations = [
            {"dataset_path": self.first, "kind": "update", "where_clause": "OID = 1", "updates": {"NAME": "A2"}},
            {"dataset_path": self.second, "kind": "update", "where_clause": "OID = 5", "updates": {"NAME": "C2"}},
            {"dataset_path": self.first, "kind": "update", "where_clause": "OID = 2", "updates": {"NAME": "B2"}},
        ]
        with patch.object(self.arcpy, "ListFields", wraps=self.arcpy.ListFields) as fields:
            preflight = editing.workspace_edit_preflight(self.arcpy, operations)
        self.assertEqual(fields.call_args_list, [call(self.first), call(self.second)])
        self.assertEqual(
            [entry["details"]["oid_sample"] for entry in preflight["plan"]], [[1], [5], [2]]
        )
        applied = editing.workspace_edit_apply(self.arcpy, operations, preflight["edit_token"])
        self.assertEqual(applied["changed_count"], 3)

    def test_geometry_update_rejects_missing_oid_before_opening_editor(self):
        operations = [{
            "kind": "update_geometry",
            "geometry_token": "SHAPE@WKT",
            "rows": [{"oid": 999, "geometry": "POINT (2 2)"}],
        }]
        with self.assertRaisesRegex(RuntimeError, "OID 不存在"):
            editing.edit_preflight(self.arcpy, self.first, operations)
        self.assertEqual(self.arcpy.editors, [])

    def test_preflight_is_read_only_even_for_delete_plan(self):
        operations = [{"kind": "delete", "where_clause": "OBJECTID = 1"}]
        with patch.dict(
            os.environ,
            {"ARCGIS_PRO_MCP_INPUT_ROOTS": self.root},
            clear=True,
        ):
            result = editing.edit_preflight(self.arcpy, self.first, operations)
        self.assertGreater(result["total_affected"], 0)
        self.assertEqual(result["plan"][0]["kind"], "delete")
        self.assertIn("edit_token", result)

    def test_edit_token_cannot_be_replayed_for_insert_or_update(self):
        insert_ops = [{
            "kind": "insert",
            "fields": ["NAME"],
            "rows": [["Inserted"]],
        }]
        insert_token = editing.edit_preflight(self.arcpy, self.first, insert_ops)["edit_token"]
        first_result = editing.edit_apply(self.arcpy, self.first, insert_ops, insert_token)
        self.assertTrue(first_result["committed"])
        self.assertEqual(len(self.arcpy.rows[self.first]), 3)
        self.assertEqual(len(self.arcpy.editors), 1)
        with self.assertRaisesRegex(RuntimeError, "已被使用"):
            editing.edit_apply(self.arcpy, self.first, insert_ops, insert_token)
        self.assertEqual(len(self.arcpy.rows[self.first]), 3)
        self.assertEqual(len(self.arcpy.editors), 1)

        update_ops = [{
            "kind": "update_geometry",
            "geometry_token": "SHAPE@WKT",
            "rows": [{"oid": 1, "geometry": "POINT (7 7)"}],
        }]
        update_token = editing.edit_preflight(self.arcpy, self.first, update_ops)["edit_token"]
        editing.edit_apply(self.arcpy, self.first, update_ops, update_token)
        with self.assertRaisesRegex(RuntimeError, "已被使用"):
            editing.edit_apply(self.arcpy, self.first, update_ops, update_token)

    def test_workspace_edit_token_cannot_be_replayed(self):
        operations = [
            {
                "dataset_path": self.first,
                "kind": "insert",
                "fields": ["NAME"],
                "rows": [["W1"]],
            },
            {
                "dataset_path": self.second,
                "kind": "insert",
                "fields": ["NAME"],
                "rows": [["W2"]],
            },
        ]
        token = editing.workspace_edit_preflight(self.arcpy, operations)["edit_token"]
        editing.workspace_edit_apply(self.arcpy, operations, token)
        self.assertEqual(len(self.arcpy.editors), 1)
        with self.assertRaisesRegex(RuntimeError, "已被使用"):
            editing.workspace_edit_apply(self.arcpy, operations, token)
        self.assertEqual(len(self.arcpy.editors), 1)
        self.assertEqual(len(self.arcpy.rows[self.first]), 3)
        self.assertEqual(len(self.arcpy.rows[self.second]), 2)

    def test_consumed_token_nonces_are_pruned_after_expiry(self):
        with editing._CONSUMED_TOKENS_LOCK:
            editing._CONSUMED_TOKENS["expired-jti"] = time.time() - 10
            editing._CONSUMED_TOKENS["active-jti"] = time.time() + 300
        try:
            self.assertFalse(editing._is_token_consumed("expired-jti", time.time()))
            with editing._CONSUMED_TOKENS_LOCK:
                self.assertNotIn("expired-jti", editing._CONSUMED_TOKENS)
                self.assertIn("active-jti", editing._CONSUMED_TOKENS)
        finally:
            with editing._CONSUMED_TOKENS_LOCK:
                editing._CONSUMED_TOKENS.pop("expired-jti", None)
                editing._CONSUMED_TOKENS.pop("active-jti", None)

    def test_consume_token_rejects_expired_token_even_after_initial_verify(self):
        with self.assertRaisesRegex(RuntimeError, "已过期"):
            editing._consume_token("late-expired-jti", time.time() - 0.1)
        with editing._CONSUMED_TOKENS_LOCK:
            self.assertNotIn("late-expired-jti", editing._CONSUMED_TOKENS)

        # Simulate token expiring between _verify_token and _consume_token.
        ops = [{"kind": "insert", "fields": ["NAME"], "rows": [["Late"]]}]
        base_now = 10_000.0
        with patch.object(editing.time, "time", return_value=base_now):
            token = editing.edit_preflight(self.arcpy, self.first, ops)["edit_token"]
        # First call (_verify_token): not yet expired; second call (_consume_token): expired!
        times = iter([base_now + 100.0, base_now + editing._TOKEN_TTL_SECONDS + 1.0])
        with patch.object(editing.time, "time", side_effect=lambda: next(times)):
            with self.assertRaisesRegex(RuntimeError, "已过期"):
                editing.edit_apply(self.arcpy, self.first, ops, token)
        self.assertEqual(self.arcpy.editors, [])
        self.assertEqual(len(self.arcpy.rows[self.first]), 2)

    def test_oid_lock_prevents_intra_batch_predicate_interference(self):
        operations = [
            {"kind": "update", "where_clause": "NAME = 'A'", "updates": {"NAME": "B"}},
            {"kind": "delete", "where_clause": "NAME = 'B'"},
        ]
        preflight = editing.edit_preflight(self.arcpy, self.first, operations)
        self.assertEqual(preflight["plan"][0]["oid_sample"], [1])
        self.assertEqual(preflight["plan"][1]["oid_sample"], [2])

        result = editing.edit_apply(
            self.arcpy, self.first, operations, preflight["edit_token"]
        )
        self.assertTrue(result["committed"])
        # OID 1 was updated to 'B' and MUST NOT have been deleted by op 1; only OID 2 was deleted.
        self.assertEqual([row["OID"] for row in self.arcpy.rows[self.first]], [1])
        self.assertEqual(self.arcpy.rows[self.first][0]["NAME"], "B")

    def test_oid_lock_detects_concurrent_row_swap_preserving_count_and_rolls_back(self):
        operations = [
            {"kind": "update", "where_clause": "NAME = 'A'", "updates": {"NAME": "UPDATED"}},
        ]
        preflight = editing.edit_preflight(self.arcpy, self.first, operations)

        def concurrent_swap():
            # Replace OID 1 with OID 3 matching the same WHERE clause (same cardinality = 1).
            self.arcpy.rows[self.first] = [
                {"OID": 2, "NAME": "B", "SHAPE@WKT": "POINT (1 1)"},
                {"OID": 3, "NAME": "A", "SHAPE@WKT": "POINT (3 3)"},
            ]

        self.arcpy.on_start_operation = concurrent_swap
        with self.assertRaisesRegex(RuntimeError, "漂移|回滚"):
            editing.edit_apply(self.arcpy, self.first, operations, preflight["edit_token"])
        self.assertIn(("abortOperation",), self.arcpy.editors[-1].calls)
        self.assertIn(("stopEditing", False), self.arcpy.editors[-1].calls)
        # OID 3 must never have been modified.
        self.assertEqual(self.arcpy.rows[self.first][1]["NAME"], "A")

    def test_geometry_preflight_rejects_truncated_malformed_empty_type_sr_and_zm_mismatches(self):
        native_arcpy = NativeGeometryFakeArcpy(
            self.workspace,
            {
                self.first: [
                    {"OID": 1, "NAME": "A", "SHAPE@": None},
                ],
            },
            shape_type="Point",
            sr_wkid=4326,
            has_z=False,
            has_m=False,
        )
        bad_cases = [
            ("SHAPE@WKT", "POINT (1 2)…", "截断"),
            ("SHAPE@WKT", "POLYGON ((0 0, 1 0, ...", "截断"),
            ("SHAPE@WKT", "NOT_A_WKT (1 2)", "WKT 格式无效"),
            ("SHAPE@WKT", "POINT EMPTY", "空几何"),
            ("SHAPE@WKT", "POLYGON ((0 0, 1 0, 1 1, 0 0))", "几何类型不匹配"),
            ("SHAPE@WKT", "POINT Z (1 2 3)", "Z 维不兼容"),
            ("SHAPE@WKT", "POINT M (1 2 5)", "M 维不兼容"),
            ("SHAPE@JSON", '{"x": 1, "y": 2…', "截断"),
            ("SHAPE@JSON", "{not json", "解析失败"),
            ("SHAPE@JSON", '{"rings": []}', "不能为空"),
            ("SHAPE@JSON", '{"rings": [[[0,0],[1,0],[1,1],[0,0]]]}', "几何类型不匹配"),
            (
                "SHAPE@JSON",
                '{"x": 1, "y": 2, "spatialReference": {"wkid": 3857}}',
                "空间参考",
            ),
            ("SHAPE@JSON", '{"x": 1, "y": 2, "z": 10}', "Z 维不兼容"),
        ]
        for token, geom_text, pattern in bad_cases:
            with self.subTest(token=token, geom_text=geom_text):
                ops = [{
                    "kind": "update_geometry",
                    "geometry_token": token,
                    "rows": [{"oid": 1, "geometry": geom_text}],
                }]
                with self.assertRaisesRegex(RuntimeError, pattern):
                    editing.edit_preflight(native_arcpy, self.first, ops)
        self.assertEqual(native_arcpy.editors, [])

    def test_geometry_apply_and_insert_write_validated_geometry_objects_via_shape_token(self):
        native_arcpy = NativeGeometryFakeArcpy(
            self.workspace,
            {
                self.first: [
                    {"OID": 1, "NAME": "A", "SHAPE@": None},
                ],
            },
            shape_type="Point",
            sr_wkid=4326,
            has_z=False,
            has_m=False,
        )
        ops = [
            {
                "kind": "update_geometry",
                "geometry_token": "SHAPE@WKT",
                "rows": [{"oid": 1, "geometry": "POINT (10 20)"}],
                "expected_count": 1,
            },
            {
                "kind": "insert",
                "fields": ["NAME", "SHAPE@JSON"],
                "rows": [
                    ["InsertedPt", '{"x": 114.5, "y": 30.1, "spatialReference": {"wkid": 4326}}']
                ],
            },
        ]
        preflight = editing.edit_preflight(native_arcpy, self.first, ops)
        self.assertTrue(preflight["plan"][0]["geometry_digest"])
        self.assertTrue(preflight["plan"][1]["geometry_digest"])

        result = editing.edit_apply(native_arcpy, self.first, ops, preflight["edit_token"])
        self.assertTrue(result["committed"])
        self.assertIsInstance(native_arcpy.rows[self.first][0]["SHAPE@"], FakeGeometry)
        self.assertEqual(native_arcpy.rows[self.first][0]["SHAPE@"].WKT, "POINT (10 20)")
        self.assertIsInstance(native_arcpy.rows[self.first][1]["SHAPE@"], FakeGeometry)
        self.assertEqual(native_arcpy.rows[self.first][1]["SHAPE@"].spatialReference.factoryCode, 4326)

        # Insert with truncated geometry must be rejected in preflight before issuing token.
        bad_insert = [{
            "kind": "insert",
            "fields": ["NAME", "SHAPE@WKT"],
            "rows": [["Bad", "POINT (1 2)…"]],
        }]
        with self.assertRaisesRegex(RuntimeError, "截断"):
            editing.edit_preflight(native_arcpy, self.first, bad_insert)

    def test_start_operation_failure_stops_editing_without_saving(self):
        self.arcpy.fail_start_operation = True
        dataset_ops = [{
            "kind": "update_geometry",
            "geometry_token": "SHAPE@WKT",
            "rows": [{"oid": 1, "geometry": "POINT (4 4)"}],
        }]
        token = editing.edit_preflight(self.arcpy, self.first, dataset_ops)["edit_token"]
        with self.assertRaisesRegex(RuntimeError, "startOperation failed"):
            editing.edit_apply(self.arcpy, self.first, dataset_ops, token)
        self.assertEqual(
            self.arcpy.editors[-1].calls,
            [
                ("startEditing", False, False),
                ("startOperation",),
                ("stopEditing", False),
            ],
        )

        workspace_ops = [{
            "dataset_path": self.first,
            "kind": "update_geometry",
            "geometry_token": "SHAPE@WKT",
            "rows": [{"oid": 1, "geometry": "POINT (4 4)"}],
        }]
        ws_token = editing.workspace_edit_preflight(self.arcpy, workspace_ops)["edit_token"]
        with self.assertRaisesRegex(RuntimeError, "startOperation failed"):
            editing.workspace_edit_apply(self.arcpy, workspace_ops, ws_token)
        self.assertEqual(
            self.arcpy.editors[-1].calls,
            [
                ("startEditing", False, False),
                ("startOperation",),
                ("stopEditing", False),
            ],
        )

    def test_edit_apply_reuses_metadata_and_scans_once_for_batch_updates(self):
        self.arcpy.rows[self.first] = [
            {"OID": i, "NAME": f"R{i}", "SHAPE@WKT": f"POINT ({i} {i})"}
            for i in range(1, 21)
        ]
        operations = [
            {"kind": "update", "where_clause": f"OID = {i}", "updates": {"NAME": f"U{i}"}}
            for i in range(1, 21)
        ]
        preflight = editing.edit_preflight(self.arcpy, self.first, operations)
        with (
            patch.object(self.arcpy, "Describe", wraps=self.arcpy.Describe) as desc_mock,
            patch.object(self.arcpy, "ListFields", wraps=self.arcpy.ListFields) as fields_mock,
            patch.object(self.arcpy.da, "SearchCursor", wraps=self.arcpy.da.SearchCursor) as search_mock,
        ):
            result = editing.edit_apply(
                self.arcpy, self.first, operations, preflight["edit_token"]
            )
        self.assertTrue(result["committed"])
        self.assertEqual(result["changed_count"], 20)
        self.assertLessEqual(desc_mock.call_count, 2)
        self.assertEqual(fields_mock.call_count, 1)
        self.assertEqual(search_mock.call_count, 20)
        self.assertEqual(
            [row["NAME"] for row in self.arcpy.rows[self.first]],
            [f"U{i}" for i in range(1, 21)],
        )

        # Duplicate where_clause within one planning pass is memoized.
        dup_ops = [
            {"kind": "update", "where_clause": "OID = 1", "updates": {"NAME": "D1"}},
            {"kind": "update", "where_clause": "OID = 1", "updates": {"NAME": "D2"}},
        ]
        dup_preflight = editing.edit_preflight(self.arcpy, self.first, dup_ops)
        with patch.object(self.arcpy.da, "SearchCursor", wraps=self.arcpy.da.SearchCursor) as dup_search:
            dup_result = editing.edit_apply(
                self.arcpy, self.first, dup_ops, dup_preflight["edit_token"]
            )
        self.assertEqual(dup_result["changed_count"], 2)
        self.assertEqual(dup_search.call_count, 1)
        self.assertEqual(self.arcpy.rows[self.first][0]["NAME"], "D2")

    def test_workspace_edit_apply_reuses_metadata_and_scans_once_across_datasets(self):
        self.arcpy.rows[self.first] = [
            {"OID": i, "NAME": f"F{i}", "SHAPE@WKT": f"POINT ({i} 0)"}
            for i in range(1, 11)
        ]
        self.arcpy.rows[self.second] = [
            {"OID": i, "NAME": f"S{i}", "SHAPE@WKT": f"POINT (0 {i})"}
            for i in range(1, 11)
        ]
        operations = []
        for i in range(1, 11):
            operations.append({
                "dataset_path": self.first,
                "kind": "update",
                "where_clause": f"OID = {i}",
                "updates": {"NAME": f"FU{i}"},
            })
            operations.append({
                "dataset_path": self.second,
                "kind": "update",
                "where_clause": f"OID = {i}",
                "updates": {"NAME": f"SU{i}"},
            })
        preflight = editing.workspace_edit_preflight(self.arcpy, operations)
        with (
            patch.object(self.arcpy, "Describe", wraps=self.arcpy.Describe) as desc_mock,
            patch.object(self.arcpy, "ListFields", wraps=self.arcpy.ListFields) as fields_mock,
            patch.object(self.arcpy.da, "SearchCursor", wraps=self.arcpy.da.SearchCursor) as search_mock,
        ):
            result = editing.workspace_edit_apply(
                self.arcpy, operations, preflight["edit_token"]
            )
        self.assertTrue(result["committed"])
        self.assertEqual(result["changed_count"], 20)
        self.assertLessEqual(desc_mock.call_count, 3)
        self.assertEqual(fields_mock.call_count, 2)
        self.assertEqual(search_mock.call_count, 20)

    def test_workspace_edit_detects_concurrent_row_swap_and_rolls_back(self):
        operations = [
            {
                "dataset_path": self.first,
                "kind": "update",
                "where_clause": "NAME = 'A'",
                "updates": {"NAME": "UPDATED"},
            },
        ]
        preflight = editing.workspace_edit_preflight(self.arcpy, operations)

        def concurrent_swap():
            self.arcpy.rows[self.first] = [
                {"OID": 2, "NAME": "B", "SHAPE@WKT": "POINT (1 1)"},
                {"OID": 3, "NAME": "A", "SHAPE@WKT": "POINT (3 3)"},
            ]

        self.arcpy.on_start_operation = concurrent_swap
        with self.assertRaisesRegex(RuntimeError, "漂移|回滚"):
            editing.workspace_edit_apply(
                self.arcpy, operations, preflight["edit_token"]
            )
        self.assertIn(("abortOperation",), self.arcpy.editors[-1].calls)
        self.assertIn(("stopEditing", False), self.arcpy.editors[-1].calls)
        self.assertEqual(self.arcpy.rows[self.first][1]["NAME"], "A")


if __name__ == "__main__":
    unittest.main()
