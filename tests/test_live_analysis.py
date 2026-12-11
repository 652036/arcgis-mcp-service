from __future__ import annotations

import os
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from arcgis_pro_mcp import live_analysis


class _FakeManagement:
    @staticmethod
    def CalculateField(**kwargs: object) -> object:
        raise AssertionError(f"CalculateField must not run: {kwargs}")


class _FakeArcpy:
    management = _FakeManagement()


class LiveAnalysisSecurityTests(unittest.TestCase):
    def test_query_current_layer_accepts_none_for_empty_selection(self) -> None:
        layer = SimpleNamespace(
            name="Roads",
            longName="Roads",
            URI="layer://roads",
            getSelectionSet=lambda: None,
        )
        map_obj = SimpleNamespace(
            name="Current",
            listLayers=lambda: [layer],
        )
        arcpy = SimpleNamespace(
            ListFields=lambda _layer: [SimpleNamespace(name="OBJECTID")]
        )
        result = live_analysis.query_current_layer(
            arcpy,
            map_obj,
            "Roads",
            ["OBJECTID"],
            selected_only=True,
        )
        self.assertEqual(result["selection_count"], 0)
        self.assertEqual(result["rows"], [])
        self.assertFalse(result["has_truncated_cells"])
        self.assertFalse(result["wkt_truncated"])

    def test_calculate_field_is_not_allowlisted_and_is_explicitly_denied(self) -> None:
        self.assertNotIn("management.CalculateField", live_analysis.CURRENT_NAMED_GP_TOOLS)
        with self.assertRaisesRegex(RuntimeError, "永久拒绝"):
            live_analysis._tool_callable(_FakeArcpy(), "management.CalculateField")
        self.assertNotIn("management.RepairGeometry", live_analysis.CURRENT_NAMED_GP_TOOLS)
        with self.assertRaisesRegex(RuntimeError, "永久拒绝"):
            live_analysis._tool_callable(_FakeArcpy(), "management.RepairGeometry")

    def test_current_analysis_cannot_execute_calculate_field(self) -> None:
        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "字段表达式可能执行代码"):
                live_analysis.run_current_analysis(
                    _FakeArcpy(),
                    object(),
                    "management.CalculateField",
                    {"in_table": {"layer": "roads"}, "expression": "__import__('os')"},
                )

    def test_current_analysis_disables_overwrite_and_requires_new_exact_output(self) -> None:
        class Arcpy:
            def __init__(self) -> None:
                self.created: set[str] = set()
                self.existing: set[str] = set()
                self.calls: list[dict[str, object]] = []
                self.env_calls: list[dict[str, object]] = []
                self.analysis = SimpleNamespace(Buffer=self.buffer)
                self.management = SimpleNamespace(
                    GetCount=lambda _path: SimpleNamespace(getOutput=lambda _index: "1")
                )

            def buffer(self, **kwargs: object) -> object:
                self.calls.append(kwargs)
                self.created.add(str(kwargs["out_feature_class"]))
                return SimpleNamespace(messageCount=0, outputCount=0)

            def Exists(self, path: object) -> bool:
                return str(path) in self.existing | self.created

            @contextmanager
            def EnvManager(self, **kwargs: object):
                self.env_calls.append(kwargs)
                yield

        class Map:
            name = "Current"

            def __init__(self) -> None:
                self.added: list[str] = []

            @staticmethod
            def listLayers() -> list[SimpleNamespace]:
                return [SimpleNamespace(name="Roads", longName="Roads", URI="layer://roads")]

            @staticmethod
            def listTables() -> list[object]:
                return []

            def addDataFromPath(self, path: str) -> None:
                self.added.append(path)

        arcpy = Arcpy()
        map_obj = Map()
        with tempfile.TemporaryDirectory() as tmp_root:
            root = os.path.realpath(tmp_root)
            with patch.dict(
                os.environ,
                {
                    "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                    "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root,
                },
                clear=True,
            ):
                output = os.path.normpath(str(Path(root) / "buffer.shp"))
                result = live_analysis.run_current_analysis(
                    arcpy,
                    map_obj,
                    "analysis.Buffer",
                    {"in_features": {"layer": "Roads"}, "out_feature_class": output},
                )
                self.assertEqual(result["outputs"][0]["value"], output)
                self.assertEqual(result["added_to_map"], [output])
                self.assertEqual(arcpy.env_calls, [{"overwriteOutput": False}])
                arcpy.existing.add(os.path.normpath(str(Path(root) / "existing.shp")))
                with self.assertRaisesRegex(RuntimeError, "拒绝覆盖已有输出"):
                    live_analysis.run_current_analysis(
                        arcpy,
                        map_obj,
                        "analysis.Buffer",
                        {
                            "in_features": {"layer": "Roads"},
                            "out_feature_class": str(Path(root) / "existing.shp"),
                        },
                    )

    def test_contract_validation_rejects_unknown_path_keys_and_destination_refs(self) -> None:
        class _CountingMap:
            name = "Current"

            def __init__(self) -> None:
                self.list_layers_calls = 0
                self.added: list[str] = []

            def listLayers(self) -> list[SimpleNamespace]:
                self.list_layers_calls += 1
                return [SimpleNamespace(name="Roads", longName="Roads", URI="layer://roads")]

            @staticmethod
            def listTables() -> list[SimpleNamespace]:
                return [SimpleNamespace(name="Stats", URI="table://stats")]

            def addDataFromPath(self, path: str) -> None:
                self.added.append(path)

        class _Arcpy:
            def __init__(self) -> None:
                self.analysis = SimpleNamespace(
                    Buffer=lambda **_kw: SimpleNamespace(messageCount=0, outputCount=0),
                    SpatialJoin=lambda **_kw: SimpleNamespace(messageCount=0, outputCount=0),
                )
                self.conversion = SimpleNamespace(
                    JSONToFeatures=lambda **_kw: SimpleNamespace(messageCount=0, outputCount=0),
                )

            def Exists(self, _path: object) -> bool:
                return False

            @contextmanager
            def EnvManager(self, **_kwargs: object):
                yield

        with tempfile.TemporaryDirectory() as tmp_root, tempfile.TemporaryDirectory() as tmp_outside:
            root = os.path.realpath(tmp_root)
            outside = os.path.realpath(tmp_outside)
            out_fc = str(Path(root) / "out.shp")
            with patch.dict(
                os.environ,
                {
                    "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                    "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root,
                    "ARCGIS_PRO_MCP_INPUT_ROOTS": root,
                },
                clear=True,
            ):
                # 1. Layer ref in output slot rejected BEFORE calling map_obj.listLayers()!
                map_obj = _CountingMap()
                with self.assertRaisesRegex(RuntimeError, "输出参数.*禁止传入图层/表引用"):
                    live_analysis.run_current_analysis(
                        _Arcpy(),
                        map_obj,
                        "analysis.Buffer",
                        {"out_feature_class": {"layer": "Roads"}, "in_features": {"layer": "Roads"}},
                    )
                self.assertEqual(map_obj.list_layers_calls, 0)

                # 2. Unknown key carrying path-like value rejected!
                with self.assertRaisesRegex(RuntimeError, "未知参数.*路径值"):
                    live_analysis.run_current_analysis(
                        _Arcpy(),
                        map_obj,
                        "analysis.Buffer",
                        {
                            "in_features": {"layer": "Roads"},
                            "out_feature_class": out_fc,
                            "sneaky_target": str(Path(outside) / "evil.shp"),
                        },
                    )

                # 3. Layer ref rejected in path-only slot (JSONToFeatures.in_json_file) before lookup!
                map_obj2 = _CountingMap()
                with self.assertRaisesRegex(RuntimeError, "不允许使用 layer 引用"):
                    live_analysis.run_current_analysis(
                        _Arcpy(),
                        map_obj2,
                        "conversion.JSONToFeatures",
                        {
                            "in_json_file": {"layer": "Roads"},
                            "out_features": out_fc,
                        },
                    )
                self.assertEqual(map_obj2.list_layers_calls, 0)

                # 4. SpatialJoin.target_features must enforce INPUT_ROOTS containment!
                with self.assertRaisesRegex(RuntimeError, "ARCGIS_PRO_MCP_INPUT_ROOTS"):
                    live_analysis.run_current_analysis(
                        _Arcpy(),
                        map_obj2,
                        "analysis.SpatialJoin",
                        {
                            "target_features": str(Path(outside) / "outside.shp"),
                            "join_features": {"layer": "Roads"},
                            "out_feature_class": out_fc,
                        },
                    )

    def test_derived_outputs_outside_controlled_targets_are_never_added_to_map(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_root, tempfile.TemporaryDirectory() as tmp_outside:
            root = os.path.realpath(tmp_root)
            outside = os.path.realpath(tmp_outside)
            expected_out = os.path.normpath(str(Path(root) / "buf.shp"))
            uncontrolled_out = os.path.normpath(str(Path(outside) / "surprise.shp"))

            class _Result:
                messageCount = 0
                outputCount = 2

                @staticmethod
                def getOutput(index: int) -> str:
                    return [expected_out, uncontrolled_out][index]

            class _Arcpy:
                def __init__(self) -> None:
                    self.ran = False
                    self.analysis = SimpleNamespace(Buffer=self._run)
                    self.management = SimpleNamespace(
                        GetCount=lambda _p: SimpleNamespace(getOutput=lambda _i: "3")
                    )

                def _run(self, **_kwargs: object) -> _Result:
                    self.ran = True
                    return _Result()

                def Exists(self, path: object) -> bool:
                    return self.ran and str(path) in {expected_out, uncontrolled_out}

                @contextmanager
                def EnvManager(self, **_kwargs: object):
                    yield

            class _Map:
                name = "Current"

                def __init__(self) -> None:
                    self.added: list[str] = []

                @staticmethod
                def listLayers() -> list[SimpleNamespace]:
                    return [SimpleNamespace(name="Roads", longName="Roads", URI="layer://roads")]

                @staticmethod
                def listTables() -> list[object]:
                    return []

                def addDataFromPath(self, path: str) -> None:
                    self.added.append(path)

            map_obj = _Map()
            with patch.dict(
                os.environ,
                {
                    "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                    "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root,
                },
                clear=True,
            ):
                res = live_analysis.run_current_analysis(
                    _Arcpy(),
                    map_obj,
                    "analysis.Buffer",
                    {"in_features": {"layer": "Roads"}, "out_feature_class": expected_out},
                )
            self.assertEqual(map_obj.added, [expected_out])
            self.assertEqual(res["added_to_map"], [expected_out])
            by_val = {item["value"]: item for item in res["outputs"]}
            self.assertTrue(by_val[expected_out]["controlled"])
            self.assertFalse(by_val[uncontrolled_out]["controlled"])

    def test_allowlist_uses_verified_arcpy_module_names(self) -> None:
        self.assertEqual(
            set(live_analysis.TOOL_PARAMETER_CONTRACTS),
            set(live_analysis.CURRENT_NAMED_GP_TOOLS),
        )
        for valid_name in (
            "management.Dissolve",
            "cartography.AggregatePolygons",
            "analysis.GenerateNearTable",
            "analysis.Statistics",
        ):
            self.assertIn(valid_name, live_analysis.CURRENT_NAMED_GP_TOOLS)
        for wrong_name in (
            "analysis.Dissolve",
            "management.AggregatePolygons",
            "management.GenerateNearTable",
            "management.Statistics",
        ):
            self.assertNotIn(wrong_name, live_analysis.CURRENT_NAMED_GP_TOOLS)

    def test_query_current_layer_truncates_large_shape_and_cell_values(self) -> None:
        huge_wkt = "POLYGON ((" + "0 0, " * 1000 + "0 0))"
        huge_json = '{"rings":[' + "[0,0]," * 1000 + "]}"
        huge_wkb = b"\x01\x02" * 2000
        huge_text = "X" * 5000

        class _Cursor:
            def __enter__(self):
                return iter(
                    [(1, huge_wkt, huge_json, huge_wkb, (10.5, 20.5), huge_text)]
                )

            def __exit__(self, *_args: object) -> bool:
                return False

        layer = SimpleNamespace(
            name="Parcels",
            longName="Parcels",
            URI="layer://parcels",
            dataSource="C:/data/parcels.shp",
            getSelectionSet=lambda: [1],
        )
        map_obj = SimpleNamespace(name="Current", listLayers=lambda: [layer])
        arcpy = SimpleNamespace(
            ListFields=lambda _layer: [
                SimpleNamespace(name="OBJECTID"),
                SimpleNamespace(name="NAME"),
            ],
            da=SimpleNamespace(SearchCursor=lambda *_args, **_kwargs: _Cursor()),
        )

        result = live_analysis.query_current_layer(
            arcpy,
            map_obj,
            "Parcels",
            ["OBJECTID", "SHAPE@WKT", "SHAPE@JSON", "SHAPE@WKB", "SHAPE@XY", "NAME"],
            selected_only=True,
        )
        self.assertTrue(result["cell_truncated"])
        self.assertTrue(result["has_truncated_cells"])
        self.assertTrue(result["wkt_truncated"])
        self.assertTrue(result["geometry_truncated"])
        row = result["rows"][0]
        self.assertEqual(row["OBJECTID"], 1)
        self.assertEqual(row["SHAPE@XY"], (10.5, 20.5))
        self.assertEqual(row["truncated_fields"], ["SHAPE@WKT", "SHAPE@JSON", "SHAPE@WKB", "NAME"])
        for field in ("SHAPE@WKT", "SHAPE@JSON", "SHAPE@WKB", "NAME"):
            self.assertIsInstance(row[field], str)
            self.assertEqual(len(row[field]), live_analysis._MAX_CELL + 1)
            self.assertTrue(row[field].endswith("…"))

    def test_field_mapping_and_field_mappings_validate_embedded_paths(self) -> None:
        calls: list[tuple[str, dict[str, object]]] = []

        class _Arcpy:
            def __init__(self) -> None:
                self.created: set[str] = set()
                self.analysis = SimpleNamespace(SpatialJoin=self._make("SpatialJoin"))
                self.management = SimpleNamespace(
                    Merge=self._make("Merge"),
                    GetCount=lambda _p: SimpleNamespace(getOutput=lambda _i: "1"),
                )

            def _make(self, name: str):
                def _run(**kwargs: object) -> object:
                    calls.append((name, kwargs))
                    for out_key in ("out_feature_class", "output"):
                        if out_key in kwargs:
                            self.created.add(str(kwargs[out_key]))
                    return SimpleNamespace(messageCount=0, outputCount=0)

                return _run

            def Exists(self, path: object) -> bool:
                return str(path) in self.created

            @contextmanager
            def EnvManager(self, **_kwargs: object):
                yield

        class _Map:
            name = "Current"

            @staticmethod
            def listLayers() -> list[SimpleNamespace]:
                return [
                    SimpleNamespace(name="Roads", longName="Roads", URI="layer://roads"),
                    SimpleNamespace(name="Zones", longName="Zones", URI="layer://zones"),
                ]

            @staticmethod
            def listTables() -> list[object]:
                return []

            @staticmethod
            def addDataFromPath(_path: str) -> None:
                return None

        with (
            tempfile.TemporaryDirectory() as raw_root,
            tempfile.TemporaryDirectory() as raw_outside,
        ):
            root = os.path.realpath(raw_root)
            outside = os.path.realpath(raw_outside)
            allowed_src = Path(root, "roads.shp")
            allowed_src.touch()
            outside_src = Path(outside, "secret.shp")
            outside_src.touch()
            escape_dir = Path(root, "escape_dir")
            if os.name == "nt":
                import subprocess

                subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(escape_dir), str(outside)],
                    check=True,
                    capture_output=True,
                )
            else:
                os.symlink(outside, escape_dir, target_is_directory=True)
            escape_link = escape_dir / "secret.shp"

            try:
                with patch.dict(
                    os.environ,
                    {
                        "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                        "ARCGIS_PRO_MCP_INPUT_ROOTS": root,
                        "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root,
                    },
                    clear=True,
                ):
                    arcpy = _Arcpy()
                    map_obj = _Map()

                    # Quoted aliases and Join separators may contain punctuation.
                    layer_fm = (
                        'NAME "Roads: name / segment" true true false 50 Text 0 0,Join," /,; ",'
                        'Roads,NAME,0,50,Zones,NAME,0,50;'
                        'CLASS "Road class" true true false 20 Text 0 0,First,#,Roads,CLASS,0,20'
                    )
                    live_analysis.run_current_analysis(
                        arcpy,
                        map_obj,
                        "analysis.SpatialJoin",
                        {
                            "target_features": {"layer": "Roads"},
                            "join_features": {"layer": "Zones"},
                            "out_feature_class": str(Path(root, "sj1.shp")),
                            "field_mapping": layer_fm,
                        },
                    )
                    self.assertEqual(calls[-1][1]["field_mapping"], layer_fm)

                    # 2. Controlled path inside INPUT_ROOTS in Merge.field_mappings passes
                    ok_fm = f'NAME "Name" true true false 50 Text 0 0,First,#,Roads,NAME,0,50,"{allowed_src}",NAME,0,50'
                    live_analysis.run_current_analysis(
                        arcpy,
                        map_obj,
                        "management.Merge",
                        {
                            "inputs": [{"layer": "Roads"}, {"layer": "Zones"}],
                            "output": str(Path(root, "merged1.shp")),
                            "field_mappings": ok_fm,
                        },
                    )
                    self.assertEqual(calls[-1][1]["field_mappings"], ok_fm)

                    # 3. Embedded paths outside INPUT_ROOTS, escaping aliases, relative/UNC/control/non-str fail
                    bad_mappings: list[object] = [
                        f'NAME "Name" true true false 50 Text 0 0,First,#,{outside_src},NAME,0,50',
                        f'NAME "Name" true true false 50 Text 0 0,First,#,"{outside_src}",NAME,0,50',
                        f'NAME "Name" true true false 50 Text 0 0,First,#,{escape_link},NAME,0,50',
                        'NAME "Name" true true false 50 Text 0 0,First,#,../secret.shp,NAME,0,50',
                        r'NAME "Name" true true false 50 Text 0 0,First,#,\\attacker\share\evil.shp,NAME,0,50',
                        'NAME "Name" true true false 50 Text 0 0,First,#,Roads,NAME,0,50\nEvil',
                        {"layer": "Roads"},
                        ["NAME"],
                    ]
                    before_calls = len(calls)
                    for idx, bad_fm in enumerate(bad_mappings):
                        with self.subTest(bad_fm=bad_fm), self.assertRaises(RuntimeError):
                            live_analysis.run_current_analysis(
                                arcpy,
                                map_obj,
                                "analysis.SpatialJoin",
                                {
                                    "target_features": {"layer": "Roads"},
                                    "join_features": {"layer": "Zones"},
                                    "out_feature_class": str(Path(root, f"sj_bad_{idx}.shp")),
                                    "field_mapping": bad_fm,
                                },
                            )
                    self.assertEqual(len(calls), before_calls)
            finally:
                if os.path.lexists(escape_dir):
                    if os.name == "nt":
                        os.rmdir(escape_dir)
                    else:
                        os.unlink(escape_dir)


if __name__ == "__main__":
    unittest.main()
