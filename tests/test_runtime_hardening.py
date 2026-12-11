"""Tests for runtime offload, HTTP/1.1 loopback pooling, probe executors, bounds, and lazy imports."""
from __future__ import annotations

import http.client
import io
import json
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch

from arcgis_pro_mcp import _gp_common, pro_attach, sdk_bridge, server, workspace_listing


class RuntimeHardeningTests(unittest.TestCase):
    def test_pro_attach_read_json_response_enforces_max_response_bytes(self) -> None:
        oversized = io.BytesIO(b"x" * (pro_attach._MAX_RESPONSE_BYTES + 16))
        with self.assertRaisesRegex(RuntimeError, "超过大小限制"):
            pro_attach._read_json_response(oversized)

        valid = io.BytesIO(json.dumps({"ok": True}).encode("utf-8"))
        self.assertEqual(pro_attach._read_json_response(valid), {"ok": True})

    def test_list_sde_catalog_enforces_cap_for_huge_max_items(self) -> None:
        env = SimpleNamespace(workspace="init")
        fake_arcpy = SimpleNamespace(
            env=env,
            ListFeatureClasses=lambda _wc, _ft, fd: (
                [f"root_{i}" for i in range(1500)]
                if fd is None
                else [f"nested_{fd}_{i}" for i in range(1000)]
            ),
            ListDatasets=lambda _wc, _dt: ["FD1", "FD2"],
            ListTables=lambda _wc: [f"tbl_{i}" for i in range(2500)],
        )
        fcs, tables = workspace_listing.list_sde_catalog(fake_arcpy, "demo.sde", max_items=100000)
        self.assertEqual(len(fcs), 2000)
        self.assertEqual(len(tables), 2000)

    def test_http11_loopback_connection_reuse_and_stale_get_retry(self) -> None:
        connection_ids: list[int] = []
        lock = threading.Lock()

        class KeepAliveHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                with lock:
                    connection_ids.append(self.connection.fileno())
                body = json.dumps({"ok": True, "path": self.path}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), KeepAliveHandler)
        httpd.daemon_threads = True
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        pool = _gp_common.LoopbackHTTPConnectionPool(max_idle_per_host=4)
        opener = _gp_common._PooledLoopbackOpener(pool)
        try:
            for i in range(4):
                req = urllib.request.Request(f"http://127.0.0.1:{port}/health?i={i}", method="GET")
                with opener.open(req, timeout=2.0) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(payload["ok"])
            self.assertEqual(len(connection_ids), 4)
            # All 4 sequential GETs should reuse the same keep-alive socket fd on the server
            self.assertEqual(len(set(connection_ids)), 1)
        finally:
            pool.close_all()
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=2)

    def test_mutating_request_cannot_borrow_idle_connection_or_replay(self) -> None:
        pool = _gp_common.LoopbackHTTPConnectionPool()
        stale_idle = Mock()
        pool._release(("127.0.0.1", 4321), stale_idle)
        fresh = Mock()
        fresh.getresponse.side_effect = http.client.RemoteDisconnected()
        with (
            patch.object(_gp_common.http.client, "HTTPConnection", return_value=fresh) as create,
            self.assertRaises(urllib.error.URLError),
        ):
            pool.request(
                host="127.0.0.1",
                port=4321,
                method="POST",
                target="/call",
                url="http://127.0.0.1:4321/call",
                headers={"Connection": "keep-alive"},
                body=b"{}",
                timeout=2,
            )
        stale_idle.request.assert_not_called()
        create.assert_called_once_with("127.0.0.1", 4321, timeout=2)
        fresh.request.assert_called_once_with("POST", "/call", body=b"{}", headers={"Connection": "close"})
        fresh.close.assert_called_once()
        pool.close_all()

    def test_shared_probe_executors_reused_in_pro_attach_and_sdk_bridge(self) -> None:
        pool_a1 = pro_attach._get_probe_executor()
        pool_a2 = pro_attach._get_probe_executor()
        self.assertIs(pool_a1, pool_a2)

        pool_s1 = sdk_bridge._get_probe_executor()
        pool_s2 = sdk_bridge._get_probe_executor()
        self.assertIs(pool_s1, pool_s2)

    def test_bounded_list_and_message_tools_enforce_max_items(self) -> None:
        fake_arcpy = SimpleNamespace(
            GetMessageCount=lambda: 15,
            GetMessage=lambda idx: f"msg-{idx}",
            ListToolboxes=lambda: [f"tb-{i}" for i in range(12)],
            ListTools=lambda _pat: [f"tool-{i}" for i in range(10)],
        )
        with patch.object(server, "_arcpy", return_value=fake_arcpy):
            msgs = json.loads(server.arcgis_pro_gp_get_messages(max_items=5))
            self.assertEqual(msgs["count"], 5)
            self.assertEqual(msgs["total_count"], 15)
            self.assertTrue(msgs["truncated"])

            tbs = json.loads(server.arcgis_pro_gp_list_toolboxes(max_items=4))
            self.assertEqual(tbs["count"], 4)
            self.assertEqual(tbs["total_count"], 12)
            self.assertTrue(tbs["truncated"])

            tools = json.loads(server.arcgis_pro_gp_list_tools_in_toolbox("analysis", max_items=3))
            self.assertEqual(tools["count"], 3)
            self.assertEqual(tools["total_count"], 10)
            self.assertTrue(tools["truncated"])

    def test_deferred_backend_imports_on_server_startup(self) -> None:
        code = (
            "import sys, json\n"
            "import arcgis_pro_mcp.server as s\n"
            "eager_before = {\n"
            "  'lidar': 'arcgis_pro_mcp.lidar' in sys.modules,\n"
            "  'geocoding': 'arcgis_pro_mcp.geocoding' in sys.modules,\n"
            "  'utility_network': 'arcgis_pro_mcp.utility_network' in sys.modules,\n"
            "}\n"
            "_ = s.lidar\n"
            "after = 'arcgis_pro_mcp.lidar' in sys.modules\n"
            "print(json.dumps({'before': eager_before, 'after_lidar': after}))\n"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
        result = json.loads(proc.stdout.strip())
        self.assertFalse(result["before"]["lidar"])
        self.assertFalse(result["before"]["geocoding"])
        self.assertFalse(result["before"]["utility_network"])
        self.assertTrue(result["after_lidar"])


if __name__ == "__main__":
    unittest.main()
