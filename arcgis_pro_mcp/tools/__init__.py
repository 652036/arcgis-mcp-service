"""Domain tool modules and profile-aware single-pass registration for ArcGIS Pro MCP."""
from __future__ import annotations

import importlib
from typing import Any

from arcgis_pro_mcp import tool_protocol
from arcgis_pro_mcp.tools._registry import (
    AVAILABLE_TOOL_PROFILES,
    CORE_PROFILE_DOMAINS,
    CORE_PROFILE_TOOLS,
    DEFAULT_TOOL_PROFILE,
    DOMAIN_ALIASES,
    DOMAIN_KEYS,
    DOMAIN_MODULES,
    LAZY_SERVER_EXPORTS,
    TOOL_PROFILE_ENV,
    ResolvedToolProfile,
    ToolSpec,
    collect_module_tools,
    parse_tool_profile,
    profile_required_domains,
    tool,
    validate_tool_specs,
)


def load_domain_module(srv: Any, domain_key: str, module_name: str) -> tuple[Any, list[ToolSpec]]:
    """Import a domain tool module and attach its exports/callables onto ``srv`` without MCP registration."""
    module = importlib.import_module(f'arcgis_pro_mcp.tools.{module_name}')
    specs = collect_module_tools(module, domain_key)
    srv_dict = vars(srv)
    tool_domains: dict[str, str] = getattr(srv, '_TOOL_DOMAINS', None)
    if not isinstance(tool_domains, dict):
        tool_domains = {}
        srv._TOOL_DOMAINS = tool_domains
    for export_name in getattr(module, 'SERVER_EXPORTS', ()):
        if export_name not in srv_dict:
            setattr(srv, export_name, getattr(module, export_name))
    for spec in specs:
        if spec.fn.__name__ not in srv_dict:
            setattr(srv, spec.fn.__name__, spec.fn)
        tool_domains.setdefault(spec.name, domain_key)
    unloaded = getattr(srv, '_UNLOADED_TOOL_DOMAINS', None)
    if isinstance(unloaded, dict):
        unloaded.pop(domain_key, None)
    return module, specs


def register_tools(mcp: Any, srv: Any, *, profile: str | None=None) -> dict[str, Any]:
    """Load profile-selected domain modules, export functions onto ``srv``, and register active profile tools.

    Only domain modules required by ``ARCGIS_PRO_MCP_TOOL_PROFILE`` are imported eagerly.
    Remaining domain modules are recorded in ``srv._UNLOADED_TOOL_DOMAINS`` and loaded lazily
    via PEP 562 ``server.__getattr__`` if accessed directly by Python callers or unit tests.
    """
    resolved = parse_tool_profile(profile)
    required_domains = profile_required_domains(resolved)
    loaded_modules: list[tuple[str, Any, list[ToolSpec]]] = []
    unloaded_domains: dict[str, str] = {}
    all_specs: list[ToolSpec] = []
    for domain_key, module_name in DOMAIN_MODULES:
        if domain_key not in required_domains:
            unloaded_domains[domain_key] = module_name
            continue
        module = importlib.import_module(f'arcgis_pro_mcp.tools.{module_name}')
        specs = collect_module_tools(module, domain_key)
        loaded_modules.append((domain_key, module, specs))
        all_specs.extend(specs)
    required_core = CORE_PROFILE_TOOLS if (resolved.include_all or resolved.explicit_tools) else frozenset()
    validate_tool_specs(all_specs, required_core_tools=required_core)
    registered_names: list[str] = []
    tool_domains: dict[str, str] = {}
    for domain_key, module, specs in loaded_modules:
        for export_name in getattr(module, 'SERVER_EXPORTS', ()):
            setattr(srv, export_name, getattr(module, export_name))
        for spec in specs:
            setattr(srv, spec.fn.__name__, spec.fn)
            tool_domains[spec.name] = domain_key
            if resolved.allows(spec.name, domain_key):
                tool_protocol.register_structured_tool(mcp, spec.fn, name=spec.name, description=spec.description)
                registered_names.append(spec.name)
    srv._ACTIVE_TOOL_PROFILE = resolved.profile
    srv._AVAILABLE_TOOL_PROFILES = list(AVAILABLE_TOOL_PROFILES)
    srv._TOOL_DOMAINS = tool_domains
    srv._UNLOADED_TOOL_DOMAINS = unloaded_domains
    return {'tool_profile': resolved.profile, 'available_tool_profiles': list(AVAILABLE_TOOL_PROFILES), 'registered_tool_count': len(registered_names), 'registered_tools': registered_names}
__all__ = ['AVAILABLE_TOOL_PROFILES', 'CORE_PROFILE_DOMAINS', 'CORE_PROFILE_TOOLS', 'DEFAULT_TOOL_PROFILE', 'DOMAIN_ALIASES', 'DOMAIN_KEYS', 'DOMAIN_MODULES', 'LAZY_SERVER_EXPORTS', 'ResolvedToolProfile', 'TOOL_PROFILE_ENV', 'ToolSpec', 'collect_module_tools', 'load_domain_module', 'parse_tool_profile', 'profile_required_domains', 'register_tools', 'tool', 'validate_tool_specs']
