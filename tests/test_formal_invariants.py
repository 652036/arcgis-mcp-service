"""Executable formal invariant verification & counterexample elimination tests.

Each test either:
- Exhaustively verifies a finite-state invariant over its entire domain, OR
- Directly executes the exact concrete counterexamples uncovered during our
  formal invariant audit and asserts every single one is now blocked / fixed.
"""

from __future__ import annotations

import itertools
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from arcgis_pro_mcp import (
    analysis_quality,
    arcade,
    editing,
    gp_generic,
    paths,
    private_state,
    pro_attach,
    publishing,
    redaction,
    sdk_bridge,
    server,
    session_refs,
    tool_protocol,
    weighted_overlay,
)


class FormalInvariantVerificationTests(unittest.TestCase):
    """Formal proofs (finite-state exhaustive checks) and counterexample guards."""

    # INV-1: Path sandbox closure — mixed-slash device paths, NT object paths, mixed UNC, double-quoted Win32 components
    def test_inv1_path_sandbox_rejects_all_device_and_mixed_slash_counterexamples(self) -> None:
        counterexamples = [
            r"\\./PhysicalDrive0",
            r"\\?/GLOBALROOT/Device/HarddiskVolume1",
            r"/\.\PIPE\foo",
            r"\/?\C:\Windows\System32",
            r"\??\C:\Windows\System32",
            r'""C:\root\foo. ""',
            r"/\evil\share\a.aprx",
            r"\/evil\share\a.aprx",
        ]
        for payload in counterexamples:
            with self.subTest(payload=payload):
                with patch.dict(os.environ, {}, clear=True):
                    with self.assertRaises(RuntimeError):
                        paths.validate_project_path(payload)
                    self.assertFalse(paths.path_under_root(payload, r"C:\root"))

        # private_state override dir must also reject mixed-slash UNC/device paths
        for bad_dir in (r"/\server\share\state", r"\/?\C:\state", r"\\./pipe"):
            with self.subTest(bad_dir=bad_dir):
                with self.assertRaises(RuntimeError):
                    private_state._validate_override_dir_string(bad_dir)

    # INV-2: Redaction completeness, parity, and idempotence
    def test_inv2_redaction_counterexamples_eliminated(self) -> None:
        # CE-2a: '@' inside URL userinfo password
        out = redaction.redact_text("https://user:p@ss@host.example.com/db")
        self.assertNotIn("p@ss", out)
        self.assertNotIn("ss@", out)
        self.assertEqual(out, "https://[REDACTED]@host.example.com/db")

        # CE-2b: Triple URL-encoded sensitive query key (%252574oken = token)
        out_q = redaction.redact_text("https://host.example/api?%252574oken=my_secret_123")
        self.assertNotIn("my_secret_123", out_q)

        # CE-2c: Dict-key / text-key parity for 'sig'
        d = redaction.redact_sensitive({"sig": "top_secret_sig", "design": "keep_me"})
        self.assertEqual(d["sig"], "[REDACTED]")
        self.assertEqual(d["design"], "keep_me")

        # Idempotence across all counterexamples
        for sample in (
            "https://user:p@ss@host.example.com/db",
            "https://host.example/api?%252574oken=my_secret_123",
            "Authorization: Bearer abc.def_123",
            'password="abc\\"def"',
        ):
            r1 = redaction.redact_text(sample)
            self.assertEqual(redaction.redact_text(r1), r1)

    # INV-3: Arcade expression purity (no assignments, no method calls on $feature, valid sci notation)
    def test_inv3_arcade_purity_counterexamples_eliminated(self) -> None:
        for forbidden in (
            "$feature.STATUS = 'HACKED'",
            "$feature.COUNT += 1",
            "$feature.foo()",
            "$feature['eval']()",
            "true = 1",
            "$feature.A\u2028return 1",
        ):
            with self.subTest(forbidden=forbidden):
                with self.assertRaises(RuntimeError):
                    arcade.validate_safe_arcade_expression(forbidden)

        # Valid scientific notation numbers and equality comparisons remain accepted
        for valid in (
            "1e10 + $feature.AREA",
            "1.5e-3 * $feature.VAL",
            "$feature.STATUS == 'OPEN' and $feature.SCORE >= 2E+2",
        ):
            with self.subTest(valid=valid):
                self.assertEqual(arcade.validate_safe_arcade_expression(valid), valid)

    # INV-4: Session reference handle qualification & concurrency safety
    def test_inv4_session_ref_counterexamples_eliminated(self) -> None:
        # CE-4a: Semicolon multi-value injection in memory\* path
        bad_semi = session_refs.SessionReference("r1", "feature_layer", r"memory\tmp;roads", "x", "s", 0.0)
        self.assertFalse(session_refs._is_qualified_temporary_handle(bad_semi))

        # CE-4b: os.PathLike pointing to real filesystem dataset
        bad_path = session_refs.SessionReference("r2", "feature_layer", Path("C:/real.gdb/roads"), "x", "s", 0.0)
        self.assertFalse(session_refs._is_qualified_temporary_handle(bad_path))

        # CE-4c: Unhashable reference raises RuntimeError (not TypeError)
        with self.assertRaises(RuntimeError):
            session_refs.resolve(["arcgis-mcp-ref:abc"])  # type: ignore[arg-type]

        # CE-4d: Concurrent resolve/release during Delete() is rejected fail-closed
        session_refs.clear_for_tests()
        ref = session_refs.register(r"memory\safe_tmp", kind="feature_layer", name="safe_tmp", source="s")
        concurrent_errors: list[str] = []

        def fake_delete(_target: object) -> None:
            for fn in (lambda: session_refs.resolve(ref), lambda: session_refs.release(arcpy, ref)):
                try:
                    fn()
                except RuntimeError as exc:
                    concurrent_errors.append(str(exc))

        arcpy = SimpleNamespace(management=SimpleNamespace(Delete=fake_delete))
        session_refs.release(arcpy, ref)
        self.assertEqual(len(concurrent_errors), 2)

    # INV-5: Weighted overlay post-resolution delimiter validation
    def test_inv5_weighted_overlay_post_resolution_delimiter_guard(self) -> None:
        session_refs.clear_for_tests()
        bad_ref = session_refs.register("memory\\bad'name;evil", kind="raster", name="x", source="s")
        fake_arcpy = SimpleNamespace(sa=SimpleNamespace(WOTable=lambda r, s: str(r), RemapValue=lambda r: r))
        spec = {
            "evaluation_scale": [1, 3, 1],
            "rasters": [{"raster": bad_ref, "influence": 100, "field": "VALUE", "remap": [[1, 1]]}],
        }
        with self.assertRaises(RuntimeError):
            weighted_overlay.native_table(fake_arcpy, spec)
        session_refs.clear_for_tests()

    # INV-6: Generic GP sensitive-dict & ValueTable & secret-named dataset guards
    def test_inv6_gp_generic_counterexamples_eliminated(self) -> None:
        with tempfile.TemporaryDirectory() as allowed, tempfile.TemporaryDirectory() as forbidden:
            with patch.dict(
                os.environ,
                {"ARCGIS_PRO_MCP_INPUT_ROOTS": allowed, "ARCGIS_PRO_MCP_ALLOW_INLINE_DB_PASSWORD": "0"},
                clear=True,
            ):
                # CE-6a: sensitive-key dict smuggling
                with self.assertRaises(RuntimeError):
                    gp_generic._sanitize_parameter_value("password", {"k": "supersecret"}, "input")

                # CE-6b: ValueTable smuggling of in_memory / CURRENT
                vt_param = SimpleNamespace(datatype="GPValueTable", direction="Input", parameterType="Required")
                with self.assertRaises(RuntimeError):
                    gp_generic._sanitize_parameter_value("in_weights", [["in_memory", "CURRENT"]], "input", vt_param)
                with self.assertRaises(RuntimeError):
                    gp_generic._sanitize_parameter_value("in_weights", [], "input", vt_param)

                # CE-6c: Dataset param with 'token' in name still validates INPUT_ROOTS
                with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_INLINE_DB_PASSWORD": "1"}, clear=False):
                    ds_param = SimpleNamespace(datatype="DEFeatureClass", direction="Input", parameterType="Required")
                    with self.assertRaises(RuntimeError):
                        gp_generic._sanitize_parameter_value(
                            "in_token_features", str(Path(forbidden) / "evil.shp"), "input", ds_param
                        )

    # INV-7: Publishing .sd ZIP drive-letter, dir traversal, polyglot, and inline Bearer/api_key guards
    def test_inv7_publishing_counterexamples_eliminated(self) -> None:
        # CE-7a: Inline Bearer / api_key rejection
        for bad in ("Authorization: Bearer eyJsecret", "api_key=sk-12345"):
            with self.subTest(bad=bad):
                with self.assertRaises(RuntimeError):
                    publishing._reject_inline_secret("summary", bad)

        # CE-7b: Windows drive-letter ZIP member
        with self.assertRaises(RuntimeError):
            publishing._normalize_zip_entry_name("C:/Windows/System32/evil.xml")

        # CE-7c: XML + ZIP polyglot rejected
        with tempfile.TemporaryDirectory() as root:
            good_zip = Path(root) / "good.zip"
            with zipfile.ZipFile(good_zip, "w") as zf:
                zf.writestr("manifest.xml", "<SVCManifest><Type>esriServiceDefinitionType_New</Type></SVCManifest>")
            polyglot = Path(root) / "polyglot.sd"
            polyglot.write_bytes(
                b"<SVCManifest><Type>esriServiceDefinitionType_Replacement</Type></SVCManifest>\n"
                + good_zip.read_bytes()
            )
            with self.assertRaises(RuntimeError):
                publishing._validate_sd_policy(str(polyglot), sharing_level="OWNER", overwrite_existing_service=False)

    # INV-8: Editing geometry precheck covers curvePaths/curveRings, 3D LINESTRING WKT, and invalid SR dicts
    def test_inv8_editing_geometry_counterexamples_eliminated(self) -> None:
        poly_profile = {"shape_type": "polygon", "has_z": False, "has_m": False, "spatial_ref": {"wkid": 4326}}
        line_profile = {"shape_type": "polyline", "has_z": False, "has_m": False, "spatial_ref": {"wkid": 4326}}

        # CE-8a: curveRings with NaN/Inf
        with self.assertRaises(RuntimeError):
            editing._precheck_esri_json(json.dumps({"curveRings": [[["NaN", "Inf"]]]}), poly_profile, "g")
        # CE-8b: 3D LINESTRING WKT against 2D polyline dataset
        with self.assertRaises(RuntimeError):
            editing._precheck_wkt("LINESTRING (0 0 99, 1 1 88)", line_profile, "g")
        # CE-8c: Invalid spatialReference dict {"wkid": -1} or {}
        for bad_sr in ({"wkid": -1}, {}):
            with self.assertRaises(RuntimeError):
                editing._precheck_esri_json(
                    json.dumps({"rings": [[[0, 0], [1, 0], [1, 1], [0, 0]]], "spatialReference": bad_sr}),
                    poly_profile,
                    "g",
                )

    # INV-9: Loopback snapshot endpoint cannot exfiltrate local token when _endpoint_token is omitted
    def test_inv9_pro_attach_snapshot_token_exfiltration_blocked(self) -> None:
        with self.assertRaises(RuntimeError):
            pro_attach._snapshot_endpoint({"_endpoint_base": "http://evil.attacker.example:80"})

    # INV-10: analysis_quality strict numeric/int contracts & exhaustive eligibility truth table
    def test_inv10_analysis_quality_strict_types_and_exhaustive_gate_table(self) -> None:
        for bad_exp, bad_cov in [
            (float("nan"), float("nan")),
            (float("inf"), 1),
            (True, True),
            (1.5, 1),
        ]:
            with self.assertRaises(RuntimeError):
                analysis_quality.coverage_counts(bad_exp, bad_cov)  # type: ignore[arg-type]

        ref = {"x0": 0, "y0": 10, "dx": 1, "dy": 1, "rows": 1, "cols": 1}
        bad_act = {"x0": False, "y0": 10, "dx": 1, "dy": 1, "rows": True, "cols": True}
        with self.assertRaises(RuntimeError):
            analysis_quality.grid_offset(ref, bad_act, same_window=True)

        # Exhaustive finite-state proof of write-gate monotonicity (2^5 = 32 gate combinations)
        gate_envs = [
            "ARCGIS_PRO_MCP_ALLOW_WRITE",
            "ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE",
            "ARCGIS_PRO_MCP_ALLOW_CIM_WRITE",
            "ARCGIS_PRO_MCP_ALLOW_PUBLISH",
            "ARCGIS_PRO_MCP_ALLOW_ENTERPRISE_WRITE",
        ]
        for bits in itertools.product(("0", "1"), repeat=len(gate_envs)):
            env = dict(zip(gate_envs, bits, strict=True))
            with patch.dict(os.environ, env, clear=True):
                w = paths.writes_allowed()
                # Theorem: If ALLOW_WRITE=0, EVERY higher write gate MUST fail closed!
                if not w:
                    for gate_fn in (
                        paths.require_allow_write,
                        paths.require_allow_destructive,
                        paths.require_allow_cim_write,
                        paths.require_allow_publish,
                        paths.require_allow_public_share,
                        paths.require_allow_publish_overwrite,
                        paths.require_allow_enterprise_write,
                    ):
                        with self.assertRaises(RuntimeError):
                            gate_fn()

    # INV-11: SDK bridge rejects bools in discovery port/pid
    def test_inv11_sdk_bridge_rejects_bool_pid_and_port(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            disc = Path(root) / "bridge-1.json"
            private_state.write_private_json(
                disc,
                {
                    "protocolVersion": "1",
                    "processId": True,
                    "port": True,
                    "token": "abc",
                    "serverSessionId": "s1",
                    "createdAtUtc": "2026-01-01T00:00:00Z",
                },
                temp_tag="booltest",
            )
            with self.assertRaises(RuntimeError):
                sdk_bridge._load_discovery(disc)

    # INV-12: Exhaustive verification across ALL 460 registered tools: policy/annotation/meta coherence
    def test_inv12_all_460_tools_policy_coherence(self) -> None:
        tools = list(server.mcp._tool_manager.list_tools())
        self.assertEqual(len(tools), 460)
        for t in tools:
            policy = tool_protocol.tool_policy(t.name)
            # Invariant: read_only => NOT destructive AND idempotent AND no ALLOW_WRITE gate
            if policy["read_only"]:
                self.assertFalse(policy["destructive"], f"{t.name}: read_only tool marked destructive")
                self.assertTrue(policy["idempotent"], f"{t.name}: read_only tool not idempotent")
                self.assertNotIn("ARCGIS_PRO_MCP_ALLOW_WRITE", policy["gates"], f"{t.name}: read_only has ALLOW_WRITE")
            # Invariant: destructive => ALLOW_DESTRUCTIVE gate present
            if policy["destructive"]:
                self.assertIn("ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE", policy["gates"], f"{t.name}: destructive missing gate")
            # Invariant: MCP annotations match policy 1:1
            ann = t.annotations
            self.assertEqual(ann.readOnlyHint, policy["read_only"])
            self.assertEqual(ann.destructiveHint, policy["destructive"])
            self.assertEqual(ann.idempotentHint, policy["idempotent"])
            self.assertEqual(ann.openWorldHint, policy["open_world"])
            # Invariant: output schema is always object-typed
            self.assertEqual(t.output_schema.get("type"), "object")


if __name__ == "__main__":
    unittest.main()
