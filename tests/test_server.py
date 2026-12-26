from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from arcgis_pro_mcp import server


class ServerToolTests(unittest.TestCase):
    def tearDown(self) -> None:
        server._PROJECT_CACHE.clear()

    def test_list_projects_without_roots_returns_empty_payload(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            payload = json.loads(server.arcgis_pro_list_projects(max_items=10))
        self.assertEqual(payload["project_count"], 0)
        self.assertEqual(payload["projects"], [])
        self.assertIn("ARCGIS_PRO_MCP_PROJECT_ROOTS", payload["note"])

    def test_list_projects_uses_configured_roots(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            nested = Path(root) / "nested"
            nested.mkdir()
            first = Path(root) / "first.aprx"
            second = nested / "second.aprx"
            first.touch()
            second.touch()
            with patch.dict(
                os.environ,
                {"ARCGIS_PRO_MCP_PROJECT_ROOTS": root},
                clear=True,
            ):
                payload = json.loads(server.arcgis_pro_list_projects(max_items=10))
        self.assertEqual(payload["project_count"], 2)
        self.assertEqual(set(payload["projects"]), {os.path.normpath(str(first)), os.path.normpath(str(second))})

    def test_list_projects_does_not_materialize_a_large_directory(self) -> None:
        def entries():
            for _ in range(3):
                yield SimpleNamespace(is_symlink=lambda: True)
            self.fail("directory read past the scan budget")

        scanner = MagicMock()
        scanner.__enter__.return_value = entries()
        with (
            patch.object(server, "project_roots", return_value=["root"]),
            patch("arcgis_pro_mcp.tools.project_map.scandir", return_value=scanner),
        ):
            payload = json.loads(server.arcgis_pro_list_projects(max_scan_entries=4))
        self.assertEqual(payload["scanned_entries"], 4)
        self.assertEqual(payload["truncated_reason"], "max_scan_entries")
        scanner.__exit__.assert_called_once()

    def test_list_projects_respects_max_scan_entries_and_reports_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            for idx in range(15):
                (Path(root) / f"noise_{idx:02d}.txt").touch()
            nested = Path(root) / "nested"
            nested.mkdir()
            (nested / "later.aprx").touch()

            with patch.dict(
                os.environ,
                {"ARCGIS_PRO_MCP_PROJECT_ROOTS": root},
                clear=True,
            ):
                truncated_payload = json.loads(
                    server.arcgis_pro_list_projects(max_items=100, max_scan_entries=5)
                )
                full_payload = json.loads(server.arcgis_pro_list_projects(max_items=100))

        self.assertTrue(truncated_payload["truncated"])
        self.assertEqual(truncated_payload["truncated_reason"], "max_scan_entries")
        self.assertEqual(truncated_payload["scanned_entries"], 5)
        self.assertEqual(truncated_payload["max_scan_entries"], 5)
        self.assertEqual(truncated_payload["project_count"], 0)

        self.assertFalse(full_payload["truncated"])
        self.assertIsNone(full_payload["truncated_reason"])
        # 2 directories (root + nested) + 15 noise files + 1 .aprx file = 18 entries
        self.assertEqual(full_payload["scanned_entries"], 18)
        self.assertEqual(full_payload["max_scan_entries"], 10000)
        self.assertEqual(full_payload["project_count"], 1)

    def test_list_projects_reports_max_items_truncation_and_clamps_scan_budget(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            for idx in range(3):
                (Path(root) / f"proj_{idx}.aprx").touch()

            with patch.dict(
                os.environ,
                {"ARCGIS_PRO_MCP_PROJECT_ROOTS": root},
                clear=True,
            ):
                item_capped = json.loads(
                    server.arcgis_pro_list_projects(max_items=2, max_scan_entries=100)
                )
                min_clamped = json.loads(
                    server.arcgis_pro_list_projects(max_items=10, max_scan_entries=0)
                )
                max_clamped = json.loads(
                    server.arcgis_pro_list_projects(max_items=10, max_scan_entries=999999)
                )

        self.assertEqual(item_capped["project_count"], 2)
        self.assertTrue(item_capped["truncated"])
        self.assertEqual(item_capped["truncated_reason"], "max_items")
        self.assertEqual(item_capped["max_scan_entries"], 100)

        self.assertEqual(min_clamped["max_scan_entries"], 1)
        self.assertEqual(min_clamped["scanned_entries"], 1)
        self.assertTrue(min_clamped["truncated"])
        self.assertEqual(min_clamped["truncated_reason"], "max_scan_entries")

        self.assertEqual(max_clamped["max_scan_entries"], 100000)
        self.assertFalse(max_clamped["truncated"])
        self.assertIsNone(max_clamped["truncated_reason"])

    def test_open_project_reuses_cached_project_for_same_path(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            project_path = Path(root) / "demo.aprx"
            project_path.touch()
            opened_project = object()
            arcgis_project = MagicMock(return_value=opened_project)
            fake_arcpy = SimpleNamespace(mp=SimpleNamespace(ArcGISProject=arcgis_project))

            with patch.dict(
                os.environ,
                {"ARCGIS_PRO_MCP_PROJECT_ROOTS": root},
                clear=True,
            ), patch.object(server, "_arcpy", return_value=fake_arcpy):
                first = server._open_project(str(project_path))
                second = server._open_project(f'"{project_path}"')

        self.assertIs(first[1], opened_project)
        self.assertIs(second[1], opened_project)
        self.assertEqual(first[2], second[2])
        arcgis_project.assert_called_once_with(os.path.realpath(str(project_path)))

    def test_open_project_current_is_not_cached(self) -> None:
        first_project = SimpleNamespace(filePath=r"C:\work\a.aprx")
        second_project = SimpleNamespace(filePath=r"C:\work\b.aprx")
        arcgis_project = MagicMock(side_effect=[first_project, second_project])
        fake_arcpy = SimpleNamespace(mp=SimpleNamespace(ArcGISProject=arcgis_project))
        with patch.object(server, "_arcpy", return_value=fake_arcpy):
            first = server._open_project("CURRENT")
            second = server._open_project("current")
        self.assertIs(first[1], first_project)
        self.assertIs(second[1], second_project)
        self.assertEqual(first[2], r"C:\work\a.aprx")
        self.assertEqual(second[2], r"C:\work\b.aprx")
        self.assertEqual(arcgis_project.call_count, 2)
        arcgis_project.assert_called_with("CURRENT")

    def test_open_project_current_reuses_request_bound_reference(self) -> None:
        bound_project = SimpleNamespace(filePath=r"C:\\work\\live.aprx")
        arcgis_project = MagicMock()
        fake_arcpy = SimpleNamespace(mp=SimpleNamespace(ArcGISProject=arcgis_project))
        with patch.object(server, "_arcpy", return_value=fake_arcpy), server._bind_current_project(
            bound_project,
            r"C:\\work\\live.aprx",
        ):
            first = server._open_project("CURRENT")
            second = server._open_project("CURRENT")
        self.assertIs(first[1], bound_project)
        self.assertIs(second[1], bound_project)
        self.assertEqual(first[2], r"C:\\work\\live.aprx")
        arcgis_project.assert_not_called()

    def test_release_project_requires_destructive_gate_and_exact_path_echo(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            project_path = Path(root, "cached.aprx")
            project_path.touch()
            cache_key = server._project_cache_key(str(project_path))
            server._PROJECT_CACHE[cache_key] = object()
            with patch.dict(
                os.environ,
                {
                    "ARCGIS_PRO_MCP_PROJECT_ROOTS": root,
                    "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                },
                clear=True,
            ):
                with self.assertRaisesRegex(RuntimeError, "破坏性操作已禁用"):
                    server.arcgis_pro_release_project(str(project_path), str(project_path))
            with patch.dict(
                os.environ,
                {
                    "ARCGIS_PRO_MCP_PROJECT_ROOTS": root,
                    "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                    "ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE": "1",
                },
                clear=True,
            ):
                with self.assertRaisesRegex(RuntimeError, "完全一致"):
                    server.arcgis_pro_release_project(str(project_path), str(project_path).upper())
                payload = json.loads(
                    server.arcgis_pro_release_project(str(project_path), str(project_path))
                )
            self.assertTrue(payload["released"])
            self.assertNotIn(cache_key, server._PROJECT_CACHE)

    def test_duplicate_layer_names_require_long_name_or_uri(self) -> None:
        first = SimpleNamespace(name="Roads", longName=r"Group A\Roads", URI="layer://a")
        second = SimpleNamespace(name="Roads", longName=r"Group B\Roads", URI="layer://b")
        target_map = SimpleNamespace(listLayers=lambda: [first, second])

        with self.assertRaisesRegex(RuntimeError, "名称不唯一"):
            server._find_layer(target_map, "Roads")
        self.assertIs(server._find_layer(target_map, r"Group B\Roads"), second)
        self.assertIs(server._find_layer(target_map, "layer://a"), first)

    def test_duplicate_map_names_can_be_selected_by_uri(self) -> None:
        first = SimpleNamespace(name="Map", URI="map://a")
        second = SimpleNamespace(name="Map", URI="map://b")
        project = SimpleNamespace(listMaps=lambda: [first, second])

        with self.assertRaisesRegex(RuntimeError, "名称不唯一"):
            server._get_map(project, "Map")
        self.assertIs(server._get_map(project, "map://b"), second)

    def test_insert_layer_accepts_single_layer_returned_by_arcpy_36(self) -> None:
        reference = SimpleNamespace(name="Reference")
        source = SimpleNamespace(name="Source")
        inserted = SimpleNamespace(name="Inserted", URI="layer://inserted")
        target_map = SimpleNamespace(insertLayer=MagicMock(return_value=inserted))

        with patch.dict(
            os.environ,
            {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"},
            clear=True,
        ), patch.object(
            server,
            "_open_project",
            return_value=(object(), object(), r"C:\\demo.aprx"),
        ), patch.object(server, "_get_map", return_value=target_map), patch.object(
            server,
            "_find_layer",
            side_effect=[reference, source],
        ):
            payload = json.loads(
                server.arcgis_pro_insert_layer(
                    r"C:\\demo.aprx", "Map", "Reference", "Source", "AFTER"
                )
            )

        target_map.insertLayer.assert_called_once_with(reference, source, "AFTER")
        self.assertEqual(payload["added_count"], 1)

    def test_add_field_alias_releases_file_project_cache_before_alter(self) -> None:
        project_path = r"C:\\work\\demo.aprx"
        project = object()
        layer = SimpleNamespace(name="Roads", dataSource=r"C:\\data\\roads.gdb\\roads")
        target_map = object()
        management = SimpleNamespace(
            ClearWorkspaceCache=MagicMock(),
            AlterField=MagicMock(),
        )
        fake_arcpy = SimpleNamespace(management=management)
        cache_key = server._project_cache_key(project_path)
        server._PROJECT_CACHE[cache_key] = project

        with patch.dict(
            os.environ,
            {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"},
            clear=True,
        ), patch.object(
            server,
            "_open_project",
            return_value=(fake_arcpy, project, project_path),
        ), patch.object(server, "_get_map", return_value=target_map), patch.object(
            server, "_find_layer", return_value=layer
        ):
            payload = json.loads(
                server.arcgis_pro_layer_add_field_alias(
                    project_path, "Map", "Roads", "NAME", "Road name"
                )
            )

        self.assertNotIn(cache_key, server._PROJECT_CACHE)
        management.ClearWorkspaceCache.assert_called_once_with()
        management.AlterField.assert_called_once_with(
            layer.dataSource, "NAME", new_field_alias="Road name"
        )
        self.assertEqual(payload["layer_name"], "Roads")

    def test_layer_properties_reads_renderer_type_not_symbology_type(self) -> None:
        renderer = SimpleNamespace(type="SimpleRenderer")
        layer = SimpleNamespace(
            name="Roads",
            longName="Roads",
            visible=True,
            symbology=SimpleNamespace(renderer=renderer),
        )
        with patch.object(
            server,
            "_open_project",
            return_value=(object(), object(), r"C:\\demo.aprx"),
        ), patch.object(server, "_get_map", return_value="map"), patch.object(
            server,
            "_find_layer",
            return_value=layer,
        ):
            payload = json.loads(
                server.arcgis_pro_layer_properties(r"C:\\demo.aprx", "Map", "Roads")
            )

        self.assertEqual(payload["symbology_kind"], "renderer")
        self.assertEqual(payload["symbology_type"], "SimpleRenderer")
        self.assertNotIn("symbology_error", payload)

    def test_attribute_selection_verifies_actual_set_and_refreshes_current_window(self) -> None:
        result = SimpleNamespace(getOutput=lambda index: "1" if index == 1 else "layer")
        select = MagicMock(return_value=result)
        refresh = MagicMock()
        fake_arcpy = SimpleNamespace(
            management=SimpleNamespace(SelectLayerByAttribute=select),
            RefreshLayer=refresh,
        )
        layer = SimpleNamespace(name="Roads", getSelectionSet=lambda: {7})
        with patch.dict(
            os.environ,
            {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"},
            clear=True,
        ), patch.object(
            server,
            "_open_project",
            return_value=(fake_arcpy, object(), r"C:\\live.aprx"),
        ), patch.object(server, "_get_map", return_value="map"), patch.object(
            server,
            "_find_layer",
            return_value=layer,
        ):
            payload = json.loads(
                server.arcgis_pro_select_layer_by_attribute(
                    "CURRENT",
                    "Map",
                    "Roads",
                    "NEW_SELECTION",
                    '"NAME" = \'Target\'',
                )
            )

        select.assert_called_once_with(layer, "NEW_SELECTION", '"NAME" = \'Target\'')
        refresh.assert_called_once_with("Roads")
        self.assertEqual(payload["selected_count"], 1)
        self.assertEqual(payload["result_count"], 1)
        self.assertIs(payload["selection_verified"], True)
        self.assertIs(payload["ui_refresh_requested"], True)

    def test_attribute_selection_rejects_mismatched_result_count(self) -> None:
        result = SimpleNamespace(getOutput=lambda index: "25" if index == 1 else "layer")
        fake_arcpy = SimpleNamespace(
            management=SimpleNamespace(
                SelectLayerByAttribute=MagicMock(return_value=result)
            ),
            RefreshLayer=MagicMock(),
        )
        layer = SimpleNamespace(name="Roads", getSelectionSet=lambda: {7})
        with patch.dict(
            os.environ,
            {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"},
            clear=True,
        ), patch.object(
            server,
            "_open_project",
            return_value=(fake_arcpy, object(), r"C:\\live.aprx"),
        ), patch.object(server, "_get_map", return_value="map"), patch.object(
            server,
            "_find_layer",
            return_value=layer,
        ):
            with self.assertRaisesRegex(RuntimeError, "计数与图层实际选择集不一致"):
                server.arcgis_pro_select_layer_by_attribute(
                    "CURRENT",
                    "Map",
                    "Roads",
                    "NEW_SELECTION",
                    '"NAME" = \'Target\'',
                )

        fake_arcpy.RefreshLayer.assert_not_called()

    def test_location_selection_uses_count_output_and_verifies_selection(self) -> None:
        def get_output(index: int) -> str:
            return {0: "input", 1: "input;other", 2: "2"}[index]

        result = SimpleNamespace(getOutput=get_output)
        select = MagicMock(return_value=result)
        refresh = MagicMock()
        fake_arcpy = SimpleNamespace(
            management=SimpleNamespace(SelectLayerByLocation=select),
            RefreshLayer=refresh,
        )
        input_layer = SimpleNamespace(name="Parcels", getSelectionSet=lambda: {4, 8})
        selecting_layer = SimpleNamespace(name="Districts")

        def find_layer(_map: object, name: str) -> object:
            return input_layer if name == "Parcels" else selecting_layer

        with patch.dict(
            os.environ,
            {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"},
            clear=True,
        ), patch.object(
            server,
            "_open_project",
            return_value=(fake_arcpy, object(), r"C:\\live.aprx"),
        ), patch.object(server, "_get_map", return_value="map"), patch.object(
            server,
            "_find_layer",
            side_effect=find_layer,
        ):
            payload = json.loads(
                server.arcgis_pro_select_layer_by_location(
                    "CURRENT",
                    "Map",
                    "Parcels",
                    "INTERSECT",
                    "Districts",
                )
            )

        select.assert_called_once_with(
            input_layer,
            "INTERSECT",
            selecting_layer,
            "",
            "NEW_SELECTION",
            "NOT_INVERT",
        )
        refresh.assert_called_once_with("Parcels")
        self.assertEqual(payload["selected_count"], 2)
        self.assertEqual(payload["result_count"], 2)
        self.assertIs(payload["selection_verified"], True)

    def test_table_attribute_selection_verifies_derived_count(self) -> None:
        table = SimpleNamespace(
            name="Records",
            getSelectionSet=MagicMock(return_value={1, 2}),
        )
        result = SimpleNamespace(getOutput=MagicMock(return_value="2"))
        select = MagicMock(return_value=result)
        fake_arcpy = SimpleNamespace(
            management=SimpleNamespace(SelectLayerByAttribute=select)
        )

        with patch.dict(
            os.environ,
            {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"},
            clear=True,
        ), patch.object(
            server,
            "_open_project",
            return_value=(fake_arcpy, object(), r"C:\\demo.aprx"),
        ), patch.object(server, "_get_map", return_value=object()), patch.object(
            server, "_get_table", return_value=table
        ):
            payload = json.loads(
                server.arcgis_pro_select_table_by_attribute(
                    r"C:\\demo.aprx", "Map", "Records", where_clause="1=1"
                )
            )

        select.assert_called_once_with(table, "NEW_SELECTION", "1=1")
        result.getOutput.assert_called_once_with(1)
        self.assertEqual(payload["selected_count"], 2)
        self.assertEqual(payload["result_count"], 2)

    def test_clear_layer_selection_verifies_empty_set(self) -> None:
        selected = {3}

        def clear_selection(*_args: object) -> None:
            selected.clear()

        clear = MagicMock(side_effect=clear_selection)
        refresh = MagicMock()
        fake_arcpy = SimpleNamespace(
            management=SimpleNamespace(SelectLayerByAttribute=clear),
            RefreshLayer=refresh,
        )
        layer = SimpleNamespace(name="Roads", getSelectionSet=lambda: selected)
        with patch.dict(
            os.environ,
            {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"},
            clear=True,
        ), patch.object(
            server,
            "_open_project",
            return_value=(fake_arcpy, object(), r"C:\\live.aprx"),
        ), patch.object(server, "_get_map", return_value="map"), patch.object(
            server,
            "_find_layer",
            return_value=layer,
        ):
            payload = json.loads(
                server.arcgis_pro_clear_map_selection(
                    "CURRENT",
                    "Map",
                    scope="layer",
                    layer_name="Roads",
                )
            )

        clear.assert_called_once_with(layer, "CLEAR_SELECTION", "")
        refresh.assert_called_once_with("Roads")
        self.assertEqual(payload["layers_cleared"], 1)
        self.assertIs(payload["selection_verified"], True)

    def test_clear_layer_selection_rejects_remaining_selection(self) -> None:
        clear = MagicMock()
        fake_arcpy = SimpleNamespace(
            management=SimpleNamespace(SelectLayerByAttribute=clear),
            RefreshLayer=MagicMock(),
        )
        layer = SimpleNamespace(name="Roads", getSelectionSet=lambda: {3})
        with patch.dict(
            os.environ,
            {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"},
            clear=True,
        ), patch.object(
            server,
            "_open_project",
            return_value=(fake_arcpy, object(), r"C:\\live.aprx"),
        ), patch.object(server, "_get_map", return_value="map"), patch.object(
            server,
            "_find_layer",
            return_value=layer,
        ):
            with self.assertRaisesRegex(RuntimeError, "仍有选中要素"):
                server.arcgis_pro_clear_map_selection(
                    "CURRENT",
                    "Map",
                    scope="layer",
                    layer_name="Roads",
                )

        clear.assert_called_once_with(layer, "CLEAR_SELECTION", "")
        fake_arcpy.RefreshLayer.assert_not_called()

    def test_clear_map_selection_skips_only_layers_without_an_applied_selection(self) -> None:
        selected = {3}
        active = SimpleNamespace(name="Roads", isFeatureLayer=True, getSelectionSet=lambda: selected)
        inactive = SimpleNamespace(name="Parcels", isFeatureLayer=True, getSelectionSet=lambda: set())
        empty_selection = SimpleNamespace(name="Signs", isFeatureLayer=True, getSelectionSet=lambda: set())
        non_feature = SimpleNamespace(name="Elevation", isFeatureLayer=False)
        clear = MagicMock(side_effect=lambda *_args: selected.clear())
        fake_arcpy = SimpleNamespace(
            da=SimpleNamespace(Describe=lambda layer: {"FIDSet": {"Roads": [3], "Parcels": None, "Signs": []}[layer.name]}),
            management=SimpleNamespace(SelectLayerByAttribute=clear), RefreshLayer=MagicMock(),
        )
        fake_map = SimpleNamespace(listLayers=lambda: [inactive, active, empty_selection, non_feature])
        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"}, clear=True), patch.object(
            server, "_open_project", return_value=(fake_arcpy, object(), r"C:\live.aprx")
        ), patch.object(server, "_get_map", return_value=fake_map):
            payload = json.loads(server.arcgis_pro_clear_map_selection("CURRENT", "Map"))

        self.assertEqual([invocation.args for invocation in clear.call_args_list], [
            (active, "CLEAR_SELECTION", ""), (empty_selection, "CLEAR_SELECTION", ""),
        ])
        self.assertEqual([invocation.args for invocation in fake_arcpy.RefreshLayer.call_args_list], [(["Roads", "Signs"],)])
        self.assertEqual(payload["layers_cleared"], 3)
        self.assertIs(payload["selection_verified"], True)

    def test_clear_map_selection_all_layers_only_clears_and_refreshes_selected_layers(self) -> None:
        selected_indices = {3, 14}
        selections = {i: ({i * 10} if i in selected_indices else set()) for i in range(20)}
        layers = [
            SimpleNamespace(
                name=f"Layer{i}",
                isGroupLayer=False,
                isFeatureLayer=True,
                getSelectionSet=(lambda idx=i: set(selections[idx])),
            )
            for i in range(20)
        ]

        def fake_clear(layer, _sel_type, _where):
            idx = int(layer.name.removeprefix("Layer"))
            selections[idx].clear()

        clear = MagicMock(side_effect=fake_clear)
        refresh = MagicMock()
        fake_arcpy = SimpleNamespace(
            da=SimpleNamespace(
                Describe=lambda layer: {
                    "FIDSet": list(selections[int(layer.name.removeprefix("Layer"))])
                    if int(layer.name.removeprefix("Layer")) in selected_indices
                    else None
                }
            ),
            management=SimpleNamespace(SelectLayerByAttribute=clear),
            RefreshLayer=refresh,
        )
        fake_map = SimpleNamespace(listLayers=lambda: layers)
        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"}, clear=True), patch.object(
            server, "_open_project", return_value=(fake_arcpy, object(), r"C:\live.aprx")
        ), patch.object(server, "_get_map", return_value=fake_map):
            payload = json.loads(server.arcgis_pro_clear_map_selection("CURRENT", "Map", scope="all_layers"))

        self.assertEqual(clear.call_count, 2)
        self.assertEqual(refresh.call_count, 1)
        self.assertEqual([call.args[0].name for call in clear.call_args_list], ["Layer3", "Layer14"])
        self.assertEqual([call.args for call in refresh.call_args_list], [(["Layer3", "Layer14"],)])
        self.assertEqual(payload["layers_cleared"], 20)
        self.assertIs(payload["selection_verified"], True)

    def test_list_sde_datasets_single_workspace_switch_early_skip_and_dedup_order(self) -> None:
        workspace_assignments: list[str] = []

        class TrackingEnv:
            def __init__(self, initial: str) -> None:
                self._workspace = initial

            @property
            def workspace(self) -> str:
                return self._workspace

            @workspace.setter
            def workspace(self, value: str) -> None:
                workspace_assignments.append(value)
                self._workspace = value

        sde_path = r"C:\conn\enterprise.sde"
        env = TrackingEnv("initial_ws")
        datasets = [f"FD_{i}" for i in range(10)]
        list_datasets_mock = MagicMock(return_value=datasets)

        def fake_list_fcs(_wc, _ft, fd):
            if fd is None:
                return ["root_a", "root_b", "root_a"]
            if fd == "FD_0":
                return ["fc_0", "FD_0/fc_0", "fc_0_b"]
            return [f"fc_{fd}"]

        fake_arcpy = SimpleNamespace(
            env=env,
            ListFeatureClasses=MagicMock(side_effect=fake_list_fcs),
            ListDatasets=list_datasets_mock,
            ListTables=MagicMock(return_value=["tbl_1", "tbl_2"]),
        )
        with (
            patch.object(server, "_arcpy", return_value=fake_arcpy),
            patch.object(server, "validate_input_path_optional", return_value=sde_path),
        ):
            payload = json.loads(server.arcgis_pro_list_sde_datasets(sde_path, max_items=50))

        # Single set to sde_path + single restore to initial_ws.
        self.assertEqual(workspace_assignments, [sde_path, "initial_ws"])
        self.assertEqual(env.workspace, "initial_ws")
        self.assertEqual(list_datasets_mock.call_count, 1)
        expected_fcs = [
            "root_a",
            "root_b",
            "root_a",
            "FD_0/fc_0",
            "FD_0/fc_0_b",
            *[f"FD_{i}/fc_FD_{i}" for i in range(1, 10)],
        ]
        self.assertEqual(payload["feature_classes"], expected_fcs)
        self.assertEqual(payload["tables"], ["tbl_1", "tbl_2"])

        # When root feature classes already reach max_items, ListDatasets is skipped completely.
        workspace_assignments.clear()
        list_datasets_mock.reset_mock()
        with (
            patch.object(server, "_arcpy", return_value=fake_arcpy),
            patch.object(server, "validate_input_path_optional", return_value=sde_path),
        ):
            capped = json.loads(server.arcgis_pro_list_sde_datasets(sde_path, max_items=2))

        self.assertEqual(workspace_assignments, [sde_path, "initial_ws"])
        list_datasets_mock.assert_not_called()
        self.assertEqual(capped["feature_classes"], ["root_a", "root_b"])
        self.assertEqual(capped["tables"], ["tbl_1", "tbl_2"])

        workspace_assignments.clear()
        list_datasets_mock.reset_mock()
        with (
            patch.object(server, "_arcpy", return_value=fake_arcpy),
            patch.object(server, "validate_input_path_optional", return_value=sde_path),
        ):
            nested_capped = json.loads(server.arcgis_pro_list_sde_datasets(sde_path, max_items=5))

        self.assertEqual(workspace_assignments, [sde_path, "initial_ws"])
        list_datasets_mock.assert_called_once()
        self.assertEqual(
            nested_capped["feature_classes"],
            ["root_a", "root_b", "root_a", "FD_0/fc_0", "FD_1/fc_FD_1"],
        )

        workspace_assignments.clear()
        list_datasets_mock.reset_mock()
        with (
            patch.object(server, "_arcpy", return_value=fake_arcpy),
            patch.object(server, "validate_input_path_optional", return_value=sde_path),
        ):
            zero = json.loads(server.arcgis_pro_list_sde_datasets(sde_path, max_items=0))

        self.assertEqual(workspace_assignments, [sde_path, "initial_ws"])
        list_datasets_mock.assert_not_called()
        self.assertEqual(zero["feature_classes"], [])
        self.assertEqual(zero["tables"], ["tbl_1"])

    def test_selection_readers_use_exact_layer_selection_set(self) -> None:
        layer = SimpleNamespace(name="Roads", getSelectionSet=lambda: {25, 1, 9})
        with patch.object(
            server,
            "_open_project",
            return_value=(object(), object(), r"C:\\demo.aprx"),
        ), patch.object(server, "_get_map", return_value="map"), patch.object(
            server,
            "_find_layer",
            return_value=layer,
        ):
            count_payload = json.loads(
                server.arcgis_pro_layer_selection_count(
                    r"C:\\demo.aprx",
                    "Map",
                    "Roads",
                )
            )
            fids_payload = json.loads(
                server.arcgis_pro_layer_selection_fids(
                    r"C:\\demo.aprx",
                    "Map",
                    "Roads",
                    max_fids=2,
                )
            )

        self.assertEqual(count_payload["selected_count"], 3)
        self.assertEqual(count_payload["selected_or_total_count"], 3)
        self.assertIs(count_payload["selection_verified"], True)
        self.assertEqual(fids_payload["fids"], [1, 9])
        self.assertEqual(fids_payload["selected_count"], 3)
        self.assertIs(fids_payload["truncated"], True)

    def test_current_selection_state_accepts_arcgis_none_for_empty_selection(self) -> None:
        values, digest = server._selection_state(
            SimpleNamespace(getSelectionSet=lambda: None)
        )
        self.assertEqual(values, [])
        self.assertEqual(
            digest,
            "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945",
        )

    def test_da_query_rows_delegates_to_shared_reader(self) -> None:
        captured: dict[str, object] = {}

        def fake_query_rows(
            arcpy: object,
            dataset_path: str,
            fields: list[str],
            where_clause: str,
            order_by: str,
            max_rows: int,
            offset: int,
            include_shape_wkt: bool,
        ) -> list[dict[str, object]]:
            captured["arcpy"] = arcpy
            captured["dataset_path"] = dataset_path
            captured["fields"] = fields
            captured["where_clause"] = where_clause
            captured["order_by"] = order_by
            captured["max_rows"] = max_rows
            captured["offset"] = offset
            captured["include_shape_wkt"] = include_shape_wkt
            return [{"OBJECTID": 1}]

        with patch.object(server, "_arcpy", return_value="fake-arcpy"), patch.object(
            server,
            "validate_input_path_optional",
            return_value="/tmp/data.gdb/roads",
        ), patch.object(server.da_read, "query_rows", side_effect=fake_query_rows):
            payload = json.loads(
                server.arcgis_pro_da_query_rows(
                    "ignored",
                    ["OBJECTID"],
                    where_clause="OBJECTID > 0",
                    order_by="OBJECTID",
                    max_rows=10,
                    offset=5,
                    include_shape_wkt=True,
                )
            )

        self.assertEqual(payload["row_count"], 1)
        self.assertEqual(captured["dataset_path"], "/tmp/data.gdb/roads")
        self.assertEqual(captured["order_by"], "OBJECTID")
        self.assertEqual(captured["include_shape_wkt"], True)

    def test_remove_join_uses_arcpy_from_open_project(self) -> None:
        remove_join = MagicMock()
        fake_arcpy = SimpleNamespace(management=SimpleNamespace(RemoveJoin=remove_join))

        with patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE": "1",
            },
            clear=True,
        ), patch.object(
            server,
            "_open_project",
            return_value=(fake_arcpy, object(), "/tmp/demo.aprx"),
        ), patch.object(server, "_get_map", return_value="map"), patch.object(
            server,
            "_find_layer",
            return_value="layer",
        ):
            payload = json.loads(
                server.arcgis_pro_remove_join(
                    "/tmp/demo.aprx",
                    "Map",
                    "Layer",
                    "join_1",
                    "join_1",
                )
            )

        remove_join.assert_called_once_with("layer", "join_1")
        self.assertEqual(payload["ok"], True)

    def test_active_view_info_reports_live_camera(self) -> None:
        extent = SimpleNamespace(
            XMin=1,
            YMin=2,
            XMax=3,
            YMax=4,
            spatialReference=SimpleNamespace(name="WGS 84", factoryCode=4326, type="Geographic"),
        )
        camera = SimpleNamespace(
            scale=25000,
            heading=0,
            pitch=-90,
            roll=0,
            mode="MAP",
            getExtent=lambda: extent,
        )
        active_map = SimpleNamespace(name="Live Map")
        view = SimpleNamespace(map=active_map, camera=camera)
        project = SimpleNamespace(
            activeView=view,
            activeMap=active_map,
            isReadOnly=False,
        )
        with patch.object(
            server,
            "_open_project",
            return_value=(object(), project, r"C:\\live.aprx"),
        ):
            payload = json.loads(server.arcgis_pro_active_view_info("CURRENT"))
        self.assertEqual(payload["active_view"]["type"], "MAP_VIEW")
        self.assertEqual(payload["active_view"]["map_name"], "Live Map")
        self.assertEqual(payload["active_view"]["camera"]["extent"]["xmin"], 1.0)

    def test_active_view_tools_reject_file_mode(self) -> None:
        with patch.object(server, "_open_project") as open_project:
            with self.assertRaisesRegex(RuntimeError, "CURRENT"):
                server.arcgis_pro_active_view_info(r"C:\\offline.aprx")
        open_project.assert_not_called()

    def test_capabilities_classify_live_window_tools(self) -> None:
        with patch.object(
            server,
            "_window_status_fields",
            return_value={"window_attached": False, "execution_mode": "file"},
        ):
            payload = json.loads(server.arcgis_pro_server_capabilities())
        self.assertIn("arcgis_pro_active_view_info", payload["tools_read_only"])
        self.assertIn("arcgis_pro_set_active_view_extent", payload["tools_require_allow_write"])
        self.assertIn("arcgis_pro_refresh_layer", payload["tools_require_window"])
        self.assertIn("arcgis_pro_select_window", payload["tools_require_window"])
        self.assertIn("arcgis_pro_detach_window", payload["tools_require_window"])
        self.assertNotIn("arcgis_pro_window_status", payload["tools_require_window"])
        self.assertNotIn("arcgis_pro_list_windows", payload["tools_require_window"])

        no_write_gate_tools = (
            "arcgis_pro_select_window",
            "arcgis_pro_sdk_acquire_project_lease",
            "arcgis_pro_sdk_renew_project_lease",
            "arcgis_pro_sdk_release_project_lease",
            "arcgis_pro_window_job_submit",
            "arcgis_pro_window_job_cancel",
        )
        for name in no_write_gate_tools:
            self.assertNotIn(name, payload["tools_require_allow_write"])
        for name in (
            "arcgis_pro_export_attribute_rules",
            "arcgis_pro_export_contingent_values",
            "arcgis_pro_export_layout_pdf",
            "arcgis_pro_export_layout_image",
            "arcgis_pro_export_subnetwork",
        ):
            self.assertIn(name, payload["tools_require_allow_write"])

        policy_catalog = payload["tool_policy"]
        expected_write = {
            name
            for name, policy in policy_catalog.items()
            if "ARCGIS_PRO_MCP_ALLOW_WRITE"
            in (set(policy["gates"]) | {item["gate"] for item in policy.get("conditional_gates", [])})
        }
        expected_window = {
            name
            for name, policy in policy_catalog.items()
            if policy["requires_current"]
        }
        self.assertEqual(set(payload["tools_require_allow_write"]), expected_write)
        self.assertEqual(set(payload["tools_require_window"]), expected_window)

    def test_capabilities_follow_checker_version_and_required_checks(self) -> None:
        with patch.object(server, "_window_status_fields", return_value={}), patch.object(
            server.analysis_quality, "CHECKER_VERSION", "test-version"
        ), patch.object(server.raster_checked, "_REQUIRED", {"new-check", "existing-check"}):
            payload = json.loads(server.arcgis_pro_server_capabilities())
        quality = payload["analysis_quality"]
        self.assertEqual(quality["checker_version"], "test-version")
        self.assertEqual(quality["required_checks"], ["existing-check", "new-check"])

    def test_capabilities_prefer_native_gp_without_deployment_allowlist(self) -> None:
        with patch.dict(os.environ, {}, clear=True), patch.object(
            server, "_window_status_fields", return_value={}
        ), patch.object(server, "_arcpy", return_value=SimpleNamespace()):
            capabilities = json.loads(server.arcgis_pro_server_capabilities())
            environment = json.loads(server.arcgis_pro_environment_info())
        for payload in (capabilities, environment):
            self.assertTrue(payload["generic_gp_enabled"])
            self.assertFalse(payload["generic_gp_allowlist_required"])
            self.assertEqual(payload["generic_gp_allowlist"], [])
            self.assertTrue(payload["generic_gp_manifest_required"])
            self.assertIn("Buffer_analysis", payload["generic_gp_approved_tools"])
            self.assertIn("CopyFeatures_management", payload["generic_gp_approved_tools"])
            self.assertEqual(payload["preferred_gp_execution"], "native_generic")

    def test_open_map_view_can_focus_it_after_closing_views(self) -> None:
        target_map = SimpleNamespace(name="Target", openView=MagicMock())
        project = SimpleNamespace(closeViews=MagicMock())
        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"}, clear=True), patch.object(
            server,
            "_open_project",
            return_value=(object(), project, r"C:\\live.aprx"),
        ), patch.object(server, "_get_map", return_value=target_map):
            payload = json.loads(
                server.arcgis_pro_open_map_view("CURRENT", "Target", close_other_views=True)
            )
        project.closeViews.assert_called_once_with("MAPS_AND_LAYOUTS")
        target_map.openView.assert_called_once_with()
        self.assertEqual(payload["opened_map"], "Target")

    def test_close_views_rejects_closing_the_active_map_view(self) -> None:
        active_view = SimpleNamespace(map=object(), camera=object())
        project = SimpleNamespace(activeView=active_view, closeViews=MagicMock())
        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"}, clear=True), patch.object(
            server,
            "_open_project",
            return_value=(object(), project, r"C:\\live.aprx"),
        ):
            with self.assertRaisesRegex(RuntimeError, "拒绝关闭当前活动视图"):
                server.arcgis_pro_close_views("CURRENT", "MAPS_AND_LAYOUTS")
        project.closeViews.assert_not_called()

    def test_close_views_can_close_non_active_view_categories(self) -> None:
        class ReportView:
            pass

        project = SimpleNamespace(activeView=ReportView(), closeViews=MagicMock())
        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"}, clear=True), patch.object(
            server,
            "_open_project",
            return_value=(object(), project, r"C:\\live.aprx"),
        ):
            payload = json.loads(server.arcgis_pro_close_views("CURRENT", "MAPS_AND_LAYOUTS"))
        project.closeViews.assert_called_once_with("MAPS_AND_LAYOUTS")
        self.assertEqual(payload["closed_view_type"], "MAPS_AND_LAYOUTS")

    def test_set_active_view_extent_uses_map_view_camera(self) -> None:
        extent = SimpleNamespace(
            XMin=1,
            YMin=2,
            XMax=3,
            YMax=4,
            spatialReference=None,
        )
        camera = SimpleNamespace(
            scale=1000,
            heading=0,
            pitch=-90,
            roll=0,
            getExtent=lambda: extent,
            setExtent=MagicMock(),
        )
        spatial_reference = SimpleNamespace()
        active_map = SimpleNamespace(name="Live Map", spatialReference=spatial_reference)
        view = SimpleNamespace(map=active_map, camera=camera, panToExtent=MagicMock())
        project = SimpleNamespace(activeView=view)
        made_extent = SimpleNamespace(spatialReference=None)
        fake_arcpy = SimpleNamespace(Extent=MagicMock(return_value=made_extent))
        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"}, clear=True), patch.object(
            server,
            "_open_project",
            return_value=(fake_arcpy, project, r"C:\\live.aprx"),
        ):
            payload = json.loads(
                server.arcgis_pro_set_active_view_extent("CURRENT", 1, 2, 3, 4)
            )
        camera.setExtent.assert_called_once_with(made_extent)
        fake_arcpy.Extent.assert_called_once_with(
            1.0,
            2.0,
            3.0,
            4.0,
            None,
            None,
            None,
            None,
            spatial_reference,
        )
        view.panToExtent.assert_not_called()
        self.assertEqual(payload["map_name"], "Live Map")

    def test_zoom_active_view_to_layer_uses_map_view_extent(self) -> None:
        extent = SimpleNamespace(
            XMin=1,
            YMin=2,
            XMax=3,
            YMax=4,
            spatialReference=None,
        )
        camera = SimpleNamespace(
            scale=1000,
            heading=0,
            pitch=-90,
            roll=0,
            getExtent=lambda: extent,
            setExtent=MagicMock(),
        )
        layer = SimpleNamespace(name="Roads", getSelectionSet=lambda: {1})
        active_map = SimpleNamespace(name="Live Map")
        view = SimpleNamespace(
            map=active_map,
            camera=camera,
            getLayerExtent=MagicMock(return_value=extent),
        )
        project = SimpleNamespace(activeView=view)
        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"}, clear=True), patch.object(
            server,
            "_open_project",
            return_value=(object(), project, r"C:\\live.aprx"),
        ), patch.object(server, "_find_layer", return_value=layer):
            server.arcgis_pro_zoom_active_view_to_layer(
                "CURRENT",
                "Roads",
                selection_only=True,
            )
        view.getLayerExtent.assert_called_once_with(layer, True, True)
        camera.setExtent.assert_called_once_with(extent)

    def test_clip_map_layers_uses_outline_layer(self) -> None:
        layer = SimpleNamespace(name="420100_武汉市")
        active_map = SimpleNamespace(name="地图", clipLayers=MagicMock())
        view = SimpleNamespace(map=active_map, camera=object())
        project = SimpleNamespace(activeView=view)
        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"}, clear=True), patch.object(
            server,
            "_open_project",
            return_value=(object(), project, r"C:\\live.aprx"),
        ), patch.object(server, "_find_layer", return_value=layer):
            payload = json.loads(server.arcgis_pro_clip_map_layers("CURRENT", "420100_武汉市"))
        self.assertTrue(payload["clipped"])
        active_map.clipLayers.assert_called_once_with(layer, "ALL")

    def test_refresh_layer_requests_pro_redraw(self) -> None:
        refresh = MagicMock()
        fake_arcpy = SimpleNamespace(RefreshLayer=refresh)
        project = object()
        layer = SimpleNamespace(name="Roads")
        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"}, clear=True), patch.object(
            server,
            "_open_project",
            return_value=(fake_arcpy, project, r"C:\\live.aprx"),
        ), patch.object(server, "_get_map", return_value="map"), patch.object(
            server,
            "_find_layer",
            return_value=layer,
        ):
            payload = json.loads(server.arcgis_pro_refresh_layer("CURRENT", "Map", "Roads"))
        refresh.assert_called_once_with("Roads")
        self.assertEqual(payload["ok"], True)

    def test_save_project_rejects_read_only_current_reference(self) -> None:
        project = SimpleNamespace(isReadOnly=True, save=MagicMock())
        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"}, clear=True), patch.object(
            server,
            "_open_project",
            return_value=(object(), project, r"C:\\live.aprx"),
        ):
            with self.assertRaisesRegex(RuntimeError, "只读"):
                server.arcgis_pro_save_project("CURRENT")
        project.save.assert_not_called()

    def test_create_db_connection_supports_env_backed_credentials(self) -> None:
        create_connection = MagicMock()
        fake_arcpy = SimpleNamespace(management=SimpleNamespace(CreateDatabaseConnection=create_connection))

        with tempfile.TemporaryDirectory() as output_root, patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": output_root,
                "ARCGIS_PRO_MCP_DB_INSTANCE_ALLOWLIST": "SQL_SERVER|db-instance",
                "ARCGIS_PRO_MCP_DB_USERNAME": "gis_user",
                "ARCGIS_PRO_MCP_DB_PASSWORD": "secret_pass",
            },
            clear=True,
        ), patch.object(server, "_arcpy", return_value=fake_arcpy):
            payload = json.loads(
                server.arcgis_pro_create_db_connection(
                    output_root,
                    "enterprise",
                    "SQL_SERVER",
                    "db-instance",
                    authentication="DATABASE_AUTH",
                )
            )

        create_connection.assert_called_once()
        _, kwargs = create_connection.call_args
        self.assertEqual(kwargs["username"], "gis_user")
        self.assertEqual(kwargs["password"], "secret_pass")
        self.assertEqual(kwargs["save_user_pass"], "DO_NOT_SAVE_USERNAME")
        self.assertEqual(payload["username_source"], "fixed_env")
        self.assertEqual(payload["password_source"], "fixed_env")
        self.assertFalse(payload["credentials_saved"])

    def test_create_db_connection_requires_exact_target_allowlist(self) -> None:
        fake_arcpy = SimpleNamespace(
            management=SimpleNamespace(CreateDatabaseConnection=MagicMock())
        )
        with tempfile.TemporaryDirectory() as output_root, patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": output_root,
                "ARCGIS_PRO_MCP_DB_INSTANCE_ALLOWLIST": "SQL_SERVER|approved",
                "ARCGIS_PRO_MCP_DB_USERNAME": "gis_user",
                "ARCGIS_PRO_MCP_DB_PASSWORD": "secret_pass",
            },
            clear=True,
        ), patch.object(server, "_arcpy", return_value=fake_arcpy):
            with self.assertRaisesRegex(RuntimeError, "精确白名单"):
                server.arcgis_pro_create_db_connection(
                    output_root,
                    "blocked",
                    "SQL_SERVER",
                    "attacker.example",
                )
        fake_arcpy.management.CreateDatabaseConnection.assert_not_called()

    def test_create_db_connection_refuses_existing_output_and_unconfirmed_secret_storage(self) -> None:
        fake_arcpy = SimpleNamespace(
            management=SimpleNamespace(CreateDatabaseConnection=MagicMock())
        )
        with tempfile.TemporaryDirectory() as output_root, patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": output_root,
                "ARCGIS_PRO_MCP_DB_INSTANCE_ALLOWLIST": "SQL_SERVER|approved",
                "ARCGIS_PRO_MCP_DB_USERNAME": "gis_user",
                "ARCGIS_PRO_MCP_DB_PASSWORD": "secret_pass",
            },
            clear=True,
        ), patch.object(server, "_arcpy", return_value=fake_arcpy):
            existing = Path(output_root, "existing.sde")
            existing.write_bytes(b"keep")
            with self.assertRaisesRegex(RuntimeError, "拒绝隐式覆盖"):
                server.arcgis_pro_create_db_connection(
                    output_root,
                    "existing",
                    "SQL_SERVER",
                    "approved",
                )
            with self.assertRaisesRegex(RuntimeError, "confirm_save_credentials"):
                server.arcgis_pro_create_db_connection(
                    output_root,
                    "new",
                    "SQL_SERVER",
                    "approved",
                    save_credentials=True,
                )
            self.assertEqual(existing.read_bytes(), b"keep")
        fake_arcpy.management.CreateDatabaseConnection.assert_not_called()

    def test_da_delete_selected_closes_search_cursor_before_update_cursor(self) -> None:
        events: list[str] = []

        class TrackingCursor:
            def __enter__(self):
                events.append("search_enter")
                return iter([(1,), (2,)])

            def __exit__(self, *args: object) -> bool:
                events.append("search_exit")
                return False

        def fake_delete_selected(arcpy_mod, dataset_path, where_clause, max_rows_deleted):
            del arcpy_mod, dataset_path, where_clause, max_rows_deleted
            events.append("delete_selected")
            return 2, False

        fake_arcpy = SimpleNamespace(
            da=SimpleNamespace(SearchCursor=MagicMock(return_value=TrackingCursor()))
        )
        with patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE": "1",
            },
            clear=True,
        ), patch.object(server, "_arcpy", return_value=fake_arcpy), patch.object(
            server,
            "validate_input_path_optional",
            return_value=r"C:\data\roads.gdb\roads",
        ), patch.object(server.da_write, "delete_selected", side_effect=fake_delete_selected):
            payload = json.loads(
                server.arcgis_pro_da_delete_selected(
                    r"C:\data\roads.gdb\roads",
                    "OBJECTID > 0",
                    max_rows_deleted=10,
                    expected_count=2,
                )
            )

        self.assertEqual(events, ["search_enter", "search_exit", "delete_selected"])
        self.assertEqual(payload["rows_deleted"], 2)

    def test_open_project_validates_path_before_importing_arcpy(self) -> None:
        with tempfile.TemporaryDirectory() as allowed_root, patch.dict(
            os.environ,
            {"ARCGIS_PRO_MCP_PROJECT_ROOTS": allowed_root},
            clear=True,
        ), patch.object(server, "_arcpy") as mock_arcpy:
            for bad_path in (
                r"C:\outside\forbidden.aprx",
                r"\\server\share\demo.aprx",
                "relative.aprx",
            ):
                with self.subTest(bad_path=bad_path):
                    with self.assertRaises(RuntimeError):
                        server._open_project(bad_path)
            mock_arcpy.assert_not_called()

    def test_open_project_current_enforces_explicit_project_roots_and_opt_out(self) -> None:
        with (
            tempfile.TemporaryDirectory() as allowed_root,
            tempfile.TemporaryDirectory() as outside_root,
        ):
            inside_path = str(Path(allowed_root) / "inside.aprx")
            outside_path = str(Path(outside_root) / "project.aprx")
            outside_project = SimpleNamespace(filePath=outside_path)
            inside_project = SimpleNamespace(filePath=inside_path)

            # Default (PROJECT_ROOTS unset): CURRENT works unchanged
            fake_arcpy = SimpleNamespace(
                mp=SimpleNamespace(ArcGISProject=MagicMock(return_value=outside_project))
            )
            with patch.dict(os.environ, {}, clear=True), patch.object(
                server, "_arcpy", return_value=fake_arcpy
            ):
                _, proj, resolved = server._open_project("CURRENT")
            self.assertIs(proj, outside_project)
            self.assertEqual(resolved, outside_path)

            # Explicit PROJECT_ROOTS configured: outside CURRENT is rejected
            with patch.dict(
                os.environ,
                {"ARCGIS_PRO_MCP_PROJECT_ROOTS": allowed_root},
                clear=True,
            ), patch.object(server, "_arcpy", return_value=fake_arcpy):
                with self.assertRaisesRegex(RuntimeError, "ARCGIS_PRO_MCP_PROJECT_ROOTS"):
                    server._open_project("CURRENT")

            # Explicit opt-out allows unrooted CURRENT
            with patch.dict(
                os.environ,
                {
                    "ARCGIS_PRO_MCP_PROJECT_ROOTS": allowed_root,
                    "ARCGIS_PRO_MCP_ALLOW_UNROOTED_CURRENT": "1",
                },
                clear=True,
            ), patch.object(server, "_arcpy", return_value=fake_arcpy):
                _, proj, resolved = server._open_project("CURRENT")
            self.assertIs(proj, outside_project)

            # Inside PROJECT_ROOTS succeeds without opt-out
            fake_arcpy_in = SimpleNamespace(
                mp=SimpleNamespace(ArcGISProject=MagicMock(return_value=inside_project))
            )
            with patch.dict(
                os.environ,
                {"ARCGIS_PRO_MCP_PROJECT_ROOTS": allowed_root},
                clear=True,
            ), patch.object(server, "_arcpy", return_value=fake_arcpy_in):
                _, proj, resolved = server._open_project("CURRENT")
            self.assertIs(proj, inside_project)
            self.assertEqual(resolved, inside_path)

    def test_server_capabilities_compact_and_selective_flags(self) -> None:
        with patch.object(server, "_window_status_fields", return_value={}):
            full_raw = server.arcgis_pro_server_capabilities()
            compact_raw = server.arcgis_pro_server_capabilities(compact=True)
            no_policy_raw = server.arcgis_pro_server_capabilities(include_tool_policy=False)
            no_list_raw = server.arcgis_pro_server_capabilities(include_tool_list=False)

        full = json.loads(full_raw)
        compact = json.loads(compact_raw)
        no_policy = json.loads(no_policy_raw)
        no_list = json.loads(no_list_raw)

        # Default preserves 100% backwards-compatible full payload
        self.assertIn("registered_tools", full)
        self.assertIn("tools_read_only", full)
        self.assertIn("tool_policy", full)
        self.assertFalse(full["compact"])

        # Compact mode skips large sections and stays small (~3 KB)
        self.assertTrue(compact["compact"])
        self.assertFalse(compact["include_tool_list"])
        self.assertFalse(compact["include_tool_policy"])
        self.assertNotIn("registered_tools", compact)
        self.assertNotIn("tools_read_only", compact)
        self.assertNotIn("tool_policy", compact)
        self.assertEqual(compact["registered_tool_count"], full["registered_tool_count"])
        self.assertEqual(
            compact["tool_category_counts"]["read_only"],
            len(full["tools_read_only"]),
        )
        self.assertIn("arcgis_pro_tool_info", compact["tool_inspection_hint"])
        self.assertLess(len(compact_raw.encode("utf-8")), 8_000)

        # Selective flags
        self.assertIn("registered_tools", no_policy)
        self.assertNotIn("tool_policy", no_policy)
        self.assertNotIn("registered_tools", no_list)
        self.assertIn("tool_policy", no_list)

    def test_window_job_submit_enforces_active_profile_and_argument_schema(self) -> None:
        from arcgis_pro_mcp import pro_attach

        with patch.object(pro_attach, "submit_host_job") as submit:
            # Tool not registered on active mcp tool manager (simulating core profile)
            with patch.object(server.mcp._tool_manager, "get_tool", return_value=None):
                with self.assertRaisesRegex(RuntimeError, "未在当前工具配置"):
                    server.arcgis_pro_window_job_submit(
                        "arcgis_pro_create_version",
                        {"aprx_path": "CURRENT"},
                    )
            # Registered tool without aprx_path parameter
            with self.assertRaisesRegex(RuntimeError, "没有 aprx_path 参数"):
                server.arcgis_pro_window_job_submit(
                    "arcgis_pro_list_windows",
                    {"aprx_path": "CURRENT"},
                )
            # Invalid argument type for registered tool
            with self.assertRaisesRegex(RuntimeError, "参数校验失败"):
                server.arcgis_pro_window_job_submit(
                    "arcgis_pro_set_layer_visible",
                    {
                        "aprx_path": "CURRENT",
                        "map_name": "Map",
                        "layer_name": "Roads",
                        "visible": {"not": "a bool"},
                    },
                )
            # Unknown extra parameter rejected
            with self.assertRaisesRegex(RuntimeError, "未知参数"):
                server.arcgis_pro_window_job_submit(
                    "arcgis_pro_list_maps",
                    {"aprx_path": "CURRENT", "bogus": 1},
                )
            submit.assert_not_called()

    def test_zoom_to_selection_uses_point_bounds_and_first_matching_mapframe(self) -> None:
        from arcgis_pro_mcp.tools import project_map

        frame = SimpleNamespace(name="Frame", getLayerExtent=MagicMock())
        layout = SimpleNamespace(listElements=MagicMock(return_value=[frame, SimpleNamespace(name="Frame")]))
        layer = SimpleNamespace(getSelectionSet=MagicMock(return_value={9, 3}))
        cursor = MagicMock()
        cursor.return_value.__enter__.return_value = iter([((1.5, 20_000_000.0),), ((-3.5, -5.0),)])
        arcpy = SimpleNamespace(
            Describe=MagicMock(return_value=SimpleNamespace(shapeType="Point")),
            da=SimpleNamespace(SearchCursor=cursor),
            Extent=MagicMock(return_value=object()),
        )
        with (
            patch.object(project_map, "open_layer", return_value=(arcpy, object(), "CURRENT", object(), layer)),
            patch.object(server, "_get_layout", return_value=layout),
            patch.object(server, "_set_mapframe_extent") as set_extent,
        ):
            result = json.loads(server.arcgis_pro_zoom_to_selection("CURRENT", "Map", "Points", "Layout", "Frame"))

        self.assertTrue(result["ok"])
        layer.getSelectionSet.assert_called_once_with()
        layout.listElements.assert_called_once_with("MAPFRAME_ELEMENT")
        cursor.assert_called_once_with(layer, ["SHAPE@XY"])
        arcpy.Extent.assert_called_once_with(-3.5, -5.0, 1.5, 20_000_000.0)
        set_extent.assert_called_once_with(frame, arcpy.Extent.return_value)
        frame.getLayerExtent.assert_not_called()

    def test_zoom_to_selection_falls_back_to_full_geometry(self) -> None:
        from arcgis_pro_mcp.tools import project_map

        frame = SimpleNamespace(name="Frame")
        layer = SimpleNamespace(getSelectionSet=lambda: {1, 2})
        geometry = SimpleNamespace(extent=SimpleNamespace(XMin=-1.0, YMin=-2.0, XMax=10.0, YMax=20.0))
        for shape, point_rows, expected_fields in [
            ("Polygon", None, [["SHAPE@"]]),
            ("Multipoint", None, [["SHAPE@"]]),
            ("Point", [((1.0, 1.0),), ((float("nan"), 2.0),)], [["SHAPE@XY"], ["SHAPE@"]]),
            ("Point", [(None,)], [["SHAPE@XY"], ["SHAPE@"]]),
            ("Point", [], [["SHAPE@XY"], ["SHAPE@"]]),
            ("Point", None, [["SHAPE@XY"], ["SHAPE@"]]),
        ]:
            with self.subTest(shape=shape, point_rows=point_rows):
                geometry_cursor = MagicMock()
                geometry_cursor.__enter__.return_value = iter([(None,), (geometry,)])
                cursor_results = [geometry_cursor]
                if shape == "Point":
                    if point_rows is None:
                        cursor_results.insert(0, RuntimeError("unsupported cursor field"))
                    else:
                        point_cursor = MagicMock()
                        point_cursor.__enter__.return_value = iter(point_rows)
                        cursor_results.insert(0, point_cursor)
                cursor = MagicMock(side_effect=cursor_results)
                arcpy = SimpleNamespace(
                    Describe=MagicMock(return_value=SimpleNamespace(shapeType=shape)),
                    da=SimpleNamespace(SearchCursor=cursor),
                    Extent=MagicMock(return_value=object()),
                )
                with (
                    patch.object(project_map, "open_layer", return_value=(arcpy, object(), "CURRENT", object(), layer)),
                    patch.object(server, "_get_layout", return_value=SimpleNamespace(listElements=lambda _t: [frame])),
                    patch.object(server, "_set_mapframe_extent") as set_extent,
                ):
                    server.arcgis_pro_zoom_to_selection("CURRENT", "Map", "Features", "Layout", "Frame")
                self.assertEqual([call.args for call in cursor.call_args_list], [(layer, fields) for fields in expected_fields])
                arcpy.Extent.assert_called_once_with(-1.0, -2.0, 10.0, 20.0)
                set_extent.assert_called_once_with(frame, arcpy.Extent.return_value)

    def test_zoom_to_selection_resolves_mapframe_before_checking_selection(self) -> None:
        from arcgis_pro_mcp.tools import project_map

        frame = SimpleNamespace(name="Frame")
        layout = SimpleNamespace(listElements=MagicMock(return_value=[frame]))
        layer = SimpleNamespace(getSelectionSet=MagicMock(return_value=set()))
        cursor = MagicMock()
        arcpy = SimpleNamespace(Describe=MagicMock(), da=SimpleNamespace(SearchCursor=cursor))
        with (
            patch.object(project_map, "open_layer", return_value=(arcpy, object(), "CURRENT", object(), layer)),
            patch.object(server, "_get_layout", return_value=layout),
            patch.object(server, "_set_mapframe_extent") as set_extent,
        ):
            with self.assertRaisesRegex(RuntimeError, "Missing"):
                server.arcgis_pro_zoom_to_selection("CURRENT", "Map", "Features", "Layout", "Missing")
            layout.listElements.assert_called_once_with("MAPFRAME_ELEMENT")
            layer.getSelectionSet.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "当前选择集为空"):
                server.arcgis_pro_zoom_to_selection("CURRENT", "Map", "Features", "Layout", "Frame")
            arcpy.Describe.assert_not_called()
            cursor.assert_not_called()

            layer.getSelectionSet.return_value = {1}
            arcpy.Describe.return_value = SimpleNamespace(shapeType="Polygon")
            cursor.return_value.__enter__.return_value = iter([(None,)])
            with self.assertRaisesRegex(RuntimeError, "选择集没有可用几何"):
                server.arcgis_pro_zoom_to_selection("CURRENT", "Map", "Features", "Layout", "Frame")
            cursor.assert_called_once_with(layer, ["SHAPE@"])
            set_extent.assert_not_called()
