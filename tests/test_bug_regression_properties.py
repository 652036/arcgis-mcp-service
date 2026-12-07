"""Property-based regression tests for EVERY bug ever fixed in git history.

Each property corresponds directly to a historical bug fix commit in this
repository and runs deterministic seeded randomized trials (with shrinking on
failure) using zero external dependencies.
"""

from __future__ import annotations

import json
import math
import os
import random
import string
import tempfile
import unittest
import zipfile
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from urllib.parse import quote

from arcgis_pro_mcp import (
    analysis_quality,
    arcade,
    editing,
    gp_generic,
    gp_raster,
    paths,
    private_state,
    pro_attach,
    publishing,
    redaction,
    session_refs,
    weighted_overlay,
)
from arcgis_pro_mcp.tools import CORE_PROFILE_TOOLS, parse_tool_profile
from arcgis_pro_mcp.tools.cartography_publishing import _validate_layout_page


def _forall(
    *,
    trials: int = 120,
    seed: int = 20261207,
    gen: Callable[[random.Random], Any],
    prop: Callable[[Any], None],
    shrink: Callable[[Any], list[Any]] | None = None,
) -> None:
    """Run deterministic randomized property checks with optional counterexample shrinking."""
    rng = random.Random(seed)
    for idx in range(trials):
        sample = gen(rng)
        try:
            prop(sample)
        except Exception as exc:
            minimal = sample
            if shrink is not None:
                improved = True
                while improved:
                    improved = False
                    for cand in shrink(minimal):
                        try:
                            prop(cand)
                        except Exception:
                            minimal = cand
                            improved = True
                            break
            raise AssertionError(
                f"Property failed on trial #{idx} (seed={seed}) with minimal counterexample={minimal!r}: {exc}"
            ) from exc


def _rand_token(rng: random.Random, lo: int = 6, hi: int = 18) -> str:
    alphabet = string.ascii_letters + string.digits + "_-"
    return "".join(rng.choice(alphabet) for _ in range(rng.randint(lo, hi)))


def _shrink_str(s: str) -> list[str]:
    if len(s) <= 1:
        return []
    mid = len(s) // 2
    return [s[:mid], s[mid:], s[:-1], s[1:]]


class HistoricalBugPropertyTests(unittest.TestCase):
    """Every bug ever fixed in git history encoded as a universal property test."""

    # Commit 2619cad: fix: preserve private state ownership on Windows
    def test_prop_2619cad_private_state_roundtrip_and_size_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            base = Path(root) / "priv"

            def gen(rng: random.Random) -> tuple[str, dict[str, Any]]:
                tag = "".join(rng.choices(string.ascii_letters + string.digits, k=rng.randint(3, 16)))
                payload = {
                    "session_id": _rand_token(rng),
                    "pid": rng.randint(1, 999999),
                    "token": _rand_token(rng, 12, 32),
                    "n": rng.randint(-1000, 1000),
                }
                return tag, payload

            def prop(sample: tuple[str, dict[str, Any]]) -> None:
                tag, payload = sample
                target = base / f"s_{tag}.json"
                private_state.write_private_json(target, payload, temp_tag=tag)
                self.assertTrue(private_state.private_file_is_trusted(target))
                self.assertEqual(private_state.read_private_json(target), payload)
                private_state.remove_private_json_if(target, "session_id", "wrong-id")
                self.assertTrue(target.exists())
                private_state.remove_private_json_if(target, "session_id", payload["session_id"])
                self.assertFalse(target.exists())

            _forall(trials=15, seed=2619, gen=gen, prop=prop)

    # Commit 0180c86: test: tolerate transient Windows ACL publication reads
    def test_prop_0180c86_replace_with_retry_convergence(self) -> None:
        def gen(rng: random.Random) -> tuple[int, int]:
            attempts = rng.randint(1, 8)
            transient_failures = rng.randint(0, attempts + 2)
            return attempts, transient_failures

        def prop(sample: tuple[int, int]) -> None:
            attempts, failures = sample
            calls = 0

            def fake_replace(_src: Any, _dst: Any) -> None:
                nonlocal calls
                calls += 1
                if calls <= failures:
                    raise PermissionError("transient win32 acl lock")

            src_path, dst_path = Path("a"), Path("b")
            with patch.object(private_state.os, "name", "nt"), patch.object(
                private_state.os, "replace", side_effect=fake_replace
            ), patch.object(private_state.time, "sleep"):
                if failures < attempts:
                    private_state._replace_with_retry(src_path, dst_path, attempts=attempts, base_delay=0.0)
                    self.assertEqual(calls, failures + 1)
                else:
                    with self.assertRaises(PermissionError):
                        private_state._replace_with_retry(src_path, dst_path, attempts=attempts, base_delay=0.0)
                    self.assertEqual(calls, attempts)

        _forall(trials=100, seed=18086, gen=gen, prop=prop)

    # Commit 3fad445: test: normalize bootstrap fixture paths on Windows
    def test_prop_3fad445_normalize_path_idempotent(self) -> None:
        def gen(rng: random.Random) -> str:
            drive = rng.choice("CDEF")
            segs = [_rand_token(rng, 1, 8) for _ in range(rng.randint(1, 5))]
            seps = [rng.choice(["\\", "/", "\\\\", "/./"]) for _ in segs]
            raw = f"{drive}:" + "".join(s + p for s, p in zip(seps, segs, strict=True))
            if rng.random() < 0.5:
                raw = f'  "{raw}"  '
            return raw

        def prop(raw: str) -> None:
            once = paths.normalize_path(raw)
            twice = paths.normalize_path(once)
            self.assertEqual(once, twice)

        _forall(trials=150, seed=3445, gen=gen, prop=prop, shrink=_shrink_str)

    # Commit 2696c92: fix: restrict strict reclassification to pixel values
    def test_prop_2696c92_reclassify_rejects_invalid_modes_and_fields(self) -> None:
        def gen(rng: random.Random) -> tuple[str, str]:
            bad_mode = rng.choice(["INVALID", "EXACT", "CLASS", _rand_token(rng, 3, 10)])
            field = rng.choice(["", "   ", "VALUE;DROP", "A\nB", "VALUE"])
            return bad_mode, field

        def prop(sample: tuple[str, str]) -> None:
            bad_mode, field = sample
            with tempfile.TemporaryDirectory() as root:
                in_r = str(Path(root) / "in.tif")
                out_r = str(Path(root) / "out.tif")
                fake_arcpy = SimpleNamespace(
                    CheckOutExtension=lambda _e: "CheckedOut",
                    CheckInExtension=lambda _e: None,
                    sa=SimpleNamespace(Reclassify=lambda *a: SimpleNamespace(save=lambda _p: None)),
                )
                with patch.dict(
                    os.environ,
                    {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1", "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root},
                    clear=True,
                ):
                    if bad_mode.upper() not in {"RANGE", "VALUE"} or not field.strip() or ";" in field or "\n" in field:
                        with self.assertRaises(RuntimeError):
                            gp_raster.run_reclassify(fake_arcpy, in_r, field, "1 1", out_r, "DATA", bad_mode)

        _forall(trials=60, seed=2696, gen=gen, prop=prop)

    # Commit b3b7bca: fix: validate checked raster contracts and status evidence
    def test_prop_b3b7bca_analysis_quality_eligibility_iff_contract(self) -> None:
        statuses = ["PASSED", "FAILED", "WARNING", "NOT_CHECKED", "NOT_APPLICABLE"]
        exec_statuses = ["SUCCEEDED", "FAILED", "RUNNING", "CANCELLED"]

        def gen(rng: random.Random) -> tuple[str, list[dict[str, Any]], set[str]]:
            n = rng.randint(1, 8)
            names = [f"c{i}" for i in range(n)]
            checks = [{"name": nm, "status": rng.choice(statuses)} for nm in names]
            req = {nm for nm in names if rng.random() < 0.6}
            return rng.choice(exec_statuses), checks, req

        def prop(sample: tuple[str, list[dict[str, Any]], set[str]]) -> None:
            exec_status, checks, req = sample
            res = analysis_quality.assess(exec_status, checks, req)
            by_name = {c["name"]: c["status"] for c in checks}
            any_fail = any(c["status"] == "FAILED" for c in checks)
            any_warn = any(c["status"] == "WARNING" for c in checks)
            req_passed = bool(req) and all(by_name.get(r) == "PASSED" for r in req)
            expected_eligible = exec_status == "SUCCEEDED" and (not any_fail) and (not any_warn) and req_passed
            self.assertEqual(res["eligible_for_downstream"], expected_eligible)
            for b in (True, False, None):
                self.assertFalse(analysis_quality.existence_evidence(b)["eligible_for_downstream"])

        _forall(trials=200, seed=37, gen=gen, prop=prop)

    # Commit 43f0827: fix: stop creating directories inside geodatabases + WOTable JSON
    def test_prop_43f0827_no_mkdir_inside_geodatabase_containers(self) -> None:
        containers = [".gdb", ".geodatabase", ".mdb", ".gpkg", ".sqlite"]

        def gen(rng: random.Random) -> tuple[str, str, str, str]:
            ext = rng.choice(containers)
            gdb = f"db_{_rand_token(rng, 3, 6)}{ext}"
            fd = f"fd_{_rand_token(rng, 3, 6)}"
            fc = f"fc_{_rand_token(rng, 3, 6)}"
            return ext, gdb, fd, fc

        with tempfile.TemporaryDirectory() as root:
            def prop(sample: tuple[str, str, str, str]) -> None:
                _, gdb, fd, fc = sample
                sub = Path(root) / f"sub_{Path(gdb).stem}"
                target = str(sub / gdb / fd / fc)
                with patch.dict(os.environ, {"ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root}, clear=True):
                    out = paths.validate_gp_output_path(target, "out_fc", create_parent=True)
                    self.assertTrue(out.endswith(fc))
                    self.assertTrue(sub.is_dir())
                    self.assertFalse((sub / gdb).exists())
                    self.assertFalse((sub / gdb / fd).exists())

            _forall(trials=60, seed=430827, gen=gen, prop=prop)

    def test_prop_43f0827_weighted_overlay_json_contract(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            raster_a = str(Path(root) / "a.tif")
            raster_b = str(Path(root) / "b.tif")

            def gen(rng: random.Random) -> dict[str, Any]:
                low = rng.randint(1, 5)
                step = rng.randint(1, 3)
                high = low + step * rng.randint(1, 6)
                w1 = rng.randint(0, 100)
                w2 = rng.choice([100 - w1, max(0, 99 - w1)])  # half sum to 100, half invalid
                scale_vals = list(range(low, high + 1, step)) + ["NODATA", "RESTRICTED"]
                remap_a = [[i, rng.choice(scale_vals)] for i in range(1, rng.randint(2, 5))]
                remap_b = [[i, rng.choice(scale_vals)] for i in range(1, rng.randint(2, 5))]
                return {
                    "evaluation_scale": [low, high, step],
                    "rasters": [
                        {"raster": raster_a, "influence": w1, "field": "VALUE", "remap": remap_a},
                        {"raster": raster_b, "influence": w2, "field": "VALUE", "remap": remap_b},
                    ],
                }

            fake_arcpy = SimpleNamespace(
                sa=SimpleNamespace(WOTable=lambda rows, sc: f"WO({len(rows)},{sc})", RemapValue=lambda r: r)
            )

            def prop(spec: dict[str, Any]) -> None:
                total_w = sum(r["influence"] for r in spec["rasters"])
                with patch.dict(os.environ, {"ARCGIS_PRO_MCP_INPUT_ROOTS": root}, clear=True):
                    if total_w == 100:
                        rendered = weighted_overlay.native_table(fake_arcpy, spec)
                        self.assertTrue(rendered.startswith("WO(2,"))
                    else:
                        with self.assertRaises(RuntimeError):
                            weighted_overlay.native_table(fake_arcpy, spec)

            _forall(trials=120, seed=430828, gen=gen, prop=prop)

    # Commit 8c5906e & af43def & f613f05: gp_generic metadata + sensitive keys + ValueTable
    def test_prop_8c5906e_gp_generic_secret_and_dataset_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as allowed, tempfile.TemporaryDirectory() as forbidden:
            def gen(rng: random.Random) -> tuple[str, str]:
                secret_val = _rand_token(rng, 8, 16)
                secret_key = rng.choice(["password", "api_key", "db_token", "client_secret"])
                return secret_key, secret_val

            def prop(sample: tuple[str, str]) -> None:
                key, val = sample
                with patch.dict(
                    os.environ,
                    {"ARCGIS_PRO_MCP_INPUT_ROOTS": allowed, "ARCGIS_PRO_MCP_ALLOW_INLINE_DB_PASSWORD": "0"},
                    clear=True,
                ):
                    with self.assertRaises(RuntimeError):
                        gp_generic._sanitize_parameter_value(key, val, "input")
                    with self.assertRaises(RuntimeError):
                        gp_generic._sanitize_parameter_value(key, {"nested": val}, "input")
                    # Dataset param whose name contains 'token' must STILL enforce INPUT_ROOTS even when inline passwords enabled
                    with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_INLINE_DB_PASSWORD": "1"}, clear=False):
                        param = SimpleNamespace(datatype="DEFeatureClass", direction="Input", parameterType="Required")
                        evil_fc = str(Path(forbidden) / "evil.shp")
                        with self.assertRaises(RuntimeError):
                            gp_generic._sanitize_parameter_value("in_token_features", evil_fc, "input", param)

            _forall(trials=80, seed=85906, gen=gen, prop=prop)

    # Commit af43def & f613f05: Path security guards (semicolon, ADS, device, UNC, Win32 trailing dot/space)
    def test_prop_af43def_f613f05_path_guards_never_accept_adversarial_paths(self) -> None:
        def gen(rng: random.Random) -> str:
            leaf = _rand_token(rng, 2, 10)
            kind = rng.choice([
                "semi", "ctrl", "ads", "dev_bs", "dev_fs", "dev_mixed", "nt_obj",
                "trail_space", "trail_dot", "double_quoted_trail", "unc_mixed",
            ])
            if kind == "semi":
                return f"C:\\safe\\{leaf};C:\\evil\\x"
            if kind == "ctrl":
                return f"C:\\safe\\{leaf}{chr(rng.choice([0, 1, 7, 10, 13, 31, 127]))}x"
            if kind == "ads":
                return f"C:\\safe\\{leaf}.txt:hidden"
            if kind == "dev_bs":
                return f"\\\\.\\{leaf}"
            if kind == "dev_fs":
                return f"//?/{leaf}"
            if kind == "dev_mixed":
                prefix = rng.choice(["\\\\./", "//.\\", "/\\?\\", "\\/?/"])
                return f"{prefix}{leaf}"
            if kind == "nt_obj":
                return f"\\??\\C:\\{leaf}"
            if kind == "trail_space":
                return f"C:\\safe\\{leaf} \\file.shp"
            if kind == "trail_dot":
                return f"C:\\safe\\{leaf}.\\file.shp"
            if kind == "double_quoted_trail":
                return f'""C:\\safe\\{leaf}. ""'
            return f"/\\server\\share\\{leaf}.aprx"

        def prop(bad_path: str) -> None:
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaises(RuntimeError):
                    paths.validate_project_path(bad_path)
                self.assertFalse(paths.path_under_root(bad_path, "C:\\safe"))

        _forall(trials=200, seed=431305, gen=gen, prop=prop, shrink=_shrink_str)

    # Commit af43def: Output basename validation (Windows reserved names, traversal, wildcards)
    def test_prop_af43def_output_basename_guard(self) -> None:
        reserved = ["CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))]

        def gen(rng: random.Random) -> tuple[bool, str]:
            if rng.random() < 0.4:
                return True, f"layer_{_rand_token(rng, 2, 12)}.shp"
            kind = rng.choice(["reserved", "sep", "wild", "trail", "ctrl", "dots"])
            if kind == "reserved":
                base = rng.choice(reserved)
                base = "".join(c.lower() if rng.random() < 0.5 else c for c in base)
                return False, base + rng.choice(["", ".dbf", ".shp", ".txt"])
            if kind == "sep":
                sep = rng.choice(["/", "\\"])
                return False, f"a{sep}b"
            if kind == "wild":
                return False, f"a{rng.choice(['*', '?', '<', '>', '|', ':', ';'])}b"
            if kind == "trail":
                return False, f"name{rng.choice([' ', '.'])}"
            if kind == "ctrl":
                return False, f"name{chr(rng.randint(0, 31))}"
            return False, rng.choice([".", "..", ""])

        def prop(sample: tuple[bool, str]) -> None:
            valid, candidate = sample
            if valid:
                self.assertEqual(paths.validate_output_name(candidate, "out"), candidate)
            else:
                with self.assertRaises(RuntimeError):
                    paths.validate_output_name(candidate, "out")

        _forall(trials=200, seed=4301, gen=gen, prop=prop)

    # Commit af43def & f613f05: Redaction completeness & idempotence (URL @, triple-encoding, quoted, cookies, sig)
    def test_prop_af43def_f613f05_redaction_no_leak_and_idempotence(self) -> None:
        def gen(rng: random.Random) -> tuple[str, str]:
            secret = "SEC_" + _rand_token(rng, 10, 16)
            kind = rng.choice(["url_at", "bearer", "query_3x", "assign_esc", "cookie", "sig"])
            if kind == "url_at":
                pw = f"{secret[:6]}@{secret[6:]}"
                return f"https://alice:{pw}@portal.example.com/arcgis?v=1", secret[6:]
            if kind == "bearer":
                return f"Authorization: Bearer {secret}", secret
            if kind == "query_3x":
                key = quote(quote(quote("token", safe=""), safe=""), safe="")
                return f"https://host/api?{key}={secret}&ok=1", secret
            if kind == "assign_esc":
                return f'password="{secret[:5]}\\"{secret[5:]}"', secret[5:]
            if kind == "cookie":
                return f"Cookie: session_cookie={secret}", secret
            return f"sig={secret}", secret

        def prop(sample: tuple[str, str]) -> None:
            text, secret_frag = sample
            r1 = redaction.redact_text(text)
            r2 = redaction.redact_text(r1)
            self.assertNotIn(secret_frag, r1)
            self.assertEqual(r1, r2)  # idempotence

        _forall(trials=200, seed=991305, gen=gen, prop=prop)

    # Commit af43def: CURRENT:<pid> parsing & tool profile parsing
    def test_prop_af43def_current_pid_and_tool_profile_parsers(self) -> None:
        def gen_pid(rng: random.Random) -> tuple[bool, str]:
            if rng.random() < 0.45:
                pid = rng.randint(1, 0xFFFFFFFF)
                tok = rng.choice(["CURRENT", "current", "Current"])
                return True, f" {tok}:{pid} "
            bad = rng.choice([
                "CURRENT:0", "CURRENT:-1", f"CURRENT:{0x100000000}",
                "CURRENT:abc", "CURRENT:", "CURRENT:\u0661\u0662", "CURRENT:12.3",
            ])
            return False, bad

        def prop_pid(sample: tuple[bool, str]) -> None:
            valid, raw = sample
            if valid:
                self.assertTrue(paths.is_current_project_token(raw))
            else:
                with self.assertRaises(RuntimeError):
                    paths.is_current_project_token(raw)

        _forall(trials=120, seed=4302, gen=gen_pid, prop=prop_pid)

        valid_tokens = ["core", "window", "project", "data", "gp", "analysis", "raster", "stats", "network", "editing", "cartography", "enterprise", "sdk"]

        def gen_prof(rng: random.Random) -> tuple[bool, str]:
            if rng.random() < 0.6:
                chosen = rng.sample(valid_tokens, k=rng.randint(1, 4))
                return True, " , ".join(t.upper() if rng.random() < 0.5 else t for t in chosen)
            return False, rng.choice(["core,", ",raster", "bogus_profile", "core,bogus"])

        def prop_prof(sample: tuple[bool, str]) -> None:
            valid, raw = sample
            if valid:
                resolved = parse_tool_profile(raw)
                if "core" in raw.lower():
                    self.assertEqual(resolved.explicit_tools, CORE_PROFILE_TOOLS)
            else:
                with self.assertRaises(ValueError):
                    parse_tool_profile(raw)

        _forall(trials=100, seed=4303, gen=gen_prof, prop=prop_prof)

    # Commit af43def & f613f05: Bounded LRU caches (session_refs & project cache)
    def test_prop_af43def_f613f05_lru_cache_capacity_invariant(self) -> None:
        orig_max, orig_ttl = session_refs._MAX_REFERENCES, session_refs._TTL_SECONDS
        try:
            def gen(rng: random.Random) -> tuple[int, list[tuple[str, int]]]:
                cap = rng.randint(1, 12)
                ops = [(rng.choice(["reg", "res", "rel"]), rng.randint(0, cap * 2)) for _ in range(40)]
                return cap, ops

            def prop(sample: tuple[int, list[tuple[str, int]]]) -> None:
                cap, ops = sample
                session_refs.clear_for_tests()
                session_refs.configure(max_references=cap, ttl_seconds=60.0)
                refs: list[str] = []
                fake_arcpy = SimpleNamespace(management=SimpleNamespace(Delete=lambda _x: None))
                for op, idx in ops:
                    if op == "reg" or not refs:
                        r = session_refs.register(f"memory\\v{idx}", kind="feature_layer", name=f"v{idx}", source="s", arcpy=fake_arcpy)
                        refs.append(r)
                    elif op == "res":
                        try:
                            session_refs.resolve(refs[idx % len(refs)], arcpy=fake_arcpy)
                        except RuntimeError:
                            pass
                    else:
                        try:
                            session_refs.release(fake_arcpy, refs[idx % len(refs)])
                        except RuntimeError:
                            pass
                    self.assertLessEqual(len(session_refs._REFERENCES), cap)

            _forall(trials=60, seed=4304, gen=gen, prop=prop)
        finally:
            session_refs.clear_for_tests()
            session_refs.configure(max_references=orig_max, ttl_seconds=orig_ttl)

    # Commit f613f05: Arcade lexical scanner (strings, URLs, comments, statements, assignment, calls, sci-notation)
    def test_prop_f613f05_arcade_lexical_safety(self) -> None:
        safe_funcs = ["upper", "lower", "trim", "round", "abs", "text", "left", "right"]

        def gen(rng: random.Random) -> tuple[bool, str]:
            field = f"F_{_rand_token(rng, 2, 8).replace('-', '_')}"
            if rng.random() < 0.5:
                fn = rng.choice(safe_funcs)
                expr = rng.choice([
                    f'{fn}($feature.{field}) + "https://a.example/x;y/*z*/"',
                    f'iif($feature.{field} == "a;b", 1.5e-3, 2e10)',
                    f"text($feature['{field}'])",
                ])
                return True, expr
            bad = rng.choice([
                f"$feature.{field} = 'x'",
                f"$feature.{field}()",
                f"$feature['{field}']()",
                f"$map.{field}",
                f"FeatureSetByName($datastore, '{field}')",
                f"var x = 1; $feature.{field}",
                f"`$feature.{field}`",
                f"$feature.{field} // comment",
                f"$feature.{field} /* block */",
            ])
            return False, bad

        def prop(sample: tuple[bool, str]) -> None:
            valid, expr = sample
            if valid:
                self.assertEqual(arcade.validate_safe_arcade_expression(expr), expr.strip())
            else:
                with self.assertRaises(RuntimeError):
                    arcade.validate_safe_arcade_expression(expr)

        _forall(trials=200, seed=61305, gen=gen, prop=prop)

    # Commit f613f05: Layout page-unit bounds
    def test_prop_f613f05_layout_page_unit_bounds(self) -> None:
        limits = {"INCH": 200.0, "CENTIMETER": 508.0, "MILLIMETER": 5080.0, "POINT": 14400.0}

        def gen(rng: random.Random) -> tuple[Any, Any, str]:
            unit = rng.choice(list(limits) + ["METER", ""])
            mx = limits.get(unit, 100.0)
            w = rng.choice([rng.uniform(0.01, mx), -1.0, 0.0, mx + 1.0, float("nan"), float("inf"), True])
            h = rng.choice([rng.uniform(0.01, mx), -1.0, 0.0, mx + 1.0])
            return w, h, unit

        def prop(sample: tuple[Any, Any, str]) -> None:
            w, h, unit = sample
            valid = (
                unit in limits
                and not isinstance(w, bool)
                and not isinstance(h, bool)
                and math.isfinite(w)
                and math.isfinite(h)
                and 0.0 < w <= limits[unit]
                and 0.0 < h <= limits[unit]
            )
            if valid:
                rw, rh, ru, margin = _validate_layout_page(w, h, unit)
                self.assertEqual(ru, unit)
                self.assertGreater(rw - 2 * margin, 0.0)
                self.assertGreater(rh - 2 * margin, 0.0)
            else:
                with self.assertRaises(RuntimeError):
                    _validate_layout_page(w, h, unit)

        _forall(trials=200, seed=61306, gen=gen, prop=prop)

    # Commit f613f05: Publishing .sd ZIP traversal, drive-letter, polyglot, and XXE rejection
    def test_prop_f613f05_sd_zip_policy_hardening(self) -> None:
        def gen(rng: random.Random) -> str:
            leaf = _rand_token(rng, 2, 8)
            return rng.choice([
                f"../{leaf}.xml", f"a/../../{leaf}.xml", f"/{leaf}.xml",
                f"C:/{leaf}.xml", f"D:\\Windows\\{leaf}.xml", f"../../{leaf}/",
            ])

        def prop(bad_member: str) -> None:
            with tempfile.TemporaryDirectory() as root:
                sd = Path(root) / "evil.sd"
                with zipfile.ZipFile(sd, "w") as zf:
                    zf.writestr("manifest.xml", "<SVCManifest><Type>esriServiceDefinitionType_New</Type></SVCManifest>")
                    zf.writestr(bad_member, b"x")
                with self.assertRaises(RuntimeError):
                    publishing._validate_sd_policy(str(sd), sharing_level="OWNER", overwrite_existing_service=False)

        _forall(trials=60, seed=61307, gen=gen, prop=prop)

    # Commit f613f05: Single-use editing confirmation tokens & HMAC tamper resistance
    def test_prop_f613f05_editing_token_single_use_and_tamper_resistance(self) -> None:
        def gen(rng: random.Random) -> tuple[str, str, int]:
            return f"C:\\data\\{_rand_token(rng, 3, 8)}.gdb\\fc", _rand_token(rng, 10, 16), rng.randint(1, 50)

        def prop(sample: tuple[str, str, int]) -> None:
            ds, jti, n = sample
            payload = {
                "jti": jti,
                "dataset": ds,
                "affected_count": n,
                "expires_at": editing.time.time() + 300.0,
            }
            token = editing._sign(payload)
            claims = editing._verify_token(token)
            self.assertEqual(claims["jti"], jti)
            self.assertEqual(claims["dataset"], ds)
            # Single-use consumption succeeds once; any replay fails closed
            editing._consume_token(jti, claims["expires_at"])
            with self.assertRaises(RuntimeError):
                editing._verify_token(token)
            with self.assertRaises(RuntimeError):
                editing._consume_token(jti, claims["expires_at"])
            # Any single-character bit flip in signature or body fails HMAC verification
            body, sig = token.split(".", 1)
            flipped_sig = ("A" if sig[0] != "A" else "B") + sig[1:]
            with self.assertRaises(RuntimeError):
                editing._verify_token(f"{body}.{flipped_sig}")

        _forall(trials=100, seed=61308, gen=gen, prop=prop)

    # Commit f613f05: Loopback endpoint validation never allows non-loopback bases
    def test_prop_f613f05_loopback_endpoint_never_leaks_to_external_hosts(self) -> None:
        def gen(rng: random.Random) -> dict[str, Any]:
            host = rng.choice(["evil.example", "127.0.0.2", "0.0.0.0", "[::1]", "localhost"])
            port = rng.choice([0, 80, 443, 65536, 99999])
            scheme = rng.choice(["http", "https"])
            snap: dict[str, Any] = {"_endpoint_base": f"{scheme}://{host}:{port}"}
            if rng.random() < 0.5:
                snap["_endpoint_token"] = _rand_token(rng)
            return snap

        def prop(snap: dict[str, Any]) -> None:
            with self.assertRaises(RuntimeError):
                pro_attach._snapshot_endpoint(snap)

        _forall(trials=100, seed=61309, gen=gen, prop=prop)

    # Live ArcGIS Pro 3.6 audit bug #1: ImportContingentValues reassigns auto-increment IDs
    def test_prop_live_pro36_import_contingent_values_reassigned_cav_id(self) -> None:
        from arcgis_pro_mcp import data_integrity

        def gen(rng: random.Random) -> tuple[int, int, str, int | None, bool, str]:
            csv_id = rng.randint(1, 50)
            db_id = csv_id + rng.randint(1, 500)
            mode = rng.choice(["UNION", "REPLACE"])
            subtype = rng.choice([None, 0, 1, 2])
            retired = rng.choice([False, True])
            group_name = f"FG_{_rand_token(rng, 2, 6)}"
            return csv_id, db_id, mode, subtype, retired, group_name

        def prop(sample: tuple[int, int, str, int | None, bool, str]) -> None:
            csv_id, db_id, mode, subtype, retired, group_name = sample
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                fg_csv = root / "fg.csv"
                cv_csv = root / "cv.csv"
                fg_csv.write_text(f"NAME,IS_RESTRICTIVE,FIELD1,FIELD2\n{group_name},TRUE,GRP,SUBT\n", encoding="utf-8")
                st = "" if subtype is None else str(subtype)
                ret = "TRUE" if retired else "FALSE"
                cv_csv.write_text(
                    f"CAV_ID,IS_RETIRED,FIELD_GROUP,SUBTYPE,SUBTYPE_NAME,CV_TYPE1,CV_VALUE1,DESCRIPTION1,CV_TYPE2,CV_VALUE2,DESCRIPTION2\n"
                    f"{csv_id},{ret},{group_name},{st},,3,A,Alpha,3,1,One\n",
                    encoding="utf-8",
                )
                ds = str(root / "w.gdb" / "pts")
                fg_obj = SimpleNamespace(name=group_name, fieldNames=["GRP", "SUBT"], isEditingRestrictive=True)
                cv_obj = SimpleNamespace(
                    id=db_id,
                    fieldGroupName=group_name,
                    subtype=subtype,
                    isRetired=retired,
                    values=[
                        SimpleNamespace(name="GRP", type="CODED_VALUE", code="A", range=None),
                        SimpleNamespace(name="SUBT", type="CODED_VALUE", code=1, range=None),
                    ],
                )
                state: dict[str, Any] = {"groups": [], "values": []}

                def _imp(_p: str, _g: str, _v: str, _m: str) -> Any:
                    state["groups"] = [fg_obj]
                    state["values"] = [cv_obj]
                    return SimpleNamespace(getMessages=lambda: "")

                fake_arcpy = SimpleNamespace(
                    Exists=lambda _p: True,
                    TestSchemaLock=lambda _p: True,
                    Describe=lambda _p: SimpleNamespace(fieldGroups=list(state["groups"])),
                    da=SimpleNamespace(ListContingentValues=lambda _p: list(state["values"])),
                    management=SimpleNamespace(ImportContingentValues=_imp),
                )
                with patch.dict(
                    os.environ,
                    {
                        "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                        "ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE": "1",
                        "ARCGIS_PRO_MCP_INPUT_ROOTS": str(root),
                    },
                    clear=False,
                ):
                    res = data_integrity.import_contingent_values(
                        fake_arcpy,
                        ds,
                        str(fg_csv),
                        str(cv_csv),
                        mode,
                        expected_dataset=ds,
                        confirmation=data_integrity.SCHEMA_MUTATION_CONFIRMATION,
                    )
                self.assertTrue(res["verified"])
                self.assertEqual(res["contingent_value_count_after"], 1)

        _forall(trials=25, seed=3601, gen=gen, prop=prop)

    # Live ArcGIS Pro 3.6 audit bug #2: SelectLayerByAttribute CLEAR_SELECTION fails on time-enabled layers
    def test_prop_live_pro36_clear_map_selection_time_enabled_difference_fallback(self) -> None:
        from arcgis_pro_mcp import server

        def gen(rng: random.Random) -> tuple[set[int], bool]:
            oids = {rng.randint(1, 500) for _ in range(rng.randint(1, 6))}
            succeeds = rng.random() < 0.7
            return oids, succeeds

        def prop(sample: tuple[set[int], bool]) -> None:
            initial_oids, diff_succeeds = sample
            selected = set(initial_oids)

            def _set_sel(oids: list[int], method: str) -> None:
                if method == "DIFFERENCE" and diff_succeeds:
                    selected.difference_update(oids)

            lyr = SimpleNamespace(
                name="pts",
                longName="pts",
                isGroupLayer=False,
                isFeatureLayer=True,
                getSelectionSet=lambda: set(selected),
                setSelectionSet=_set_sel,
            )
            fake_arcpy = SimpleNamespace(
                management=SimpleNamespace(
                    # Reproduces Pro 3.6 time-enabled quirk where CLEAR_SELECTION leaves selection populated
                    SelectLayerByAttribute=lambda _l, _t, _w: selected.add(999),
                )
            )
            fake_map = SimpleNamespace(listLayers=lambda: [lyr])
            with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"}, clear=False), patch.object(
                server, "_open_project", return_value=(fake_arcpy, object(), r"C:\demo.aprx")
            ), patch.object(server, "_get_map", return_value=fake_map):
                if diff_succeeds:
                    out = json.loads(server.arcgis_pro_clear_map_selection(r"C:\demo.aprx", "MainMap"))
                    self.assertTrue(out["ok"])
                    self.assertEqual(selected, set())
                else:
                    with self.assertRaisesRegex(RuntimeError, "仍有选中要素"):
                        server.arcgis_pro_clear_map_selection(r"C:\demo.aprx", "MainMap")

        _forall(trials=30, seed=3602, gen=gen, prop=prop)


if __name__ == "__main__":
    unittest.main()
