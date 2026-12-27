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

    def test_index_rechecks_equal_size_output_even_when_mtime_is_preserved(self) -> None:
        ok_run = self._run_synthetic_clip(out_bytes=b"qualified-1", diag_bytes=b"diagnostic")
        path = Path(ok_run["output_raster"])
        original = path.stat()
        index = checked._RootReportIndex()
        index.sync(self.root / "_analysis_runs")
        for payload in (b"qualified-2", b"qualified-3"):
            self.assertEqual(len(payload), original.st_size)
            path.write_bytes(payload)
            os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
            self.assertEqual(path.stat().st_mtime_ns, original.st_mtime_ns)
            digest = checked._hash(path)
            self.assertEqual(index.matching_run_ids(digest, "", len(payload)), [ok_run["run_id"]])
            copied = self.root / "copied.tif"
            copied.write_bytes(payload)
            with patch.object(checked, "_raster", return_value=(None, self.meta)):
                asset = checked.asset_info(str(copied), "CONTINUOUS", "copied output")
                with self.assertRaisesRegex(RuntimeError, "INELIGIBLE_UPSTREAM_ASSET"):
                    checked._verify_asset(asset, {"CONTINUOUS"})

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
                    for _ in range(2):
                        self.assertEqual(index.matching_run_ids("unrelated-hash", "", 1), [])
                # Only a recorded artifact of a different size can be skipped.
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


class _FakeGdalMaskBand:
    def __init__(self, array) -> None:
        self._array = array

    def ReadAsArray(self, xoff: int = 0, yoff: int = 0, win_xsize: int | None = None, win_ysize: int | None = None):
        if win_xsize is None or win_ysize is None:
            return self._array.copy()
        return self._array[yoff : yoff + win_ysize, xoff : xoff + win_xsize].copy()


class _FakeGdalBand:
    def __init__(self, array, mask, data_type: str, scale: float | None = 1.0, offset: float | None = 0.0) -> None:
        self._array = array
        self._mask = _FakeGdalMaskBand(mask)
        self.DataType = data_type
        self._scale = scale
        self._offset = offset
        self.read_calls: list[tuple[int, int, int, int]] = []
        self.nodata = None

    def GetMaskBand(self) -> _FakeGdalMaskBand:
        return self._mask

    def GetScale(self):
        return self._scale

    def GetOffset(self):
        return self._offset

    def SetNoDataValue(self, value) -> None:
        self.nodata = value

    def ReadAsArray(self, xoff: int = 0, yoff: int = 0, win_xsize: int | None = None, win_ysize: int | None = None):
        if win_xsize is None or win_ysize is None:
            return self._array.copy()
        self.read_calls.append((xoff, yoff, win_xsize, win_ysize))
        return self._array[yoff : yoff + win_ysize, xoff : xoff + win_xsize].copy()

    def WriteArray(self, block, xoff: int = 0, yoff: int = 0) -> None:
        h, w = block.shape
        self._array[yoff : yoff + h, xoff : xoff + w] = block


class _FakeGdalDataset:
    def __init__(self, array, mask, gt: tuple[float, ...], data_type: str = "Int32", scale: float | None = 1.0, offset: float | None = 0.0) -> None:
        self.RasterYSize, self.RasterXSize = array.shape
        self._gt = gt
        self._proj = ""
        self._band = _FakeGdalBand(array, mask, data_type=data_type, scale=scale, offset=offset)

    def GetGeoTransform(self) -> tuple[float, ...]:
        return self._gt

    def SetGeoTransform(self, gt: tuple[float, ...]) -> None:
        self._gt = gt

    def SetProjection(self, wkt: str) -> None:
        self._proj = wkt

    def GetRasterBand(self, index: int) -> _FakeGdalBand:
        assert index == 1
        return self._band

    def ReadAsArray(self, xoff: int = 0, yoff: int = 0, win_xsize: int | None = None, win_ysize: int | None = None):
        return self._band.ReadAsArray(xoff, yoff, win_xsize, win_ysize)

    def FlushCache(self) -> None:
        return None


class CheckedRasterValidationOptimizationTests(unittest.TestCase):
    """Tests for lazy _read_on_grid allocations and strip-level polygon mask rasterization."""

    def setUp(self) -> None:
        import numpy as np

        self.np = np
        self.grid = {
            "x0": 0.0,
            "y0": 1024.0,
            "dx": 1.0,
            "dy": 1.0,
            "cols": 1024,
            "rows": 1024,
            "crs_wkt": 'PROJCS["synthetic"]',
        }
        self.gt = (0.0, 1.0, 0.0, 1024.0, 0.0, -1.0)

    def _fake_gdal_module(self, *, fail_on_call: int | None = None):
        np = self.np
        diag_datasets: list[_FakeGdalDataset] = []
        mem_datasets: list[_FakeGdalDataset] = []
        rasterize_calls: list[dict] = []

        class _MemDriver:
            def Create(self, _name: str, w: int, h: int, _bands: int, _dtype: str, options=None):
                arr = np.zeros((h, w), dtype=np.uint8)
                ds = _FakeGdalDataset(arr, np.full((h, w), 255, dtype=np.uint8), (0, 1, 0, 0, 0, -1), data_type="Byte")
                mem_datasets.append(ds)
                return ds

        class _GTiffDriver:
            def Create(self, _name: str, w: int, h: int, _bands: int, _dtype: str, options=None):
                arr = np.full((h, w), 255, dtype=np.uint8)
                ds = _FakeGdalDataset(arr, np.full((h, w), 255, dtype=np.uint8), (0, 1, 0, 0, 0, -1), data_type="Byte")
                diag_datasets.append(ds)
                return ds

        def get_driver(name: str):
            return _MemDriver() if name == "MEM" else _GTiffDriver()

        def rasterize_layer(mem_ds, _bands, layer, burn_values=None, options=None):
            call_idx = len(rasterize_calls) + 1
            opts = list(options or [])
            burn = burn_values[0]
            rasterize_calls.append({"w": mem_ds.RasterXSize, "h": mem_ds.RasterYSize, "burn": burn, "options": opts})
            if fail_on_call == call_idx:
                return 1
            gt = mem_ds.GetGeoTransform()
            col0 = round((gt[0] - self.grid["x0"]) / self.grid["dx"])
            row0 = round((self.grid["y0"] - gt[3]) / self.grid["dy"])
            h, w = mem_ds.RasterYSize, mem_ds.RasterXSize
            sl = (slice(row0, row0 + h), slice(col0, col0 + w))
            mask = layer.touched_mask[sl] if "ALL_TOUCHED=TRUE" in opts else layer.center_mask[sl]
            mem_ds._band._array[mask] = burn
            return 0

        fake_gdal = SimpleNamespace(
            GDT_Byte="Byte",
            GetDataTypeName=lambda dt: dt,
            GetDriverByName=get_driver,
            RasterizeLayer=rasterize_layer,
        )
        return fake_gdal, diag_datasets, mem_datasets, rasterize_calls

    def test_read_on_grid_lazy_flags_skip_unused_allocations(self) -> None:
        np = self.np
        data = np.array([[10, 20], [30, 40]], dtype=np.int32)
        mask = np.full((2, 2), 255, dtype=np.uint8)
        ds = _FakeGdalDataset(data, mask, (0.0, 1.0, 0.0, 2.0, 0.0, -1.0), data_type="Int32")
        grid = {"x0": 0.0, "y0": 2.0, "dx": 1.0, "dy": 1.0, "cols": 2, "rows": 2, "crs_wkt": "wkt"}
        fake_gdal = SimpleNamespace(GetDataTypeName=lambda dt: dt)

        with patch.object(checked, "_backend", return_value=(np, fake_gdal, None, None)):
            # RAW integer read with need_physical=False must not allocate float64 arrays.
            with patch.object(np, "zeros", wraps=np.zeros) as zeros_spy:
                raw, phys, present, valid = checked._read_on_grid(
                    ds, grid, 0, 0, 2, 2, {"value_space": "RAW"},
                    need_raw=True, need_physical=False, compute_valid=True,
                )
            self.assertIsNotNone(raw)
            self.assertEqual(raw.dtype, np.int64)
            self.assertIsNone(phys)
            self.assertTrue(present.all())
            self.assertTrue(valid.all())
            self.assertFalse(any(call.kwargs.get("dtype") == "float64" for call in zeros_spy.call_args_list))

            # Source read with need_raw=True, need_physical=False, compute_valid=False skips both phys and valid.
            raw2, phys2, present2, valid2 = checked._read_on_grid(
                ds, grid, 0, 0, 2, 2, {"value_space": "RAW"},
                need_raw=True, need_physical=False, compute_valid=False,
            )
            self.assertIsNotNone(raw2)
            self.assertIsNone(phys2)
            self.assertTrue(present2.all())
            self.assertIsNone(valid2)

            # Float read with need_raw=False skips raw_values allocation.
            raw3, phys3, present3, valid3 = checked._read_on_grid(
                ds, grid, 0, 0, 2, 2, {"value_space": "RAW"},
                need_raw=False, need_physical=True, compute_valid=False,
            )
            self.assertIsNone(raw3)
            self.assertIsNotNone(phys3)
            self.assertEqual(phys3.dtype, np.float64)
            self.assertTrue(present3.all())
            self.assertIsNone(valid3)

    def test_read_on_grid_preserves_inv11_post_scale_inf_rejection(self) -> None:
        np = self.np
        data = np.array([[1, 2000]], dtype=np.int32)
        mask = np.full((1, 2), 255, dtype=np.uint8)
        # 2000 * 1e306 overflows float64 to +inf, while 1 * 1e306 stays finite.
        ds = _FakeGdalDataset(data, mask, (0.0, 1.0, 0.0, 1.0, 0.0, -1.0), data_type="Int32", scale=1e306, offset=0.0)
        grid = {"x0": 0.0, "y0": 1.0, "dx": 1.0, "dy": 1.0, "cols": 2, "rows": 1, "crs_wkt": "wkt"}
        fake_gdal = SimpleNamespace(GetDataTypeName=lambda dt: dt)

        with patch.object(checked, "_backend", return_value=(np, fake_gdal, None, None)):
            for need_physical in (True, False):
                with self.subTest(need_physical=need_physical):
                    _raw, _phys, present, valid = checked._read_on_grid(
                        ds, grid, 0, 0, 2, 1, {"value_space": "PHYSICAL"},
                        need_raw=True, need_physical=need_physical, compute_valid=True,
                    )
                    self.assertEqual(present.tolist(), [[True, True]])
                    self.assertEqual(valid.tolist(), [[True, False]])

    def test_validate_output_strip_masks_match_per_block_and_skip_exterior_src_reads(self) -> None:
        np = self.np
        # 1024x1024 grid (4 blocks of 512x512). Polygon occupies top-left quadrant with a hole and a boundary tie.
        center = np.zeros((1024, 1024), dtype=bool)
        center[100:400, 100:400] = True
        center[200:250, 200:250] = False  # interior hole
        touched = center.copy()
        touched[99, 100:400] = True  # boundary-tie strip

        src_arr = np.arange(1024 * 1024, dtype=np.int32).reshape(1024, 1024)
        src_mask = np.full((1024, 1024), 255, dtype=np.uint8)
        out_arr = np.zeros((1024, 1024), dtype=np.int32)
        out_mask = np.zeros((1024, 1024), dtype=np.uint8)
        out_arr[center] = src_arr[center]
        out_mask[center] = 255
        out_arr[99, 100:110] = src_arr[99, 100:110]  # 10 preserved boundary-tie cells
        out_mask[99, 100:110] = 255

        meta = {"grid": self.grid, "pixel_type": "Int32", "scale": 1, "offset": 0}
        results = {}
        call_counts = {}
        src_read_counts = {}

        for label, mem_cap in (
            ("single_strip", 64 * 1024 * 1024),
            ("multi_strip", 512 * 1024),
            ("per_block_fallback", 256 * 1024),
        ):
            src_ds = _FakeGdalDataset(src_arr, src_mask, self.gt, data_type="Int32")
            out_ds = _FakeGdalDataset(out_arr, out_mask, self.gt, data_type="Int32")
            fake_gdal, diags, _mems, rasterize_calls = self._fake_gdal_module()
            layer = SimpleNamespace(
                center_mask=center,
                touched_mask=touched,
                SetSpatialFilterRect=MagicMock(),
                SetSpatialFilter=MagicMock(),
            )
            with (
                patch.object(checked, "_MAX_MASK_MEM_BYTES", mem_cap),
                patch.object(checked, "_backend", return_value=(np, fake_gdal, None, None)),
                patch.object(checked, "_raster", side_effect=[(src_ds, meta), (out_ds, meta)]),
                patch.object(checked, "_same_crs", return_value=None),
            ):
                checks, frac = checked._validate_output(
                    "src.tif", "out.tif", self.grid, layer, [0.0, 0.0, 1024.0, 1024.0],
                    {"value_space": "RAW"}, 1.0, "diag.tif",
                )
            layer.SetSpatialFilter.assert_called_with(None)
            results[label] = (checks, frac, diags[0]._band._array.copy())
            call_counts[label] = len(rasterize_calls)
            src_read_counts[label] = len(src_ds._band.read_calls)

        # Single-strip -> 2 calls, 2-strip -> 4 calls (<= 4), per-block fallback -> 8 calls (4 blocks * 2 passes).
        self.assertEqual(call_counts["single_strip"], 2)
        self.assertEqual(call_counts["multi_strip"], 4)
        self.assertEqual(call_counts["per_block_fallback"], 8)

        # Exterior 3 blocks have empty compare_mask, so src is only read for the 1 interior block.
        for label in ("single_strip", "multi_strip", "per_block_fallback"):
            self.assertEqual(src_read_counts[label], 1)

        # All three modes produce identical QA checks, coverage fraction, and diagnostic raster.
        base_checks, base_frac, base_diag = results["per_block_fallback"]
        self.assertEqual(base_frac, 1.0)
        for label in ("single_strip", "multi_strip"):
            checks, frac, diag_arr = results[label]
            self.assertEqual(checks, base_checks)
            self.assertEqual(frac, base_frac)
            self.assertTrue(np.array_equal(diag_arr, base_diag))

    def test_validate_output_raises_on_rasterize_failure_and_resets_filter(self) -> None:
        np = self.np
        meta = {"grid": self.grid, "pixel_type": "Int32", "scale": 1, "offset": 0}
        zeros = np.zeros((1024, 1024), dtype=np.int32)
        mask = np.zeros((1024, 1024), dtype=np.uint8)
        for fail_pass in (1, 2):
            with self.subTest(fail_pass=fail_pass):
                src_ds = _FakeGdalDataset(zeros, mask, self.gt, data_type="Int32")
                out_ds = _FakeGdalDataset(zeros, mask, self.gt, data_type="Int32")
                fake_gdal, _diags, _mems, _calls = self._fake_gdal_module(fail_on_call=fail_pass)
                layer = SimpleNamespace(
                    center_mask=np.zeros((1024, 1024), dtype=bool),
                    touched_mask=np.zeros((1024, 1024), dtype=bool),
                    SetSpatialFilterRect=MagicMock(),
                    SetSpatialFilter=MagicMock(),
                )
                with (
                    patch.object(checked, "_backend", return_value=(np, fake_gdal, None, None)),
                    patch.object(checked, "_raster", side_effect=[(src_ds, meta), (out_ds, meta)]),
                    patch.object(checked, "_same_crs", return_value=None),
                ):
                    with self.assertRaisesRegex(RuntimeError, "EXPECTED_MASK_RASTERIZATION_FAILED"):
                        checked._validate_output(
                            "src.tif", "out.tif", self.grid, layer, [0.0, 0.0, 1024.0, 1024.0],
                            {"value_space": "RAW"}, 1.0, "diag.tif",
                        )
                layer.SetSpatialFilter.assert_called_with(None)


if __name__ == "__main__":
    unittest.main()
