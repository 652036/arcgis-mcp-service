from __future__ import annotations

import os
import sys
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from arcgis_pro_mcp import pro_attach, pro_host, server


class ProHostTests(unittest.TestCase):
    def test_window_host_endpoint_is_exclusive(self) -> None:
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

        first = pro_host._ExclusiveThreadingHTTPServer(("127.0.0.1", 0), Handler)
        try:
            port = int(first.server_address[1])
            with self.assertRaises(OSError):
                pro_host._ExclusiveThreadingHTTPServer(("127.0.0.1", port), Handler)
        finally:
            first.server_close()

    def test_client_environment_applies_allowlist_and_restores_process(self) -> None:
        with patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_EXPORT_ROOT": r"C:\\before",
            },
            clear=True,
        ):
            with pro_host._client_environment({"ARCGIS_PRO_MCP_ALLOW_WRITE": "0"}):
                self.assertEqual(os.environ["ARCGIS_PRO_MCP_ALLOW_WRITE"], "0")
                self.assertNotIn("ARCGIS_PRO_MCP_EXPORT_ROOT", os.environ)
                self.assertEqual(os.environ[pro_host.ENV_IN_HOST], "1")
            self.assertEqual(os.environ["ARCGIS_PRO_MCP_ALLOW_WRITE"], "1")
            self.assertEqual(os.environ["ARCGIS_PRO_MCP_EXPORT_ROOT"], r"C:\\before")
            self.assertNotIn(pro_host.ENV_IN_HOST, os.environ)

    def test_client_environment_rejects_unknown_keys(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "不允许的键"):
            with pro_host._client_environment({"PATH": "bad"}):
                pass

    def test_current_project_rejects_unsaved_project_identity(self) -> None:
        fake_arcpy = SimpleNamespace(
            mp=SimpleNamespace(ArcGISProject=lambda _target: SimpleNamespace(filePath=""))
        )
        with patch.dict(sys.modules, {"arcpy": fake_arcpy}):
            with self.assertRaisesRegex(RuntimeError, "尚未保存"):
                pro_host._current_project()

    def test_invoke_tool_accepts_only_current_project(self) -> None:
        calls: list[str] = []

        def tool_fn(aprx_path: str) -> str:
            calls.append(aprx_path)
            return f"{aprx_path}:{os.environ.get('ARCGIS_PRO_MCP_ALLOW_WRITE')}"

        manager = SimpleNamespace(get_tool=lambda name: SimpleNamespace(fn=tool_fn))
        fake_mcp = SimpleNamespace(_tool_manager=manager)
        with patch.object(server, "mcp", fake_mcp):
            with self.assertRaisesRegex(RuntimeError, "只接受 aprx_path=CURRENT"):
                pro_host._invoke_tool("demo", {"aprx_path": r"C:\\demo.aprx"}, {})
            with self.assertRaisesRegex(RuntimeError, "必须显式携带|只接受"):
                pro_host._invoke_tool("demo", {}, {})
            result = pro_host._invoke_tool(
                "demo",
                {"aprx_path": "current"},
                {"ARCGIS_PRO_MCP_ALLOW_WRITE": "0"},
            )
        self.assertEqual(result, "CURRENT:0")
        self.assertEqual(calls, ["CURRENT"])

    def test_clear_state_only_removes_own_session(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "state.json"
            with patch.object(pro_host, "state_path", return_value=str(path)):
                pro_host._write_state(17865, r"C:\current.aprx", "new", "secret", 1.0)
                pro_host._clear_state("old")
                self.assertTrue(path.exists())
                pro_host._clear_state("new")
                self.assertFalse(path.exists())

    def test_job_cancel_and_claim_are_atomic(self) -> None:
        cancelled = pro_host._Job({}, "cancelled")
        self.assertTrue(cancelled.cancel_if_queued())
        self.assertFalse(cancelled.claim())

        running = pro_host._Job({}, "running")
        self.assertTrue(running.claim())
        self.assertFalse(running.cancel_if_queued())
        running.finish("SUCCEEDED")
        self.assertEqual(running.state, "SUCCEEDED")

        expired = pro_host._Job({}, "expired")
        expired.deadline = 0
        self.assertFalse(expired.claim())
        self.assertEqual(expired.state, "CANCELLED")

    def test_automatic_multi_instance_and_explicit_port_state_paths_are_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            with (
                patch.dict(os.environ, {}, clear=False),
                patch.object(
                    pro_attach,
                    "default_state_directory",
                    return_value=Path(root),
                ),
            ):
                os.environ.pop(pro_attach.ENV_PORT, None)
                default_path = pro_attach.state_path()
                self.assertEqual(pro_host._candidate_ports(), [pro_attach.DEFAULT_PORT, 0])

                with patch.dict(
                    os.environ,
                    {pro_attach.ENV_PORT: str(pro_attach.DEFAULT_PORT)},
                ):
                    self.assertEqual(pro_attach.state_path(), default_path)
                    self.assertEqual(pro_host._candidate_ports(), [pro_attach.DEFAULT_PORT])

                explicit_ports = (19001, 19002)
                explicit_paths: list[str] = []
                for port in explicit_ports:
                    with patch.dict(os.environ, {pro_attach.ENV_PORT: str(port)}):
                        path = pro_attach.state_path()
                        explicit_paths.append(path)
                        self.assertEqual(path, pro_attach.state_path())
                        self.assertEqual(pro_host._candidate_ports(), [port])

            self.assertEqual(len({default_path, *explicit_paths}), 3)
            self.assertEqual(Path(default_path).name, pro_attach.STATE_NAME)
            self.assertIn("19001", Path(explicit_paths[0]).name)
            self.assertIn("19002", Path(explicit_paths[1]).name)



    def test_write_console_survives_cp1252_stdout(self) -> None:
        import io

        buf = io.BytesIO()
        narrow = io.TextIOWrapper(buf, encoding="cp1252", errors="strict")
        with patch.object(sys, "stdout", narrow):
            pro_host._write_console("已接入 ArcGIS Pro 当前窗口\n")
            pro_host._write_console("窗口宿主已停止。\n")
        self.assertGreater(buf.tell(), 0)

    def test_prefer_replace_errors_makes_print_safe_on_cp1252(self) -> None:
        import io

        buf = io.BytesIO()
        narrow = io.TextIOWrapper(buf, encoding="cp1252", errors="strict")
        with patch.object(sys, "stdout", narrow), patch.object(sys, "stderr", narrow):
            # Without replace-mode, this print raises UnicodeEncodeError on cp1252.
            with self.assertRaises(UnicodeEncodeError):
                print("工程：demo")
            pro_host._prefer_replace_errors_on_stdio()
            print("工程：demo")

    def test_prune_stale_state_files_only_removes_unreachable_dead_pid_records(self) -> None:
        import secrets
        import socket

        from arcgis_pro_mcp.private_state import write_private_json

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            closed_port = int(sock.getsockname()[1])

        with tempfile.TemporaryDirectory() as root:
            root_path = Path(root)
            dead_session = secrets.token_hex(16)
            dead_state = {
                "service": pro_attach.SERVICE_NAME,
                "protocol_version": pro_attach.PROTOCOL_VERSION,
                "package_version": pro_attach.PACKAGE_VERSION,
                "port": closed_port,
                "pid": 99999992,
                "project": r"C:\GIS\dead.aprx",
                "session_id": dead_session,
                "token": "dead-token",
            }
            dead_inst = root_path / f"arcgis-pro-mcp-instance-99999992-{dead_session}.json"
            dead_compat = root_path / f"arcgis-pro-mcp-host-{closed_port}.json"
            write_private_json(dead_inst, dead_state, temp_tag=dead_session)
            write_private_json(dead_compat, dead_state, temp_tag=dead_session)

            live_session = secrets.token_hex(16)
            live_pid = os.getpid()
            live_state = {
                **dead_state,
                "pid": live_pid,
                "session_id": live_session,
                "project": r"C:\GIS\busy.aprx",
            }
            live_inst = root_path / f"arcgis-pro-mcp-instance-{live_pid}-{live_session}.json"
            write_private_json(live_inst, live_state, temp_tag=live_session)

            with patch.object(pro_attach, "HEALTH_TIMEOUT", 0.05):
                removed = pro_attach.prune_stale_state_files(directory=root_path)
            self.assertEqual(removed, 2)
            self.assertFalse(dead_inst.exists())
            self.assertFalse(dead_compat.exists())
            self.assertTrue(live_inst.exists())

    def test_invoke_tool_enforces_project_roots_and_unrooted_opt_out(self) -> None:
        calls: list[str] = []

        def tool_fn(aprx_path: str) -> str:
            calls.append(aprx_path)
            return "ok"

        manager = SimpleNamespace(get_tool=lambda name: SimpleNamespace(fn=tool_fn))
        fake_mcp = SimpleNamespace(_tool_manager=manager)
        with (
            tempfile.TemporaryDirectory() as allowed_root,
            tempfile.TemporaryDirectory() as outside_root,
            patch.object(server, "mcp", fake_mcp),
        ):
            outside = str(Path(outside_root) / "project.aprx")
            with self.assertRaisesRegex(RuntimeError, "ARCGIS_PRO_MCP_PROJECT_ROOTS"):
                pro_host._invoke_tool(
                    "demo",
                    {"aprx_path": "CURRENT"},
                    {"ARCGIS_PRO_MCP_PROJECT_ROOTS": allowed_root},
                    current_project=object(),
                    current_project_path=outside,
                )
            self.assertEqual(calls, [])

            res = pro_host._invoke_tool(
                "demo",
                {"aprx_path": "CURRENT"},
                {
                    "ARCGIS_PRO_MCP_PROJECT_ROOTS": allowed_root,
                    "ARCGIS_PRO_MCP_ALLOW_UNROOTED_CURRENT": "1",
                },
                current_project=object(),
                current_project_path=outside,
            )
            self.assertEqual(res, "ok")
            self.assertEqual(calls, ["CURRENT"])

    def test_invoke_tool_enforces_forwarded_profile_and_pydantic_argument_validation(self) -> None:
        from mcp.server.fastmcp import FastMCP

        local_mcp = FastMCP("pro-host-validation-test")
        received: list[tuple[str, int]] = []

        @local_mcp.tool(name="arcgis_pro_list_maps")
        def list_maps(aprx_path: str, limit: int = 10) -> str:
            received.append((aprx_path, limit))
            return f"{aprx_path}:{limit}"

        @local_mcp.tool(name="arcgis_pro_create_version")
        def create_version(aprx_path: str) -> str:
            return aprx_path

        with patch.object(server, "mcp", local_mcp):
            # Non-core tool rejected when client forwards ARCGIS_PRO_MCP_TOOL_PROFILE=core
            with self.assertRaisesRegex(RuntimeError, "不在当前工具配置"):
                pro_host._invoke_tool(
                    "arcgis_pro_create_version",
                    {"aprx_path": "CURRENT"},
                    {"ARCGIS_PRO_MCP_TOOL_PROFILE": "core"},
                )
            # Invalid argument type rejected by Pydantic arg_model
            with self.assertRaisesRegex(RuntimeError, "参数校验失败"):
                pro_host._invoke_tool(
                    "arcgis_pro_list_maps",
                    {"aprx_path": "CURRENT", "limit": "not_an_int"},
                    {"ARCGIS_PRO_MCP_TOOL_PROFILE": "core"},
                )
            # Unknown argument rejected
            with self.assertRaisesRegex(RuntimeError, "未知参数"):
                pro_host._invoke_tool(
                    "arcgis_pro_list_maps",
                    {"aprx_path": "CURRENT", "unexpected_param": 1},
                    {"ARCGIS_PRO_MCP_TOOL_PROFILE": "core"},
                )
            # Valid call succeeds with coerced/validated args
            out = pro_host._invoke_tool(
                "arcgis_pro_list_maps",
                {"aprx_path": "CURRENT", "limit": 5},
                {"ARCGIS_PRO_MCP_TOOL_PROFILE": "core"},
            )
            self.assertEqual(out, "CURRENT:5")
            self.assertEqual(received, [("CURRENT", 5)])

    def test_exclusive_http_server_enforces_max_concurrent_connections(self) -> None:
        import json
        import threading
        import urllib.error
        import urllib.request

        entered = threading.Event()
        release = threading.Event()

        class SlowHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                entered.set()
                release.wait(timeout=3.0)
                body = b'{"ok": true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = pro_host._ExclusiveThreadingHTTPServer(
            ("127.0.0.1", 0),
            SlowHandler,
            max_connections=1,
        )
        httpd.daemon_threads = True
        port = int(httpd.server_address[1])
        thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.02},
            daemon=True,
        )
        thread.start()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        first_status: list[int] = []

        def first_req() -> None:
            with opener.open(f"http://127.0.0.1:{port}/slow", timeout=3.0) as resp:
                first_status.append(int(resp.status))

        t1 = threading.Thread(target=first_req, daemon=True)
        try:
            t1.start()
            self.assertTrue(entered.wait(timeout=2.0))
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(f"http://127.0.0.1:{port}/second", timeout=2.0)
            self.assertEqual(ctx.exception.code, 503)
            err_body = json.loads(ctx.exception.read().decode("utf-8"))
            self.assertIn("concurrent connections", err_body["error"])
        finally:
            release.set()
            t1.join(timeout=2.0)
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=2.0)
        self.assertEqual(first_status, [200])


if __name__ == "__main__":
    unittest.main()
