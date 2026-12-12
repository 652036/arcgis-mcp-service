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
    TOOL_PROFILE_ENV,
    ResolvedToolProfile,
    ToolSpec,
    collect_module_tools,
    parse_tool_profile,
    required_domains_for_profile,
    tool,
    validate_tool_specs,
)


def load_domain_exports(srv: Any, domain_key: str, module_name: str) -> list[ToolSpec]:
    """Lazily import a domain module and attach its exports and callables onto ``srv``.

    Does not register any tools on ``mcp``; intended for backwards-compatible Python
    attribute resolution under scoped ``ARCGIS_PRO_MCP_TOOL_PROFILE`` configurations.
    """
    module = importlib.import_module(f'arcgis_pro_mcp.tools.{module_name}')
    specs = collect_module_tools(module, domain_key)
    for export_name in getattr(module, 'SERVER_EXPORTS', ()):
        setattr(srv, export_name, getattr(module, export_name))
    tool_domains = getattr(srv, '_TOOL_DOMAINS', None)
    for spec in specs:
        setattr(srv, spec.fn.__name__, spec.fn)
        if isinstance(tool_domains, dict):
            tool_domains[spec.name] = domain_key
    return specs


def register_tools(mcp: Any, srv: Any, *, profile: str | None=None) -> dict[str, Any]:
    """Load profile-required domain modules, export functions onto ``srv``, and register active tools.

    Only domain modules needed by ``ARCGIS_PRO_MCP_TOOL_PROFILE`` are imported at startup.
    Remaining domain modules are recorded in ``srv._UNLOADED_TOOL_DOMAINS`` for on-demand
    PEP 562 resolution via ``server.__getattr__`` without registering them on ``mcp``.
    """
    resolved = parse_tool_profile(profile)
    needed_domains = required_domains_for_profile(resolved)
    loaded_modules: list[tuple[str, Any, list[ToolSpec]]] = []
    unloaded_domains: dict[str, str] = {}
    all_specs: list[ToolSpec] = []
    for domain_key, module_name in DOMAIN_MODULES:
        if domain_key not in needed_domains:
            unloaded_domains[domain_key] = module_name
            continue
        module = importlib.import_module(f'arcgis_pro_mcp.tools.{module_name}')
        specs = collect_module_tools(module, domain_key)
        loaded_modules.append((domain_key, module, specs))
        all_specs.extend(specs)
    required_core = CORE_PROFILE_TOOLS if (resolved.include_all or bool(resolved.explicit_tools)) else frozenset()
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
__all__ = ['AVAILABLE_TOOL_PROFILES', 'CORE_PROFILE_DOMAINS', 'CORE_PROFILE_TOOLS', 'DEFAULT_TOOL_PROFILE', 'DOMAIN_ALIASES', 'DOMAIN_KEYS', 'DOMAIN_MODULES', 'ResolvedToolProfile', 'TOOL_PROFILE_ENV', 'ToolSpec', 'collect_module_tools', 'load_domain_exports', 'parse_tool_profile', 'register_tools', 'required_domains_for_profile', 'tool', 'validate_tool_specs']
