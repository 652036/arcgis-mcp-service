from __future__ import annotations

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from arcgis_pro_mcp import project_io, server


class FakeItem:
    def __init__(self, name: str, uri: str, workspace: str = "") -> None:
        self.name = name
        self.URI = uri
        self.longName = name
        self.isBroken = False
        self.connectionProperties = {
            "connection_info": {"database": workspace, "password": "do-not-return"},
            "dataset": name,
        }
        self.pasted = None

    def updateConnectionProperties(self, old, new, auto, validate, ignore_case):
        del old, auto, validate, ignore_case
        if isinstance(new, dict):
            self.connectionProperties = new
        else:
            self.connectionProperties["connection_info"]["database"] = new

    def pasteProperties(self, source, properties):
        self.pasted = (source, properties)

    def exportToMAPX(self, output):
        with open(output, "wb") as stream:
            stream.write(b"mapx")

    def saveACopy(self, output):
        with open(output, "wb") as stream:
            stream.write(b"lyrx")


class FakeMap:
    def __init__(self, name: str, uri: str, layers=None, tables=None) -> None:
        self.name = name
        self.URI = uri
        self._layers = list(layers or [])
        self._tables = list(tables or [])

    def listLayers(self):
        return self._layers

    def listTables(self):
        return self._tables


class FakeProject:
    def __init__(self, maps=None) -> None:
        self._maps = list(maps or [])
        self._layouts = []
        self._reports = []
        self.homeFolder = ""
        self.import_args = None

    def listMaps(self):
        return self._maps

    def listLayouts(self):
        return self._layouts

    def listReports(self):
        return self._reports

    def importDocument(self, *args):
        self.import_args = args
        item = FakeMap("Imported", "map://imported")
        self._maps.append(item)
        return item


class ProjectIoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.temp.name)
        self.env = patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE": "1",
                "ARCGIS_PRO_MCP_INPUT_ROOTS": self.root,
                "ARCGIS_PRO_MCP_EXPORT_ROOT": self.root,
            },
            clear=False,
        )
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.temp.cleanup()

    def test_import_document_uses_boolean_log_flag_and_reports_added_items(self) -> None:
        source = os.path.join(self.root, "legacy.mapx")
        with open(source, "wb") as stream:
            stream.write(b"x")
        project = FakeProject()
        result = project_io.import_document(project, source)
        self.assertEqual(project.import_args, (source, True, False, False))
        self.assertEqual(result["added"]["maps"][0]["name"], "Imported")

    def test_export_and_layer_file_verify_created_artifacts(self) -> None:
        item = FakeItem("Roads", "layer://roads")
        mapx = os.path.join(self.root, "map.mapx")
        lyrx = os.path.join(self.root, "roads.lyrx")
        self.assertEqual(project_io.export_mapx(item, mapx)["bytes"], 4)
        self.assertEqual(project_io.save_layer_file(item, lyrx)["bytes"], 4)

    def test_paste_properties_rejects_all_and_accepts_semantic_subset(self) -> None:
        source = FakeItem("Source", "layer://source")
        target = FakeItem("Target", "layer://target")
        with self.assertRaisesRegex(RuntimeError, "显式选择"):
            project_io.paste_layer_properties(target, source, ["ALL"])
        result = project_io.paste_layer_properties(
            target, source, ["popups", "display_filters"]
        )
        self.assertEqual(result["properties"], ["POPUPS", "DISPLAY_FILTERS"])

    def test_connection_repair_is_preflight_bound_and_redacts_passwords(self) -> None:
        old = os.path.join(self.root, "old.gdb")
        new = os.path.join(self.root, "new.gdb")
        item = FakeItem("Roads", "layer://roads", old)
        project = FakeProject([FakeMap("Main", "map://main", [item])])
        repairs = [
            {
                "map_identifier": "map://main",
                "item_identifier": "layer://roads",
                "current_workspace": old,
                "new_workspace": new,
                "new_dataset_name": "RoadCenterlines",
            }
        ]
        preflight = project_io.connection_repair_preflight(project, repairs)
        self.assertNotIn("do-not-return", str(preflight))
        applied = project_io.connection_repair_apply(
            project, repairs, preflight["repair_token"]
        )
        self.assertEqual(applied["repaired_count"], 1)
        self.assertEqual(item.connectionProperties["dataset"], "RoadCenterlines")
        self.assertNotIn("do-not-return", str(applied))

    def test_connection_repair_rejects_changed_target_after_preflight(self) -> None:
        old = os.path.join(self.root, "old.gdb")
        new = os.path.join(self.root, "new.gdb")
        item = FakeItem("Roads", "layer://roads", old)
        project = FakeProject([FakeMap("Main", "map://main", [item])])
        repairs = [{
            "map_identifier": "Main",
            "item_identifier": "Roads",
            "current_workspace": old,
            "new_workspace": new,
        }]
        token = project_io.connection_repair_preflight(project, repairs)["repair_token"]
        item.connectionProperties["dataset"] = "Changed"
        with self.assertRaisesRegex(RuntimeError, "预检后改变"):
            project_io.connection_repair_apply(project, repairs, token)

    def test_connection_repair_preflight_does_not_require_write_gate(self) -> None:
        old = os.path.join(self.root, "old.gdb")
        new = os.path.join(self.root, "new.gdb")
        item = FakeItem("Roads", "layer://roads", old)
        project = FakeProject([FakeMap("Main", "map://main", [item])])
        repairs = [{
            "map_identifier": "map://main",
            "item_identifier": "layer://roads",
            "current_workspace": old,
            "new_workspace": new,
        }]
        with patch.dict(
            os.environ,
            {"ARCGIS_PRO_MCP_INPUT_ROOTS": self.root},
            clear=True,
        ):
            preflight = project_io.connection_repair_preflight(project, repairs)
        self.assertIn("repair_token", preflight)

    def test_connection_repair_apply_scans_project_once_and_reads_fresh_properties_for_each_write(self) -> None:
        old = os.path.join(self.root, "old.gdb")
        mid = os.path.join(self.root, "mid.gdb")
        new = os.path.join(self.root, "new.gdb")

        class CountingItem(FakeItem):
            def __init__(self, name: str, uri: str, workspace: str = "") -> None:
                self._conn_props = None
                self.conn_reads = 0
                super().__init__(name, uri, workspace)

            @property
            def connectionProperties(self):
                self.conn_reads += 1
                return self._conn_props

            @connectionProperties.setter
            def connectionProperties(self, value) -> None:
                self._conn_props = value

            def updateConnectionProperties(self, old, new, auto, validate, ignore_case):
                del old, auto, validate, ignore_case
                if isinstance(new, dict):
                    self._conn_props = new
                else:
                    self._conn_props["connection_info"]["database"] = new

        roads = CountingItem("Roads", "layer://roads", old)
        parcels = CountingItem("Parcels", "layer://parcels", old)
        tables = CountingItem("Owners", "table://owners", old)
        project = FakeProject([FakeMap("Main", "map://main", [roads, parcels], [tables])])
        repairs = [
            {
                "map_identifier": "map://main",
                "item_identifier": "layer://roads",
                "current_workspace": old,
                "new_workspace": new,
            },
            {
                "map_identifier": "map://main",
                "item_identifier": "layer://parcels",
                "current_workspace": old,
                "new_workspace": new,
                "new_dataset_name": "ParcelsV2",
            },
            {
                "map_identifier": "map://main",
                "item_identifier": "table://owners",
                "current_workspace": old,
                "new_workspace": new,
            },
        ]
        preflight = project_io.connection_repair_preflight(project, repairs)
        roads.conn_reads = 0
        parcels.conn_reads = 0
        tables.conn_reads = 0

        with patch.object(project, "listMaps", wraps=project.listMaps) as list_maps:
            applied = project_io.connection_repair_apply(
                project, repairs, preflight["repair_token"]
            )

        self.assertEqual(applied["repaired_count"], 3)
        self.assertEqual(list_maps.call_count, 1)
        self.assertEqual(roads.conn_reads, 3)
        self.assertEqual(parcels.conn_reads, 3)
        self.assertEqual(tables.conn_reads, 3)
        self.assertEqual(parcels._conn_props["dataset"], "ParcelsV2")

        # Repeated repair on the same item reads fresh post-mutation connectionProperties on the second repair.
        multi_item = CountingItem("Pipes", "layer://pipes", old)
        multi_project = FakeProject([FakeMap("Main", "map://main", [multi_item])])
        multi_repairs = [
            {
                "map_identifier": "map://main",
                "item_identifier": "layer://pipes",
                "current_workspace": old,
                "new_workspace": mid,
            },
            {
                "map_identifier": "map://main",
                "item_identifier": "layer://pipes",
                "current_workspace": mid,
                "new_workspace": new,
            },
        ]
        multi_preflight = project_io.connection_repair_preflight(multi_project, multi_repairs)
        multi_item.conn_reads = 0
        multi_applied = project_io.connection_repair_apply(
            multi_project, multi_repairs, multi_preflight["repair_token"]
        )
        self.assertEqual(multi_applied["repaired_count"], 2)
        self.assertEqual(
            multi_applied["results"][1]["before"]["connection_properties"]["connection_info"]["database"],
            mid,
        )
        self.assertEqual(
            multi_applied["results"][1]["after"]["connection_properties"]["connection_info"]["database"],
            new,
        )
        self.assertEqual(multi_item.conn_reads, 5)

    def test_connection_repair_uses_properties_changed_by_an_earlier_repair(self) -> None:
        old = os.path.join(self.root, "old.gdb")
        mid = os.path.join(self.root, "mid.gdb")
        new = os.path.join(self.root, "new.gdb")

        class MatchingItem(FakeItem):
            def updateConnectionProperties(self, old, new, auto, validate, ignore_case):
                if old == self.connectionProperties:
                    super().updateConnectionProperties(old, new, auto, validate, ignore_case)

        parcels = MatchingItem("Parcels", "layer://parcels", old)

        class RelatedItem(FakeItem):
            def updateConnectionProperties(self, old, new, auto, validate, ignore_case):
                super().updateConnectionProperties(old, new, auto, validate, ignore_case)
                if auto:
                    parcels.connectionProperties = {
                        **parcels.connectionProperties,
                        "connection_info": {
                            **parcels.connectionProperties["connection_info"],
                            "database": new,
                        },
                    }

        roads = RelatedItem("Roads", "layer://roads", old)
        project = FakeProject([FakeMap("Main", "map://main", [roads, parcels])])
        repairs = [
            {
                "map_identifier": "Main",
                "item_identifier": "Roads",
                "current_workspace": old,
                "new_workspace": mid,
            },
            {
                "map_identifier": "Main",
                "item_identifier": "Parcels",
                "current_workspace": mid,
                "new_workspace": new,
                "new_dataset_name": "ParcelsV2",
            },
        ]
        token = project_io.connection_repair_preflight(project, repairs)["repair_token"]
        applied = project_io.connection_repair_apply(project, repairs, token)

        self.assertEqual(applied["repaired_count"], 2)
        self.assertEqual(
            applied["results"][1]["before"]["connection_properties"]["connection_info"]["database"],
            mid,
        )
        self.assertEqual(parcels.connectionProperties["connection_info"]["database"], new)
        self.assertEqual(parcels.connectionProperties["dataset"], "ParcelsV2")

    def test_connection_repair_rolls_back_after_an_in_place_property_update(self) -> None:
        old = os.path.join(self.root, "old.gdb")
        new = os.path.join(self.root, "new.gdb")

        class InPlaceItem(FakeItem):
            calls = 0

            def updateConnectionProperties(self, old, new, auto, validate, ignore_case):
                self.calls += 1
                self.connectionProperties.clear()
                self.connectionProperties.update(new)
                self.isBroken = self.calls == 1

        item = InPlaceItem("Roads", "layer://roads", old)
        with self.assertRaisesRegex(RuntimeError, "恢复原连接"):
            project_io.replace_item_connection(item, old, new, new_dataset_name="RoadsV2")

        self.assertEqual(item.calls, 2)
        self.assertEqual(item.connectionProperties["connection_info"]["database"], old)
        self.assertEqual(item.connectionProperties["dataset"], "Roads")

    def test_transformations_build_extent_and_return_recommended(self) -> None:
        class SpatialReference:
            def __init__(self, wkid):
                self.factoryCode = wkid

        class Extent:
            def __init__(self, *values):
                self.values = values
                self.spatialReference = None

        arcpy = SimpleNamespace(
            SpatialReference=SpatialReference,
            Extent=Extent,
            ListTransformations=lambda *args: ["Best", "Fallback"],
        )
        result = project_io.list_transformations(
            arcpy, 4326, 3857, extent=[-10, -5, 10, 5]
        )
        self.assertEqual(result["recommended"], "Best")

    def test_create_and_update_report(self) -> None:
        section = SimpleNamespace(
            name="Main",
            type="REPORT_SECTION",
            visible=True,
            definitionQuery="",
            fields=[],
            statistics=[],
            referenceDataSource={},
            setReferenceDataSource=lambda source: setattr(
                section, "referenceDataSource", source
            ),
        )
        report = SimpleNamespace(
            name="Report",
            URI="report://one",
            listSections=lambda: [section],
        )
        captured: list[tuple[object, ...]] = []

        def create_report(*args: object) -> object:
            captured.append(args)
            return report

        project = SimpleNamespace(createReport=create_report)
        created = project_io.create_report(
            project,
            object(),
            name="Report",
            fields=[{"fieldName": "TYPE", "sortInfo": "ASC"}],
        )
        self.assertEqual(created["report"]["name"], "Report")
        self.assertEqual(
            captured[0][2],
            [{"fieldName": "TYPE", "sortInfo": "ASC", "groupField": False}],
        )
        updated = project_io.update_report_section(
            report, "Main", definition_query="TYPE = 1", visible=False
        )
        self.assertEqual(updated["sections"][0]["definition_query"], "TYPE = 1")
        self.assertFalse(updated["sections"][0]["visible"])


class LayerInspectionToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE": "1",
            },
            clear=False,
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_definition_queries_validates_member_type_before_table_lookup(self) -> None:
        table_lookup_called = False

        class _Map:
            name = "Map"
            URI = "map://1"

            def listLayers(self):
                return []

            def listTables(self):
                nonlocal table_lookup_called
                table_lookup_called = True
                return []

        project = SimpleNamespace(listMaps=lambda: [_Map()])
        with patch.object(server, "_open_project", return_value=(None, project, "demo.aprx")):
            with self.assertRaisesRegex(RuntimeError, "member_type 须为 LAYER 或 TABLE"):
                server.arcgis_pro_list_definition_queries("demo.aprx", "Map", "Anything", member_type="MAP")
            with self.assertRaisesRegex(RuntimeError, "member_type 须为 LAYER 或 TABLE"):
                server.arcgis_pro_upsert_definition_query(
                    "demo.aprx", "Map", "Anything", "Q1", "1=1", member_type="BAD"
                )
            with self.assertRaisesRegex(RuntimeError, "member_type 须为 LAYER 或 TABLE"):
                server.arcgis_pro_delete_definition_query(
                    "demo.aprx", "Map", "Anything", "Q1", member_type="BAD", confirm=True
                )
        self.assertFalse(table_lookup_called)

    def test_list_definition_queries_handles_group_raster_valid_table_and_empty_error(self) -> None:
        class _Layer:
            def __init__(
                self,
                name: str,
                *,
                is_group: bool = False,
                is_raster: bool = False,
                is_feature: bool = False,
                is_broken: bool = False,
                supports_dq: bool = True,
                queries=None,
                raise_exc: Exception | None = None,
            ) -> None:
                self.name = name
                self.longName = name
                self.URI = f"layer://{name}"
                self.isGroupLayer = is_group
                self.isRasterLayer = is_raster
                self.isFeatureLayer = is_feature
                self.isBroken = is_broken
                self._supports_dq = supports_dq
                self._queries = list(queries or [])
                self._raise_exc = raise_exc

            def supports(self, cap: str) -> bool:
                return self._supports_dq if cap == "DEFINITIONQUERY" else False

            def listDefinitionQueries(self):
                if self._raise_exc is not None:
                    raise self._raise_exc
                return list(self._queries)

        group_lyr = _Layer("资料组", is_group=True, supports_dq=False, raise_exc=RuntimeError(""))
        raster_lyr = _Layer("示例栅格", is_raster=True, supports_dq=False, raise_exc=RuntimeError(""))
        feat_lyr = _Layer(
            "道路",
            is_feature=True,
            supports_dq=True,
            queries=[{"name": "Active", "sql": "CLASS = 1", "isActive": True}],
        )
        broken_lyr = _Layer("损坏要素", is_feature=True, is_broken=True, raise_exc=RuntimeError(""))
        err_lyr = _Layer("异常要素", is_feature=True, is_broken=False, raise_exc=RuntimeError(""))
        table_obj = SimpleNamespace(
            name="统计表",
            URI="table://1",
            isBroken=False,
            listDefinitionQueries=lambda: [{"name": "T1", "sql": "VAL > 0", "isActive": True}],
        )
        fake_map = SimpleNamespace(
            name="Map",
            URI="map://1",
            listLayers=lambda: [group_lyr, raster_lyr, feat_lyr, broken_lyr, err_lyr],
            listTables=lambda: [table_obj],
        )
        fake_project = SimpleNamespace(listMaps=lambda: [fake_map])

        with patch.object(server, "_open_project", return_value=(None, fake_project, "demo.aprx")):
            grp = json.loads(server.arcgis_pro_list_definition_queries("demo.aprx", "Map", "资料组"))
            self.assertFalse(grp["supported"])
            self.assertEqual(grp["status"], "unsupported")
            self.assertEqual(grp["definition_queries"], [])
            self.assertEqual(grp["queries"], [])
            self.assertIn("组图层", grp["reason"])

            rst = json.loads(server.arcgis_pro_list_definition_queries("demo.aprx", "Map", "示例栅格"))
            self.assertFalse(rst["supported"])
            self.assertEqual(rst["status"], "unsupported")
            self.assertEqual(rst["definition_queries"], [])
            self.assertIn("栅格图层", rst["reason"])

            feat = json.loads(server.arcgis_pro_list_definition_queries("demo.aprx", "Map", "道路"))
            self.assertTrue(feat["ok"])
            self.assertTrue(feat["supported"])
            self.assertEqual(feat["status"], "ok")
            self.assertEqual(feat["count"], 1)
            self.assertEqual(feat["queries"][0]["name"], "Active")
            self.assertEqual(feat["definition_queries"][0]["name"], "Active")

            tbl = json.loads(
                server.arcgis_pro_list_definition_queries("demo.aprx", "Map", "统计表", member_type="TABLE")
            )
            self.assertTrue(tbl["ok"])
            self.assertTrue(tbl["supported"])
            self.assertEqual(tbl["status"], "ok")
            self.assertEqual(tbl["queries"][0]["name"], "T1")

            broken = json.loads(server.arcgis_pro_list_definition_queries("demo.aprx", "Map", "损坏要素"))
            self.assertFalse(broken["ok"])
            self.assertEqual(broken["status"], "broken_source")
            self.assertIn("RuntimeError", broken["reason"])

            err = json.loads(server.arcgis_pro_list_definition_queries("demo.aprx", "Map", "异常要素"))
            self.assertFalse(err["ok"])
            self.assertEqual(err["status"], "inspection_error")
            self.assertIn("RuntimeError", err["reason"])

    def test_get_layer_extent_handles_group_broken_raster_empty_and_errors(self) -> None:
        describe_calls: list[str] = []

        def fake_describe(lyr):
            describe_calls.append(lyr.name)
            if lyr.name == "高程栅格":
                return SimpleNamespace(
                    extent=SimpleNamespace(XMin=10.0, YMin=20.0, XMax=30.0, YMax=40.0, spatialReference=None)
                )
            if lyr.name == "道路":
                return SimpleNamespace(
                    extent=SimpleNamespace(XMin=1.0, YMin=2.0, XMax=3.0, YMax=4.0, spatialReference=None)
                )
            if lyr.name == "空图层":
                return SimpleNamespace(
                    extent=SimpleNamespace(
                        XMin=float("nan"), YMin=float("nan"), XMax=float("nan"), YMax=float("nan")
                    )
                )
            if lyr.name == "无范围图层":
                raise AttributeError("DescribeData: 方法 extent 不存在")
            raise RuntimeError("")

        arcpy_stub = SimpleNamespace(Describe=fake_describe)
        layers = [
            SimpleNamespace(name="资料组", longName="资料组", URI="l://g", isGroupLayer=True, isBroken=False),
            SimpleNamespace(name="损坏图层", longName="损坏图层", URI="l://b", isGroupLayer=False, isBroken=True),
            SimpleNamespace(
                name="高程栅格", longName="高程栅格", URI="l://r", isGroupLayer=False, isRasterLayer=True, isBroken=False
            ),
            SimpleNamespace(
                name="道路", longName="道路", URI="l://f", isGroupLayer=False, isFeatureLayer=True, isBroken=False
            ),
            SimpleNamespace(
                name="空图层", longName="空图层", URI="l://e", isGroupLayer=False, isFeatureLayer=True, isBroken=False
            ),
            SimpleNamespace(
                name="无范围图层", longName="无范围图层", URI="l://u", isGroupLayer=False, isWebLayer=True, isBroken=False
            ),
            SimpleNamespace(
                name="空异常图层", longName="空异常图层", URI="l://x", isGroupLayer=False, isFeatureLayer=True, isBroken=False
            ),
        ]
        fake_map = SimpleNamespace(name="Map", URI="map://1", listLayers=lambda: layers)
        fake_project = SimpleNamespace(listMaps=lambda: [fake_map])

        with patch.object(server, "_open_project", return_value=(arcpy_stub, fake_project, "demo.aprx")):
            grp = json.loads(server.arcgis_pro_get_layer_extent("demo.aprx", "Map", "资料组"))
            self.assertFalse(grp["supported"])
            self.assertEqual(grp["status"], "unsupported")
            self.assertIsNone(grp["extent"])
            self.assertIn("组图层", grp["reason"])

            brk = json.loads(server.arcgis_pro_get_layer_extent("demo.aprx", "Map", "损坏图层"))
            self.assertFalse(brk["ok"])
            self.assertEqual(brk["status"], "broken_source")
            self.assertIsNone(brk["extent"])
            # Neither group nor broken layers should trigger slow arcpy.Describe()
            self.assertEqual(describe_calls, [])

            rst = json.loads(server.arcgis_pro_get_layer_extent("demo.aprx", "Map", "高程栅格"))
            self.assertTrue(rst["ok"])
            self.assertTrue(rst["supported"])
            self.assertEqual(rst["status"], "ok")
            self.assertEqual(rst["extent"]["xmin"], 10.0)
            self.assertEqual(rst["extent"]["ymax"], 40.0)

            feat = json.loads(server.arcgis_pro_get_layer_extent("demo.aprx", "Map", "道路"))
            self.assertEqual(feat["status"], "ok")
            self.assertEqual(feat["extent"]["xmax"], 3.0)

            emp = json.loads(server.arcgis_pro_get_layer_extent("demo.aprx", "Map", "空图层"))
            self.assertTrue(emp["ok"])
            self.assertEqual(emp["status"], "empty")
            self.assertIsNone(emp["extent"])

            unsup = json.loads(server.arcgis_pro_get_layer_extent("demo.aprx", "Map", "无范围图层"))
            self.assertFalse(unsup["supported"])
            self.assertEqual(unsup["status"], "unsupported")
            self.assertIn("extent", unsup["reason"])

            err = json.loads(server.arcgis_pro_get_layer_extent("demo.aprx", "Map", "空异常图层"))
            self.assertFalse(err["ok"])
            self.assertEqual(err["status"], "inspection_error")
            self.assertIn("RuntimeError", err["reason"])


if __name__ == "__main__":
    unittest.main()
