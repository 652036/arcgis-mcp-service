from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from arcgis_pro_mcp import private_state, sdk_bridge


def _future_utc(seconds: int = 300) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


class SdkBridgeClientTests(unittest.TestCase):
    def setUp(self) -> None:
        sdk_bridge.clear_local_sessions()
        self.temp = tempfile.TemporaryDirectory()
        self.project = str(Path(self.temp.name) / "project.aprx")
        Path(self.project).touch()
        self.discovery = sdk_bridge._Discovery(
            path=str(Path(self.temp.name) / f"bridge-{os.getpid()}.json"),
            protocol_version="1",
            process_id=os.getpid(),
            port=50000,
            token="bearer-secret",
            server_session_id="server-session",
            created_at_utc=_future_utc(0),
        )
        self.env = patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_PROJECT_ROOTS": self.temp.name,
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE": "1",
            },
            clear=True,
        )
        self.env.start()

    def tearDown(self) -> None:
        sdk_bridge.clear_local_sessions()
        self.env.stop()
        self.temp.cleanup()

    def _acquire(
        self,
        *,
        lease_id: str = "lease-secret",
        expires_at_utc: str | None = None,
    ) -> str:
        response = {
            "ok": True,
            "lease": {
                "leaseId": lease_id,
                "serverSessionId": "server-session",
                "projectUri": self.project,
                "generation": 7,
                "expiresAtUtc": expires_at_utc or _future_utc(300),
            },
        }
        with (
            patch.object(sdk_bridge, "_discoveries", return_value=[self.discovery]),
            patch.object(sdk_bridge, "_request", return_value=response),
        ):
            result = sdk_bridge.acquire_lease(
                self.project,
                process_id=self.discovery.process_id,
            )
        self.assertNotIn(lease_id, str(result))
        self.assertNotIn("bearer-secret", str(result))
        self.assertEqual(result["lease_generation"], 7)
        return result["sdk_session_ref"]

    def test_acquire_hides_secrets_and_tracks_generation(self) -> None:
        reference = self._acquire()
        self.assertTrue(reference.startswith("arcgis-sdk-session:"))

    def test_edit_undo_sends_concurrency_preconditions(self) -> None:
        reference = self._acquire()
        with patch.object(
            sdk_bridge, "_request", return_value={"ok": True, "edit": {}}
        ) as request:
            sdk_bridge.edit_command(
                reference,
                "undo",
                expected_edit_generation=11,
                expected_map_uri="map://active",
                confirm=True,
            )
        body = request.call_args.kwargs["body"]
        self.assertEqual(body["expectedEditGeneration"], 11)
        self.assertEqual(body["expectedMapUri"], "map://active")

    def test_discard_requires_second_confirmation(self) -> None:
        reference = self._acquire()
        with self.assertRaisesRegex(RuntimeError, "confirm_discard_all"):
            sdk_bridge.edit_command(
                reference,
                "discard",
                expected_edit_generation=11,
                confirm=True,
            )

    def test_job_submit_validates_shape_before_transport(self) -> None:
        reference = self._acquire()
        with patch.object(sdk_bridge, "_request") as request:
            with self.assertRaisesRegex(RuntimeError, "tool_name"):
                sdk_bridge.start_gp_job(
                    reference,
                    "management.CopyFeatures;evil",
                    ["in", "out"],
                    confirm=True,
                )
        request.assert_not_called()

    def test_status_never_exposes_discovery_token(self) -> None:
        with (
            patch.object(sdk_bridge, "_discoveries", return_value=[self.discovery]),
            patch.object(
                sdk_bridge,
                "_request",
                return_value={
                    "ok": True,
                    "protocolVersion": "1",
                    "processId": self.discovery.process_id,
                    "port": self.discovery.port,
                    "serverSessionId": "server-session",
                    "writeEnabled": True,
                    "featureEditsEnabled": True,
                    "gpAllowlistCount": 3,
                    "typedGpContracts": ["management.CopyFeatures"],
                    "capabilities": {"contextSnapshot": True},
                    "context": {"projectUri": self.project},
                },
            ),
        ):
            result = sdk_bridge.bridge_status()
        self.assertNotIn("bearer-secret", str(result))
        self.assertNotIn("server-session", str(result))
        self.assertTrue(result["bridges"][0]["feature_edits_enabled"])
        self.assertEqual(
            result["bridges"][0]["typed_gp_contracts"],
            ["management.CopyFeatures"],
        )

    def test_context_and_camera_use_lease_and_exact_cas_body(self) -> None:
        reference = self._acquire()
        with patch.object(
            sdk_bridge,
            "_request",
            return_value={"ok": True, "context": {"contextGeneration": 9}},
        ) as request:
            sdk_bridge.context_snapshot(reference)
            self.assertEqual(request.call_args.args[2], "/v1/context")
            sdk_bridge.set_camera(
                reference,
                "map://active",
                9,
                3857,
                x=1,
                y=2,
                scale=5000,
                duration_milliseconds=250,
                confirm=True,
            )
        body = request.call_args.kwargs["body"]
        self.assertEqual(
            body,
            {
                "confirm": True,
                "expectedMapUri": "map://active",
                "expectedContextGeneration": 9,
                "expectedSpatialReferenceWkid": 3857,
                "durationMilliseconds": 250,
                "x": 1.0,
                "y": 2.0,
                "scale": 5000.0,
            },
        )

    def test_camera_rejects_invalid_values_before_transport(self) -> None:
        reference = self._acquire()
        with patch.object(sdk_bridge, "_request") as request:
            with self.assertRaisesRegex(RuntimeError, "pitch"):
                sdk_bridge.set_camera(
                    reference,
                    "map://active",
                    9,
                    3857,
                    pitch=91,
                    confirm=True,
                )
        request.assert_not_called()

    def test_active_time_requires_explicit_offset_and_pairs(self) -> None:
        reference = self._acquire()
        with self.assertRaisesRegex(RuntimeError, "同时提供"):
            sdk_bridge.set_active_time(
                reference,
                "map://active",
                9,
                start_time="2026-09-03T00:00:00Z",
                confirm=True,
            )
        with self.assertRaisesRegex(RuntimeError, "UTC offset"):
            sdk_bridge.set_active_time(
                reference,
                "map://active",
                9,
                start_time="2026-09-03T00:00:00",
                end_time="2026-09-04T00:00:00",
                confirm=True,
            )

    def test_create_feature_converts_geometry_contract(self) -> None:
        reference = self._acquire()
        geometry = {
            "type": "polygon",
            "spatial_reference_wkid": 3857,
            "coordinates": [[0, 0], [1, 0], [1, 1], [0, 0]],
        }
        with patch.object(
            sdk_bridge,
            "_request",
            return_value={"ok": True, "edit": {"affectedCount": 1}},
        ) as request:
            sdk_bridge.create_feature(
                reference,
                "map://active",
                9,
                "layer://roads",
                4,
                geometry,
                attributes={"Name": "new"},
                confirm=True,
            )
        body = request.call_args.kwargs["body"]
        self.assertEqual(body["geometry"]["spatialReferenceWkid"], 3857)
        self.assertNotIn("spatial_reference_wkid", body["geometry"])
        self.assertEqual(body["expectedEditGeneration"], 4)

    def test_modify_selected_features_sends_selection_cas(self) -> None:
        reference = self._acquire()
        digest = "a" * 64
        with patch.object(
            sdk_bridge,
            "_request",
            return_value={"ok": True, "edit": {"affectedCount": 2}},
        ) as request:
            sdk_bridge.modify_selected_features(
                reference,
                "map://active",
                9,
                "layer://roads",
                4,
                6,
                2,
                digest,
                attributes={"Status": 1},
                confirm=True,
            )
        body = request.call_args.kwargs["body"]
        self.assertEqual(body["expectedSelectionGeneration"], 6)
        self.assertEqual(body["expectedCount"], 2)
        self.assertEqual(body["expectedOidDigest"], digest)

    def test_delete_selected_features_requires_second_confirmation(self) -> None:
        reference = self._acquire()
        with patch.object(sdk_bridge, "_request") as request:
            with self.assertRaisesRegex(RuntimeError, "confirm_delete_selection"):
                sdk_bridge.delete_selected_features(
                    reference,
                    "map://active",
                    9,
                    "layer://roads",
                    4,
                    6,
                    2,
                    "b" * 64,
                    confirm=True,
                )
        request.assert_not_called()

    def test_discovery_enforces_private_acl_and_rejects_reparse_points(self) -> None:
        with tempfile.TemporaryDirectory() as local_app_data:
            bridge_dir = Path(local_app_data) / "ArcGISProMcp" / "sdk-bridge"
            trusted_path = bridge_dir / "bridge-42.json"
            document = {
                "protocolVersion": "1",
                "processId": 42,
                "port": 51234,
                "token": "bridge-secret-token",
                "serverSessionId": "session-42",
                "createdAtUtc": _future_utc(0),
            }
            private_state.write_private_json(trusted_path, document, temp_tag="bridge42")
            with patch.dict(os.environ, {"LOCALAPPDATA": local_app_data}, clear=False):
                discovered = sdk_bridge._discoveries()
                self.assertEqual(len(discovered), 1)
                self.assertEqual(discovered[0].process_id, 42)
                self.assertEqual(discovered[0].port, 51234)

                # Reparse point / junction on discovery directory must fail closed.
                with patch.object(sdk_bridge, "is_reparse_or_link", return_value=True):
                    self.assertEqual(sdk_bridge._discoveries(), [])

        # Plain temp directory/file without private ACL must fail closed.
        with tempfile.TemporaryDirectory() as untrusted_root:
            untrusted_dir = Path(untrusted_root) / "ArcGISProMcp" / "sdk-bridge"
            untrusted_dir.mkdir(parents=True, exist_ok=True)
            untrusted_file = untrusted_dir / "bridge-99.json"
            untrusted_file.write_text(
                json.dumps(
                    {
                        "protocolVersion": "1",
                        "processId": 99,
                        "port": 51235,
                        "token": "untrusted-token",
                        "serverSessionId": "session-99",
                        "createdAtUtc": _future_utc(0),
                    }
                ),
                encoding="utf-8",
            )
            if os.name == "posix":
                # A restrictive umask (077) otherwise makes this negative fixture private.
                untrusted_file.chmod(0o640)
            with self.assertRaisesRegex(RuntimeError, "私有权限"):
                sdk_bridge._load_discovery(untrusted_file)
            with patch.dict(os.environ, {"LOCALAPPDATA": untrusted_root}, clear=False):
                self.assertEqual(sdk_bridge._discoveries(), [])

    def test_sessions_auto_prune_expired_leases(self) -> None:
        expired_ref = self._acquire(
            lease_id="lease-expired",
            expires_at_utc="2020-01-01T00:00:00Z",
        )
        with self.assertRaisesRegex(RuntimeError, "sdk_session_ref"):
            sdk_bridge._session(expired_ref)

        active_ref = self._acquire(lease_id="lease-active")
        with sdk_bridge._SESSIONS_LOCK:
            sdk_bridge._SESSIONS[active_ref].expires_at_monotonic = 0.0
        with patch.object(sdk_bridge, "_discoveries", return_value=[]):
            status = sdk_bridge.bridge_status()
        self.assertEqual(status["active_sdk_session_count"], 0)
        with self.assertRaisesRegex(RuntimeError, "sdk_session_ref"):
            sdk_bridge._session(active_ref)

    def test_sessions_evict_least_recently_used_above_max_limit(self) -> None:
        with patch.object(sdk_bridge, "_MAX_LOCAL_SESSIONS", 2):
            ref1 = self._acquire(lease_id="lease-1")
            ref2 = self._acquire(lease_id="lease-2")
            # Touch ref1 so ref2 becomes least recently used.
            self.assertEqual(sdk_bridge._session(ref1).lease_id, "lease-1")
            ref3 = self._acquire(lease_id="lease-3")

            self.assertEqual(sdk_bridge._session(ref1).lease_id, "lease-1")
            self.assertEqual(sdk_bridge._session(ref3).lease_id, "lease-3")
            with self.assertRaisesRegex(RuntimeError, "sdk_session_ref"):
                sdk_bridge._session(ref2)
            with sdk_bridge._SESSIONS_LOCK:
                self.assertEqual(len(sdk_bridge._SESSIONS), 2)

    def test_sdk_opener_disables_proxies_and_rejects_3xx_redirects(self) -> None:
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        redirect_handlers = [
            h
            for h in sdk_bridge._DIRECT_HTTP_OPENER.handlers
            if isinstance(h, sdk_bridge.urllib.request.HTTPRedirectHandler)
        ]
        self.assertEqual(len(redirect_handlers), 1)
        self.assertIsInstance(redirect_handlers[0], sdk_bridge._NoRedirectHandler)
        self.assertFalse(
            any(
                isinstance(h, sdk_bridge.urllib.request.ProxyHandler) and h.proxies
                for h in sdk_bridge._DIRECT_HTTP_OPENER.handlers
            )
        )

        trap_hits: list[dict[str, str]] = []

        class TrapHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                trap_hits.append(dict(self.headers))
                self.send_response(200)
                self.end_headers()

        trap = ThreadingHTTPServer(("127.0.0.1", 0), TrapHandler)
        trap.daemon_threads = True
        trap_port = trap.server_address[1]
        trap_thread = threading.Thread(
            target=trap.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        trap_thread.start()

        class RedirectHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{trap_port}/steal")
                self.send_header("Content-Length", "0")
                self.end_headers()

        redir = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        redir.daemon_threads = True
        redir_port = redir.server_address[1]
        redir_thread = threading.Thread(
            target=redir.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
        )
        redir_thread.start()
        try:
            disc = sdk_bridge._Discovery(
                path=self.discovery.path,
                protocol_version="1",
                process_id=os.getpid(),
                port=redir_port,
                token="super-secret-sdk-bearer",
                server_session_id="server-session",
                created_at_utc=_future_utc(0),
            )
            with self.assertRaisesRegex(RuntimeError, "重定向|302"):
                sdk_bridge._request(disc, "GET", "/v1/status", timeout_seconds=1.0)
            self.assertEqual(trap_hits, [])
        finally:
            redir.shutdown()
            redir.server_close()
            redir_thread.join(timeout=2)
            trap.shutdown()
            trap.server_close()
            trap_thread.join(timeout=2)

    def test_sdk_http_error_body_is_redacted_and_truncated(self) -> None:
        from io import BytesIO
        from urllib.error import HTTPError

        secret_msg = (
            "failed with Authorization: Bearer topsecret_token_xyz "
            "and password=hunter2_secret " + ("x" * 1000)
        )
        body = BytesIO(
            json.dumps(
                {"ok": False, "error": {"code": "auth_failed", "message": secret_msg}}
            ).encode("utf-8")
        )
        err = HTTPError("http://127.0.0.1:50000/v1/status", 403, "Forbidden", {}, body)
        with patch.object(sdk_bridge._DIRECT_HTTP_OPENER, "open", side_effect=err):
            with self.assertRaises(RuntimeError) as ctx:
                sdk_bridge._request(self.discovery, "GET", "/v1/status")
        text = str(ctx.exception)
        self.assertNotIn("topsecret_token_xyz", text)
        self.assertNotIn("hunter2_secret", text)
        self.assertIn("[REDACTED]", text)
        self.assertLessEqual(len(text), 620)

    def test_bridge_status_skips_dead_pids_fast_without_unlinking_files(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as local_app_data:
            bridge_dir = Path(local_app_data) / "ArcGISProMcp" / "sdk-bridge"
            created_files: list[Path] = []
            for idx in range(20):
                dead_pid = 99_000_000 + idx * 4
                path = bridge_dir / f"bridge-{dead_pid}.json"
                private_state.write_private_json(
                    path,
                    {
                        "protocolVersion": "1",
                        "processId": dead_pid,
                        "port": 52000 + idx,
                        "token": f"dead-token-{idx}",
                        "serverSessionId": f"dead-sess-{idx}",
                        "createdAtUtc": _future_utc(0),
                    },
                    temp_tag=f"dead{idx}",
                )
                created_files.append(path)

            with (
                patch.dict(os.environ, {"LOCALAPPDATA": local_app_data}, clear=False),
                patch.object(sdk_bridge, "_request") as req,
            ):
                started = time.monotonic()
                status = sdk_bridge.bridge_status()
                elapsed = time.monotonic() - started

            self.assertLess(elapsed, 0.5)
            self.assertEqual(status["bridge_count"], 0)
            self.assertEqual(status["skipped_stale_count"], 20)
            req.assert_not_called()
            # Strictly read-only: status must NEVER unlink stale discovery files.
            self.assertTrue(all(path.exists() for path in created_files))

    def test_bridge_status_rejects_mismatched_response_identity(self) -> None:
        with (
            patch.object(sdk_bridge, "_discoveries", return_value=[self.discovery]),
            patch.object(
                sdk_bridge,
                "_request",
                return_value={
                    "ok": True,
                    "protocolVersion": "1",
                    "processId": self.discovery.process_id + 1,
                    "port": self.discovery.port,
                    "serverSessionId": "wrong-session",
                },
            ),
        ):
            status = sdk_bridge.bridge_status()
        self.assertEqual(status["bridge_count"], 1)
        self.assertFalse(status["bridges"][0]["reachable"])
        self.assertIn("身份", status["bridges"][0]["error"])

    def test_acquire_lease_ignores_dead_and_unreachable_stale_records(self) -> None:
        dead_disc = sdk_bridge._Discovery(
            path=str(Path(self.temp.name) / "bridge-99999992.json"),
            protocol_version="1",
            process_id=99_999_992,
            port=50001,
            token="dead-token",
            server_session_id="dead-session",
            created_at_utc=_future_utc(0),
        )
        unreachable_disc = sdk_bridge._Discovery(
            path=str(Path(self.temp.name) / "bridge-99999996.json"),
            protocol_version="1",
            process_id=os.getpid(),
            port=50002,
            token="stale-token",
            server_session_id="stale-session",
            created_at_utc=_future_utc(0),
        )
        lease_resp = {
            "ok": True,
            "lease": {
                "leaseId": "lease-live",
                "serverSessionId": "server-session",
                "projectUri": self.project,
                "generation": 1,
                "expiresAtUtc": _future_utc(300),
            },
        }
        # Case 1: 1 live + 1 dead PID -> resolves cleanly without ambiguity
        with (
            patch.object(sdk_bridge, "_discoveries", return_value=[self.discovery, dead_disc]),
            patch.object(sdk_bridge, "_request", return_value=lease_resp),
        ):
            result = sdk_bridge.acquire_lease(self.project)
        self.assertEqual(result["process_id"], self.discovery.process_id)

        # Case 2: 1 live + 1 alive-PID-but-unreachable -> resolves cleanly without ambiguity
        def fake_request(disc, method, target, **kwargs):
            del method, kwargs
            if target == "/v1/status":
                if disc is self.discovery:
                    return {
                        "ok": True,
                        "protocolVersion": "1",
                        "processId": disc.process_id,
                        "port": disc.port,
                        "serverSessionId": disc.server_session_id,
                    }
                raise RuntimeError("SDK bridge 不可达：ConnectionRefusedError")
            return lease_resp

        with (
            patch.object(
                sdk_bridge,
                "_discoveries",
                return_value=[self.discovery, unreachable_disc],
            ),
            patch.object(sdk_bridge, "_request", side_effect=fake_request),
        ):
            result2 = sdk_bridge.acquire_lease(self.project)
        self.assertEqual(result2["process_id"], self.discovery.process_id)

    def test_pid_reuse_detected_by_process_creation_time(self) -> None:
        if os.name != "nt":
            self.skipTest("Win32 GetProcessTimes check is Windows-only")
        reused = sdk_bridge._Discovery(
            path=self.discovery.path,
            protocol_version="1",
            process_id=os.getpid(),
            port=50000,
            token="old-token",
            server_session_id="old-session",
            created_at_utc="2020-01-01T00:00:00Z",
        )
        self.assertFalse(sdk_bridge._process_matches_discovery(reused))
        self.assertTrue(sdk_bridge._process_matches_discovery(self.discovery))


if __name__ == "__main__":
    unittest.main()
