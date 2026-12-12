"""Tool registration, domain mapping, profile resolution, and shared tool helpers."""
from __future__ import annotations

import os
import sys
from contextlib import suppress
from dataclasses import dataclass
from typing import Any


class _ServerProxy:
    __slots__ = ()

    def __getattr__(self, name: str) -> Any:
        return getattr(sys.modules['arcgis_pro_mcp.server'], name)
SERVER_PROXY: Any = _ServerProxy()
TOOL_PROFILE_ENV = 'ARCGIS_PRO_MCP_TOOL_PROFILE'
DEFAULT_TOOL_PROFILE = 'full'
DOMAIN_MODULES: tuple[tuple[str, str], ...] = (('window', 'core_window'), ('project', 'project_map'), ('data', 'data_access'), ('gp', 'gp_core'), ('analysis', 'gp_analysis'), ('raster', 'gp_raster'), ('stats_network', 'gp_stats_network'), ('editing', 'editing_schema'), ('cartography', 'cartography_publishing'), ('enterprise', 'enterprise_utility_sdk'))
DOMAIN_KEYS: frozenset[str] = frozenset((d for d, _ in DOMAIN_MODULES))
DOMAIN_ALIASES: dict[str, str] = {**{d: d for d, _ in DOMAIN_MODULES}, **{m: d for d, m in DOMAIN_MODULES}, 'stats': 'stats_network', 'network': 'stats_network', 'schema': 'editing', 'publishing': 'cartography', 'utility': 'enterprise', 'sdk': 'enterprise'}
AVAILABLE_TOOL_PROFILES: tuple[str, ...] = ('full', 'core', *(d for d, _ in DOMAIN_MODULES))
CORE_PROFILE_TOOLS: frozenset[str] = frozenset(f'arcgis_pro_{n}' for n in 'environment_info server_capabilities tool_info list_windows select_window window_status detach_window window_job_submit window_job_status window_job_cancel window_wait_for_change active_view_info open_map_view zoom_active_view_to_layer export_active_view_image list_projects project_summary save_project save_project_copy list_maps list_layouts list_layers list_tables layer_properties get_layer_extent map_spatial_reference list_broken_sources add_layer_from_path remove_layer set_layer_visible set_definition_query select_layer_by_attribute describe list_fields dataset_exists dataset_schema verify_output_dataset workspace_list_feature_classes workspace_list_rasters workspace_list_tables da_table_sample da_query_rows da_distinct_values gp_run_tool gp_list_registered gp_list_toolboxes gp_list_tools_in_toolbox gp_get_messages gp_get_count extension_status analysis_asset_info analysis_result_status gp_clip_raster_checked raster_info export_layout_pdf export_layout_image export_map_to_image set_simple_renderer set_unique_value_renderer toggle_layer_labels'.split())
CORE_PROFILE_DOMAINS: frozenset[str] = frozenset({'window', 'project', 'data', 'gp', 'raster', 'cartography'})
LAZY_SERVER_EXPORTS: dict[str, tuple[str, str]] = {
    '_detach_selected_window': ('window', 'core_window'),
    '_selection_state': ('window', 'core_window'),
    '_layer_position': ('project', 'project_map'),
    '_project_item': ('project', 'project_map'),
    '_project_data_source': ('project', 'project_map'),
    '_clamp_dpi': ('cartography', 'cartography_publishing'),
    '_find_layout_text_element': ('cartography', 'cartography_publishing'),
    '_symbology_template_path': ('cartography', 'cartography_publishing'),
    '_publishing_arcpy': ('cartography', 'cartography_publishing'),
    '_chart_member': ('cartography', 'cartography_publishing'),
    '_sdk_edit_command': ('enterprise', 'enterprise_utility_sdk'),
    '_utility_network_source': ('enterprise', 'enterprise_utility_sdk'),
}

@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    fn: Any
    domain: str

@dataclass(frozen=True)
class ResolvedToolProfile:
    profile: str
    include_all: bool
    domains: frozenset[str]
    explicit_tools: frozenset[str]

    def allows(self, tool_name: str, domain: str) -> bool:
        return self.include_all or domain in self.domains or tool_name in self.explicit_tools

def tool(*, name: str, description: str='', offload: bool=False) -> Any:

    def decorator(fn: Any) -> Any:
        fn.__arcgis_tool_spec__ = (name, description)
        if offload:
            fn.__arcgis_always_offload__ = True
        return fn
    return decorator

def clamp_list_items(max_items: int) -> int:
    return max(1, min(int(max_items), 2000))

def collect_module_tools(module: Any, domain: str) -> list[ToolSpec]:
    cached = getattr(module, '__arcgis_collected_specs__', None)
    if cached is not None and cached[0] == domain:
        return list(cached[1])
    specs: list[ToolSpec] = []
    module_name = getattr(module, '__name__', '')
    for value in vars(module).values():
        spec = getattr(value, '__arcgis_tool_spec__', None)
        if spec is None or getattr(value, '__module__', '') != module_name:
            continue
        specs.append(ToolSpec(name=spec[0], description=spec[1], fn=value, domain=domain))
    with suppress(AttributeError, TypeError):
        module.__arcgis_collected_specs__ = (domain, tuple(specs))
    return specs

def validate_tool_specs(specs: list[ToolSpec], *, required_core_tools: frozenset[str]=CORE_PROFILE_TOOLS) -> dict[str, ToolSpec]:
    by_name: dict[str, ToolSpec] = {}
    duplicates: list[str] = []
    for spec in specs:
        name = (spec.name or '').strip()
        if not name:
            raise RuntimeError(f'Empty MCP tool name detected in domain {spec.domain!r}')
        if name in by_name:
            duplicates.append(name)
        else:
            by_name[name] = spec
    if duplicates:
        raise RuntimeError(f'Duplicate MCP tool names detected at startup: {sorted(set(duplicates))}')
    missing_core = sorted(required_core_tools - set(by_name))
    if missing_core:
        raise RuntimeError(f'CORE_PROFILE_TOOLS contains unregistered tool names: {missing_core}')
    return by_name

def parse_tool_profile(raw_profile: str | None=None) -> ResolvedToolProfile:
    raw = os.environ.get(TOOL_PROFILE_ENV, '') if raw_profile is None else raw_profile
    cleaned = raw.strip()
    if not cleaned:
        return ResolvedToolProfile(DEFAULT_TOOL_PROFILE, True, DOMAIN_KEYS, frozenset())
    parts = [p.strip().lower() for p in cleaned.split(',')]
    if any(not p for p in parts):
        raise ValueError(f"Invalid {TOOL_PROFILE_ENV} value {raw!r}: empty profile token. Valid profiles: {', '.join(AVAILABLE_TOOL_PROFILES)}")
    include_all = include_core = False
    selected_domains: set[str] = set()
    normalized: list[str] = []
    for token in parts:
        if token == 'full':
            include_all = True
            if 'full' not in normalized:
                normalized.append('full')
        elif token == 'core':
            include_core = True
            if 'core' not in normalized:
                normalized.append('core')
        elif token in DOMAIN_ALIASES:
            canonical = DOMAIN_ALIASES[token]
            selected_domains.add(canonical)
            if canonical not in normalized:
                normalized.append(canonical)
        else:
            raise ValueError(f"Invalid {TOOL_PROFILE_ENV} token {token!r} in {raw!r}. Valid profiles: {', '.join(AVAILABLE_TOOL_PROFILES)}")
    if include_all:
        return ResolvedToolProfile('full', True, DOMAIN_KEYS, frozenset())
    return ResolvedToolProfile(','.join(normalized), False, frozenset(selected_domains), CORE_PROFILE_TOOLS if include_core else frozenset())


def profile_required_domains(resolved: ResolvedToolProfile) -> frozenset[str]:
    """Return the exact domain keys whose tool modules must be imported for ``resolved``."""
    if resolved.include_all:
        return DOMAIN_KEYS
    domains = set(resolved.domains)
    if resolved.explicit_tools:
        if resolved.explicit_tools.issubset(CORE_PROFILE_TOOLS):
            domains.update(CORE_PROFILE_DOMAINS)
        else:
            return DOMAIN_KEYS
    return frozenset(domains)

def call_arcpy(mod_name: str, fn_name: str, *args: Any, **kwargs: Any) -> str:
    with SERVER_PROXY.arcpy_execution_lock():
        return SERVER_PROXY._json_dumps(getattr(getattr(SERVER_PROXY, mod_name), fn_name)(SERVER_PROXY._arcpy(), *args, **kwargs))

def call_gp_out(mod_name: str, fn_name: str, out_key: str, out_val: str, *args: Any, **kwargs: Any) -> str:
    with SERVER_PROXY.arcpy_execution_lock():
        getattr(getattr(SERVER_PROXY, mod_name), fn_name)(SERVER_PROXY._arcpy(), *args, **kwargs)
    return SERVER_PROXY._json_dumps({'ok': True, out_key: SERVER_PROXY.normalize_path(out_val)})

def call_gp_msgs(mod_name: str, fn_name: str, out_key: str | None, out_val: str | None, *args: Any, **kwargs: Any) -> str:
    with SERVER_PROXY.arcpy_execution_lock():
        msgs = getattr(getattr(SERVER_PROXY, mod_name), fn_name)(SERVER_PROXY._arcpy(), *args, **kwargs)
    payload: dict[str, Any] = {'ok': True}
    if out_key is not None and out_val is not None:
        payload[out_key] = SERVER_PROXY.normalize_path(out_val)
    payload['messages'] = msgs
    return SERVER_PROXY._json_dumps(payload)

def open_map(aprx_path: str, map_name: str, *, write: bool=False) -> tuple[Any, Any, str, Any]:
    if write:
        SERVER_PROXY.require_allow_write()
    arcpy, project, path = SERVER_PROXY._open_project(aprx_path)
    return (arcpy, project, path, SERVER_PROXY._get_map(project, map_name))

def open_layer(aprx_path: str, map_name: str, layer_name: str, *, write: bool=False) -> tuple[Any, Any, str, Any, Any]:
    arcpy, project, path, m = open_map(aprx_path, map_name, write=write)
    return (arcpy, project, path, m, SERVER_PROXY._find_layer(m, layer_name))

def open_layout(aprx_path: str, layout_name: str, *, write: bool=False) -> tuple[Any, Any, str, Any]:
    if write:
        SERVER_PROXY.require_allow_write()
    arcpy, project, path = SERVER_PROXY._open_project(aprx_path)
    return (arcpy, project, path, SERVER_PROXY._get_layout(project, layout_name))

def non_empty_error(exc: Exception, context: str, limit: int=500) -> str:
    raw = SERVER_PROXY._safe_error(exc, limit).strip()
    exc_type = type(exc).__name__
    return f'{context}（{exc_type}: {raw}）' if raw else f'{context}（{exc_type}：ArcPy 未返回具体错误文本）'

def safe_bool_attr(obj: Any, attr: str) -> bool:
    try:
        return bool(getattr(obj, attr, False))
    except Exception:
        return False

def layer_supports(layer: Any, capability: str) -> bool | None:
    fn = getattr(layer, 'supports', None)
    if not callable(fn):
        return None
    try:
        return bool(fn(capability))
    except Exception:
        return None

def layer_kind_label(layer: Any) -> str:
    for attr, label in (('isGroupLayer', '组图层'), ('isRasterLayer', '栅格图层'), ('isWebLayer', 'Web 图层'), ('isBasemapLayer', '底图图层'), ('isNetworkAnalystLayer', '网络分析图层'), ('isFeatureLayer', '要素图层')):
        if safe_bool_attr(layer, attr):
            return label
    return '图层'
