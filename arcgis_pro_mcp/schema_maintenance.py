"""Enterprise dataset index, statistics, tracking, and Global ID helpers.

ArcPy is injected by callers so this module remains importable outside ArcGIS
Pro.  All mutations require the enterprise-write gate; operations that remove
an index or disable audit tracking additionally require the destructive gate
and an exact target confirmation.
"""

from __future__ import annotations

import os
import re
from typing import Any

from arcgis_pro_mcp._gp_common import (
    gp_messages as _messages,
)
from arcgis_pro_mcp._gp_common import (
    management_tool as _management_tool,
)
from arcgis_pro_mcp._gp_common import (
    require_exists as _require_exists,
)
from arcgis_pro_mcp._gp_common import (
    require_schema_lock as _require_schema_lock,
)
from arcgis_pro_mcp._gp_common import (
    required_text,
)
from arcgis_pro_mcp._gp_common import (
    validated_enum as _enum,
)
from arcgis_pro_mcp.paths import (
    path_under_root,
    require_allow_destructive,
    require_allow_enterprise_write,
    require_allow_write,
    require_gp_output_root_mandatory,
    validate_gp_output_path,
    validate_input_path_optional,
)

_UNIQUE = frozenset({"UNIQUE", "NON_UNIQUE"})
_ASCENDING = frozenset({"ASCENDING", "NON_ASCENDING"})
_DELTA_ONLY = frozenset({"ALL", "ONLY_DELTAS"})
_RECORD_DATES_IN = frozenset({"UTC", "DATABASE_TIME"})


def _name(value: str, label: str, *, max_length: int = 160) -> str:
    raw = str(value or "")
    cleaned = required_text(raw, label)
    if raw != cleaned:
        raise RuntimeError(f"{label} 首尾不能包含空白")
    if len(cleaned) > max_length or any(
        ch in cleaned for ch in ("\r", "\n", ";", "\\", "/", '"', "'")
    ):
        raise RuntimeError(f"{label} 无效")
    return cleaned


def _enterprise_dataset(dataset_path: str, label: str = "dataset_path") -> str:
    path = validate_input_path_optional(dataset_path, label)
    if not isinstance(path, str):
        raise RuntimeError(f"{label} 必须是企业地理数据库中的受控绝对路径")
    if not re.search(r"\.sde(?:[\\/]|$)", path, re.IGNORECASE):
        raise RuntimeError(f"{label} 必须位于 .sde 企业地理数据库连接内")
    return path


def _enterprise_workspace(workspace_path: str) -> str:
    path = validate_input_path_optional(workspace_path, "workspace_path")
    if not isinstance(path, str) or not path.casefold().endswith(".sde"):
        raise RuntimeError("workspace_path 必须是受控的 .sde 连接文件")
    return path


def _field_map(arcpy: Any, dataset_path: str) -> dict[str, Any]:
    list_fields = getattr(arcpy, "ListFields", None)
    if not callable(list_fields):
        raise RuntimeError("当前 ArcPy 不支持 ListFields")
    result: dict[str, Any] = {}
    for field in list_fields(dataset_path) or []:
        field_name = str(getattr(field, "name", ""))
        if field_name:
            result[field_name.casefold()] = field
    return result


def _index_payloads(arcpy: Any, dataset_path: str) -> list[dict[str, Any]]:
    list_indexes = getattr(arcpy, "ListIndexes", None)
    if not callable(list_indexes):
        raise RuntimeError("当前 ArcPy 不支持 ListIndexes")
    values: list[dict[str, Any]] = []
    for index in list_indexes(dataset_path) or []:
        values.append(
            {
                "name": str(getattr(index, "name", "")),
                "unique": bool(getattr(index, "isUnique", False)),
                "ascending": bool(getattr(index, "isAscending", False)),
                "fields": [
                    str(getattr(field, "name", field))
                    for field in getattr(index, "fields", None) or []
                ],
            }
        )
    return values


def _tracking_payload(description: Any) -> dict[str, Any]:
    return {
        "enabled": bool(getattr(description, "editorTrackingEnabled", False)),
        "creator_field": getattr(description, "creatorFieldName", None) or None,
        "creation_date_field": getattr(description, "createdAtFieldName", None) or None,
        "last_editor_field": getattr(description, "editorFieldName", None) or None,
        "last_edit_date_field": getattr(description, "editedAtFieldName", None) or None,
        "dates_in_utc": getattr(description, "isTimeInUTC", None),
    }


def _global_id_field(arcpy: Any, dataset_path: str, description: Any | None = None) -> str | None:
    desc = description if description is not None else arcpy.Describe(dataset_path)
    value = getattr(desc, "globalIDFieldName", None)
    if value:
        return str(value)
    for field in _field_map(arcpy, dataset_path).values():
        if str(getattr(field, "type", "")).casefold() == "globalid":
            return str(getattr(field, "name", "")) or None
    return None


def dataset_maintenance_info(arcpy: Any, dataset_path: str) -> dict[str, Any]:
    """Inspect index, editor-tracking, Global ID, and versioned state."""
    path = _enterprise_dataset(dataset_path)
    _require_exists(arcpy, path, "dataset_path")
    description = arcpy.Describe(path)
    return {
        "dataset_path": path,
        "is_versioned": bool(getattr(description, "isVersioned", False)),
        "indexes": _index_payloads(arcpy, path),
        "editor_tracking": _tracking_payload(description),
        "global_id_field": _global_id_field(arcpy, path, description),
    }


def add_index(
    arcpy: Any,
    dataset_path: str,
    fields: list[str],
    index_name: str,
    *,
    unique: str = "NON_UNIQUE",
    ascending: str = "NON_ASCENDING",
) -> dict[str, Any]:
    require_allow_enterprise_write()
    path = _enterprise_dataset(dataset_path)
    _require_exists(arcpy, path, "dataset_path")
    _require_schema_lock(arcpy, path)
    name = _name(index_name, "index_name")
    if not isinstance(fields, list) or not fields or len(fields) > 32:
        raise RuntimeError("fields 必须为包含 1 到 32 个字段名的数组")
    available = _field_map(arcpy, path)
    canonical: list[str] = []
    for index, value in enumerate(fields):
        requested = _name(value, f"fields[{index}]")
        field = available.get(requested.casefold())
        if field is None:
            raise RuntimeError(f"字段不存在：{requested}")
        canonical.append(str(getattr(field, "name", requested)))
    if len({value.casefold() for value in canonical}) != len(canonical):
        raise RuntimeError("fields 不能包含重复字段")
    if any(item["name"].casefold() == name.casefold() for item in _index_payloads(arcpy, path)):
        raise RuntimeError(f"索引已存在：{name}")
    unique_value = _enum(unique, _UNIQUE, "unique")
    ascending_value = _enum(ascending, _ASCENDING, "ascending")
    result = _management_tool(arcpy, "AddIndex")(
        path,
        canonical,
        name,
        unique_value,
        ascending_value,
    )
    matches = [
        item
        for item in _index_payloads(arcpy, path)
        if item["name"].casefold() == name.casefold()
    ]
    if len(matches) != 1 or [value.casefold() for value in matches[0]["fields"]] != [
        value.casefold() for value in canonical
    ]:
        raise RuntimeError("AddIndex 已返回但无法验证索引及字段；不要自动重试")
    return {
        "dataset_path": path,
        "added": True,
        "index": matches[0],
        "messages": _messages(result),
    }


def remove_index(
    arcpy: Any,
    dataset_path: str,
    index_name: str,
    *,
    confirm_index_name: str = "",
) -> dict[str, Any]:
    require_allow_enterprise_write()
    require_allow_destructive()
    path = _enterprise_dataset(dataset_path)
    _require_exists(arcpy, path, "dataset_path")
    _require_schema_lock(arcpy, path)
    name = _name(index_name, "index_name")
    if confirm_index_name != name:
        raise RuntimeError("confirm_index_name 必须精确回显 index_name")
    matches = [item for item in _index_payloads(arcpy, path) if item["name"] == name]
    if len(matches) != 1:
        raise RuntimeError(f"索引不存在或名称未精确匹配：{name}")
    result = _management_tool(arcpy, "RemoveIndex")(path, name)
    if any(item["name"] == name for item in _index_payloads(arcpy, path)):
        raise RuntimeError("RemoveIndex 已返回但索引仍存在；不要自动重试")
    return {
        "dataset_path": path,
        "removed": True,
        "index": matches[0],
        "messages": _messages(result),
    }


def _relative_datasets(values: list[str], label: str = "datasets") -> list[str]:
    if not isinstance(values, list) or len(values) > 500:
        raise RuntimeError(f"{label} 必须为最多 500 项的字符串数组")
    cleaned: list[str] = []
    for index, value in enumerate(values):
        item = _name(value, f"{label}[{index}]", max_length=256)
        if ":" in item or item in {".", ".."}:
            raise RuntimeError(f"{label}[{index}] 必须是相对 workspace 的数据集名")
        cleaned.append(item)
    if len({item.casefold() for item in cleaned}) != len(cleaned):
        raise RuntimeError(f"{label} 不能包含重复数据集")
    return cleaned


def rebuild_indexes(
    arcpy: Any,
    workspace_path: str,
    datasets: list[str],
    *,
    include_system: bool = False,
    delta_only: str = "ONLY_DELTAS",
) -> dict[str, Any]:
    require_allow_enterprise_write()
    workspace = _enterprise_workspace(workspace_path)
    _require_exists(arcpy, workspace, "workspace_path")
    names = _relative_datasets(datasets)
    if not include_system and not names:
        raise RuntimeError("include_system=false 时必须显式提供 datasets")
    delta = _enum(delta_only, _DELTA_ONLY, "delta_only")
    result = _management_tool(arcpy, "RebuildIndexes")(
        workspace,
        "SYSTEM" if include_system else "NO_SYSTEM",
        names,
        delta,
    )
    return {
        "workspace_path": workspace,
        "rebuilt": True,
        "include_system": include_system,
        "datasets": names,
        "delta_only": delta,
        "messages": _messages(result),
    }


def analyze_datasets(
    arcpy: Any,
    workspace_path: str,
    datasets: list[str],
    *,
    include_system: bool = False,
    analyze_base: bool = True,
    analyze_delta: bool = True,
    analyze_archive: bool = True,
) -> dict[str, Any]:
    require_allow_enterprise_write()
    workspace = _enterprise_workspace(workspace_path)
    _require_exists(arcpy, workspace, "workspace_path")
    names = _relative_datasets(datasets)
    if not include_system and not names:
        raise RuntimeError("include_system=false 时必须显式提供 datasets")
    if names and not any((analyze_base, analyze_delta, analyze_archive)):
        raise RuntimeError("至少启用 analyze_base、analyze_delta 或 analyze_archive 之一")
    result = _management_tool(arcpy, "AnalyzeDatasets")(
        workspace,
        "SYSTEM" if include_system else "NO_SYSTEM",
        names,
        "ANALYZE_BASE" if analyze_base else "NO_ANALYZE_BASE",
        "ANALYZE_DELTA" if analyze_delta else "NO_ANALYZE_DELTA",
        "ANALYZE_ARCHIVE" if analyze_archive else "NO_ANALYZE_ARCHIVE",
    )
    return {
        "workspace_path": workspace,
        "analyzed": True,
        "include_system": include_system,
        "datasets": names,
        "analyze_base": analyze_base,
        "analyze_delta": analyze_delta,
        "analyze_archive": analyze_archive,
        "messages": _messages(result),
    }


def enable_editor_tracking(
    arcpy: Any,
    dataset_path: str,
    creator_field: str,
    creation_date_field: str,
    last_editor_field: str,
    last_edit_date_field: str,
    *,
    add_fields: bool = False,
    record_dates_in: str = "UTC",
) -> dict[str, Any]:
    require_allow_enterprise_write()
    path = _enterprise_dataset(dataset_path)
    _require_exists(arcpy, path, "dataset_path")
    _require_schema_lock(arcpy, path)
    requested = {
        "creator_field": _name(creator_field, "creator_field"),
        "creation_date_field": _name(creation_date_field, "creation_date_field"),
        "last_editor_field": _name(last_editor_field, "last_editor_field"),
        "last_edit_date_field": _name(last_edit_date_field, "last_edit_date_field"),
    }
    if not add_fields:
        fields = _field_map(arcpy, path)
        missing = [value for value in requested.values() if value.casefold() not in fields]
        if missing:
            raise RuntimeError(f"add_fields=false 时字段必须已存在：{missing}")
    else:
        fields = _field_map(arcpy, path)
    expected_types = {
        "creator_field": {"string", "text"},
        "creation_date_field": {"date"},
        "last_editor_field": {"string", "text"},
        "last_edit_date_field": {"date"},
    }
    for key, value in requested.items():
        field = fields.get(value.casefold())
        if field is None:
            continue
        field_type = str(getattr(field, "type", "")).casefold()
        if field_type not in expected_types[key]:
            raise RuntimeError(
                f"{key} 的现有字段类型不兼容：{value} ({field_type or 'unknown'})"
            )
    date_mode = _enum(record_dates_in, _RECORD_DATES_IN, "record_dates_in")
    result = _management_tool(arcpy, "EnableEditorTracking")(
        path,
        requested["creator_field"],
        requested["creation_date_field"],
        requested["last_editor_field"],
        requested["last_edit_date_field"],
        "ADD_FIELDS" if add_fields else "NO_ADD_FIELDS",
        date_mode,
    )
    observed = _tracking_payload(arcpy.Describe(path))
    if not observed["enabled"]:
        raise RuntimeError(
            "EnableEditorTracking 已返回但 Describe.editorTrackingEnabled 仍为 false；"
            "不要自动重试"
        )
    for key, value in requested.items():
        actual = observed.get(key)
        if actual and str(actual).casefold() != value.casefold():
            raise RuntimeError(f"编辑者追踪字段验证失败：{key}")
    return {
        "dataset_path": path,
        "enabled": True,
        "add_fields": add_fields,
        "record_dates_in": date_mode,
        "editor_tracking": observed,
        "messages": _messages(result),
    }


def disable_editor_tracking(
    arcpy: Any,
    dataset_path: str,
    *,
    disable_creator: bool = True,
    disable_creation_date: bool = True,
    disable_last_editor: bool = True,
    disable_last_edit_date: bool = True,
    confirm_dataset_path: str = "",
) -> dict[str, Any]:
    require_allow_enterprise_write()
    require_allow_destructive()
    if confirm_dataset_path != dataset_path:
        raise RuntimeError("confirm_dataset_path 必须精确回显 dataset_path")
    if not any(
        (
            disable_creator,
            disable_creation_date,
            disable_last_editor,
            disable_last_edit_date,
        )
    ):
        raise RuntimeError("至少要禁用一种编辑者追踪字段")
    path = _enterprise_dataset(dataset_path)
    _require_exists(arcpy, path, "dataset_path")
    _require_schema_lock(arcpy, path)
    before = _tracking_payload(arcpy.Describe(path))
    if not before["enabled"]:
        raise RuntimeError("dataset_path 当前未启用编辑者追踪")
    result = _management_tool(arcpy, "DisableEditorTracking")(
        path,
        "DISABLE_CREATOR" if disable_creator else "NO_DISABLE_CREATOR",
        "DISABLE_CREATION_DATE" if disable_creation_date else "NO_DISABLE_CREATION_DATE",
        "DISABLE_LAST_EDITOR" if disable_last_editor else "NO_DISABLE_LAST_EDITOR",
        "DISABLE_LAST_EDIT_DATE" if disable_last_edit_date else "NO_DISABLE_LAST_EDIT_DATE",
    )
    observed = _tracking_payload(arcpy.Describe(path))
    disabled_all = all(
        (
            disable_creator,
            disable_creation_date,
            disable_last_editor,
            disable_last_edit_date,
        )
    )
    if disabled_all and observed["enabled"]:
        raise RuntimeError(
            "DisableEditorTracking 已返回但 Describe.editorTrackingEnabled 仍为 true；"
            "不要自动重试"
        )
    return {
        "dataset_path": path,
        "disabled": True,
        "disabled_all": disabled_all,
        "fields_retained": True,
        "editor_tracking": observed,
        "messages": _messages(result),
    }


_EXTERNAL_CONN_RE = re.compile(r"\.(?:sde|ags)(?:[\\/]|$)", re.IGNORECASE)
_SDE_PATH_RE = re.compile(r"\.sde(?:[\\/]|$)", re.IGNORECASE)


def _is_sde_path(raw: str) -> bool:
    return isinstance(raw, str) and bool(_SDE_PATH_RE.search(raw.strip().strip('"')))


def _find_gdb_container(path: str) -> tuple[str, str] | None:
    current = os.path.normpath(path)
    rel_parts: list[str] = []
    while current:
        if os.path.splitext(current)[1].casefold() == ".gdb":
            rel = os.path.join(*reversed(rel_parts)) if rel_parts else ""
            return current, rel
        parent, leaf = os.path.split(current)
        if parent == current:
            break
        if leaf:
            rel_parts.append(leaf)
        current = parent
    return None


def _canonical_local_file_gdb_dataset(
    dataset_path: str,
    label: str,
    gp_output_root: str,
) -> tuple[str, str]:
    validated = validate_gp_output_path(dataset_path, label, create_parent=False)
    found = _find_gdb_container(validated)
    if found is None:
        raise RuntimeError(f"{label} 必须位于 .sde 企业地理数据库或受控 .gdb FileGDB 内")
    gdb_container, rel_inside = found
    if not rel_inside or rel_inside in {".", ".."}:
        raise RuntimeError(f"{label} 必须指向 .gdb 内的具体数据集或要素数据集，而非 .gdb 根目录")
    if _EXTERNAL_CONN_RE.search(rel_inside):
        raise RuntimeError(f"{label} 不能包含 .sde/.ags 路径段")

    gdb_real = os.path.normpath(os.path.realpath(gdb_container))
    if os.path.splitext(gdb_real)[1].casefold() != ".gdb":
        raise RuntimeError(f"{label} 规范化后的容器不是 .gdb FileGDB：{gdb_real}")
    if _EXTERNAL_CONN_RE.search(gdb_real):
        raise RuntimeError(f"{label} 规范化路径不能位于 .sde/.ags 外部连接内")
    if not path_under_root(gdb_real, gp_output_root):
        raise RuntimeError(
            f"{label} 规范化后的 .gdb 必须位于 ARCGIS_PRO_MCP_GP_OUTPUT_ROOT 内：{gp_output_root}"
        )

    canonical_dataset = os.path.normpath(os.path.join(gdb_real, rel_inside))
    if not path_under_root(canonical_dataset, gdb_real) or not path_under_root(
        canonical_dataset, gp_output_root
    ):
        raise RuntimeError(
            f"{label} 必须位于 ARCGIS_PRO_MCP_GP_OUTPUT_ROOT 内的同一 .gdb FileGDB 中"
        )
    return canonical_dataset, gdb_real


def _verify_local_gdb_workspace(arcpy: Any, gdb_real: str, label: str) -> None:
    describe = getattr(arcpy, "Describe", None)
    if not callable(describe):
        return
    try:
        ws_desc = describe(gdb_real)
    except Exception:  # noqa: BLE001
        return
    ws_type = str(getattr(ws_desc, "workspaceType", "") or "").strip()
    if ws_type and ws_type.casefold() != "localdatabase":
        raise RuntimeError(
            f"{label} 所属工作空间不是本地 FileGDB（workspaceType={ws_type!r}）"
        )


def _discover_feature_dataset_members(
    arcpy: Any,
    gdb_real: str,
    fd_path: str,
) -> list[str]:
    members: list[str] = []
    da = getattr(arcpy, "da", None)
    walk = getattr(da, "Walk", None) if da is not None else None
    if callable(walk):
        for dirpath, _dirnames, filenames in walk(fd_path) or []:
            for filename in filenames or []:
                members.append(os.path.normpath(os.path.join(str(dirpath), str(filename))))
        if members:
            return members

    list_fcs = getattr(arcpy, "ListFeatureClasses", None)
    env_mgr = getattr(arcpy, "EnvManager", None)
    if callable(list_fcs) and callable(env_mgr):
        fd_name = os.path.basename(fd_path)
        with env_mgr(workspace=gdb_real):
            names = list_fcs(feature_dataset=fd_name) or []
        for name in names:
            text = str(name).strip()
            if text:
                members.append(os.path.normpath(os.path.join(fd_path, text)))
        if members:
            return members

    describe = getattr(arcpy, "Describe", None)
    if callable(describe):
        try:
            fd_desc = describe(fd_path)
        except Exception:  # noqa: BLE001
            fd_desc = None
        children = getattr(fd_desc, "children", None) if fd_desc is not None else None
        for child in children or []:
            child_path = str(getattr(child, "catalogPath", "") or "").strip()
            if not child_path:
                child_name = str(getattr(child, "name", "") or "").strip()
                if child_name:
                    child_path = os.path.join(fd_path, child_name)
            if child_path:
                members.append(os.path.normpath(child_path))
    return members


def _expand_local_gdb_target(
    arcpy: Any,
    canonical_path: str,
    gdb_real: str,
    gp_output_root: str,
    label: str,
) -> tuple[list[str], str | None]:
    desc = arcpy.Describe(canonical_path)
    data_type = str(getattr(desc, "dataType", "") or "").strip().casefold()
    parent = os.path.normpath(os.path.dirname(canonical_path))

    fd_path: str | None = None
    if data_type == "featuredataset":
        fd_path = canonical_path
    elif os.path.normcase(parent) != os.path.normcase(gdb_real):
        fd_path = parent

    if fd_path is None:
        return [canonical_path], None

    discovered = _discover_feature_dataset_members(arcpy, gdb_real, fd_path)
    raw_members = list(discovered)
    if data_type != "featuredataset":
        if all(os.path.normcase(item) != os.path.normcase(canonical_path) for item in raw_members):
            raw_members.append(canonical_path)
    elif not raw_members:
        raise RuntimeError(f"{label} 要素数据集内未发现可验证的成员数据集：{fd_path}")

    validated_members: list[str] = []
    seen: set[str] = set()
    for member_index, member in enumerate(raw_members):
        member_canonical, member_gdb_real = _canonical_local_file_gdb_dataset(
            member,
            f"{label}.feature_dataset_member[{member_index}]",
            gp_output_root,
        )
        if os.path.normcase(member_gdb_real) != os.path.normcase(gdb_real):
            raise RuntimeError(
                f"{label} 要素数据集包含跨工作空间成员，已拒绝就地 AddGlobalIDs：{member_canonical}"
            )
        folded = os.path.normcase(member_canonical)
        if folded not in seen:
            seen.add(folded)
            validated_members.append(member_canonical)
    return validated_members, fd_path


def _add_global_ids_local_file_gdb(
    arcpy: Any,
    dataset_paths: list[str],
    *,
    confirm: bool,
    confirm_dataset_paths: list[str] | None,
) -> dict[str, Any]:
    require_allow_write()
    gp_output_root = require_gp_output_root_mandatory()
    if confirm is not True:
        raise RuntimeError(
            "本地 FileGDB 就地添加 GlobalID 必须显式设置 confirm=true"
        )
    if confirm_dataset_paths is not None:
        if not isinstance(confirm_dataset_paths, list) or confirm_dataset_paths != dataset_paths:
            raise RuntimeError("confirm_dataset_paths 必须精确回显 dataset_paths")

    canonical_targets: list[str] = []
    target_gdbs: list[str] = []
    for index, value in enumerate(dataset_paths):
        canonical, gdb_real = _canonical_local_file_gdb_dataset(
            value,
            f"dataset_paths[{index}]",
            gp_output_root,
        )
        canonical_targets.append(canonical)
        target_gdbs.append(gdb_real)

    if len({os.path.normcase(value) for value in canonical_targets}) != len(canonical_targets):
        raise RuntimeError("dataset_paths 不能包含重复路径")

    verified_gdbs: set[str] = set()
    expanded_paths: list[str] = []
    expanded_seen: set[str] = set()
    feature_datasets: list[str] = []
    for index, (target_path, gdb_real) in enumerate(
        zip(canonical_targets, target_gdbs, strict=True)
    ):
        gdb_key = os.path.normcase(gdb_real)
        if gdb_key not in verified_gdbs:
            _verify_local_gdb_workspace(arcpy, gdb_real, f"dataset_paths[{index}]")
            verified_gdbs.add(gdb_key)
        _require_exists(arcpy, target_path, f"dataset_paths[{index}]")
        members, fd_path = _expand_local_gdb_target(
            arcpy,
            target_path,
            gdb_real,
            gp_output_root,
            f"dataset_paths[{index}]",
        )
        if fd_path and all(
            os.path.normcase(existing_fd) != os.path.normcase(fd_path)
            for existing_fd in feature_datasets
        ):
            feature_datasets.append(fd_path)
        for member in members:
            member_key = os.path.normcase(member)
            if member_key not in expanded_seen:
                expanded_seen.add(member_key)
                expanded_paths.append(member)

    pending: list[str] = []
    existing: dict[str, str] = {}
    for path in expanded_paths:
        _require_exists(arcpy, path, "dataset_path")
        _require_schema_lock(arcpy, path)
        field = _global_id_field(arcpy, path)
        if field:
            existing[path] = field
        else:
            pending.append(path)

    result = None
    if pending:
        result = _management_tool(arcpy, "AddGlobalIDs")(
            pending[0] if len(pending) == 1 else pending
        )

    fields: dict[str, str] = dict(existing)
    for path in pending:
        field = _global_id_field(arcpy, path)
        if not field:
            raise RuntimeError(
                "AddGlobalIDs 已返回但无法验证 GlobalID 字段；不要自动重试"
            )
        fields[path] = field

    response: dict[str, Any] = {
        "storage_scope": "local_file_gdb",
        "dataset_paths": canonical_targets,
        "changed": bool(pending),
        "updated_count": len(pending),
        "already_present_count": len(existing),
        "global_id_fields": [
            {"dataset_path": path, "field_name": fields[path]} for path in expanded_paths
        ],
        "messages": _messages(result) if result is not None else [],
    }
    if feature_datasets:
        response["feature_datasets"] = feature_datasets
        response["expanded_dataset_paths"] = expanded_paths
    return response


def add_global_ids(
    arcpy: Any,
    dataset_paths: list[str],
    *,
    confirm: bool = False,
    confirm_dataset_paths: list[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(dataset_paths, list) or not dataset_paths or len(dataset_paths) > 50:
        raise RuntimeError("dataset_paths 必须为包含 1 到 50 个路径的数组")
    for index, value in enumerate(dataset_paths):
        if not isinstance(value, str) or not value.strip():
            raise RuntimeError(f"dataset_paths[{index}] 必须为非空路径字符串")

    sde_flags = [_is_sde_path(value) for value in dataset_paths]
    if any(sde_flags) and not all(sde_flags):
        raise RuntimeError("dataset_paths 不能混用 .sde 企业地理数据库与本地 FileGDB 路径")

    if not all(sde_flags):
        return _add_global_ids_local_file_gdb(
            arcpy,
            dataset_paths,
            confirm=confirm,
            confirm_dataset_paths=confirm_dataset_paths,
        )

    require_allow_enterprise_write()
    paths = [_enterprise_dataset(value, f"dataset_paths[{index}]") for index, value in enumerate(dataset_paths)]
    if len({value.casefold() for value in paths}) != len(paths):
        raise RuntimeError("dataset_paths 不能包含重复路径")
    pending: list[str] = []
    existing: dict[str, str] = {}
    for path in paths:
        _require_exists(arcpy, path, "dataset_path")
        _require_schema_lock(arcpy, path)
        field = _global_id_field(arcpy, path)
        if field:
            existing[path] = field
        else:
            pending.append(path)
    result = None
    if pending:
        result = _management_tool(arcpy, "AddGlobalIDs")(
            pending[0] if len(pending) == 1 else pending
        )
    fields: dict[str, str] = dict(existing)
    for path in pending:
        field = _global_id_field(arcpy, path)
        if not field:
            raise RuntimeError(
                "AddGlobalIDs 已返回但无法验证 GlobalID 字段；不要自动重试"
            )
        fields[path] = field
    return {
        "storage_scope": "enterprise_sde",
        "dataset_paths": paths,
        "changed": bool(pending),
        "updated_count": len(pending),
        "already_present_count": len(existing),
        "global_id_fields": [
            {"dataset_path": path, "field_name": fields[path]} for path in paths
        ],
        "messages": _messages(result) if result is not None else [],
    }
