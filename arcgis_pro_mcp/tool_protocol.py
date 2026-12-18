"""MCP discovery metadata, fast schema compilation, and structured-result adaptation."""
from __future__ import annotations

import inspect
import json
import math
import re
import types
import typing
from contextlib import suppress
from contextvars import ContextVar
from functools import lru_cache, partial, wraps
from typing import Any

import anyio
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from arcgis_pro_mcp._tool_catalog import (
    TOOL_DESCRIPTIONS,
    describe_parameter,
)
from arcgis_pro_mcp.redaction import redact_text, redact_text_values, safe_error

_LARGE_RESULT_TEXT_BYTES = 16 * 1024
_TOOL_INFO_DEFAULT_LIMIT = 50
_TOOL_INFO_MAX_LIMIT = 200

_IN_STRUCTURED_TOOL: ContextVar[bool] = ContextVar('arcgis_pro_in_structured_tool', default=False)
_SHARED_OUTPUT_MODEL: Any = None
try:
    from mcp.server.fastmcp.tools.base import Tool as _FAST_MCP_TOOL
except Exception:
    _FAST_MCP_TOOL = None

class _JsonNativePreRedactedDict(dict[str, Any]):
    __slots__ = ()


class _PreRedactedPayload:
    __slots__ = ('value', 'json_native')

    def __init__(self, value: Any, *, json_native: bool = False) -> None:
        self.value = value
        self.json_native = bool(json_native)


def _is_json_native(value: Any) -> bool:
    t = type(value)
    if value is None or t is str or t is int or t is bool:
        return True
    if t is float:
        return math.isfinite(value)
    if t is list:
        return all(_is_json_native(item) for item in value)
    if t is dict or t is _JsonNativePreRedactedDict:
        return all(type(k) is str and _is_json_native(v) for k, v in value.items())
    return False


def is_in_structured_tool() -> bool:
    return _IN_STRUCTURED_TOOL.get()

def pre_redacted_payload(value: Any, *, json_native: bool = False) -> _PreRedactedPayload:
    return _PreRedactedPayload(value, json_native=json_native)
_ACTION_LABELS: dict[str, str] = {'add': '添加', 'alter': '修改', 'apply': '应用', 'check': '检查', 'clear': '清除', 'clip': '裁剪', 'close': '关闭', 'copy': '复制', 'create': '创建', 'delete': '删除', 'describe': '描述', 'detach': '断开', 'distinct': '读取唯一值', 'duplicate': '复制', 'enable': '启用', 'environment': '读取环境', 'exists': '检查存在性', 'export': '导出', 'get': '读取', 'import': '导入', 'insert': '插入', 'list': '列出', 'make': '创建', 'move': '移动', 'open': '打开', 'pan': '平移', 'properties': '读取属性', 'query': '查询', 'refresh': '刷新', 'release': '释放', 'reload': '重新加载', 'remove': '移除', 'rename': '重命名', 'repair': '修复', 'run': '运行', 'save': '保存', 'select': '选择', 'set': '设置', 'solve': '求解', 'stage': '暂存', 'status': '读取状态', 'summary': '读取摘要', 'submit': '提交', 'toggle': '切换', 'truncate': '清空', 'update': '更新', 'validate': '验证', 'verify': '核验', 'wait': '等待', 'zoom': '缩放'}
_OBJECT_LABELS: dict[str, str] = {'active_view': '活动视图', 'bookmark': '书签', 'bookmarks': '书签', 'capabilities': '服务能力', 'chart': '图表', 'cim': 'CIM 定义', 'dataset': '数据集', 'domain': '属性域', 'environment': '地理处理环境', 'extension': '扩展许可', 'feature': '要素', 'features': '要素', 'field': '字段', 'fields': '字段', 'job': '任务', 'label': '标注', 'layer': '图层', 'layout': '布局', 'map': '地图', 'mapframe': '地图框', 'map_series': '地图系列', 'metadata': '元数据', 'portal': 'Portal', 'project': '工程', 'raster': '栅格', 'report': '报表', 'selection': '选择集', 'service': '服务', 'subtype': '子类型', 'table': '表', 'time': '时间范围', 'tool': '工具', 'topology': '拓扑', 'travel_modes': '出行模式', 'view': '视图', 'workspace': '工作空间'}
_OBJECT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = tuple((re.compile(f'(?:^|_){re.escape(k)}(?:_|$)'), _OBJECT_LABELS[k]) for k in sorted(_OBJECT_LABELS, key=len, reverse=True))
_READ_ACTIONS = frozenset('active camera capabilities check connections context count describe distinct environment exists get info list properties query status summary verify wait'.split())
_KNOWN_ACTIONS = frozenset(_ACTION_LABELS) | _READ_ACTIONS

def _p(names: str) -> frozenset[str]:
    return frozenset(f'arcgis_pro_{n}' for n in names.split())
_READ_ONLY_EXACT = _p('analysis_asset_info analysis_result_status calculate_distance_band connection_repair_preflight da_table_sample dataset_schema edit_geometry_preflight edit_preflight edit_workspace_preflight map_spatial_reference mapframe_extent validate_analysis_environment')
_WRITE_EXACT = _p('export_active_view_image export_attribute_rules export_bookmarks export_chart export_contingent_values export_layout_image export_layout_pdf export_map_series_pdf export_map_to_image export_mapx export_report_pdf export_subnetwork export_topology_errors gp_check_geometry gp_count_overlapping_features gp_export_features gp_export_table gp_validate_topology paste_layer_properties save_layer_file upsert_definition_query validate_topology validate_utility_network_topology')
_DESTRUCTIVE_EXACT = _p('add_attribute_rule add_contingent_value clear_subtype_field create_field_group delete_attribute_rules gp_calculate_field gp_calculate_geometry gp_delete_field delete_field_group disable_attachments disable_editor_tracking edit_apply import_attribute_rules import_contingent_values post_version reconcile_versions release_project remove_contingent_value reload_project unregister_as_versioned edit_workspace_apply')
_NON_DESTRUCTIVE_EXACT = _p('detach_window')
_INPUT_ROOT_TOOLS = _p('import_attribute_rules import_contingent_values')
_CIM_WRITE_TOOLS = _p('set_heatmap_renderer set_label_font update_label_expression upsert_label_class')
_EXPORT_ROOT_TOOLS = _p('create_sharing_draft get_artifact_digest publish_service_definition stage_service_definition')
_DESTRUCTIVE_PARTS = ('_delete_', '_remove_', '_truncate_', '_discard_', '_detach_')
_NON_IDEMPOTENT_PARTS = ('_add_', '_append', '_copy_', '_create_', '_duplicate_', '_import_', '_insert_', '_publish', '_run_', '_solve', '_submit')
_READ_MARKERS = ('_report_sections', '_selection_count', '_selection_fids', '_spatial_autocorrelation', '_average_nearest_neighbor', '_test_schema_lock', '_relationship_classes', '_travel_modes')
_CURRENT_PARTS = ('active_view', 'window_job_', 'window_wait_', 'open_map_view', 'open_layout_view', 'open_report_view', 'open_layer_table_view', 'close_views', 'refresh_layer', 'clip_map_layers', 'current_layer_', 'current_map_', 'delete_layer_selection', 'set_active_view_camera')
_CURRENT_EXACT = _p('select_window detach_window')
_CURRENT_SDK_PREFIXES = ('arcgis_pro_sdk_context', 'arcgis_pro_sdk_set_', 'arcgis_pro_sdk_zoom_', 'arcgis_pro_sdk_refresh_', 'arcgis_pro_sdk_open_', 'arcgis_pro_sdk_create_feature', 'arcgis_pro_sdk_modify_selected_features', 'arcgis_pro_sdk_delete_selected_features')
_NO_WRITE_GATE = _p('select_window sdk_acquire_project_lease sdk_release_project_lease sdk_renew_project_lease window_job_cancel window_job_submit')
_SDK_FEATURE_EDIT_TOOLS = _p('sdk_create_feature sdk_modify_selected_features sdk_delete_selected_features')
_ENTERPRISE_WRITE_TOOLS = _p('create_version change_version reconcile_versions post_version delete_version register_as_versioned unregister_as_versioned add_index remove_index rebuild_indexes analyze_datasets enable_editor_tracking disable_editor_tracking add_global_ids validate_utility_network_topology update_subnetwork')
_GP_OUTPUT_ROOT_TOOLS = _p('gp_clip_raster_checked analysis_result_status add_feature_class_to_topology add_rule_to_topology create_db_connection create_las_dataset create_mosaic_dataset create_relationship_class create_space_time_cube create_topology curve_fit_forecast delete_relationship_class emerging_hot_spot_analysis evaluate_forecasts_by_location exponential_smoothing_forecast export_topology_errors find_point_clusters forest_based_forecast generalized_linear_regression generate_spatial_weights_matrix geocode_addresses gp_aggregate_polygons gp_analysis_select gp_aspect gp_buffer gp_central_feature gp_check_geometry gp_clip gp_clip_raster gp_cluster_outlier gp_convex_hull gp_copy_feature_class gp_copy_features gp_count_overlapping_features gp_create_feature_class gp_create_feature_dataset gp_create_file_gdb gp_create_random_points gp_create_table gp_directional_distribution gp_dissolve gp_eliminate gp_erase gp_excel_to_table gp_export_features gp_export_table gp_extract_by_attributes gp_extract_by_mask gp_feature_class_to_shapefile gp_feature_to_line gp_feature_to_point gp_feature_to_raster gp_features_to_json gp_forest gp_frequency gp_generate_near_table gp_generate_tessellation gp_gwr gp_hillshade gp_hot_spots gp_identity gp_idw gp_import_csv_to_table gp_intersect gp_json_to_features gp_kernel_density gp_kml_to_layer gp_kriging gp_mean_center gp_merge gp_minimum_bounding_geometry gp_mosaic_to_new_raster gp_multi_distance_spatial_clustering gp_multipart_to_singlepart gp_multiple_ring_buffer gp_nibble gp_optimized_hot_spots gp_ordinary_least_squares gp_point_density gp_points_to_line gp_polygon_to_line gp_polygon_to_raster gp_project gp_project_raster gp_raster_calculator gp_raster_to_polygon gp_reclassify gp_resample gp_slope gp_spatial_join gp_split_by_attributes gp_statistics gp_symmetrical_difference gp_table_select gp_table_to_excel gp_table_to_table gp_topo_to_raster gp_union gp_xy_table_to_point gp_zonal_statistics_as_table multivariate_clustering network_solve_closest_facility network_solve_od_cost_matrix network_solve_route network_solve_service_area raster_basin raster_cell_statistics raster_con raster_copy raster_distance_accumulation raster_euclidean_distance raster_fill raster_flow_accumulation raster_flow_direction raster_focal_statistics raster_optimal_path_as_line raster_set_null raster_snap_pour_point raster_stream_order raster_stream_to_feature raster_watershed remove_feature_class_from_topology remove_rule_from_topology reverse_geocode spatially_constrained_multivariate_clustering time_series_clustering validate_topology verify_output_dataset')
_CONDITIONAL_GATES: dict[str, tuple[tuple[str, str], ...]] = {'arcgis_pro_update_subnetwork': (('all_subnetworks=true', 'ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE'),), 'arcgis_pro_create_las_dataset': (('create_las_prj=ALL_FILES', 'ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE'),), 'arcgis_pro_calculate_las_statistics': (('calculation_type=OVERWRITE_EXISTING_STATS', 'ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE'), ('out_report is provided', 'ARCGIS_PRO_MCP_EXPORT_ROOT')), 'arcgis_pro_import_document': (('log_files=true', 'ARCGIS_PRO_MCP_EXPORT_ROOT'),), 'arcgis_pro_reconcile_versions': (('out_log_path is provided', 'ARCGIS_PRO_MCP_EXPORT_ROOT'),), 'arcgis_pro_post_version': (('out_log_path is provided', 'ARCGIS_PRO_MCP_EXPORT_ROOT'),), 'arcgis_pro_add_rasters_to_mosaic_dataset': (('duplicate_items_action=OVERWRITE_DUPLICATES', 'ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE'),), 'arcgis_pro_create_db_connection': (('authentication=DATABASE_AUTH and username is omitted', 'ARCGIS_PRO_MCP_DB_USERNAME'), ('authentication=DATABASE_AUTH and password is omitted', 'ARCGIS_PRO_MCP_DB_PASSWORD'), ('password is provided inline', 'ARCGIS_PRO_MCP_ALLOW_INLINE_DB_PASSWORD')), 'arcgis_pro_raster_build_pyramids': (('pyramid_level=0', 'ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE'),), 'arcgis_pro_network_solve_route': (('overwrite=true', 'ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE'),), 'arcgis_pro_edit_apply': (('operations contains delete', 'ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE'),), 'arcgis_pro_edit_workspace_apply': (('operations contains delete', 'ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE'),), 'arcgis_pro_export_mapx': (('output exists and overwrite=true', 'ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE'),), 'arcgis_pro_save_layer_file': (('output exists and overwrite=true', 'ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE'),)}

def _action(name: str) -> str:
    tokens = [p for p in name.removeprefix('arcgis_pro_').split('_') if p]
    if tokens and tokens[0] in {'da', 'gp', 'na'}:
        tokens = tokens[1:]
    for token in tokens:
        if token in _KNOWN_ACTIONS:
            return token
    return tokens[0] if tokens else 'run'

def _object_text(name: str) -> str:
    short = name.removeprefix('arcgis_pro_')
    for pattern, label in _OBJECT_PATTERNS:
        if pattern.search(short):
            return label
    words = short.replace('_', ' ')
    return words if words else '操作'

@lru_cache(maxsize=1024)
def generated_description(name: str) -> str:
    act = _action(name)
    action = _ACTION_LABELS.get(act, act.replace('_', ' '))
    return f'ArcGIS Pro：{action}{_object_text(name)}。返回可验证的结构化结果；写入和路径限制以服务能力为准。'

@lru_cache(maxsize=1024)
def _tool_policy_cached(name: str) -> tuple[bool, bool, bool, bool, bool, bool, tuple[str, ...], tuple[tuple[str, str], ...]]:
    short_padded = f"_{name.removeprefix('arcgis_pro_')}_"
    read_only = False if name in _WRITE_EXACT else True if name in _READ_ONLY_EXACT or _action(name) in _READ_ACTIONS else any(m in name for m in _READ_MARKERS)
    destructive = False if name in _NON_DESTRUCTIVE_EXACT else name in _DESTRUCTIVE_EXACT or any(p in short_padded for p in _DESTRUCTIVE_PARTS)
    idempotent = True if read_only else not any(p in short_padded for p in _NON_IDEMPOTENT_PARTS)
    open_world = any(p in name for p in ('portal', 'publish', 'sharing')) or name in {'arcgis_pro_create_db_connection', 'arcgis_pro_stage_service_definition'}
    requires_current = any(p in name for p in _CURRENT_PARTS) or name in _CURRENT_EXACT or name.startswith(_CURRENT_SDK_PREFIXES)
    requires_sdk_bridge = name.startswith('arcgis_pro_sdk_') and name != 'arcgis_pro_sdk_bridge_status'
    gates: list[str] = []
    skip_write = name in _NO_WRITE_GATE or (('_export_' in name or name == 'arcgis_pro_save_layer_file') and name not in _WRITE_EXACT)
    if not read_only and (not skip_write):
        gates.append('ARCGIS_PRO_MCP_ALLOW_WRITE')
    if destructive:
        gates.append('ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE')
    if '_publish' in name or '_sharing' in name or name == 'arcgis_pro_stage_service_definition':
        gates.append('ARCGIS_PRO_MCP_ALLOW_PUBLISH')
    if '_cim' in name or name in _CIM_WRITE_TOOLS:
        gates.append('ARCGIS_PRO_MCP_ALLOW_CIM_WRITE')
    if '_export' in name or name in _EXPORT_ROOT_TOOLS or name in {'arcgis_pro_save_layer_file', 'arcgis_pro_save_project_copy'}:
        gates.append('ARCGIS_PRO_MCP_EXPORT_ROOT')
    if name == 'arcgis_pro_sdk_gp_job_submit':
        gates.extend(('ARCGIS_PRO_MCP_SDK_GP_ALLOWLIST', 'ARCGIS_PRO_MCP_SDK_GP_ENV_ALLOWLIST', 'ARCGIS_PRO_MCP_GP_OUTPUT_ROOT'))
    if name == 'arcgis_pro_gp_run_tool':
        gates.extend(('ARCGIS_PRO_MCP_ENABLE_GENERIC_GP', 'ARCGIS_PRO_MCP_GP_OUTPUT_ROOT'))
    if name == 'arcgis_pro_current_map_run_analysis' or name in _GP_OUTPUT_ROOT_TOOLS:
        gates.append('ARCGIS_PRO_MCP_GP_OUTPUT_ROOT')
    if name in _INPUT_ROOT_TOOLS:
        gates.append('ARCGIS_PRO_MCP_INPUT_ROOTS')
    if name.startswith('arcgis_pro_sdk_edit_') and (not name.endswith('_status')):
        gates.append('ARCGIS_PRO_MCP_SDK_ALLOW_EDIT_COMMANDS')
    if name in _SDK_FEATURE_EDIT_TOOLS:
        gates.append('ARCGIS_PRO_MCP_SDK_ALLOW_FEATURE_EDITS')
    if name == 'arcgis_pro_sdk_edit_discard':
        gates.append('ARCGIS_PRO_MCP_SDK_ALLOW_DISCARD_EDITS')
    if name in _ENTERPRISE_WRITE_TOOLS:
        gates.append('ARCGIS_PRO_MCP_ALLOW_ENTERPRISE_WRITE')
    if name == 'arcgis_pro_create_db_connection':
        gates.append('ARCGIS_PRO_MCP_DB_INSTANCE_ALLOWLIST')
    return (read_only, destructive, idempotent, open_world, requires_current, requires_sdk_bridge, tuple(gates), _CONDITIONAL_GATES.get(name, ()))

@lru_cache(maxsize=1024)
def _tool_policy_template(name: str) -> tuple[dict[str, Any], list[str], tuple[tuple[str, str], ...]]:
    ro, dest, idem, ow, req_cur, req_sdk, gates, cond = _tool_policy_cached(name)
    base = {'read_only': ro, 'destructive': dest, 'idempotent': idem, 'open_world': ow, 'requires_current': req_cur, 'requires_sdk_bridge': req_sdk}
    return (base, list(gates), cond)

def tool_policy(name: str) -> dict[str, Any]:
    base, gates, cond = _tool_policy_template(name)
    out = base.copy()
    out['gates'] = gates.copy()
    out['conditional_gates'] = [{'when': w, 'gate': g} for w, g in cond] if cond else []
    return out

def _coerce_structured_result(value: Any) -> dict[str, Any]:
    if isinstance(value, _PreRedactedPayload):
        payload = value.value
        if isinstance(payload, dict):
            if value.json_native or _is_json_native(payload):
                return payload if type(payload) is _JsonNativePreRedactedDict else _JsonNativePreRedactedDict(payload)
            return payload
        wrapped = {'ok': True} if payload is None else {'ok': True, 'result': payload}
        if value.json_native or _is_json_native(wrapped):
            return _JsonNativePreRedactedDict(wrapped)
        return wrapped
    if isinstance(value, dict):
        return redact_text_values(value)
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return _JsonNativePreRedactedDict({'ok': True, 'result': redact_text_values(value)})
        redacted = redact_text_values(decoded)
        wrapped = redacted if isinstance(redacted, dict) else {'ok': True, 'result': redacted}
        return _JsonNativePreRedactedDict(wrapped) if _is_json_native(wrapped) else wrapped
    return {'ok': True} if value is None else {'ok': True, 'result': redact_text_values(value)}

def _is_structured_error_payload(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get('ok') is False:
        return True
    err = payload.get('error')
    return err is not None and err != ''


def _format_message_dict(item: dict[str, Any]) -> str:
    body = item.get('text')
    if body is None or (isinstance(body, str) and not body.strip()):
        body = item.get('message')
    body_text = str(body).strip() if body is not None else ''
    severity = item.get('severity')
    severity_text = '' if severity is None else str(severity).strip()
    if severity_text and body_text:
        rendered = f'[{severity_text}] {body_text}'
    elif body_text:
        rendered = body_text
    elif severity_text:
        rendered = f'[{severity_text}]'
    else:
        rendered = json.dumps(item, ensure_ascii=False, separators=(',', ':'), default=str)
    return redact_text(rendered)


def _normalize_structured_messages(payload: dict[str, Any]) -> dict[str, Any]:
    if 'messages' not in payload:
        return payload
    raw_messages = payload['messages']
    if isinstance(raw_messages, list) and all(type(item) is str for item in raw_messages):
        return payload
    out = dict(payload)
    if raw_messages is None:
        out['messages'] = []
        return out
    if isinstance(raw_messages, str):
        out['messages'] = [redact_text(line.strip()) for line in raw_messages.splitlines() if line.strip()]
        return out
    if isinstance(raw_messages, dict):
        out['messages'] = [_format_message_dict(raw_messages)]
        out.setdefault('message_details', [redact_text_values(raw_messages)])
        return out
    if isinstance(raw_messages, (list, tuple)):
        normalized: list[str] = []
        details: list[dict[str, Any]] = []
        for item in raw_messages:
            if isinstance(item, dict):
                normalized.append(_format_message_dict(item))
                details.append(redact_text_values(item))
            elif isinstance(item, str):
                normalized.append(redact_text(item))
            elif item is not None:
                normalized.append(redact_text(str(item)))
        out['messages'] = normalized
        if details:
            out.setdefault('message_details', details)
        return out
    out['messages'] = [redact_text(str(raw_messages))]
    return out


def _compact_summary_text(payload: dict[str, Any], payload_bytes: int) -> str:
    summary: dict[str, Any] = {
        'ok': payload.get('ok', True),
        'summary': 'Structured payload exceeds 16 KB text threshold; full data is in structuredContent.',
        'payload_bytes': payload_bytes,
    }
    for key in (
        'status',
        'reason',
        'error',
        'aprx_path',
        'tool_count',
        'total_count',
        'count',
        'offset',
        'limit',
        'has_more',
        'registered_tool_count',
        'compact',
    ):
        if key in payload and isinstance(payload[key], (str, int, float, bool, type(None))):
            summary[key] = payload[key]
    summary['keys'] = list(payload.keys())[:24]
    return json.dumps(summary, ensure_ascii=False, separators=(',', ':'), default=str)


def _error_call_tool_result(payload: dict[str, Any]) -> CallToolResult:
    if type(payload) is _JsonNativePreRedactedDict:
        normalized: dict[str, Any] = dict(payload)
    elif _is_json_native(payload):
        normalized = payload
    else:
        normalized = _shared_output_model().model_validate(payload).model_dump(mode='json', by_alias=True)
    normalized = _normalize_structured_messages(normalized)
    serialized = json.dumps(normalized, ensure_ascii=False, separators=(',', ':'), default=str)
    byte_len = len(serialized.encode('utf-8'))
    text = serialized if byte_len <= _LARGE_RESULT_TEXT_BYTES else _compact_summary_text(normalized, byte_len)
    return CallToolResult(
        content=[TextContent(type='text', text=text)],
        structuredContent=normalized,
        isError=True,
    )


def _structured_callable(fn: Any) -> Any:
    if getattr(fn, '__arcgis_structured_output__', False):
        return fn
    cached = getattr(fn, '__arcgis_structured_wrapper__', None)
    if cached is not None:
        return cached
    if inspect.iscoroutinefunction(fn):

        @wraps(fn)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            token = _IN_STRUCTURED_TOOL.set(True)
            try:
                coerced = _coerce_structured_result(await fn(*args, **kwargs))
                if _is_structured_error_payload(coerced):
                    return _error_call_tool_result(coerced)
                return coerced
            except Exception as exc:
                raise RuntimeError(safe_error(exc, 2000)) from exc
            finally:
                _IN_STRUCTURED_TOOL.reset(token)
        wrapper: Any = async_wrapper
    else:

        @wraps(fn)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            token = _IN_STRUCTURED_TOOL.set(True)
            try:
                coerced = _coerce_structured_result(fn(*args, **kwargs))
                if _is_structured_error_payload(coerced):
                    return _error_call_tool_result(coerced)
                return coerced
            except Exception as exc:
                raise RuntimeError(safe_error(exc, 2000)) from exc
            finally:
                _IN_STRUCTURED_TOOL.reset(token)
        wrapper = sync_wrapper
    annotations = dict(getattr(fn, '__annotations__', {}))
    annotations['return'] = dict[str, Any]
    wrapper.__annotations__ = annotations
    wrapper.__arcgis_structured_output__ = True
    wrapper.__arcgis_raw_fn__ = fn
    if getattr(fn, '__arcgis_always_offload__', False):
        wrapper.__arcgis_always_offload__ = True
    with suppress(AttributeError, TypeError):
        fn.__arcgis_structured_wrapper__ = wrapper
    return wrapper
_PRIMITIVE_SCHEMAS: dict[Any, dict[str, Any]] = {str: {'type': 'string'}, int: {'type': 'integer'}, float: {'type': 'number'}, bool: {'type': 'boolean'}}
_STR_ANNOTATION_SCHEMAS: dict[str, dict[str, Any]] = {
    'str': {'type': 'string'},
    'int': {'type': 'integer'},
    'float': {'type': 'number'},
    'bool': {'type': 'boolean'},
    'Any': {},
    'str | None': {'anyOf': [{'type': 'string'}, {'type': 'null'}]},
    'int | None': {'anyOf': [{'type': 'integer'}, {'type': 'null'}]},
    'float | None': {'anyOf': [{'type': 'number'}, {'type': 'null'}]},
    'bool | None': {'anyOf': [{'type': 'boolean'}, {'type': 'null'}]},
    'int | float': {'anyOf': [{'type': 'integer'}, {'type': 'number'}]},
    'int | float | None': {'anyOf': [{'type': 'integer'}, {'type': 'number'}, {'type': 'null'}]},
    'int | str': {'anyOf': [{'type': 'integer'}, {'type': 'string'}]},
    'float | str | None': {'anyOf': [{'type': 'number'}, {'type': 'string'}, {'type': 'null'}]},
    'str | int | float': {'anyOf': [{'type': 'string'}, {'type': 'integer'}, {'type': 'number'}]},
    'str | int | float | None': {'anyOf': [{'type': 'string'}, {'type': 'integer'}, {'type': 'number'}, {'type': 'null'}]},
    'str | float | int | None': {'anyOf': [{'type': 'string'}, {'type': 'number'}, {'type': 'integer'}, {'type': 'null'}]},
    'list[str]': {'items': {'type': 'string'}, 'type': 'array'},
    'list[str] | None': {'anyOf': [{'items': {'type': 'string'}, 'type': 'array'}, {'type': 'null'}]},
    'list[int]': {'items': {'type': 'integer'}, 'type': 'array'},
    'list[int] | None': {'anyOf': [{'items': {'type': 'integer'}, 'type': 'array'}, {'type': 'null'}]},
    'list[float]': {'items': {'type': 'number'}, 'type': 'array'},
    'list[float] | None': {'anyOf': [{'items': {'type': 'number'}, 'type': 'array'}, {'type': 'null'}]},
    'list[str | int | float]': {'items': {'anyOf': [{'type': 'string'}, {'type': 'integer'}, {'type': 'number'}]}, 'type': 'array'},
    'list[str | int | float] | None': {'anyOf': [{'items': {'anyOf': [{'type': 'string'}, {'type': 'integer'}, {'type': 'number'}]}, 'type': 'array'}, {'type': 'null'}]},
    'list[list[str | int | float | bool | None]]': {
        'items': {
            'items': {'anyOf': [{'type': 'string'}, {'type': 'integer'}, {'type': 'number'}, {'type': 'boolean'}, {'type': 'null'}]},
            'type': 'array',
        },
        'type': 'array',
    },
    'list[list[int | float | str]]': {
        'items': {
            'items': {'anyOf': [{'type': 'integer'}, {'type': 'number'}, {'type': 'string'}]},
            'type': 'array',
        },
        'type': 'array',
    },
    'list[list[str | int | float]] | None': {
        'anyOf': [
            {
                'items': {
                    'items': {'anyOf': [{'type': 'string'}, {'type': 'integer'}, {'type': 'number'}]},
                    'type': 'array',
                },
                'type': 'array',
            },
            {'type': 'null'},
        ]
    },
    'list[Any]': {'items': {}, 'type': 'array'},
    'dict[str, Any]': {'additionalProperties': True, 'type': 'object'},
    'dict[str, Any] | None': {'anyOf': [{'additionalProperties': True, 'type': 'object'}, {'type': 'null'}]},
    'dict[str, str] | None': {'anyOf': [{'additionalProperties': {'type': 'string'}, 'type': 'object'}, {'type': 'null'}]},
    'list[dict[str, Any]]': {'items': {'additionalProperties': True, 'type': 'object'}, 'type': 'array'},
    'list[dict[str, Any]] | None': {'anyOf': [{'items': {'additionalProperties': True, 'type': 'object'}, 'type': 'array'}, {'type': 'null'}]},
}

def _type_to_json_schema(tp: Any) -> dict[str, Any]:
    if tp is Any or tp is inspect._empty:
        return {}
    if tp in _PRIMITIVE_SCHEMAS:
        return dict(_PRIMITIVE_SCHEMAS[tp])
    if tp is type(None):
        return {'type': 'null'}
    origin = typing.get_origin(tp)
    args = typing.get_args(tp)
    if origin is typing.Annotated:
        base = _type_to_json_schema(args[0])
        for meta in args[1:]:
            desc = getattr(meta, 'description', None)
            if isinstance(desc, str):
                base['description'] = desc
        return base
    if origin is types.UnionType or origin is typing.Union:
        seen: list[dict[str, Any]] = []
        for arg in args:
            item = _type_to_json_schema(arg)
            if item not in seen:
                seen.append(item)
        return {'anyOf': seen}
    if origin in (list, tuple):
        return {'items': _type_to_json_schema(args[0]) if args else {}, 'type': 'array'}
    if origin is dict:
        if len(args) == 2 and args[1] is not Any:
            return {'additionalProperties': _type_to_json_schema(args[1]), 'type': 'object'}
        return {'additionalProperties': True, 'type': 'object'}
    raise TypeError(f'Unsupported fast schema annotation: {tp!r}')

def _fast_parameters_schema(fn: Any, *, tool_name: str = '') -> dict[str, Any] | None:
    raw = getattr(fn, '__arcgis_raw_fn__', fn)
    code = getattr(raw, '__code__', None)
    if code is None or code.co_flags & (inspect.CO_VARARGS | inspect.CO_VARKEYWORDS):
        return None
    resolved_tool_name = tool_name or getattr(raw, '__name__', '')
    nargs = code.co_argcount + code.co_kwonlyargcount
    varnames = code.co_varnames[:nargs]
    pos_count = code.co_argcount
    defaults = raw.__defaults__ or ()
    kwdefaults = raw.__kwdefaults__ or {}
    first_default = pos_count - len(defaults)
    anns = raw.__annotations__
    hints: dict[str, Any] | None = None
    props: dict[str, Any] = {}
    required: list[str] = []
    for idx, param_name in enumerate(varnames):
        raw_ann = anns.get(param_name, inspect._empty)
        if isinstance(raw_ann, str) and raw_ann in _STR_ANNOTATION_SCHEMAS:
            schema = dict(_STR_ANNOTATION_SCHEMAS[raw_ann])
        elif raw_ann in _PRIMITIVE_SCHEMAS:
            schema = dict(_PRIMITIVE_SCHEMAS[raw_ann])
        elif raw_ann is inspect._empty or raw_ann is Any:
            schema = {}
        else:
            if hints is None:
                try:
                    hints = typing.get_type_hints(raw, include_extras=True)
                except Exception:
                    return None
            try:
                schema = _type_to_json_schema(hints.get(param_name, Any))
            except TypeError:
                return None
        if idx < pos_count:
            if idx >= first_default:
                schema['default'] = defaults[idx - first_default]
            else:
                required.append(param_name)
        elif param_name in kwdefaults:
            schema['default'] = kwdefaults[param_name]
        else:
            required.append(param_name)
        schema['title'] = param_name.replace('_', ' ').title()
        if not (isinstance(schema.get('description'), str) and schema['description'].strip()):
            schema['description'] = describe_parameter(resolved_tool_name, param_name)
        props[param_name] = schema
    out: dict[str, Any] = {
        'additionalProperties': False,
        'properties': props,
        'title': f'{raw.__name__}Arguments',
        'type': 'object',
    }
    if required:
        out['required'] = required
    return out


def _documented_output_schema(raw_name: str) -> dict[str, Any]:
    return {
        'type': 'object',
        'title': f'{raw_name}DictOutput',
        'description': 'Structured JSON response from ArcGIS Pro MCP tool.',
        'properties': {
            'ok': {'type': 'boolean', 'description': 'Operation success flag.'},
            'status': {'type': 'string', 'description': 'Execution status.'},
            'reason': {'type': 'string', 'description': 'Diagnostic detail.'},
            'messages': {'type': 'array', 'items': {'type': 'string'}, 'description': 'GP messages.'},
        },
        'additionalProperties': True,
    }


def _fn_accepts_var_kwargs(fn: Any) -> bool:
    raw = getattr(fn, '__arcgis_raw_fn__', fn)
    try:
        return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in inspect.signature(raw).parameters.values())
    except (TypeError, ValueError):
        return False


def _forbid_extra_arg_model(arg_model: Any, fn: Any) -> Any:
    if arg_model is None or _fn_accepts_var_kwargs(fn):
        return arg_model
    try:
        from pydantic import ConfigDict

        class _StrictArgModel(arg_model):  # type: ignore[valid-type, misc]
            model_config = ConfigDict(extra='forbid', arbitrary_types_allowed=True)

        _StrictArgModel.__name__ = getattr(arg_model, '__name__', 'StrictArgModel')
        return _StrictArgModel
    except Exception:
        return arg_model


def _shared_output_model() -> Any:
    global _SHARED_OUTPUT_MODEL
    if _SHARED_OUTPUT_MODEL is None:
        from pydantic import RootModel
        _SHARED_OUTPUT_MODEL = RootModel[dict[str, Any]]
    return _SHARED_OUTPUT_MODEL


async def _call_with_strict_validation_and_offload(
    real_metadata: Any,
    fn: Any,
    fn_is_async: bool,
    arguments_to_validate: dict[str, Any],
    arguments_to_pass_directly: dict[str, Any] | None,
) -> Any:
    if isinstance(arguments_to_validate, dict) and not _fn_accepts_var_kwargs(fn):
        model_fields = getattr(real_metadata.arg_model, 'model_fields', {})
        unknown = sorted(set(arguments_to_validate) - set(model_fields))
        if unknown:
            raise ValueError(f'Unknown argument(s): {", ".join(unknown)}')
    arguments_pre_parsed = real_metadata.pre_parse_json(arguments_to_validate)
    arguments_parsed_model = real_metadata.arg_model.model_validate(arguments_pre_parsed)
    arguments_parsed_dict = arguments_parsed_model.model_dump_one_level()
    arguments_parsed_dict |= arguments_to_pass_directly or {}
    if fn_is_async:
        return await fn(**arguments_parsed_dict)
    # In-process tools can share cached ArcPy objects and environment state.
    # Keep them on the server thread; only an explicitly routed IPC call or
    # loopback-only tool marked __arcgis_always_offload__ is safe to run on a
    # worker thread, since ArcPy stays in the Pro host process.
    raw = getattr(fn, '__arcgis_raw_fn__', fn)
    should_offload = bool(
        getattr(fn, '__arcgis_always_offload__', False)
        or getattr(raw, '__arcgis_always_offload__', False)
    )
    if not should_offload:
        offload = getattr(fn, '__arcgis_should_offload__', None)
        should_offload = offload is not None and bool(offload(arguments_parsed_dict))
    if should_offload:
        return await anyio.to_thread.run_sync(partial(fn, **arguments_parsed_dict))
    return fn(**arguments_parsed_dict)


def _is_fast_json_native_dict(payload: Any) -> bool:
    return type(payload) is _JsonNativePreRedactedDict or (isinstance(payload, dict) and _is_json_native(payload))


def _convert_structured_result(real_metadata: Any, result: Any) -> Any:
    if isinstance(result, CallToolResult):
        if real_metadata.output_schema is not None and result.structuredContent is not None:
            assert real_metadata.output_model is not None
            if not (
                real_metadata.output_model is _shared_output_model()
                and _is_fast_json_native_dict(result.structuredContent)
            ):
                real_metadata.output_model.model_validate(result.structuredContent)
        return result
    if isinstance(result, dict):
        output_model = real_metadata.output_model
        if output_model is None:
            validated = result
        elif output_model is _shared_output_model() and _is_fast_json_native_dict(result):
            validated = dict(result) if type(result) is _JsonNativePreRedactedDict else result
        else:
            validated = output_model.model_validate(result).model_dump(mode='json', by_alias=True)
        validated = _normalize_structured_messages(validated)
        if _is_structured_error_payload(validated):
            return _error_call_tool_result(validated)
        serialized = json.dumps(validated, ensure_ascii=False, separators=(',', ':'), default=str)
        byte_len = len(serialized.encode('utf-8'))
        text = serialized if byte_len <= _LARGE_RESULT_TEXT_BYTES else _compact_summary_text(validated, byte_len)
        return CallToolResult(
            content=[TextContent(type='text', text=text)],
            structuredContent=validated,
            isError=False,
        )
    return real_metadata.convert_result(result)


class _RuntimeFuncMetadataAdapter:
    __slots__ = ('_real', '_fn', 'output_schema', 'wrap_output')

    def __init__(self, real: Any, fn: Any, raw_name: str) -> None:
        self._fn = fn
        self.output_schema = _documented_output_schema(raw_name)
        self.wrap_output = False
        real.arg_model = _forbid_extra_arg_model(getattr(real, 'arg_model', None), fn)
        real.output_schema = self.output_schema
        real.output_model = _shared_output_model()
        self._real = real

    @property
    def arg_model(self) -> Any:
        return self._real.arg_model

    @property
    def output_model(self) -> Any:
        return self._real.output_model

    def pre_parse_json(self, data: dict[str, Any]) -> dict[str, Any]:
        return self._real.pre_parse_json(data)

    async def call_fn_with_arg_validation(
        self,
        fn: Any,
        fn_is_async: bool,
        arguments_to_validate: dict[str, Any],
        arguments_to_pass_directly: dict[str, Any] | None,
    ) -> Any:
        return await _call_with_strict_validation_and_offload(
            self._real, fn, fn_is_async, arguments_to_validate, arguments_to_pass_directly
        )

    def convert_result(self, result: Any) -> Any:
        return _convert_structured_result(self._real, result)


class _LazyFuncMetadata:
    __slots__ = ('_fn', '_real', 'output_schema', 'wrap_output')

    def __init__(self, fn: Any, raw_name: str) -> None:
        self._fn = fn
        self._real: Any = None
        self.output_schema = _documented_output_schema(raw_name)
        self.wrap_output = False

    def _ensure_real(self) -> Any:
        if self._real is None:
            from mcp.server.fastmcp.utilities.func_metadata import func_metadata
            real = func_metadata(self._fn, skip_names=[], structured_output=False)
            real.arg_model = _forbid_extra_arg_model(real.arg_model, self._fn)
            real.output_schema = self.output_schema
            real.output_model = _shared_output_model()
            self._real = real
        return self._real

    @property
    def arg_model(self) -> Any:
        return self._ensure_real().arg_model

    @property
    def output_model(self) -> Any:
        return _shared_output_model()

    def pre_parse_json(self, data: dict[str, Any]) -> dict[str, Any]:
        return self._ensure_real().pre_parse_json(data)

    async def call_fn_with_arg_validation(self, fn: Any, fn_is_async: bool, arguments_to_validate: dict[str, Any], arguments_to_pass_directly: dict[str, Any] | None) -> Any:
        return await _call_with_strict_validation_and_offload(
            self._ensure_real(), fn, fn_is_async, arguments_to_validate, arguments_to_pass_directly
        )

    def convert_result(self, result: Any) -> Any:
        return _convert_structured_result(self._ensure_real(), result)

@lru_cache(maxsize=1024)
def _cached_tool_metadata(name: str, title: str | None, description: str | None) -> tuple[str, str, ToolAnnotations, dict[str, Any]]:
    ro, dest, idem, ow, req_cur, req_sdk, gates, _ = _tool_policy_cached(name)
    resolved_description = (description or '').strip() or TOOL_DESCRIPTIONS.get(name, '').strip() or generated_description(name)
    resolved_title = title or name.removeprefix('arcgis_pro_').replace('_', ' ').title()
    resolved_annotations = ToolAnnotations.model_construct(_fields_set={'title', 'readOnlyHint', 'destructiveHint', 'idempotentHint', 'openWorldHint'}, title=resolved_title, readOnlyHint=ro, destructiveHint=dest, idempotentHint=idem, openWorldHint=ow)
    arcgis_meta = {'requiresCurrent': req_cur, 'requiresSdkBridge': req_sdk, 'gates': list(gates)}
    return (resolved_title, resolved_description, resolved_annotations, arcgis_meta)

def _build_tool_metadata(name: str, *, title: str | None=None, description: str | None=None, annotations: Any=None, meta: dict[str, Any] | None=None) -> tuple[str, str, ToolAnnotations, dict[str, Any]]:
    resolved_title, resolved_description, cached_annotations, arcgis_meta = _cached_tool_metadata(name, title, description)
    resolved_annotations = annotations or cached_annotations
    resolved_meta = dict(meta) if meta else {}
    resolved_meta['arcgisPro'] = {'requiresCurrent': arcgis_meta['requiresCurrent'], 'requiresSdkBridge': arcgis_meta['requiresSdkBridge'], 'gates': arcgis_meta['gates'].copy()}
    return (resolved_title, resolved_description, resolved_annotations, resolved_meta)

def _is_tool_finalized(tool: Any) -> bool:
    fn = getattr(tool, 'fn', None)
    if not getattr(fn, '__arcgis_structured_output__', False):
        return False
    meta = getattr(tool, 'meta', None)
    if not isinstance(meta, dict) or not isinstance(meta.get('arcgisPro'), dict):
        return False
    return getattr(tool, 'annotations', None) is not None and bool((getattr(tool, 'title', None) or '').strip()) and bool((getattr(tool, 'description', None) or '').strip())

def _harden_registered_tool(tool_obj: Any, tool_name: str, wrapper: Any) -> None:
    raw = getattr(wrapper, '__arcgis_raw_fn__', wrapper)
    params = getattr(tool_obj, 'parameters', None)
    if isinstance(params, dict):
        if not _fn_accepts_var_kwargs(wrapper):
            params['additionalProperties'] = False
        props = params.get('properties')
        if isinstance(props, dict):
            for param_name, schema in props.items():
                if isinstance(schema, dict) and not (isinstance(schema.get('description'), str) and schema['description'].strip()):
                    schema['description'] = describe_parameter(tool_name, param_name)
    fn_metadata = getattr(tool_obj, 'fn_metadata', None)
    if fn_metadata is not None and not isinstance(fn_metadata, (_LazyFuncMetadata, _RuntimeFuncMetadataAdapter)):
        adapter = _RuntimeFuncMetadataAdapter(fn_metadata, wrapper, getattr(raw, '__name__', tool_name))
        try:
            tool_obj.fn_metadata = adapter
        except Exception:
            object.__setattr__(tool_obj, 'fn_metadata', adapter)
    elif fn_metadata is None and hasattr(tool_obj, 'output_schema'):
        with suppress(Exception):
            tool_obj.output_schema = _documented_output_schema(getattr(raw, '__name__', tool_name))


def _try_fast_register(mcp: Any, wrapper: Any, *, tool_name: str, title: str, description: str, annotations: ToolAnnotations, icons: Any, meta: dict[str, Any]) -> bool:
    if _FAST_MCP_TOOL is None:
        return False
    manager = getattr(mcp, '_tool_manager', None)
    tools_dict = getattr(manager, '_tools', None)
    if not isinstance(tools_dict, dict) or not hasattr(mcp, 'add_tool'):
        return False
    raw = getattr(wrapper, '__arcgis_raw_fn__', wrapper)
    params = getattr(raw, '__arcgis_fast_schema__', None)
    if params is None:
        params = _fast_parameters_schema(wrapper, tool_name=tool_name)
        if params is None:
            return False
        with suppress(AttributeError, TypeError):
            raw.__arcgis_fast_schema__ = params
    tool_obj = _FAST_MCP_TOOL.model_construct(fn=wrapper, name=tool_name, title=title, description=description, parameters=params, fn_metadata=_LazyFuncMetadata(wrapper, raw.__name__), is_async=inspect.iscoroutinefunction(wrapper), context_kwarg=None, annotations=annotations, icons=icons, meta=meta)
    tools_dict[tool_name] = tool_obj
    return True

def register_structured_tool(mcp: Any, fn: Any, *, name: str | None=None, title: str | None=None, description: str | None=None, annotations: Any=None, icons: Any=None, meta: dict[str, Any] | None=None) -> Any:
    tool_name = (name or getattr(fn, '__name__', '')).strip()
    if not tool_name:
        raise ValueError('Tool name cannot be empty')
    raw_description = description if description is not None else getattr(fn, '__doc__', None)
    resolved_title, resolved_description, resolved_annotations, resolved_meta = _build_tool_metadata(tool_name, title=title, description=raw_description, annotations=annotations, meta=meta)
    wrapper = _structured_callable(fn)
    if _try_fast_register(mcp, wrapper, tool_name=tool_name, title=resolved_title, description=resolved_description, annotations=resolved_annotations, icons=icons, meta=resolved_meta):
        return fn
    if hasattr(mcp, 'add_tool'):
        mcp.add_tool(wrapper, name=tool_name, title=resolved_title, description=resolved_description, annotations=resolved_annotations, icons=icons, meta=resolved_meta, structured_output=True)
        manager = getattr(mcp, '_tool_manager', None)
        if manager is not None and hasattr(manager, 'get_tool'):
            registered = manager.get_tool(tool_name)
            if registered is not None:
                _harden_registered_tool(registered, tool_name, wrapper)
    else:
        mcp.tool(name=tool_name, title=resolved_title, description=resolved_description, annotations=resolved_annotations, icons=icons, meta=resolved_meta, structured_output=True)(wrapper)
        manager = getattr(mcp, '_tool_manager', None)
        if manager is not None and hasattr(manager, 'get_tool'):
            registered = manager.get_tool(tool_name)
            if registered is not None and (not _is_tool_finalized(registered)):
                registered = type(registered).from_function(wrapper, name=tool_name, title=resolved_title, description=resolved_description, annotations=resolved_annotations, icons=icons, meta=resolved_meta, structured_output=True)
                manager._tools[tool_name] = registered
            if registered is not None:
                _harden_registered_tool(registered, tool_name, wrapper)
    return fn

def finalize_tool_registry(mcp: Any) -> None:
    manager = mcp._tool_manager
    for old in list(manager.list_tools()):
        if _is_tool_finalized(old):
            _harden_registered_tool(old, old.name, old.fn)
            continue
        name = old.name
        title, description, annotations, meta = _build_tool_metadata(name, title=old.title, description=old.description, meta=old.meta)
        wrapper = _structured_callable(old.fn)
        rebuilt = type(old).from_function(wrapper, name=name, title=title, description=description, annotations=annotations, icons=old.icons, meta=meta, structured_output=True)
        _harden_registered_tool(rebuilt, name, wrapper)
        manager._tools[name] = rebuilt

def registered_tool_info(
    mcp: Any,
    name: str = '',
    *,
    offset: int = 0,
    limit: int = _TOOL_INFO_DEFAULT_LIMIT,
    name_prefix: str = '',
    include_schemas: bool | None = None,
) -> dict[str, Any]:
    manager = mcp._tool_manager
    cleaned_name = (name or '').strip()
    if cleaned_name:
        tool = manager.get_tool(cleaned_name)
        if tool is None:
            raise RuntimeError(f'未知工具：{cleaned_name}')
        want_schemas = True if include_schemas is None else bool(include_schemas)
        item: dict[str, Any] = {
            'name': tool.name,
            'title': tool.title,
            'description': tool.description,
            'policy': tool_policy(tool.name),
        }
        if want_schemas:
            item['input_schema'] = tool.parameters
            item['output_schema'] = tool.output_schema
        return {
            'ok': True,
            'tool_count': 1,
            'total_count': 1,
            'offset': 0,
            'limit': 1,
            'has_more': False,
            'include_schemas': want_schemas,
            'tools': [item],
        }
    prefix = (name_prefix or '').strip()
    all_tools = list(manager.list_tools())
    if prefix:
        all_tools = [t for t in all_tools if t.name.startswith(prefix)]
    total_count = len(all_tools)
    clamped_offset = max(0, int(offset))
    clamped_limit = max(1, min(int(limit), _TOOL_INFO_MAX_LIMIT))
    want_schemas = False if include_schemas is None else bool(include_schemas)
    page = all_tools[clamped_offset : clamped_offset + clamped_limit]
    items: list[dict[str, Any]] = []
    for tool in page:
        entry: dict[str, Any] = {
            'name': tool.name,
            'title': tool.title,
            'description': tool.description,
            'policy': tool_policy(tool.name),
        }
        if want_schemas:
            entry['input_schema'] = tool.parameters
            entry['output_schema'] = tool.output_schema
        items.append(entry)
    return {
        'ok': True,
        'tool_count': len(items),
        'total_count': total_count,
        'offset': clamped_offset,
        'limit': clamped_limit,
        'has_more': (clamped_offset + len(items)) < total_count,
        'include_schemas': want_schemas,
        'tools': items,
    }
