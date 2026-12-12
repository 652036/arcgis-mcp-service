"""MCP tools facade and runtime orchestrator for ArcGIS Pro via arcpy.mp."""

from __future__ import annotations

import gc  # noqa: F401
import hashlib  # noqa: F401
import importlib
import inspect
import json
import os
import re  # noqa: F401
import sys
import threading
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import Any

from mcp.server.fastmcp import FastMCP

from arcgis_pro_mcp import tool_protocol
from arcgis_pro_mcp._gp_common import _ARCPY_EXEC_LOCK, arcpy_execution_lock  # noqa: F401
from arcgis_pro_mcp.arcade import validate_safe_arcade_expression  # noqa: F401
from arcgis_pro_mcp.paths import (  # noqa: F401
    cim_write_allowed,
    destructive_allowed,
    enterprise_write_allowed,
    inline_db_password_allowed,
    is_current_project_token,
    normalize_path,
    project_roots,
    public_share_allowed,
    publish_allowed,
    publish_overwrite_allowed,
    require_allow_cim_write,
    require_allow_destructive,
    require_allow_write,
    validate_input_path_optional,
    validate_new_output_in_export_root,
    validate_output_name,
    validate_project_path,
    writes_allowed,
)
from arcgis_pro_mcp.redaction import redact_sensitive as _redact_sensitive  # noqa: F401
from arcgis_pro_mcp.redaction import redact_text_values as _redact_text_values
from arcgis_pro_mcp.redaction import safe_error as _safe_error

_LAZY_BACKEND_MODULES: frozenset[str] = frozenset(
    {
        "analysis_quality",
        "cartography",
        "charts",
        "da_read",
        "da_write",
        "data_integrity",
        "dataset_management",
        "editing",
        "enterprise_gdb",
        "geocoding",
        "gp_allowlist",
        "gp_analysis",
        "gp_convert",
        "gp_create",
        "gp_generic",
        "gp_network",
        "gp_raster",
        "gp_schema",
        "gp_stats",
        "gp_write",
        "lidar",
        "live_analysis",
        "metadata",
        "network_analysis",
        "project_catalog",
        "project_io",
        "publishing",
        "raster_advanced",
        "raster_checked",
        "raster_runtime",
        "schema_maintenance",
        "sdk_bridge",
        "session_refs",
        "spatial_modeling",
        "symbology",
        "utility_network",
        "workspace_listing",
    }
)


_LAZY_SERVER_EXPORTS: dict[str, tuple[str, str]] = {
    "_detach_selected_window": ("window", "core_window"),
    "_selection_state": ("window", "core_window"),
    "_layer_position": ("project", "project_map"),
    "_project_item": ("project", "project_map"),
    "_project_data_source": ("project", "project_map"),
    "_clamp_dpi": ("cartography", "cartography_publishing"),
    "_find_layout_text_element": ("cartography", "cartography_publishing"),
    "_symbology_template_path": ("cartography", "cartography_publishing"),
    "_publishing_arcpy": ("cartography", "cartography_publishing"),
    "_chart_member": ("cartography", "cartography_publishing"),
    "_sdk_edit_command": ("enterprise", "enterprise_utility_sdk"),
    "_utility_network_source": ("enterprise", "enterprise_utility_sdk"),
}
_LAZY_LOAD_LOCK = threading.RLock()


def _load_unloaded_tool_domain(domain_key: str) -> bool:
    with _LAZY_LOAD_LOCK:
        module_name = _UNLOADED_TOOL_DOMAINS.pop(domain_key, None)
        if module_name is None:
            return False
        try:
            from arcgis_pro_mcp.tools import load_domain_exports

            load_domain_exports(sys.modules[__name__], domain_key, module_name)
        except Exception:
            _UNLOADED_TOOL_DOMAINS[domain_key] = module_name
            raise
        return True


def __getattr__(name: str) -> Any:
    if name in _LAZY_BACKEND_MODULES:
        mod = importlib.import_module(f"arcgis_pro_mcp.{name}")
        globals()[name] = mod
        return mod
    export_target = _LAZY_SERVER_EXPORTS.get(name)
    if export_target is not None:
        _load_unloaded_tool_domain(export_target[0])
        if name in globals():
            return globals()[name]
    if name.startswith("arcgis_pro_") and _UNLOADED_TOOL_DOMAINS:
        for domain_key in list(_UNLOADED_TOOL_DOMAINS):
            _load_unloaded_tool_domain(domain_key)
            if name in globals():
                return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _LAZY_BACKEND_MODULES | set(_LAZY_SERVER_EXPORTS))

_DB_INSTANCE_ALLOWLIST_ENV = "ARCGIS_PRO_MCP_DB_INSTANCE_ALLOWLIST"
_DB_USERNAME_ENV = "ARCGIS_PRO_MCP_DB_USERNAME"
_DB_PASSWORD_ENV = "ARCGIS_PRO_MCP_DB_PASSWORD"
_DB_PLATFORMS = frozenset({"DAMENG", "DB2", "ORACLE", "POSTGRESQL", "SAP HANA", "SQL_SERVER", "TERADATA"})
_SELECTION_TYPES = frozenset({"NEW_SELECTION", "ADD_TO_SELECTION", "REMOVE_FROM_SELECTION", "SUBSET_SELECTION", "SWITCH_SELECTION", "CLEAR_SELECTION"})
_PLACE_LAYER = frozenset({"BEFORE", "AFTER"})
_OVERLAP_LOCATION = frozenset(
    "INTERSECT WITHIN_A_DISTANCE WITHIN_A_DISTANCE_GEODESIC WITHIN_A_DISTANCE_3D CONTAINS "
    "COMPLETELY_CONTAINS COMPLETELY_WITHIN HAVE_THEIR_CENTER_IN SHARE_A_LINE_SEGMENT_WITH "
    "CROSSED_BY_THE_OUTLINE_OF BOUNDARY_TOUCHES ARE_IDENTICAL_TO TOUCHES OVERLAP CROSSES WITHIN".split()
)
_DISTANCE_OVERLAP = frozenset({"WITHIN_A_DISTANCE", "WITHIN_A_DISTANCE_GEODESIC", "WITHIN_A_DISTANCE_3D"})
_JOIN_TYPES = frozenset({"KEEP_ALL", "KEEP_COMMON"})
DEFAULT_MAX_PROJECT_CACHE = 16

def _json_dumps(data: Any) -> Any:
    """Redact once and return pre-redacted object inside MCP calls or indented JSON string."""
    if tool_protocol.is_in_structured_tool():
        return tool_protocol.pre_redacted_payload(_redact_text_values(data, json_compatible=True))
    return json.dumps(_redact_text_values(data), ensure_ascii=False, indent=2, default=str)

def _parse_iso_datetime(value: str, label: str) -> datetime:
    text = (value or "").strip()
    if not text:
        raise RuntimeError(f"{label} 不能为空")
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as ex:
        raise RuntimeError(f"{label} 必须为 ISO-8601 日期时间") from ex

def _window_status_fields(*, confirm_target: bool = False) -> dict[str, Any]:
    try:
        from arcgis_pro_mcp.pro_attach import host_status

        return host_status(confirm_target=confirm_target)
    except Exception as ex:  # noqa: BLE001
        return {"window_attached": False, "window_status_error": _safe_error(ex, 300)}

mcp = FastMCP(
    "arcgis-pro",
    instructions=(
        "在显式策略边界内自动化 ArcGIS Pro：绝对 .aprx 使用文件模式，"
        "aprx_path=CURRENT 使用 Pro 内 Python v4 宿主，arcgis_pro_sdk_* 使用可选原生 Add-In。"
        "先调用 environment_info、server_capabilities 和 tool_info；写入、破坏性操作、"
        "CIM、企业维护、发布及 SDK 编辑分别受独立门禁控制。输入、工程、导出和 GP 输出"
        "必须遵守各自路径根；GP 优先使用原生工具通用入口，默认开启、无需部署白名单但仅限内置审核清单；"
        "仍须遵守新输出与操作类型限制。实时宿主、租约、generation"
        "或目标变化时失败关闭，不得自动切换模式或盲目重试未知结果。真实执行须在 Windows"
        "上使用能导入 arcpy 的 ArcGIS Pro Python。"
    ),
)

def _arcpy():
    try:
        import arcpy  # type: ignore[import-untyped]
    except ImportError as e:
        raise RuntimeError(
            "未检测到 arcpy。请在已安装 ArcGIS Pro 的 Windows 上，使用 Pro 自带的 Python 启动本 MCP，"
            '例如："C:\\Program Files\\ArcGIS\\Pro\\bin\\Python\\envs\\arcgispro-py3\\python.exe" '
            "-m arcgis_pro_mcp"
        ) from e
    return arcpy

def _initial_project_cache_limit() -> int:
    raw = os.environ.get("ARCGIS_PRO_MCP_MAX_PROJECT_CACHE", "").strip()
    if not raw:
        return DEFAULT_MAX_PROJECT_CACHE
    try:
        return max(1, int(raw))
    except ValueError:
        return DEFAULT_MAX_PROJECT_CACHE

_PROJECT_CACHE_LOCK = threading.RLock()
_PROJECT_CACHE: OrderedDict[str, Any] = OrderedDict()
_PROJECT_CACHE_MAX_SIZE: int = _initial_project_cache_limit()
_CURRENT_PROJECT_CONTEXT: ContextVar[tuple[Any, str] | None] = ContextVar("arcgis_pro_current_project_context", default=None)

def configure_project_cache(max_size: int) -> int:
    global _PROJECT_CACHE_MAX_SIZE
    limit = int(max_size)
    if limit < 1:
        raise ValueError("max_size 必须为大于等于 1 的整数")
    with _PROJECT_CACHE_LOCK:
        _PROJECT_CACHE_MAX_SIZE = limit
        while len(_PROJECT_CACHE) > _PROJECT_CACHE_MAX_SIZE:
            _, evicted = _PROJECT_CACHE.popitem(last=False)
            del evicted
        return _PROJECT_CACHE_MAX_SIZE

def clear_project_cache() -> int:
    with _PROJECT_CACHE_LOCK:
        count = len(_PROJECT_CACHE)
        _PROJECT_CACHE.clear()
        return count

def project_cache_stats() -> dict[str, Any]:
    with _PROJECT_CACHE_LOCK:
        return {"size": len(_PROJECT_CACHE), "max_size": _PROJECT_CACHE_MAX_SIZE, "keys": list(_PROJECT_CACHE.keys())}

def _cache_pop_project(key: str) -> Any:
    with _PROJECT_CACHE_LOCK:
        return _PROJECT_CACHE.pop(key, None)

def _cache_keys_snapshot() -> list[str]:
    with _PROJECT_CACHE_LOCK:
        return sorted(_PROJECT_CACHE)

@contextmanager
def _bind_current_project(project: Any, path: str):
    token = _CURRENT_PROJECT_CONTEXT.set((project, path))
    try:
        yield
    finally:
        _CURRENT_PROJECT_CONTEXT.reset(token)

def _project_cache_key(aprx_path: str) -> str:
    p = aprx_path.strip().strip('"')
    return "CURRENT" if p.upper() == "CURRENT" else os.path.realpath(os.path.abspath(os.path.expanduser(p))).lower()

def _allow_unrooted_current() -> bool:
    return os.environ.get("ARCGIS_PRO_MCP_ALLOW_UNROOTED_CURRENT", "").strip().lower() in ("1", "true", "yes", "on")

def _validate_current_project_root(resolved_path: str) -> str:
    if not os.environ.get("ARCGIS_PRO_MCP_PROJECT_ROOTS", "").strip() or _allow_unrooted_current():
        return resolved_path
    candidate = str(resolved_path or "").strip().strip('"')
    if not candidate or is_current_project_token(candidate):
        raise RuntimeError(
            "已配置 ARCGIS_PRO_MCP_PROJECT_ROOTS，但 CURRENT 工程尚未保存或缺少有效 .aprx 路径；"
            "请先保存工程到受控目录，或显式设置 ARCGIS_PRO_MCP_ALLOW_UNROOTED_CURRENT=1"
        )
    return validate_project_path(candidate, "CURRENT 工程路径")

def _validate_tool_arguments(name: str, tool: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise RuntimeError(f"工具 {name!r} 参数必须是对象")
    fn = getattr(tool, "fn", None)
    if fn is None:
        raise RuntimeError(f"工具 {name!r} 缺少可执行函数")
    raw_fn = getattr(fn, "__arcgis_raw_fn__", fn)
    fn_metadata = getattr(tool, "fn_metadata", None)
    arg_model = getattr(fn_metadata, "arg_model", None)
    if arg_model is not None and hasattr(arg_model, "model_validate"):
        model_fields = getattr(arg_model, "model_fields", {})
        try:
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in inspect.signature(raw_fn).parameters.values())
        except (TypeError, ValueError):
            accepts_var_kw = False
        if not accepts_var_kw:
            unknown = sorted(set(arguments) - set(model_fields))
            if unknown:
                raise RuntimeError(f"工具 {name!r} 包含未知参数：{unknown}")
        try:
            pre_parsed = fn_metadata.pre_parse_json(arguments) if hasattr(fn_metadata, "pre_parse_json") else arguments
            validated = arg_model.model_validate(pre_parsed)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"工具 {name!r} 参数校验失败：{_safe_error(exc, 500)}") from exc
        if hasattr(validated, "model_dump_one_level"):
            return dict(validated.model_dump_one_level())
        return {field_name: getattr(validated, field_name) for field_name in model_fields}
    try:
        inspect.signature(raw_fn).bind(**arguments)
    except TypeError as exc:
        raise RuntimeError(f"工具 {name!r} 参数校验失败：{_safe_error(exc, 500)}") from exc
    return dict(arguments)

def _open_project(aprx_path: str) -> tuple[Any, Any, str]:
    from arcgis_pro_mcp.pro_attach import current_process_id

    explicit_pid = current_process_id(aprx_path)
    if explicit_pid and explicit_pid != os.getpid():
        raise RuntimeError("指定窗口的 CURRENT 调用必须通过 MCP 代理路由，不能在另一进程内直接打开")
    path = validate_project_path(aprx_path, "aprx_path")
    if is_current_project_token(path):
        bound = _CURRENT_PROJECT_CONTEXT.get()
        if bound is not None:
            _validate_current_project_root(bound[1])
            return _arcpy(), bound[0], bound[1]
        arcpy = _arcpy()
        try:
            project = arcpy.mp.ArcGISProject("CURRENT")
        except Exception as ex:  # noqa: BLE001
            raise RuntimeError(
                "无法接入 ArcGIS Pro 当前窗口。请先打开一个工程，然后在 Pro 的 Python 窗口运行：\n"
                f"  接入当前窗口.py\n原始错误：{_safe_error(ex, 400)}"
            ) from ex
        file_path = str(getattr(project, "filePath", None) or "CURRENT")
        _validate_current_project_root(file_path)
        return arcpy, project, file_path
    arcpy = _arcpy()
    key = _project_cache_key(path)
    with _PROJECT_CACHE_LOCK:
        project = _PROJECT_CACHE.get(key)
        if project is not None:
            _PROJECT_CACHE.move_to_end(key)
            return arcpy, project, path
    try:
        project = arcpy.mp.ArcGISProject(path)
    except Exception as ex:  # noqa: BLE001
        raise RuntimeError(f"打开工程失败：{path}；{_safe_error(ex, 500)}") from ex
    with _PROJECT_CACHE_LOCK:
        existing = _PROJECT_CACHE.get(key)
        if existing is not None:
            _PROJECT_CACHE.move_to_end(key)
            return arcpy, existing, path
        _PROJECT_CACHE[key] = project
        _PROJECT_CACHE.move_to_end(key)
        while len(_PROJECT_CACHE) > _PROJECT_CACHE_MAX_SIZE:
            _, evicted = _PROJECT_CACHE.popitem(last=False)
            del evicted
    return arcpy, project, path

def _delete_project_item(project: Any, item: Any) -> None:
    if not hasattr(project, "deleteItem"):
        raise RuntimeError("当前 ArcGISProject 不支持 deleteItem，无法删除地图或布局")
    project.deleteItem(item)

_WORKSPACE_FACTORY_MAP = {
    "FILEGDB_WORKSPACE": "File Geodatabase",
    "SHAPEFILE_WORKSPACE": "Shape File",
    "RASTER_WORKSPACE": "Raster",
    "OLEDB_WORKSPACE": "OLE DB",
    "SDE_WORKSPACE": "SDE",
}

def _replace_layer_data_source(lyr: Any, workspace_path: str, dataset_name: str, workspace_type: str, validate: bool) -> None:
    if hasattr(lyr, "updateConnectionProperties"):
        old_cp = lyr.connectionProperties
        if isinstance(old_cp, dict):
            new_cp = dict(old_cp)
            info = new_cp.get("connection_info")
            if isinstance(info, dict):
                new_cp["connection_info"] = {**info, "database": workspace_path}
            if dataset_name:
                new_cp["dataset"] = dataset_name
            if workspace_type:
                new_cp["workspace_factory"] = _WORKSPACE_FACTORY_MAP.get(workspace_type.upper(), workspace_type)
            lyr.updateConnectionProperties(old_cp, new_cp, validate)
            return
        lyr.updateConnectionProperties(str(old_cp), workspace_path)
        return
    if hasattr(lyr, "replaceDataSource"):
        lyr.replaceDataSource(workspace_path, workspace_type, dataset_name, validate)
        return
    raise RuntimeError("当前 Layer 不支持 updateConnectionProperties/replaceDataSource")

def _set_mapframe_extent(mf: Any, ext: Any) -> None:
    cam = getattr(mf, "camera", None)
    if cam is not None and hasattr(cam, "setExtent"):
        cam.setExtent(ext)
        return
    raise RuntimeError("当前 MapFrame 不支持官方 camera.setExtent API")

def _mapframe_extent(mf: Any) -> Any:
    cam = getattr(mf, "camera", None)
    return cam.getExtent() if cam is not None and hasattr(cam, "getExtent") else None

def _raise_not_found(label: str, value: str, available: list[str]) -> None:
    preview = ", ".join(available[:20]) + (", ..." if len(available) > 20 else "")
    raise RuntimeError(f"未找到 {label}：{value!r}" + (f"；可选值：{preview}" if preview else ""))

def _object_uri(value: Any) -> str | None:
    for attr in ("URI", "uri"):
        if uri := getattr(value, attr, None):
            return str(uri)
    return None

def _object_choice(value: Any) -> str:
    name = str(getattr(value, "name", value))
    details = [str(item) for item in (getattr(value, "longName", None), _object_uri(value)) if item and str(item) != name]
    return f"{name} ({' | '.join(details)})" if details else name

def _select_named_object(label: str, requested: str, values: list[Any], *, allow_long_name: bool = False) -> Any:
    identity_matches = [v for v in values if _object_uri(v) == requested]
    if allow_long_name:
        for v in values:
            if getattr(v, "longName", None) == requested and not any(v is e for e in identity_matches):
                identity_matches.append(v)
    if len(identity_matches) == 1:
        return identity_matches[0]
    if len(identity_matches) > 1:
        raise RuntimeError(f"{label} 标识不唯一：{requested!r}")
    name_matches = [v for v in values if getattr(v, "name", None) == requested]
    if len(name_matches) == 1:
        return name_matches[0]
    if len(name_matches) > 1:
        choices = ", ".join(_object_choice(v) for v in name_matches[:20])
        raise RuntimeError(f"{label} 名称不唯一：{requested!r}；请使用精确 longName/URI。候选：{choices}")
    _raise_not_found(label, requested, [_object_choice(v) for v in values])

def _get_map(project: Any, map_name: str) -> Any:
    return _select_named_object("map", map_name, list(project.listMaps()))

def _get_layout(project: Any, layout_name: str) -> Any:
    return _select_named_object("layout", layout_name, list(project.listLayouts()))

def _get_report(project: Any, report_name: str) -> Any:
    if not hasattr(project, "listReports"):
        raise RuntimeError("当前 ArcGISProject 不支持 reports")
    return _select_named_object("report", report_name, list(project.listReports()))

def _get_mapframe(layout: Any, mapframe_name: str) -> Any:
    return _select_named_object("map frame", mapframe_name, list(layout.listElements("MAPFRAME_ELEMENT")))

def _find_layer(map_obj: Any, layer_name: str) -> Any:
    return _select_named_object("layer", layer_name, list(map_obj.listLayers()), allow_long_name=True)

def _get_table(map_obj: Any, table_name: str) -> Any:
    if not hasattr(map_obj, "listTables"):
        raise RuntimeError("当前 Map 不支持 listTables")
    return _select_named_object("table", table_name, list(map_obj.listTables()))

def _strict_member_type(member_type: str, allowed: set[str]) -> str:
    kind = str(member_type or "").strip().upper()
    if kind not in allowed:
        raise RuntimeError(f"member_type 须为 {sorted(allowed)}")
    return kind

def _get_map_member(project: Any, map_name: str, member_name: str, member_type: str) -> tuple[Any, Any]:
    map_obj = _get_map(project, map_name)
    if member_type == "LAYER":
        return map_obj, _find_layer(map_obj, member_name)
    if member_type == "TABLE":
        return map_obj, _get_table(map_obj, member_name)
    raise RuntimeError("member_type 必须先校验为 LAYER 或 TABLE")

class _ScopedWebLayerSharingSource:
    def __init__(self, map_obj: Any, member: Any) -> None:
        self._map, self._member = map_obj, member

    def getWebLayerSharingDraft(self, server_type: str, service_type: str, service_name: str) -> Any:
        factory = getattr(self._map, "getWebLayerSharingDraft", None)
        if not callable(factory):
            raise RuntimeError("当前 Map 不支持 getWebLayerSharingDraft")
        return factory(server_type, service_type, service_name, [self._member])

def _get_style_item(project: Any, style: str, category: str, style_name: str) -> Any | None:
    if not style_name.strip():
        return None
    if not hasattr(project, "listStyleItems"):
        raise RuntimeError("当前 ArcGISProject 不支持 listStyleItems")
    sv, cv = style.strip(), category.strip()
    if not sv or not cv:
        raise RuntimeError("使用 style_name 时必须同时提供 style 和 style_category")
    return _select_named_object("style item", style_name.strip(), list(project.listStyleItems(sv, cv, style_name.strip())))

def _layer_selection_set(layer: Any) -> set[Any]:
    getter = getattr(layer, "getSelectionSet", None)
    if not callable(getter):
        raise RuntimeError("当前图层不支持 getSelectionSet，无法验证选择结果")
    try:
        return set(getter() or ())
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"读取图层选择集失败：{_safe_error(exc, 300)}") from exc

def _result_count(result: Any, output_index: int) -> int | None:
    try:
        value = result.getOutput(output_index)
        return None if value is None or str(value).strip() == "" else int(str(value).strip())
    except Exception:  # noqa: BLE001
        return None

def _verify_selection_result(layer: Any, result: Any, *, count_output_index: int) -> tuple[int, int | None]:
    selected_count = len(_layer_selection_set(layer))
    result_count = _result_count(result, count_output_index)
    if result_count is not None and result_count != selected_count:
        raise RuntimeError(
            f"ArcPy 返回的选择计数与图层实际选择集不一致，拒绝报告成功：result_count={result_count}, selected_count={selected_count}。"
            "请先重新读取图层状态，不要自动重试写操作"
        )
    return selected_count, result_count

def _refresh_layer_after_window_change(arcpy: Any, aprx_path: str, layer: Any) -> bool:
    if not is_current_project_token(aprx_path):
        return False
    refresh = getattr(arcpy, "RefreshLayer", None)
    layer_name = str(getattr(layer, "name", "")).strip()
    if not callable(refresh) or not layer_name:
        return False
    try:
        refresh(layer_name)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            f"选择已应用并验证，但 ArcGIS Pro 图层刷新失败；结果可能已经生效，请先检查窗口状态，不要自动重试：{_safe_error(exc, 300)}"
        ) from exc
    return True

@contextmanager
def _workspace_ctx(arcpy: Any, workspace_path: str):
    with arcpy_execution_lock():
        old = arcpy.env.workspace
        arcpy.env.workspace = workspace_path
        try:
            yield
        finally:
            arcpy.env.workspace = old

def _sanitize_wild_card(wild_card: str, max_len: int = 120) -> str:
    wc = wild_card.strip()
    if len(wc) > max_len:
        raise RuntimeError("wild_card 过长")
    return wc or "*"

def _list_workspace_datasets(arcpy: Any, workspace_path: str, dataset_type: str = "", wild_card: str = "*", max_items: int = 200) -> list[str]:
    cap = max(1, min(int(max_items), 2000))
    wc = _sanitize_wild_card(wild_card)
    with _workspace_ctx(arcpy, workspace_path):
        names = arcpy.ListDatasets(wc, dataset_type.strip() or "") or []
    return [str(n) for n in names[:cap]]

def _list_workspace_domains(arcpy: Any, workspace_path: str, max_items: int = 200) -> list[dict[str, Any]]:
    cap = max(1, min(int(max_items), 2000))
    list_domains = getattr(getattr(arcpy, "da", None), "ListDomains", None) or getattr(arcpy, "ListDomains", None)
    if list_domains is None:
        raise RuntimeError("当前 arcpy 版本不支持 ListDomains")
    rows: list[dict[str, Any]] = []
    for dom in (list_domains(workspace_path) or [])[:cap]:
        row: dict[str, Any] = {}
        for attr in ("name", "domainType", "fieldType", "splitPolicy", "mergePolicy", "description", "owner"):
            try:
                if (v := getattr(dom, attr, None)) is not None:
                    row[attr] = v
            except Exception:  # noqa: BLE001
                pass
        try:
            if coded := getattr(dom, "codedValues", None):
                row["coded_values"] = coded
        except Exception:  # noqa: BLE001
            pass
        rows.append(row)
    return rows

def _validate_view_name(name: str, label: str) -> str:
    out = (name or "").strip()
    if not out:
        raise RuntimeError(f"{label} cannot be empty")
    if len(out) > 128:
        raise RuntimeError(f"{label} too long")
    if any(ch in out for ch in ("\r", "\n", ";", "\\", "/")):
        raise RuntimeError(f"{label} contains invalid characters")
    return out

def _spatial_ref_dict(sr: Any) -> dict[str, Any] | None:
    if sr is None:
        return None
    out: dict[str, Any] = {}
    for key, fn in (("name", lambda: sr.name), ("factory_code", lambda: int(sr.factoryCode)), ("type", lambda: sr.type)):
        try:
            out[key] = fn()
        except Exception:  # noqa: BLE001
            pass
    try:
        if wkt := sr.exportToString():
            out["wkt"] = wkt[:2000]
    except Exception:  # noqa: BLE001
        pass
    return out or None

def _extent_dict(ext: Any) -> dict[str, Any]:
    d: dict[str, Any] = {}
    for key in ("XMin", "YMin", "XMax", "YMax", "ZMin", "ZMax", "MMin", "MMax"):
        try:
            if (v := getattr(ext, key, None)) is not None:
                d[key.lower()] = float(v)
        except Exception:  # noqa: BLE001
            pass
    try:
        d["spatial_reference"] = _spatial_ref_dict(ext.spatialReference)
    except Exception:  # noqa: BLE001
        pass
    return d

def _camera_dict(camera: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for attr in ("scale", "heading", "pitch", "roll", "mode"):
        try:
            if (v := getattr(camera, attr, None)) is not None:
                out[attr] = float(v) if attr != "mode" else str(v)
        except Exception:  # noqa: BLE001
            pass
    try:
        if hasattr(camera, "getExtent"):
            out["extent"] = _extent_dict(camera.getExtent())
    except Exception as ex:  # noqa: BLE001
        out["extent_error"] = _safe_error(ex, 300)
    return out

def _require_current_window(aprx_path: str) -> None:
    if not is_current_project_token(aprx_path):
        raise RuntimeError("此工具只控制 ArcGIS Pro 当前窗口，请传 aprx_path=CURRENT；绝对 .aprx 路径没有可控制的活动视图")

def _active_view_payload(project: Any, path: str) -> dict[str, Any]:
    view = getattr(project, "activeView", None)
    active_map = getattr(project, "activeMap", None)
    out: dict[str, Any] = {
        "aprx_path": path,
        "project_is_read_only": bool(getattr(project, "isReadOnly", False)),
        "active_map_name": getattr(active_map, "name", None) if active_map is not None else None,
        "active_view": None,
    }
    if view is None:
        return out
    details: dict[str, Any] = {"python_type": type(view).__name__, "name": getattr(view, "name", None)}
    view_map, camera = getattr(view, "map", None), getattr(view, "camera", None)
    if view_map is not None and camera is not None:
        details.update({"type": "MAP_VIEW", "map_name": getattr(view_map, "name", None), "camera": _camera_dict(camera)})
    else:
        details["type"] = "LAYOUT_VIEW" if hasattr(view, "listElements") else type(view).__name__.upper()
    out["active_view"] = details
    return out

def _active_map_view(project: Any) -> tuple[Any, Any]:
    view = getattr(project, "activeView", None)
    view_map = getattr(view, "map", None) if view is not None else None
    if view is None or view_map is None or getattr(view, "camera", None) is None:
        raise RuntimeError("当前焦点不是地图视图。请先激活地图标签页，或调用 arcgis_pro_open_map_view")
    return view, view_map

def _describe_summary(arcpy: Any, dataset_path: str) -> dict[str, Any]:
    dobj = arcpy.Describe(dataset_path)
    out: dict[str, Any] = {}
    for attr in ("name", "baseName", "catalogPath", "path", "file", "dataType", "category", "workspacePath", "shapeType", "hasSpatialIndex", "hasM", "hasZ", "length", "areaFieldName", "geometryType"):
        try:
            v = getattr(dobj, attr, None)
            if v is not None and not callable(v):
                out[attr] = v if isinstance(v, (str, int, float, bool)) else str(v)[:1000]
        except Exception:  # noqa: BLE001
            pass
    for key, fn in (("extent", lambda: _extent_dict(dobj.extent)), ("spatial_reference", lambda: _spatial_ref_dict(dobj.spatialReference))):
        try:
            out[key] = fn()
        except Exception:  # noqa: BLE001
            pass
    return out

_ACTIVE_TOOL_PROFILE: str = "full"
_AVAILABLE_TOOL_PROFILES: list[str] = []
_TOOL_DOMAINS: dict[str, str] = {}
_UNLOADED_TOOL_DOMAINS: dict[str, str] = {}

def _register_server_tools(profile: str | None = None) -> dict[str, Any]:
    from arcgis_pro_mcp.tools import register_tools

    return register_tools(mcp, sys.modules[__name__], profile=profile)

_register_server_tools()
