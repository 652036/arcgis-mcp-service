from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from arcgis_pro_mcp import schema_maintenance


class _Result:
    messageCount = 1

    def getMessage(self, index: int) -> str:
        return f"message-{index}"


class _Management:
    def __init__(self, owner: _Arcpy) -> None:
        self.owner = owner
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def AddIndex(self, *args: object) -> _Result:
        self.calls.append(("AddIndex", args))
        self.owner.indexes.append(
            SimpleNamespace(
                name=str(args[2]),
                isUnique=args[3] == "UNIQUE",
                isAscending=args[4] == "ASCENDING",
                fields=[SimpleNamespace(name=value) for value in args[1]],
            )
        )
        return _Result()

    def RemoveIndex(self, *args: object) -> _Result:
        self.calls.append(("RemoveIndex", args))
        self.owner.indexes = [item for item in self.owner.indexes if item.name != args[1]]
        return _Result()

    def RebuildIndexes(self, *args: object) -> _Result:
        self.calls.append(("RebuildIndexes", args))
        return _Result()

    def AnalyzeDatasets(self, *args: object) -> _Result:
        self.calls.append(("AnalyzeDatasets", args))
        return _Result()

    def EnableEditorTracking(self, *args: object) -> _Result:
        self.calls.append(("EnableEditorTracking", args))
        self.owner.tracking_enabled = True
        self.owner.tracking_fields = tuple(str(value) for value in args[1:5])
        return _Result()

    def DisableEditorTracking(self, *args: object) -> _Result:
        self.calls.append(("DisableEditorTracking", args))
        if all(str(value).startswith("DISABLE_") for value in args[1:5]):
            self.owner.tracking_enabled = False
        return _Result()

    def AddGlobalIDs(self, *args: object) -> _Result:
        self.calls.append(("AddGlobalIDs", args))
        raw = args[0]
        paths = raw if isinstance(raw, list) else [raw]
        for path in paths:
            self.owner.global_ids[str(path)] = "GLOBALID"
        return _Result()


class _Arcpy:
    def __init__(self) -> None:
        self.indexes = [
            SimpleNamespace(
                name="IDX_NAME",
                isUnique=False,
                isAscending=True,
                fields=[SimpleNamespace(name="NAME")],
            )
        ]
        self.fields = [
            SimpleNamespace(name="OBJECTID", type="OID"),
            SimpleNamespace(name="NAME", type="String"),
            SimpleNamespace(name="CREATED_BY", type="String"),
            SimpleNamespace(name="CREATED_AT", type="Date"),
            SimpleNamespace(name="EDITED_BY", type="String"),
            SimpleNamespace(name="EDITED_AT", type="Date"),
        ]
        self.tracking_enabled = False
        self.tracking_fields = ("", "", "", "")
        self.global_ids: dict[str, str] = {}
        self.feature_dataset_members: dict[str, list[str]] = {}
        self.data_types: dict[str, str] = {}
        self.management = _Management(self)
        self.da = SimpleNamespace(Walk=self._walk)

    def _walk(self, fd_path: str) -> list[tuple[str, list[str], list[str]]]:
        members = self.feature_dataset_members.get(fd_path, [])
        if not members:
            return []
        grouped: dict[str, list[str]] = {}
        for item in members:
            parent = os.path.dirname(item)
            grouped.setdefault(parent, []).append(os.path.basename(item))
        return [(dirpath, [], names) for dirpath, names in grouped.items()]

    def Exists(self, _path: str) -> bool:
        return True

    def TestSchemaLock(self, _path: str) -> bool:
        return True

    def ListFields(self, path: str) -> list[SimpleNamespace]:
        values = list(self.fields)
        if path in self.global_ids:
            values.append(SimpleNamespace(name=self.global_ids[path], type="GlobalID"))
        return values

    def ListIndexes(self, _path: str) -> list[SimpleNamespace]:
        return list(self.indexes)

    def Describe(self, path: str) -> SimpleNamespace:
        if path.casefold().endswith(".gdb"):
            return SimpleNamespace(workspaceType="LocalDatabase", dataType="Workspace")
        creator, created, editor, edited = self.tracking_fields
        return SimpleNamespace(
            dataType=self.data_types.get(path, "FeatureClass"),
            isVersioned=True,
            editorTrackingEnabled=self.tracking_enabled,
            creatorFieldName=creator,
            createdAtFieldName=created,
            editorFieldName=editor,
            editedAtFieldName=edited,
            isTimeInUTC=True,
            globalIDFieldName=self.global_ids.get(path, ""),
        )


class SchemaMaintenanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = os.path.realpath(self.temp_dir.name)
        self.workspace = str(Path(self.root) / "owner.sde")
        self.dataset = str(Path(self.workspace) / "OWNER.Roads")
        self.other_dataset = str(Path(self.workspace) / "OWNER.Bridges")
        self.gdb = str(Path(self.root) / "work.gdb")
        self.gdb_fc = str(Path(self.gdb) / "Roads")
        self.gdb_fd = str(Path(self.gdb) / "TopoFD")
        self.gdb_fd_fc1 = str(Path(self.gdb_fd) / "Parcels")
        self.gdb_fd_fc2 = str(Path(self.gdb_fd) / "Buildings")
        self.write_env = {
            "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
            "ARCGIS_PRO_MCP_ALLOW_ENTERPRISE_WRITE": "1",
            "ARCGIS_PRO_MCP_INPUT_ROOTS": self.root,
        }
        self.destructive_env = {
            **self.write_env,
            "ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE": "1",
        }
        self.local_gdb_env = {
            "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
            "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": self.root,
        }

    def test_info_reports_index_tracking_global_id_and_version_state(self) -> None:
        arcpy = _Arcpy()
        arcpy.global_ids[self.dataset] = "GLOBALID"
        arcpy.tracking_enabled = True
        arcpy.tracking_fields = ("CREATED_BY", "CREATED_AT", "EDITED_BY", "EDITED_AT")
        with patch.dict(os.environ, self.write_env, clear=True):
            result = schema_maintenance.dataset_maintenance_info(arcpy, self.dataset)
        self.assertTrue(result["is_versioned"])
        self.assertEqual(result["indexes"][0]["fields"], ["NAME"])
        self.assertEqual(result["global_id_field"], "GLOBALID")
        self.assertEqual(result["editor_tracking"]["creator_field"], "CREATED_BY")

    def test_add_and_remove_index_enforce_gates_canonical_fields_and_confirmation(self) -> None:
        arcpy = _Arcpy()
        with patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_INPUT_ROOTS": self.root,
            },
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "企业级"):
                schema_maintenance.add_index(
                    arcpy,
                    self.dataset,
                    ["objectid"],
                    "IDX_OID",
                )
        with patch.dict(os.environ, self.write_env, clear=True):
            added = schema_maintenance.add_index(
                arcpy,
                self.dataset,
                ["objectid"],
                "IDX_OID",
                unique="unique",
                ascending="ascending",
            )
        self.assertEqual(added["index"]["fields"], ["OBJECTID"])
        self.assertEqual(
            arcpy.management.calls[-1][1],
            (self.dataset, ["OBJECTID"], "IDX_OID", "UNIQUE", "ASCENDING"),
        )

        with patch.dict(os.environ, self.destructive_env, clear=True):
            with self.assertRaisesRegex(RuntimeError, "精确回显"):
                schema_maintenance.remove_index(arcpy, self.dataset, "IDX_OID")
            removed = schema_maintenance.remove_index(
                arcpy,
                self.dataset,
                "IDX_OID",
                confirm_index_name="IDX_OID",
            )
        self.assertTrue(removed["removed"])
        self.assertNotIn("IDX_OID", [item.name for item in arcpy.indexes])

    def test_rebuild_and_analyze_use_relative_dataset_names_and_typed_flags(self) -> None:
        arcpy = _Arcpy()
        with patch.dict(os.environ, self.write_env, clear=True):
            rebuilt = schema_maintenance.rebuild_indexes(
                arcpy,
                self.workspace,
                ["OWNER.Roads"],
                delta_only="all",
            )
            analyzed = schema_maintenance.analyze_datasets(
                arcpy,
                self.workspace,
                ["OWNER.Roads"],
                analyze_archive=False,
            )
            with self.assertRaisesRegex(RuntimeError, "相对 workspace"):
                schema_maintenance.rebuild_indexes(
                    arcpy,
                    self.workspace,
                    ["C:OWNER.Roads"],
                )
        self.assertEqual(rebuilt["delta_only"], "ALL")
        self.assertTrue(analyzed["analyzed"])
        self.assertEqual(
            arcpy.management.calls[0][1],
            (self.workspace, "NO_SYSTEM", ["OWNER.Roads"], "ALL"),
        )
        self.assertEqual(arcpy.management.calls[1][1][-1], "NO_ANALYZE_ARCHIVE")

    def test_enable_and_disable_editor_tracking_verify_describe_state(self) -> None:
        arcpy = _Arcpy()
        with patch.dict(os.environ, self.write_env, clear=True):
            enabled = schema_maintenance.enable_editor_tracking(
                arcpy,
                self.dataset,
                "CREATED_BY",
                "CREATED_AT",
                "EDITED_BY",
                "EDITED_AT",
                add_fields=False,
                record_dates_in="utc",
            )
        self.assertTrue(enabled["editor_tracking"]["enabled"])
        self.assertEqual(arcpy.management.calls[-1][1][-2:], ("NO_ADD_FIELDS", "UTC"))

        with patch.dict(os.environ, self.write_env, clear=True):
            with self.assertRaisesRegex(RuntimeError, "破坏性"):
                schema_maintenance.disable_editor_tracking(
                    arcpy,
                    self.dataset,
                    confirm_dataset_path=self.dataset,
                )
        with patch.dict(os.environ, self.destructive_env, clear=True):
            with self.assertRaisesRegex(RuntimeError, "精确回显"):
                schema_maintenance.disable_editor_tracking(
                    arcpy,
                    self.dataset,
                    confirm_dataset_path=self.other_dataset,
                )
            disabled = schema_maintenance.disable_editor_tracking(
                arcpy,
                self.dataset,
                confirm_dataset_path=self.dataset,
            )
        self.assertTrue(disabled["fields_retained"])
        self.assertFalse(disabled["editor_tracking"]["enabled"])

    def test_add_global_ids_is_bounded_verified_and_idempotent(self) -> None:
        arcpy = _Arcpy()
        arcpy.global_ids[self.other_dataset] = "GLOBALID"
        with patch.dict(os.environ, self.write_env, clear=True):
            result = schema_maintenance.add_global_ids(
                arcpy,
                [self.dataset, self.other_dataset],
            )
            repeated = schema_maintenance.add_global_ids(
                arcpy,
                [self.dataset, self.other_dataset],
            )
        self.assertEqual(result["storage_scope"], "enterprise_sde")
        self.assertEqual(result["updated_count"], 1)
        self.assertEqual(result["already_present_count"], 1)
        self.assertFalse(repeated["changed"])
        add_calls = [call for call in arcpy.management.calls if call[0] == "AddGlobalIDs"]
        self.assertEqual(len(add_calls), 1)
        self.assertEqual(add_calls[0][1], (self.dataset,))

    def test_add_global_ids_local_file_gdb_enforces_root_confirm_and_idempotency(self) -> None:
        arcpy = _Arcpy()
        # 1. Requires ARCGIS_PRO_MCP_ALLOW_WRITE=1
        with patch.dict(
            os.environ,
            {"ARCGIS_PRO_MCP_ALLOW_WRITE": "0", "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": self.root},
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "写入类操作已禁用"):
                schema_maintenance.add_global_ids(arcpy, [self.gdb_fc], confirm=True)

        # 2. Requires ARCGIS_PRO_MCP_GP_OUTPUT_ROOT
        with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT"):
                schema_maintenance.add_global_ids(arcpy, [self.gdb_fc], confirm=True)

        # 3. Requires confirm=True and rejects mismatched confirm_dataset_paths
        with patch.dict(os.environ, self.local_gdb_env, clear=True):
            with self.assertRaisesRegex(RuntimeError, "confirm=true"):
                schema_maintenance.add_global_ids(arcpy, [self.gdb_fc])
            with self.assertRaisesRegex(RuntimeError, "confirm_dataset_paths"):
                schema_maintenance.add_global_ids(
                    arcpy,
                    [self.gdb_fc],
                    confirm=True,
                    confirm_dataset_paths=[self.gdb_fd_fc1],
                )
            # Rejects non-.gdb datasets and bare .gdb root
            with self.assertRaisesRegex(RuntimeError, r"\.gdb"):
                schema_maintenance.add_global_ids(
                    arcpy, [str(Path(self.root) / "roads.shp")], confirm=True
                )
            with self.assertRaisesRegex(RuntimeError, "具体数据集"):
                schema_maintenance.add_global_ids(arcpy, [self.gdb], confirm=True)
            # Rejects mixing .sde and .gdb
            with self.assertRaisesRegex(RuntimeError, "混用"):
                schema_maintenance.add_global_ids(
                    arcpy, [self.dataset, self.gdb_fc], confirm=True
                )
            # Rejects .gdb outside GP_OUTPUT_ROOT
            with tempfile.TemporaryDirectory() as outside_dir:
                outside_fc = str(Path(os.path.realpath(outside_dir)) / "other.gdb" / "Roads")
                with self.assertRaisesRegex(RuntimeError, "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT"):
                    schema_maintenance.add_global_ids(arcpy, [outside_fc], confirm=True)

            # Succeeds on controlled local FileGDB without ENTERPRISE_WRITE
            result = schema_maintenance.add_global_ids(
                arcpy,
                [self.gdb_fc],
                confirm=True,
                confirm_dataset_paths=[self.gdb_fc],
            )
            repeated = schema_maintenance.add_global_ids(arcpy, [self.gdb_fc], confirm=True)

        self.assertEqual(result["storage_scope"], "local_file_gdb")
        self.assertTrue(result["changed"])
        self.assertEqual(result["updated_count"], 1)
        self.assertEqual(result["already_present_count"], 0)
        self.assertFalse(repeated["changed"])
        self.assertEqual(repeated["already_present_count"], 1)
        add_calls = [call for call in arcpy.management.calls if call[0] == "AddGlobalIDs"]
        self.assertEqual(len(add_calls), 1)
        self.assertEqual(add_calls[0][1], (self.gdb_fc,))

    def test_add_global_ids_local_file_gdb_validates_all_feature_dataset_members(self) -> None:
        arcpy = _Arcpy()
        arcpy.feature_dataset_members[self.gdb_fd] = [self.gdb_fd_fc1, self.gdb_fd_fc2]
        arcpy.global_ids[self.gdb_fd_fc2] = "GLOBALID"
        with patch.dict(os.environ, self.local_gdb_env, clear=True):
            result = schema_maintenance.add_global_ids(arcpy, [self.gdb_fd_fc1], confirm=True)
        self.assertEqual(result["storage_scope"], "local_file_gdb")
        self.assertEqual(result["updated_count"], 1)
        self.assertEqual(result["already_present_count"], 1)
        self.assertEqual(result["expanded_dataset_paths"], [self.gdb_fd_fc1, self.gdb_fd_fc2])
        self.assertEqual(len(result["global_id_fields"]), 2)

        # Cross-GDB member inside feature dataset must be rejected BEFORE calling AddGlobalIDs.
        other_gdb_fc = str(Path(self.root) / "other.gdb" / "Rogue")
        bad_arcpy = _Arcpy()
        bad_arcpy.feature_dataset_members[self.gdb_fd] = [self.gdb_fd_fc1, other_gdb_fc]
        with patch.dict(os.environ, self.local_gdb_env, clear=True):
            with self.assertRaisesRegex(RuntimeError, "跨工作空间成员"):
                schema_maintenance.add_global_ids(bad_arcpy, [self.gdb_fd_fc1], confirm=True)
        self.assertEqual(bad_arcpy.management.calls, [])

    def test_sde_add_global_ids_still_requires_enterprise_write_gate(self) -> None:
        arcpy = _Arcpy()
        with patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_INPUT_ROOTS": self.root,
                "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": self.root,
            },
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "企业级"):
                schema_maintenance.add_global_ids(arcpy, [self.dataset], confirm=True)


if __name__ == "__main__":
    unittest.main()
