from __future__ import annotations

import copy
import os
import sys
import tempfile
import unittest
import uuid
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from arcgis_pro_mcp import analysis_quality as qa
from arcgis_pro_mcp import raster_checked as checked


class CheckedRasterContractTests(unittest.TestCase):
    """Policy and evidence checks that run in ordinary CI without GDAL or ArcPy."""

    def setUp(self) -> None:
        self.contexts = ExitStack()
        self.addCleanup(self.contexts.close)
        temporary = self.contexts.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(temporary).resolve()
        self.contexts.enter_context(patch.dict(os.environ, {
            "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
            "ARCGIS_PRO_MCP_INPUT_ROOTS": str(self.root),
            "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": str(self.root),
        }, clear=True))
        self.backend = self.contexts.enter_context(patch.object(
            checked, "_backend", side_effect=AssertionError("Contract tests must not load GDAL")
        ))
        self.run_id = "12345678-1234-4567-8abc-123456789abc"
        self.source = self.root / "source.tif"
        self.source.write_bytes(b"synthetic bytes for version checks only")
        self.output = self.root / "output.tif"
        self.output.write_bytes(b"synthetic output version")

    def asset(self) -> dict:
        fingerprint, files = checked._file_version(self.source)
        return {
            "asset_id": "sha256:" + fingerprint, "fingerprint": fingerprint,
            "path": str(self.source), "role": "CONTINUOUS",
            "identity_basis": "synthetic fixture", "vector_layer": "",
            "metadata": {"client_claim": "not authoritative"}, "files": files,
        }

    def report(self) -> dict:
        return {
            "run_id": self.run_id, "execution_status": "SUCCEEDED",
            "checks": [qa.check(name, True) for name in (
                "grid", "coverage", "outside_aoi", "values_preserved", "input_versions", "environment_restored"
            )],
            "assets": {"source": self.asset()},
            "output_raster": str(self.output),
            "output_fingerprint": checked._file_version(self.output)[0],
        }

    def status(self, report: dict) -> dict:
        with patch.object(checked.private_state, "read_private_json", return_value=copy.deepcopy(report)):
            return checked.result_status(self.run_id)

    def request(self, **changes) -> dict:
        return dict({
            "arcpy": MagicMock(), "run_id": self.run_id,
            "source_asset": self.asset(), "grid_asset": dict(self.asset(), role="GRID_REFERENCE"),
            "clip_mode": "RECTANGLE", "minimum_coverage": 1,
            "rectangle": [0, 0, 10, 10], "rectangle_crs": "explicit CRS fixture",
        }, **changes)

    def test_invalid_run_ids_have_consistent_errors_before_io(self) -> None:
        values = ["not-a-uuid", "", None, 123, uuid.UUID(self.run_id),
                  self.run_id.upper(), self.run_id.replace("-", ""), "../" + self.run_id]
        with patch.object(checked.private_state, "read_private_json") as read:
            for value in values:
                for operation in (checked._run_dir, checked.result_status):
                    with self.subTest(value=value, operation=operation.__name__):
                        with self.assertRaisesRegex(RuntimeError, "INVALID_RUN_ID"):
                            operation(value)
            read.assert_not_called()

    def test_valid_run_directory_is_not_created_by_lookup(self) -> None:
        folder = checked._run_dir(self.run_id)
        self.assertEqual(folder, self.root / "_analysis_runs" / self.run_id)
        self.assertFalse(folder.exists())
        with patch.object(checked.private_state, "read_private_json", return_value={}):
            with self.assertRaisesRegex(RuntimeError, "RUN_NOT_FOUND_OR_UNTRUSTED"):
                checked.result_status(self.run_id)
        self.assertFalse(folder.exists())

    def test_missing_asset_fields_are_rejected_before_inspection(self) -> None:
        for key in ("path", "identity_basis", "asset_id", "fingerprint", "role"):
            asset = self.asset()
            del asset[key]
            with self.subTest(key=key), patch.object(checked, "asset_info") as inspect:
                with self.assertRaisesRegex(RuntimeError, "INVALID_ASSET_CONTRACT.*" + key):
                    checked._verify_asset(asset, {"CONTINUOUS"})
                inspect.assert_not_called()

    def test_invalid_asset_shapes_types_and_roles_are_rejected(self) -> None:
        for asset in (None, [], dict(self.asset(), unexpected=True), dict(self.asset(), path=3),
                      dict(self.asset(), identity_basis=" "), dict(self.asset(), vector_layer=[])):
            with self.subTest(asset=asset), self.assertRaisesRegex(RuntimeError, "INVALID_ASSET_CONTRACT"):
                checked._verify_asset(asset, {"CONTINUOUS"})
        with self.assertRaisesRegex(RuntimeError, "ASSET_ROLE_MISMATCH"):
            checked._verify_asset(self.asset(), {"GRID_REFERENCE"})

    def test_asset_metadata_is_reloaded_and_upstream_eligibility_checked(self) -> None:
        asset = self.asset()
        fresh = dict(asset, metadata={"server_fact": "fresh inspection"})
        with patch.object(checked, "asset_info", return_value=fresh) as inspect, patch.object(
            checked, "_require_known_output_eligible"
        ) as eligible:
            result = checked._verify_asset(asset, {"CONTINUOUS"})
        self.assertIs(result, fresh)
        inspect.assert_called_once_with(str(self.source), "CONTINUOUS", "synthetic fixture", "")
        eligible.assert_called_once_with(fresh)

    def test_changed_asset_version_cannot_reuse_registration(self) -> None:
        asset = self.asset()
        for field in ("asset_id", "fingerprint"):
            with self.subTest(field=field), patch.object(
                checked, "asset_info", return_value=dict(asset, **{field: "changed"})
            ), patch.object(checked, "_require_known_output_eligible") as eligible:
                with self.assertRaisesRegex(RuntimeError, "ASSET_VERSION_MISMATCH"):
                    checked._verify_asset(asset, {"CONTINUOUS"})
                eligible.assert_not_called()

    def test_geometry_contract_rejected_before_creating_run(self) -> None:
        cases = [
            {"clip_mode": "AUTO"},
            {"clip_mode": "POLYGON_MASK", "boundary_asset": self.asset()},
            {"clip_mode": "POLYGON_MASK", "rectangle": None, "rectangle_crs": ""},
            {"boundary_asset": self.asset()}, {"rectangle": None}, {"rectangle_crs": ""},
            {"rectangle": [0, 0, 0, 10]}, {"rectangle": [0, 0, 10]},
            {"rectangle": [0, 0, float("nan"), 10]},
        ]
        for changes in cases:
            with self.subTest(changes=changes), patch.object(checked, "_run_dir") as run_dir:
                with self.assertRaises(RuntimeError):
                    checked.run_clip_checked(**self.request(**changes))
                run_dir.assert_not_called()

    def test_coverage_and_resource_policies_rejected_before_creating_run(self) -> None:
        cases = [{"minimum_coverage": x} for x in (-1, 2, float("inf"), True, 0.9)]
        cases += [{"maximum_output_cells": x} for x in (0, -1, 1.5, True)]
        for changes in cases:
            with self.subTest(changes=changes), patch.object(checked, "_run_dir") as run_dir:
                with self.assertRaises(RuntimeError):
                    checked.run_clip_checked(**self.request(**changes))
                run_dir.assert_not_called()

    def test_validity_contract_rejected_before_creating_run(self) -> None:
        cases = [{}, [], False, {"value_space": "UNKNOWN"}, {"value_space": "RAW", "extra": 1},
                 {"value_space": "RAW", "invalid_values": "0"},
                 {"value_space": "RAW", "invalid_values": [float("nan")]},
                 {"value_space": "RAW", "minimum": True},
                 {"value_space": "RAW", "minimum": 2, "maximum": 1}]
        for validity in cases:
            with self.subTest(validity=validity), patch.object(checked, "_run_dir") as run_dir:
                with self.assertRaises(RuntimeError):
                    checked.run_clip_checked(**self.request(validity=validity))
                run_dir.assert_not_called()

    def test_reused_run_id_returns_status_without_reexecuting(self) -> None:
        folder = self.root / "existing-run"
        folder.mkdir()
        (folder / "report.json").touch()
        request = self.request(minimum_coverage=0.9, missing_data_reason="declared gap",
                               validity={"value_space": "PHYSICAL", "invalid_values": [0], "minimum": 1})
        plan = {k: v for k, v in request.items() if k not in {"arcpy", "run_id"}}
        plan.update(boundary_asset=None, maximum_output_cells=100_000_000)
        with patch.object(checked, "_run_dir", return_value=folder), patch.object(
            checked.private_state, "read_private_json", return_value={"plan_digest": checked._digest(plan)}
        ), patch.object(checked, "result_status", return_value={"existing": True}) as status, patch.object(
            checked, "_verify_asset"
        ) as verify:
            self.assertEqual(checked.run_clip_checked(**request), {"existing": True})
            status.assert_called_once_with(self.run_id)
            verify.assert_not_called()
        request["arcpy"].management.Clip.assert_not_called()

    def test_run_id_cannot_be_reused_for_a_different_plan(self) -> None:
        folder = self.root / "existing-run"
        folder.mkdir()
        (folder / "report.json").touch()
        with patch.object(checked, "_run_dir", return_value=folder), patch.object(
            checked.private_state, "read_private_json", return_value={"plan_digest": "other-plan"}
        ):
            with self.assertRaisesRegex(RuntimeError, "RUN_ID_PLAN_CONFLICT"):
                checked.run_clip_checked(**self.request())

    def test_status_recomputes_eligibility_instead_of_trusting_report_boolean(self) -> None:
        report = self.report()
        report.update(eligible_for_downstream=False, qa_status="FAILED")
        self.assertTrue(self.status(report)["eligible_for_downstream"])
        for changes in ({"checks": []}, {"output_fingerprint": None}, {"execution_status": "FAILED"}):
            forged = dict(report, eligible_for_downstream=True, qa_status="PASSED", **changes)
            with self.subTest(changes=changes):
                self.assertFalse(self.status(forged)["eligible_for_downstream"])

    def test_running_report_is_unknown_and_not_eligible(self) -> None:
        status = self.status(dict(self.report(), execution_status="RUNNING"))
        self.assertEqual(status["execution_status"], "UNKNOWN")
        self.assertFalse(status["eligible_for_downstream"])

    def test_modified_input_or_output_invalidates_eligibility(self) -> None:
        for path in (self.source, self.output):
            report = self.report()
            path.write_bytes(path.read_bytes() + b"modified")
            with self.subTest(path=path):
                self.assertFalse(self.status(report)["eligible_for_downstream"])

    def test_malformed_reports_fail_closed_with_useful_errors(self) -> None:
        for changes in ({"run_id": str(uuid.uuid4())}, {"checks": None},
                        {"checks": [{}]}, {"checks": ["PASSED"]}):
            with self.subTest(changes=changes), self.assertRaisesRegex(RuntimeError, "INVALID_RUN_REPORT"):
                self.status(dict(self.report(), **changes))
        report = self.report()
        report["assets"] = {"source": {}}
        self.assertFalse(self.status(report)["eligible_for_downstream"])

    def test_window_uses_entire_requested_domain_not_reference_intersection(self) -> None:
        grid = dict(x0=0, y0=10, dx=1, dy=1, cols=4, rows=4, crs_wkt="fixture")
        expected = dict(grid, x0=-1, y0=11, cols=12, rows=12)
        self.assertEqual(checked._window(grid, [-1, -1, 11, 11]), expected)
        self.assertEqual(checked._window(grid, [0.25, 0.25, 9.75, 9.75]), dict(grid, cols=10, rows=10))
        self.assertEqual(checked._window(grid, [0, 0, 10, 10]), dict(grid, cols=10, rows=10))

    def test_sidecar_changes_alter_version_but_primary_rename_does_not(self) -> None:
        before = checked._file_version(self.source)[0]
        renamed = self.root / "renamed.tif"
        renamed.write_bytes(self.source.read_bytes())
        self.assertEqual(checked._file_version(renamed)[0], before)
        Path(str(renamed) + ".aux.xml").write_text("metadata", encoding="utf-8")
        self.assertNotEqual(checked._file_version(renamed)[0], before)

    def test_vat_companions_are_fingerprinted_snapshotted_and_reverified(self) -> None:
        for ext in (".tif", ".tiff"):
            with self.subTest(ext=ext):
                raster = self.root / f"classified{ext}"
                raster.write_bytes(b"synthetic raster payload")
                base_fp, base_files = checked._file_version(raster)
                self.assertEqual([item["component"] for item in base_files], ["main"])

                vat_dbf = Path(str(raster) + ".vat.dbf")
                vat_cpg = Path(str(raster) + ".vat.cpg")
                vat_dbf.write_bytes(b"dbf-table-v1")
                vat_cpg.write_bytes(b"UTF-8")
                with_vat_fp, with_vat_files = checked._file_version(raster)
                self.assertNotEqual(with_vat_fp, base_fp)
                self.assertEqual(
                    sorted(item["component"] for item in with_vat_files),
                    [".vat.cpg", ".vat.dbf", "main"],
                )

                # Primary rename with matching companions keeps the same version identity.
                renamed = self.root / f"renamed_classified{ext}"
                renamed.write_bytes(raster.read_bytes())
                Path(str(renamed) + ".vat.dbf").write_bytes(vat_dbf.read_bytes())
                Path(str(renamed) + ".vat.cpg").write_bytes(vat_cpg.read_bytes())
                self.assertEqual(checked._file_version(renamed)[0], with_vat_fp)

                # Non-matching companion name is ignored by _file_version.
                (self.root / f"unrelated{ext}.vat.dbf").write_bytes(b"other")
                (self.root / "classified.vat.dbf").write_bytes(b"missing-ext")
                self.assertEqual(checked._file_version(raster)[0], with_vat_fp)

                # Modifying .vat.dbf changes the version fingerprint.
                vat_dbf.write_bytes(b"dbf-table-v2")
                updated_fp, updated_files = checked._file_version(raster)
                self.assertNotEqual(updated_fp, with_vat_fp)

                # Snapshot copies .vat.dbf and .vat.cpg and verifies exact bundle.
                snap_dir = self.root / f"snap_{ext.lstrip('.')}"
                asset = {
                    "path": str(raster),
                    "fingerprint": updated_fp,
                    "files": updated_files,
                }
                snapped = Path(checked._snapshot(asset, snap_dir))
                self.assertTrue(Path(str(snapped) + ".vat.dbf").is_file())
                self.assertTrue(Path(str(snapped) + ".vat.cpg").is_file())
                self.assertEqual(checked._file_version(snapped)[0], updated_fp)

                # Reparse point / symlinked .vat.dbf is rejected fail-closed.
                with patch.object(
                    checked,
                    "_is_reparse_point",
                    side_effect=lambda p: p.name.endswith(".vat.dbf"),
                ):
                    with self.assertRaisesRegex(RuntimeError, "UNSAFE_ASSET_SIDECAR"):
                        checked._file_version(raster)

    def test_snapshot_detects_sidecar_appearance_during_copy(self) -> None:
        raster = self.root / "race.tif"
        raster.write_bytes(b"race raster")
        fp, files = checked._file_version(raster)
        asset = {"path": str(raster), "fingerprint": fp, "files": files}
        real_copy_and_hash = checked._copy_and_hash

        def inject_sidecar(src: Path, dst: Path) -> str:
            digest = real_copy_and_hash(src, dst)
            Path(str(raster) + ".vat.dbf").write_bytes(b"appeared-mid-snapshot")
            return digest

        with patch.object(checked, "_copy_and_hash", side_effect=inject_sidecar):
            with self.assertRaisesRegex(RuntimeError, "INPUT_CHANGED_BEFORE_EXECUTION"):
                checked._snapshot(asset, self.root / "snap_race")


class CheckedRasterBackendTests(unittest.TestCase):
    def test_backend_explicitly_sets_gdal_exception_mode_when_available(self) -> None:
        calls: list[str] = []
        fake_gdal = SimpleNamespace(DontUseExceptions=lambda: calls.append("gdal"))
        fake_ogr = SimpleNamespace(DontUseExceptions=lambda: calls.append("ogr"))
        fake_osr = SimpleNamespace(DontUseExceptions=lambda: calls.append("osr"))
        fake_osgeo = SimpleNamespace(gdal=fake_gdal, ogr=fake_ogr, osr=fake_osr)
        fake_numpy = SimpleNamespace()
        with patch.dict(
            sys.modules,
            {
                "numpy": fake_numpy,
                "osgeo": fake_osgeo,
                "osgeo.gdal": fake_gdal,
                "osgeo.ogr": fake_ogr,
                "osgeo.osr": fake_osr,
            },
        ):
            np_mod, gdal_mod, ogr_mod, osr_mod = checked._backend()
        self.assertIs(np_mod, fake_numpy)
        self.assertIs(gdal_mod, fake_gdal)
        self.assertIs(ogr_mod, fake_ogr)
        self.assertIs(osr_mod, fake_osr)
        self.assertEqual(calls, ["gdal", "ogr", "osr"])

        no_method = SimpleNamespace()
        fake_osgeo_minimal = SimpleNamespace(gdal=no_method, ogr=no_method, osr=no_method)
        with patch.dict(
            sys.modules,
            {
                "numpy": fake_numpy,
                "osgeo": fake_osgeo_minimal,
                "osgeo.gdal": no_method,
                "osgeo.ogr": no_method,
                "osgeo.osr": no_method,
            },
        ):
            checked._backend()


class CheckedRasterHashCacheAndIndexTests(unittest.TestCase):
    """Tests for fresh verification, streaming snapshots, and the report index."""

    def setUp(self) -> None:
        self.contexts = ExitStack()
        self.addCleanup(self.contexts.close)
        temporary = self.contexts.enter_context(tempfile.TemporaryDirectory())
        self.root = Path(temporary).resolve()
        self.contexts.enter_context(patch.dict(os.environ, {
            "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
            "ARCGIS_PRO_MCP_INPUT_ROOTS": str(self.root),
            "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": str(self.root),
        }, clear=True))
        self.wkt = 'PROJCS["synthetic"]'
        self.meta = {
            "grid": {"x0": 0.0, "y0": 10.0, "dx": 1.0, "dy": 1.0, "cols": 10, "rows": 10, "crs_wkt": self.wkt},
            "band_count": 1,
            "pixel_type": "Float32",
            "scale": 1,
            "offset": 0,
            "nodata": -9999.0,
            "unit": "UNKNOWN",
            "crs_name": "synthetic",
            "validity": "GDAL mask AND finite values; real zero remains valid",
        }
        self.source = self.root / "source.tif"
        self.source.write_bytes(b"source-raster-bytes-v1")
        self.grid = self.root / "grid.tif"
        self.grid.write_bytes(b"grid-raster-bytes-v1")

    def _run_synthetic_clip(
        self,
        *,
        run_id: str | None = None,
        source_asset: dict | None = None,
        grid_asset: dict | None = None,
        out_bytes: bytes = b"clip-output-bytes",
        diag_bytes: bytes = b"clip-diag-bytes",
        coverage_ok: bool = True,
    ) -> dict:
        arcpy = MagicMock()
        arcpy.env = MagicMock()
        arcpy.GetInstallInfo.return_value = {"Version": "3.6"}
        arcpy.Exists.return_value = False

        def fake_clip(_in_raster, _rect, out_raster, *_args, **_kwargs):
            Path(out_raster).write_bytes(out_bytes)
            res = MagicMock()
            res.getMessages.return_value = "Clip succeeded"
            return res

        arcpy.management.Clip.side_effect = fake_clip

        def fake_validate(_src, _out, _grid, _layer, _bounds, _validity, _minimum, diagnostic):
            Path(diagnostic).write_bytes(diag_bytes)
            checks = [
                qa.check("grid", True),
                qa.check("coverage", coverage_ok),
                qa.check("outside_aoi", True),
                qa.check("values_preserved", True),
            ]
            return (checks, 1.0 if coverage_ok else 0.5)

        with patch.object(checked, "_raster", return_value=(None, self.meta)), patch.object(
            checked, "_same_crs", return_value=None
        ), patch.object(checked, "_validate_output", side_effect=fake_validate):
            src = source_asset or checked.asset_info(str(self.source), "CONTINUOUS", "synthetic source")
            grd = grid_asset or checked.asset_info(str(self.grid), "GRID_REFERENCE", "synthetic grid")
            return checked.run_clip_checked(
                arcpy,
                run_id=run_id or str(uuid.uuid4()),
                source_asset=src,
                grid_asset=grd,
                clip_mode="RECTANGLE",
                minimum_coverage=1.0,
                rectangle=[0.0, 0.0, 10.0, 10.0],
                rectangle_crs=self.wkt,
            )

    def test_tampered_historical_output_and_diagnostic_fail_closed(self) -> None:
        # 1) Eligible run whose output is later tampered in place, then copied to a new path.
        ok_run = self._run_synthetic_clip(out_bytes=b"qualified-out-v1", diag_bytes=b"qualified-diag-v1")
        self.assertTrue(ok_run["eligible_for_downstream"])
        out_path = Path(ok_run["output_raster"])
        out_path.write_bytes(b"tampered-output-payload-v2")

        # Direct reuse of tampered historical output fails closed (path match + result_status).
        with patch.object(checked, "_raster", return_value=(None, self.meta)):
            tampered_direct = checked.asset_info(str(out_path), "CONTINUOUS", "direct tampered")
            with self.assertRaisesRegex(RuntimeError, "INELIGIBLE_UPSTREAM_ASSET"):
                checked._verify_asset(tampered_direct, {"CONTINUOUS"})

            # Copied tampered output under a new filename also fails closed (stat mismatch rehash + digest match).
            copied_tampered = self.root / "copied_tampered.tif"
            copied_tampered.write_bytes(out_path.read_bytes())
            tampered_copy_asset = checked.asset_info(str(copied_tampered), "CONTINUOUS", "copied tampered")
            with self.assertRaisesRegex(RuntimeError, "INELIGIBLE_UPSTREAM_ASSET"):
                checked._verify_asset(tampered_copy_asset, {"CONTINUOUS"})

        # 2) Failed run's diagnostic raster copied under a new filename fails closed via diagnostic_main_sha256.
        failed_run = self._run_synthetic_clip(
            out_bytes=b"failed-out-bytes",
            diag_bytes=b"failed-diag-bytes",
            coverage_ok=False,
        )
        self.assertFalse(failed_run["eligible_for_downstream"])
        copied_diag = self.root / "copied_diag.tif"
        copied_diag.write_bytes(Path(failed_run["diagnostic_raster"]).read_bytes())
        # Remove original diagnostic file to confirm persisted diagnostic_main_sha256 still blocks reuse.
        Path(failed_run["diagnostic_raster"]).unlink()
        with patch.object(checked, "_raster", return_value=(None, self.meta)):
            diag_asset = checked.asset_info(str(copied_diag), "CONTINUOUS", "copied diagnostic")
            with self.assertRaisesRegex(RuntimeError, "INELIGIBLE_UPSTREAM_ASSET"):
                checked._verify_asset(diag_asset, {"CONTINUOUS"})

    def test_legacy_report_without_stored_digests_hashes_on_demand_and_fails_closed(self) -> None:
        failed_run = self._run_synthetic_clip(
            out_bytes=b"legacy-failed-output",
            diag_bytes=b"legacy-failed-diag",
            coverage_ok=False,
        )
        run_id = failed_run["run_id"]
        report_path = self.root / "_analysis_runs" / run_id / "report.json"
        report = checked.private_state.read_private_json(report_path, max_bytes=1048576)
        for key in ("output_main_sha256", "diagnostic_main_sha256", "output_raster_stat", "diagnostic_raster_stat"):
            report.pop(key, None)
        checked._store(report_path, report)

        copied_diag = self.root / "legacy_copied_diag.tif"
        copied_diag.write_bytes(Path(failed_run["diagnostic_raster"]).read_bytes())
        with patch.object(checked, "_raster", return_value=(None, self.meta)):
            diag_asset = checked.asset_info(str(copied_diag), "CONTINUOUS", "legacy diag copy")
            with self.assertRaisesRegex(RuntimeError, "INELIGIBLE_UPSTREAM_ASSET"):
                checked._verify_asset(diag_asset, {"CONTINUOUS"})

            # Indexing report metadata does not replace reading current artifact bytes.
            unrelated = checked.asset_info(str(self.source), "CONTINUOUS", "unrelated input")
            real_hash = checked._hash
            hashed_paths: list[str] = []

            def track_hash(p: Path) -> str:
                hashed_paths.append(str(p))
                return real_hash(p)

            with patch.object(checked, "_hash", side_effect=track_hash):
                checked._require_known_output_eligible(unrelated)
            self.assertIn(str(Path(failed_run["diagnostic_raster"])), hashed_paths)

    def test_removing_a_report_copy_keeps_the_original_report_indexed(self) -> None:
        first = self._run_synthetic_clip(out_bytes=b"same raster", diag_bytes=b"first diagnostic")
        second = self._run_synthetic_clip(out_bytes=b"same raster", diag_bytes=b"second diagnostic")
        runs = self.root / "_analysis_runs"
        original_path = runs / first["run_id"] / "report.json"
        copied_path = runs / "backup-copy" / "report.json"
        report = checked.private_state.read_private_json(original_path)
        checked._store(copied_path, report)

        # Older reports still identify their output after its original file was archived.
        output_path = Path(first["output_raster"])
        output_path.unlink()
        output_key = checked._norm_resolved_path(output_path)
        output_digest = report["output_main_sha256"]
        expected = sorted([first["run_id"], second["run_id"]])
        index = checked._RootReportIndex()
        index.sync(runs)
        self.assertEqual(index.matching_run_ids(output_digest, ""), expected)
        self.assertEqual(index.matching_run_ids("", output_key), [first["run_id"]])

        copied_path.unlink()
        index.sync(runs)
        self.assertEqual(index.matching_run_ids(output_digest, ""), expected)
        self.assertEqual(index.matching_run_ids("", output_key), [first["run_id"]])

    def test_inspection_reads_current_bytes_before_and_after_backend(self) -> None:
        real_hash = checked._hash
        operations: list[str] = []

        def hash_file(path: Path) -> str:
            operations.append("hash")
            return real_hash(path)

        def inspect_raster(_path: str) -> tuple[None, dict]:
            operations.append("inspect")
            return (None, self.meta)

        with patch.object(checked, "_hash", side_effect=hash_file), patch.object(
            checked, "_raster", side_effect=inspect_raster
        ):
            asset = checked.asset_info(str(self.source), "CONTINUOUS", "synthetic source")
        self.assertEqual(operations, ["hash", "inspect", "hash"])
        self.assertEqual(asset["files"][0]["sha256"], real_hash(self.source))

    def test_standalone_result_status_is_always_uncached(self) -> None:
        ok_run = self._run_synthetic_clip(out_bytes=b"status-out-v1", diag_bytes=b"status-diag-v1")
        self.assertTrue(ok_run["eligible_for_downstream"])
        Path(ok_run["output_raster"]).write_bytes(b"status-out-tampered")
        real_hash = checked._hash
        calls: list[str] = []

        def track_hash(p: Path) -> str:
            calls.append(str(p))
            return real_hash(p)

        with patch.object(checked, "_hash", side_effect=track_hash):
            status = checked.result_status(ok_run["run_id"])
        self.assertFalse(status["eligible_for_downstream"])
        self.assertGreaterEqual(len(calls), 1)

    def test_run_clip_checked_reuses_report_metadata_and_streamed_snapshot_digests(self) -> None:
        with patch.object(checked, "_raster", return_value=(None, self.meta)):
            source_asset = checked.asset_info(str(self.source), "CONTINUOUS", "bench source")
            grid_asset = checked.asset_info(str(self.grid), "GRID_REFERENCE", "bench grid")

        historical_artifacts: set[str] = set()
        for i in range(20):
            res = self._run_synthetic_clip(
                source_asset=source_asset,
                grid_asset=grid_asset,
                out_bytes=f"hist-out-{i}".encode(),
                diag_bytes=f"hist-diag-{i}".encode(),
            )
            self.assertTrue(res["eligible_for_downstream"])
            historical_artifacts.add(str(Path(res["output_raster"]).resolve()))
            historical_artifacts.add(str(Path(res["diagnostic_raster"]).resolve()))

        checked._require_known_output_eligible(source_asset)
        real_hash = checked._hash
        real_read_report = checked.private_state.read_private_json
        hashed_paths: list[str] = []
        read_reports: list[str] = []

        def track_hash(p: Path) -> str:
            hashed_paths.append(str(p.resolve()))
            return real_hash(p)

        def track_read_report(p: Path, **kwargs) -> dict:
            read_reports.append(str(p.resolve()))
            return real_read_report(p, **kwargs)

        with patch.object(checked, "_hash", side_effect=track_hash), patch.object(
            checked.private_state, "read_private_json", side_effect=track_read_report
        ):
            final_res = self._run_synthetic_clip(
                source_asset=source_asset,
                grid_asset=grid_asset,
                out_bytes=b"current-out-payload",
                diag_bytes=b"current-diag-payload",
            )
        self.assertTrue(final_res["eligible_for_downstream"])

        report_path = self.root / "_analysis_runs" / final_res["run_id"] / "report.json"
        self.assertTrue(read_reports)
        self.assertTrue(all(p == str(report_path) for p in read_reports))
        self.assertEqual([p for p in hashed_paths if p in historical_artifacts], [])
        for directory, raster in (("source", self.source), ("grid", self.grid)):
            self.assertNotIn(str(report_path.parent / directory / raster.name), hashed_paths)
        self.assertGreaterEqual(hashed_paths.count(final_res["output_raster"]), 4)
        report = checked.private_state.read_private_json(report_path, max_bytes=1048576)
        self.assertEqual(report["output_main_sha256"], real_hash(Path(final_res["output_raster"])))
        self.assertEqual(report["diagnostic_main_sha256"], real_hash(Path(final_res["diagnostic_raster"])))
        self.assertIn("st_size", report["output_raster_stat"])
        self.assertIn("st_mtime_ns", report["output_raster_stat"])
        self.assertIn("st_size", report["diagnostic_raster_stat"])
        self.assertIn("st_mtime_ns", report["diagnostic_raster_stat"])

    def test_index_detects_in_place_tampering_by_size_and_mtime_and_caches_observed_hash(self) -> None:
        ok_run = self._run_synthetic_clip(out_bytes=b"orig-output-v1", diag_bytes=b"orig-diag-v1")
        runs = self.root / "_analysis_runs"
        out_path = Path(ok_run["output_raster"])
        diag_path = Path(ok_run["diagnostic_raster"])
        report = checked.private_state.read_private_json(runs / ok_run["run_id"] / "report.json")
        orig_mtime_ns = report["output_raster_stat"]["st_mtime_ns"]

        index = checked._RootReportIndex()
        index.sync(runs)

        real_hash_with_stat = checked._hash_file_with_stat
        hashed: list[Path] = []

        def track_hash(p: Path) -> tuple[str, dict[str, int]]:
            hashed.append(p.resolve())
            return real_hash_with_stat(p)

        # 1) Size change triggers one re-hash, then subsequent lookups hit the observed-hash cache.
        out_path.write_bytes(b"tampered-output-different-size-v2")
        tampered_size_hash = checked._hash(out_path)
        with patch.object(checked, "_hash_file_with_stat", side_effect=track_hash):
            self.assertEqual(index.matching_run_ids("unrelated-hash", ""), [])
            self.assertEqual(hashed, [out_path.resolve()])
            self.assertNotIn(diag_path.resolve(), hashed)

            hashed.clear()
            self.assertEqual(index.matching_run_ids("unrelated-hash", ""), [])
            self.assertEqual(hashed, [])

            self.assertEqual(index.matching_run_ids(tampered_size_hash, ""), [ok_run["run_id"]])
            self.assertEqual(hashed, [])

        # 2) Same-size tampering with a changed mtime_ns also invalidates stat and caches the new hash.
        same_size_bytes = b"same-size-v3!!"
        self.assertEqual(len(same_size_bytes), len(b"orig-output-v1"))
        out_path.write_bytes(same_size_bytes)
        st = out_path.stat()
        os.utime(out_path, ns=(st.st_atime_ns, orig_mtime_ns + 1_000_000))
        tampered_mtime_hash = checked._hash(out_path)
        with patch.object(checked, "_hash_file_with_stat", side_effect=track_hash):
            hashed.clear()
            self.assertEqual(index.matching_run_ids(tampered_mtime_hash, ""), [ok_run["run_id"]])
            self.assertEqual(hashed, [out_path.resolve()])

            hashed.clear()
            self.assertEqual(index.matching_run_ids(tampered_mtime_hash, ""), [ok_run["run_id"]])
            self.assertEqual(hashed, [])

    def test_index_hashes_on_demand_when_stat_metadata_missing_or_boolean(self) -> None:
        ok_run = self._run_synthetic_clip(out_bytes=b"stat-edge-out", diag_bytes=b"stat-edge-diag")
        runs = self.root / "_analysis_runs"
        report_path = runs / ok_run["run_id"] / "report.json"
        out_path = Path(ok_run["output_raster"]).resolve()
        diag_path = Path(ok_run["diagnostic_raster"]).resolve()
        base_report = checked.private_state.read_private_json(report_path)

        invalid_stats = [
            ("missing", None),
            ("bool_size", {"st_size": True, "st_mtime_ns": base_report["output_raster_stat"]["st_mtime_ns"]}),
            ("bool_mtime", {"st_size": base_report["output_raster_stat"]["st_size"], "st_mtime_ns": False}),
            ("string_size", {"st_size": "13", "st_mtime_ns": base_report["output_raster_stat"]["st_mtime_ns"]}),
            ("null_dict", None),
        ]
        real_hash_with_stat = checked._hash_file_with_stat
        index = checked._RootReportIndex()
        for label, bad_stat in invalid_stats:
            with self.subTest(case=label):
                edited = copy.deepcopy(base_report)
                if label == "missing":
                    edited.pop("output_raster_stat", None)
                else:
                    edited["output_raster_stat"] = bad_stat
                checked._store(report_path, edited)
                index.sync(runs)

                hashed: list[Path] = []

                def track_hash(p: Path, bucket: list[Path] = hashed) -> tuple[str, dict[str, int]]:
                    bucket.append(p.resolve())
                    return real_hash_with_stat(p)

                with patch.object(checked, "_hash_file_with_stat", side_effect=track_hash):
                    self.assertEqual(index.matching_run_ids("unrelated-hash", ""), [])
                    self.assertEqual(index.matching_run_ids("unrelated-hash", ""), [])
                # Legacy/invalid stat artifacts are always hashed on demand, while valid diagnostic is skipped.
                self.assertEqual(hashed, [out_path, out_path])
                self.assertNotIn(diag_path, hashed)

    def test_index_skips_hashing_deleted_historical_files_while_preserving_digest_match(self) -> None:
        failed_run = self._run_synthetic_clip(
            out_bytes=b"deleted-hist-out",
            diag_bytes=b"deleted-hist-diag",
            coverage_ok=False,
        )
        runs = self.root / "_analysis_runs"
        report = checked.private_state.read_private_json(runs / failed_run["run_id"] / "report.json")
        index = checked._RootReportIndex()
        index.sync(runs)

        Path(failed_run["output_raster"]).unlink()
        Path(failed_run["diagnostic_raster"]).unlink()

        with patch.object(
            checked, "_hash_file_with_stat", side_effect=AssertionError("Deleted files must not be hashed")
        ):
            self.assertEqual(index.matching_run_ids("unrelated-hash", ""), [])
            self.assertEqual(index.matching_run_ids(report["output_main_sha256"], ""), [failed_run["run_id"]])
            self.assertEqual(index.matching_run_ids(report["diagnostic_main_sha256"], ""), [failed_run["run_id"]])

    def test_final_report_records_artifact_read_errors_and_withholds_qualification(self) -> None:
        real_hash_with_stat = checked._hash_file_with_stat
        for artifact, filename in (("output", "result.tif"), ("diagnostic", "missing_cells.tif")):
            with self.subTest(artifact=artifact):
                run_id = str(uuid.uuid4())

                def hash_artifact(
                    path: Path, run_folder: str = run_id, artifact_name: str = filename
                ) -> tuple[str, dict[str, int]]:
                    if path.parent.name == run_folder and path.name == artifact_name:
                        raise OSError("synthetic artifact read failure")
                    return real_hash_with_stat(path)

                with patch.object(checked, "_hash_file_with_stat", side_effect=hash_artifact):
                    result = self._run_synthetic_clip(run_id=run_id)
                folder = self.root / "_analysis_runs" / result["run_id"]
                report = checked.private_state.read_private_json(folder / "report.json")
                self.assertEqual(report["execution_status"], "SUCCEEDED")
                self.assertEqual(report["qa_status"], "FAILED")
                self.assertFalse(result["eligible_for_downstream"])
                self.assertIn("synthetic artifact read failure", report["error"])
                self.assertIn("finished_at", report)
                self.assertFalse((folder / "qualified_asset.json").exists())
                checks = {check["name"]: check["status"] for check in report["checks"]}
                self.assertEqual(checks[f"{artifact}_artifact_hash"], "FAILED")


if __name__ == "__main__":
    unittest.main()
