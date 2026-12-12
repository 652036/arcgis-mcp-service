from __future__ import annotations

import asyncio
import importlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from mcp.server.fastmcp.tools import Tool

from arcgis_pro_mcp import pro_attach, tool_protocol
from arcgis_pro_mcp.tools import (
    AVAILABLE_TOOL_PROFILES,
    CORE_PROFILE_DOMAINS,
    CORE_PROFILE_TOOLS,
    DOMAIN_KEYS,
    DOMAIN_MODULES,
    TOOL_PROFILE_ENV,
    collect_module_tools,
    parse_tool_profile,
    required_domains_for_profile,
)


def _fresh_import_server(profile: str | None = None):
    """Import arcgis_pro_mcp.server freshly under an isolated ARCGIS_PRO_MCP_TOOL_PROFILE."""
    env_override: dict[str, str] = {}
    if profile is not None:
        env_override[TOOL_PROFILE_ENV] = profile
    previous = sys.modules.pop("arcgis_pro_mcp.server", None)
    try:
        with patch.dict(os.environ, env_override, clear=(profile is None)):
            return importlib.import_module("arcgis_pro_mcp.server"), previous
    except Exception:
        _restore_server(previous)
        raise


def _restore_server(previous: object | None) -> None:
    sys.modules.pop("arcgis_pro_mcp.server", None)
    pkg = sys.modules.get("arcgis_pro_mcp")
    if previous is not None:
        sys.modules["arcgis_pro_mcp.server"] = previous  # type: ignore[assignment]
        if pkg is not None:
            pkg.server = previous  # type: ignore[attr-defined]
    elif pkg is not None and hasattr(pkg, "server"):
        delattr(pkg, "server")


class ToolProfileTests(unittest.TestCase):
    def test_parse_tool_profile_defaults_combinations_and_invalid(self) -> None:
        default_profile = parse_tool_profile("")
        self.assertEqual(default_profile.profile, "full")
        self.assertTrue(default_profile.include_all)

        core = parse_tool_profile("core")
        self.assertEqual(core.profile, "core")
        self.assertFalse(core.include_all)
        self.assertEqual(core.explicit_tools, CORE_PROFILE_TOOLS)

        combo = parse_tool_profile(" core , Editing , RASTER ")
        self.assertEqual(combo.profile, "core,editing,raster")
        self.assertIn("editing", combo.domains)
        self.assertIn("raster", combo.domains)
        self.assertEqual(combo.explicit_tools, CORE_PROFILE_TOOLS)

        aliased = parse_tool_profile("core,sdk,stats,publishing")
        self.assertEqual(aliased.profile, "core,enterprise,stats_network,cartography")

        for bad in ("unknown_profile", "core,", ",editing", "core,nope"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_tool_profile(bad)

    def test_core_profile_shrinks_tools_list_under_90kb_and_keeps_python_exports(self) -> None:
        srv, prev = _fresh_import_server("core")
        try:
            tools = asyncio.run(srv.mcp.list_tools())
            registered_names = {t.name for t in tools}
            self.assertEqual(registered_names, CORE_PROFILE_TOOLS)
            self.assertGreaterEqual(len(tools), 50)
            self.assertLessEqual(len(tools), 75)

            payload = [
                t.model_dump(mode="json", by_alias=True, exclude_none=True)
                for t in tools
            ]
            byte_size = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            self.assertLess(byte_size, 90_000)

            # Backwards compatibility: non-core Python callables stay exported on server
            self.assertTrue(callable(getattr(srv, "arcgis_pro_sdk_bridge_status", None)))
            self.assertTrue(callable(getattr(srv, "arcgis_pro_create_version", None)))

            # Capabilities and environment info report active profile metadata
            with patch.object(srv, "_window_status_fields", return_value={}):
                caps = json.loads(srv.arcgis_pro_server_capabilities())
            self.assertEqual(caps["tool_profile"], "core")
            self.assertEqual(caps["registered_tool_count"], len(CORE_PROFILE_TOOLS))
            self.assertEqual(caps["available_tool_profiles"], list(AVAILABLE_TOOL_PROFILES))
            self.assertEqual(set(caps["registered_tools"]), CORE_PROFILE_TOOLS)

            fake_arcpy = SimpleNamespace(
                GetInstallInfo=lambda: {"Version": "3.4"},
                ProductInfo=lambda: "ArcInfo",
            )
            with patch.object(srv, "_arcpy", return_value=fake_arcpy), patch.object(
                srv, "_window_status_fields", return_value={}
            ):
                env_info = json.loads(srv.arcgis_pro_environment_info())
            self.assertEqual(env_info["tool_profile"], "core")
            self.assertEqual(env_info["registered_tool_count"], len(CORE_PROFILE_TOOLS))
            self.assertEqual(env_info["available_tool_profiles"], list(AVAILABLE_TOOL_PROFILES))

            # install_stdio_proxy wraps only registered tools in core mode
            with patch.object(pro_attach, "in_pro_host", return_value=False):
                wrapped_count = pro_attach.install_stdio_proxy(srv.mcp)
            self.assertEqual(wrapped_count, len(CORE_PROFILE_TOOLS))
        finally:
            _restore_server(prev)

    def test_comma_separated_domain_profile_registers_union(self) -> None:
        srv, prev = _fresh_import_server("core,editing,raster")
        try:
            registered = set(srv.mcp._tool_manager._tools)
            self.assertTrue(CORE_PROFILE_TOOLS.issubset(registered))
            self.assertIn("arcgis_pro_edit_apply", registered)
            self.assertIn("arcgis_pro_create_domain", registered)
            self.assertIn("arcgis_pro_raster_watershed", registered)
            self.assertIn("arcgis_pro_create_mosaic_dataset", registered)
            self.assertNotIn("arcgis_pro_sdk_bridge_status", registered)
            self.assertNotIn("arcgis_pro_create_version", registered)
            self.assertEqual(srv._ACTIVE_TOOL_PROFILE, "core,editing,raster")
        finally:
            _restore_server(prev)

    def test_invalid_profile_env_fails_closed_on_import(self) -> None:
        with self.assertRaises(ValueError):
            _fresh_import_server("core,does_not_exist")

    def test_validate_tool_specs_enforces_uniqueness_and_core_membership(self) -> None:
        from arcgis_pro_mcp.tools import ToolSpec, validate_tool_specs

        dummy = lambda: "{}"  # noqa: E731
        dup_specs = [
            ToolSpec(name="arcgis_pro_dup", description="", fn=dummy, domain="window"),
            ToolSpec(name="arcgis_pro_dup", description="", fn=dummy, domain="project"),
        ]
        with self.assertRaisesRegex(RuntimeError, "Duplicate MCP tool names"):
            validate_tool_specs(dup_specs, required_core_tools=frozenset({"arcgis_pro_dup"}))

        missing_core_specs = [
            ToolSpec(name="arcgis_pro_only_one", description="", fn=dummy, domain="window"),
        ]
        with self.assertRaisesRegex(RuntimeError, "CORE_PROFILE_TOOLS"):
            validate_tool_specs(
                missing_core_specs,
                required_core_tools=frozenset({"arcgis_pro_only_one", "arcgis_pro_missing"}),
            )

    def test_single_pass_schema_build_and_idempotent_finalize(self) -> None:
        orig_from_function = Tool.from_function
        call_count = 0

        def counting_from_function(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return orig_from_function(*args, **kwargs)

        with patch.object(Tool, "from_function", side_effect=counting_from_function):
            srv, prev = _fresh_import_server("core")
            try:
                registered_count = len(srv.mcp._tool_manager._tools)
                self.assertEqual(registered_count, len(CORE_PROFILE_TOOLS))
                # Zero eager Pydantic Tool.from_function builds during fast registration
                self.assertEqual(call_count, 0)
                # Calling finalize_tool_registry again performs ZERO schema rebuilds
                tool_protocol.finalize_tool_registry(srv.mcp)
                self.assertEqual(call_count, 0)
            finally:
                _restore_server(prev)

        call_count = 0
        with patch.object(Tool, "from_function", side_effect=counting_from_function):
            srv, prev = _fresh_import_server("full")
            try:
                registered_count = len(srv.mcp._tool_manager._tools)
                self.assertEqual(registered_count, 460)
                self.assertEqual(call_count, 0)
                tool_protocol.finalize_tool_registry(srv.mcp)
                self.assertEqual(call_count, 0)
            finally:
                _restore_server(prev)

    def test_required_domains_for_profile_matches_profile_scopes(self) -> None:
        self.assertEqual(
            CORE_PROFILE_DOMAINS,
            frozenset({"window", "project", "data", "gp", "raster", "cartography"}),
        )
        self.assertEqual(required_domains_for_profile(parse_tool_profile("full")), DOMAIN_KEYS)
        self.assertEqual(
            required_domains_for_profile(parse_tool_profile("core")),
            CORE_PROFILE_DOMAINS,
        )
        self.assertEqual(
            required_domains_for_profile(parse_tool_profile("window")),
            frozenset({"window"}),
        )
        self.assertEqual(
            required_domains_for_profile(parse_tool_profile("data")),
            frozenset({"data"}),
        )
        self.assertEqual(
            required_domains_for_profile(parse_tool_profile("core,editing,raster")),
            CORE_PROFILE_DOMAINS | {"editing", "raster"},
        )

    def test_cold_subprocess_import_module_counts_across_profiles(self) -> None:
        script = (
            "import json, sys\n"
            "import arcgis_pro_mcp.server as srv\n"
            "from arcgis_pro_mcp.tools._registry import DOMAIN_MODULES\n"
            "lazy_loaded = sorted(m for m in srv._LAZY_BACKEND_MODULES if f'arcgis_pro_mcp.{m}' in sys.modules)\n"
            "tool_mods = sorted(mn for _, mn in DOMAIN_MODULES if f'arcgis_pro_mcp.tools.{mn}' in sys.modules)\n"
            "print(json.dumps({\n"
            "  'lazy_loaded': lazy_loaded,\n"
            "  'tool_protocol_loaded': 'arcgis_pro_mcp.tool_protocol' in sys.modules,\n"
            "  'tool_mods': tool_mods,\n"
            "  'registered_count': len(srv.mcp._tool_manager._tools),\n"
            "}))\n"
        )
        cases = [
            ("full", 10, 460),
            ("core", 6, len(CORE_PROFILE_TOOLS)),
            ("window", 1, 33),
            ("data", 1, 28),
        ]
        for profile, expected_tool_mods, expected_reg in cases:
            with self.subTest(profile=profile):
                env = os.environ.copy()
                env[TOOL_PROFILE_ENV] = profile
                proc = subprocess.run(
                    [sys.executable, "-c", script],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                data = json.loads(proc.stdout.strip())
                self.assertEqual(data["lazy_loaded"], [])
                self.assertTrue(data["tool_protocol_loaded"])
                self.assertEqual(len(data["tool_mods"]), expected_tool_mods)
                self.assertEqual(data["registered_count"], expected_reg)

    def test_lazy_backend_resolution_and_patch_object_compatibility(self) -> None:
        script = (
            "import json, sys\n"
            "from unittest.mock import patch\n"
            "from arcgis_pro_mcp import server\n"
            "before_carto = 'arcgis_pro_mcp.cartography' in sys.modules\n"
            "before_gp = 'arcgis_pro_mcp.gp_generic' in sys.modules\n"
            "before_srefs = 'arcgis_pro_mcp.session_refs' in sys.modules\n"
            "try:\n"
            "    getattr(server, 'definitely_missing_backend_attr')\n"
            "    missing_raised = False\n"
            "except AttributeError:\n"
            "    missing_raised = True\n"
            "after_missing_loaded = [m for m in server._LAZY_BACKEND_MODULES if f'arcgis_pro_mcp.{m}' in sys.modules]\n"
            "carto_mod = server.cartography\n"
            "sentinel = object()\n"
            "with patch.object(server, 'gp_generic', sentinel):\n"
            "    patched_is_sentinel = server.gp_generic is sentinel\n"
            "restored_mod = server.gp_generic\n"
            "with patch('arcgis_pro_mcp.server.gp_generic.generic_gp_enabled', return_value=False):\n"
            "    patched_fn_val = server.gp_generic.generic_gp_enabled()\n"
            "print(json.dumps({\n"
            "  'before_carto': before_carto,\n"
            "  'before_gp': before_gp,\n"
            "  'before_srefs': before_srefs,\n"
            "  'missing_raised': missing_raised,\n"
            "  'after_missing_loaded': after_missing_loaded,\n"
            "  'carto_ok': carto_mod.__name__ == 'arcgis_pro_mcp.cartography',\n"
            "  'patched_is_sentinel': patched_is_sentinel,\n"
            "  'restored_ok': restored_mod.__name__ == 'arcgis_pro_mcp.gp_generic',\n"
            "  'patched_fn_val': patched_fn_val,\n"
            "}))\n"
        )
        env = os.environ.copy()
        env[TOOL_PROFILE_ENV] = "core"
        proc = subprocess.run(
            [sys.executable, "-c", script],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(proc.stdout.strip())
        self.assertFalse(data["before_carto"])
        self.assertFalse(data["before_gp"])
        self.assertFalse(data["before_srefs"])
        self.assertTrue(data["missing_raised"])
        self.assertEqual(data["after_missing_loaded"], [])
        self.assertTrue(data["carto_ok"])
        self.assertTrue(data["patched_is_sentinel"])
        self.assertTrue(data["restored_ok"])
        self.assertFalse(data["patched_fn_val"])

    def test_scoped_profile_lazy_tool_and_cross_domain_server_export_resolution(self) -> None:
        core_script = (
            "import json, sys\n"
            "from unittest.mock import patch\n"
            "from arcgis_pro_mcp import server\n"
            "ent_before = 'arcgis_pro_mcp.tools.enterprise_utility_sdk' in sys.modules\n"
            "fn = getattr(server, 'arcgis_pro_sdk_bridge_status')\n"
            "ent_after = 'arcgis_pro_mcp.tools.enterprise_utility_sdk' in sys.modules\n"
            "in_mcp = 'arcgis_pro_sdk_bridge_status' in server.mcp._tool_manager._tools\n"
            "domain = server._TOOL_DOMAINS.get('arcgis_pro_sdk_bridge_status')\n"
            "orig_ver = server.arcgis_pro_create_version\n"
            "with patch.object(server, 'arcgis_pro_create_version', lambda *a, **kw: 'mocked'):\n"
            "    patched_val = server.arcgis_pro_create_version()\n"
            "restored_same = server.arcgis_pro_create_version is orig_ver\n"
            "try:\n"
            "    getattr(server, 'arcgis_pro_definitely_unknown_tool_xyz')\n"
            "    unknown_tool_raised = False\n"
            "except AttributeError:\n"
            "    unknown_tool_raised = True\n"
            "print(json.dumps({\n"
            "  'ent_before': ent_before,\n"
            "  'callable': callable(fn),\n"
            "  'ent_after': ent_after,\n"
            "  'in_mcp': in_mcp,\n"
            "  'domain': domain,\n"
            "  'patched_val': patched_val,\n"
            "  'restored_same': restored_same,\n"
            "  'unknown_tool_raised': unknown_tool_raised,\n"
            "}))\n"
        )
        env = os.environ.copy()
        env[TOOL_PROFILE_ENV] = "core"
        proc = subprocess.run(
            [sys.executable, "-c", core_script],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        core_data = json.loads(proc.stdout.strip())
        self.assertFalse(core_data["ent_before"])
        self.assertTrue(core_data["callable"])
        self.assertTrue(core_data["ent_after"])
        self.assertFalse(core_data["in_mcp"])
        self.assertEqual(core_data["domain"], "enterprise")
        self.assertEqual(core_data["patched_val"], "mocked")
        self.assertTrue(core_data["restored_same"])
        self.assertTrue(core_data["unknown_tool_raised"])

        carto_script = (
            "import json, sys\n"
            "from unittest.mock import patch\n"
            "from arcgis_pro_mcp import server\n"
            "from arcgis_pro_mcp.tools._registry import DOMAIN_MODULES\n"
            "mods_before = sorted(mn for _, mn in DOMAIN_MODULES if f'arcgis_pro_mcp.tools.{mn}' in sys.modules)\n"
            "try:\n"
            "    getattr(server, 'not_a_real_attr_xyz')\n"
            "    missing_raised = False\n"
            "except AttributeError:\n"
            "    missing_raised = True\n"
            "mods_after_missing = sorted(mn for _, mn in DOMAIN_MODULES if f'arcgis_pro_mcp.tools.{mn}' in sys.modules)\n"
            "helper = server._project_data_source\n"
            "mods_after_export = sorted(mn for _, mn in DOMAIN_MODULES if f'arcgis_pro_mcp.tools.{mn}' in sys.modules)\n"
            "proj_in_mcp = 'arcgis_pro_project_summary' in server.mcp._tool_manager._tools\n"
            "with patch.object(server, '_project_data_source', lambda *a, **kw: 'patched'):\n"
            "    patched_helper = server._project_data_source()\n"
            "restored_helper = server._project_data_source is helper\n"
            "print(json.dumps({\n"
            "  'mods_before': mods_before,\n"
            "  'missing_raised': missing_raised,\n"
            "  'mods_after_missing': mods_after_missing,\n"
            "  'helper_callable': callable(helper),\n"
            "  'mods_after_export': mods_after_export,\n"
            "  'proj_in_mcp': proj_in_mcp,\n"
            "  'patched_helper': patched_helper,\n"
            "  'restored_helper': restored_helper,\n"
            "}))\n"
        )
        env[TOOL_PROFILE_ENV] = "cartography"
        proc = subprocess.run(
            [sys.executable, "-c", carto_script],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        carto_data = json.loads(proc.stdout.strip())
        self.assertEqual(carto_data["mods_before"], ["cartography_publishing"])
        self.assertTrue(carto_data["missing_raised"])
        self.assertEqual(carto_data["mods_after_missing"], ["cartography_publishing"])
        self.assertTrue(carto_data["helper_callable"])
        self.assertEqual(carto_data["mods_after_export"], ["cartography_publishing", "project_map"])
        self.assertFalse(carto_data["proj_in_mcp"])
        self.assertEqual(carto_data["patched_helper"], "patched")
        self.assertTrue(carto_data["restored_helper"])

    def test_lazy_server_exports_and_core_profile_domains_stay_in_sync(self) -> None:
        from arcgis_pro_mcp import server

        discovered_exports: dict[str, tuple[str, str]] = {}
        discovered_core_domains: set[str] = set()
        for domain_key, module_name in DOMAIN_MODULES:
            module = importlib.import_module(f"arcgis_pro_mcp.tools.{module_name}")
            for export_name in getattr(module, "SERVER_EXPORTS", ()):
                discovered_exports[export_name] = (domain_key, module_name)
            specs = collect_module_tools(module, domain_key)
            if any(spec.name in CORE_PROFILE_TOOLS for spec in specs):
                discovered_core_domains.add(domain_key)

        self.assertEqual(server._LAZY_SERVER_EXPORTS, discovered_exports)
        self.assertEqual(CORE_PROFILE_DOMAINS, frozenset(discovered_core_domains))


class ZeroCopyRedactionHotPathTests(unittest.TestCase):
    def test_structured_call_redacts_once_without_json_roundtrip(self) -> None:
        from arcgis_pro_mcp import server
        from arcgis_pro_mcp.redaction import redact_text_values

        def sample_tool() -> str:
            return server._json_dumps(
                {
                    "ok": True,
                    "url": "https://alice:topsecret@portal.example.com/arcgis",
                    "note": "password=my_secret_pw",
                    "custom_obj": Path("C:/demo/token=abc123.aprx"),
                }
            )

        wrapped = tool_protocol._structured_callable(sample_tool)

        # Direct Python call returns indented JSON str and redacts secrets
        direct = sample_tool()
        self.assertIsInstance(direct, str)
        self.assertIn("\n  ", direct)
        self.assertNotIn("topsecret", direct)
        self.assertNotIn("my_secret_pw", direct)

        # Structured MCP call bypasses json.dumps, json.loads, and second redaction
        with patch.object(
            server,
            "_redact_text_values",
            wraps=redact_text_values,
        ) as srv_redact, patch.object(
            tool_protocol,
            "redact_text_values",
            wraps=redact_text_values,
        ) as tp_redact, patch.object(
            server.json,
            "dumps",
            side_effect=AssertionError("json.dumps must not run inside structured MCP call"),
        ), patch.object(
            tool_protocol.json,
            "loads",
            side_effect=AssertionError("json.loads must not run for _PreRedactedPayload"),
        ):
            result = wrapped()

        self.assertIsInstance(result, dict)
        self.assertEqual(srv_redact.call_count, 1)
        self.assertEqual(tp_redact.call_count, 0)
        self.assertNotIn("topsecret", repr(result))
        self.assertNotIn("my_secret_pw", repr(result))
        self.assertNotIn("abc123", repr(result))
        self.assertIsInstance(result["custom_obj"], str)

    def test_structured_payload_normalizes_nested_collections_while_redacting(self) -> None:
        from arcgis_pro_mcp import server

        wrapped = tool_protocol._structured_callable(
            lambda: server._json_dumps({1: [("roads", frozenset({"token=sample-value"})), (None, True, 42)]})
        )
        self.assertEqual(wrapped(), {"1": [["roads", ["token=[REDACTED]"]], [None, True, 42]]})

    def test_non_json_dumps_returns_still_redact_in_structured_wrapper(self) -> None:
        raw_str_fn = tool_protocol._structured_callable(
            lambda: '{"secret_msg": "Bearer super_secret_token_999"}'
        )
        raw_dict_fn = tool_protocol._structured_callable(
            lambda: {"detail": "https://bob:hunter2@db.internal/sde"}
        )

        str_res = raw_str_fn()
        dict_res = raw_dict_fn()

        self.assertNotIn("super_secret_token_999", repr(str_res))
        self.assertNotIn("hunter2", repr(dict_res))


class ProjectCacheLruTests(unittest.TestCase):
    def setUp(self) -> None:
        from arcgis_pro_mcp import server

        self._server = server
        self._orig_max = server._PROJECT_CACHE_MAX_SIZE
        server.clear_project_cache()

    def tearDown(self) -> None:
        self._server.configure_project_cache(self._orig_max)
        self._server.clear_project_cache()

    def test_project_cache_is_bounded_lru_ordered_dict(self) -> None:
        srv = self._server
        self.assertIsInstance(srv._PROJECT_CACHE, OrderedDict)
        self.assertEqual(srv.DEFAULT_MAX_PROJECT_CACHE, 16)
        self.assertEqual(srv.configure_project_cache(3), 3)

        with tempfile.TemporaryDirectory() as root:
            paths = []
            for name in ("a.aprx", "b.aprx", "c.aprx", "d.aprx"):
                p = Path(root) / name
                p.touch()
                paths.append(str(p))

            opened = {os.path.realpath(p): SimpleNamespace(name=p) for p in paths}
            arcgis_project = MagicMock(side_effect=lambda p: opened[os.path.realpath(p)])
            fake_arcpy = SimpleNamespace(mp=SimpleNamespace(ArcGISProject=arcgis_project))

            with patch.dict(
                os.environ,
                {"ARCGIS_PRO_MCP_PROJECT_ROOTS": root},
                clear=True,
            ), patch.object(srv, "_arcpy", return_value=fake_arcpy):
                srv._open_project(paths[0])  # [a]
                srv._open_project(paths[1])  # [a, b]
                srv._open_project(paths[2])  # [a, b, c]
                # Touch 'a' so 'b' becomes the LRU entry
                srv._open_project(paths[0])  # [b, c, a]
                # Opening 'd' evicts 'b'
                srv._open_project(paths[3])  # [c, a, d]

            stats = srv.project_cache_stats()
            self.assertEqual(stats["size"], 3)
            self.assertEqual(stats["max_size"], 3)
            self.assertEqual(
                stats["keys"],
                [
                    srv._project_cache_key(paths[2]),
                    srv._project_cache_key(paths[0]),
                    srv._project_cache_key(paths[3]),
                ],
            )
            self.assertNotIn(srv._project_cache_key(paths[1]), srv._PROJECT_CACHE)

            # Shrinking capacity evicts oldest entries immediately
            srv.configure_project_cache(1)
            self.assertEqual(
                list(srv._PROJECT_CACHE.keys()),
                [srv._project_cache_key(paths[3])],
            )

        with self.assertRaises(ValueError):
            srv.configure_project_cache(0)

    def test_project_cache_thread_safety_under_concurrent_opens(self) -> None:
        srv = self._server
        srv.configure_project_cache(4)

        with tempfile.TemporaryDirectory() as root:
            paths = []
            for idx in range(12):
                p = Path(root) / f"proj_{idx}.aprx"
                p.touch()
                paths.append(str(p))

            fake_arcpy = SimpleNamespace(
                mp=SimpleNamespace(ArcGISProject=lambda p: SimpleNamespace(path=p))
            )
            errors: list[BaseException] = []

            def worker(worker_id: int) -> None:
                try:
                    for step in range(25):
                        srv._open_project(paths[(worker_id + step) % len(paths)])
                        srv.project_cache_stats()
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            with patch.dict(
                os.environ,
                {"ARCGIS_PRO_MCP_PROJECT_ROOTS": root},
                clear=True,
            ), patch.object(srv, "_arcpy", return_value=fake_arcpy):
                threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

            self.assertEqual(errors, [])
            self.assertLessEqual(len(srv._PROJECT_CACHE), 4)


if __name__ == "__main__":
    unittest.main()
