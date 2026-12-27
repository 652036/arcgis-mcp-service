"""Optional GDAL-only metadata checks; no ArcPy host or production data."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from arcgis_pro_mcp import raster_checked as rc


@unittest.skipUnless(os.environ.get("ARCGIS_MCP_RUN_NATIVE_QA") == "1", "requires native QA opt-in and GDAL")
class RasterMetadataTests(unittest.TestCase):
    def test_nonstandard_crs_and_unknown_crs(self):
        from osgeo import gdal, osr

        sr = osr.SpatialReference()
        sr.SetProjCS("Synthetic custom TM")
        sr.SetWellKnownGeogCS("WGS84")
        sr.SetTM(0, 3.25, 0.9996, 500000, 0)
        self.assertIsNone(sr.GetAuthorityCode(None))
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "custom.tif")
            ds = gdal.GetDriverByName("GTiff").Create(path, 1, 1, 1, gdal.GDT_Float32)
            ds.SetGeoTransform((500000, 1, 0, 1000, 0, -1))
            ds.SetProjection(sr.ExportToWkt())
            ds = None
            opened, meta = rc._raster(path)
            del opened
            self.assertIsNone(rc._srs(meta["grid"]["crs_wkt"]).GetAuthorityCode(None))
            rc._same_crs(sr.ExportToWkt(), meta["grid"]["crs_wkt"])
            ds = gdal.Open(path, gdal.GA_Update)
            ds.SetProjection("")
            ds = None
            with self.assertRaisesRegex(RuntimeError, "UNKNOWN_CRS"):
                rc._raster(path)

    def test_complex_and_int64_are_not_silently_cast(self):
        from osgeo import gdal, osr

        sr = osr.SpatialReference()
        sr.ImportFromEPSG(32631)
        with tempfile.TemporaryDirectory() as tmp:
            for dtype in (gdal.GDT_CFloat32, gdal.GDT_Int64, gdal.GDT_UInt64):
                path = str(Path(tmp) / f"type_{dtype}.tif")
                ds = gdal.GetDriverByName("GTiff").Create(path, 1, 1, 1, dtype)
                ds.SetGeoTransform((500000, 1, 0, 1000, 0, -1))
                ds.SetProjection(sr.ExportToWkt())
                ds = None
                with self.assertRaisesRegex(RuntimeError, "UNSUPPORTED_PIXEL_TYPE"):
                    rc._raster(path)

    def test_vat_companions_allowed_and_untracked_components_rejected(self):
        import numpy as np
        from osgeo import gdal, osr

        sr = osr.SpatialReference()
        sr.ImportFromEPSG(32631)
        wkt = sr.ExportToWkt()
        with tempfile.TemporaryDirectory() as tmp:
            for ext in (".tif", ".tiff"):
                path = str(Path(tmp) / f"classified{ext}")
                ds = gdal.GetDriverByName("GTiff").Create(path, 2, 2, 1, gdal.GDT_Int16)
                ds.SetGeoTransform((500000, 10, 0, 1000, 0, -10))
                ds.SetProjection(wkt)
                ds.GetRasterBand(1).WriteArray(np.array([[1, 2], [2, 3]], dtype="int16"))
                ds = None
                vat_dbf = Path(path + ".vat.dbf")
                vat_cpg = Path(path + ".vat.cpg")
                vat_dbf.write_bytes(b"synthetic-vat-dbf")
                vat_cpg.write_bytes(b"UTF-8")
                opened, meta = rc._raster(path)
                del opened
                self.assertEqual(meta["pixel_type"], "Int16")

    def test_rectangle_boundary_intersection_vs_oversized_leakage_and_filter_ordering(self):
        import numpy as np
        from osgeo import gdal, osr

        sr = osr.SpatialReference()
        sr.ImportFromEPSG(32631)
        wkt = sr.ExportToWkt()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_path = str(root / "src.tif")
            src_arr = np.arange(1, 101, dtype="int32").reshape(10, 10)
            ds = gdal.GetDriverByName("GTiff").Create(src_path, 10, 10, 1, gdal.GDT_Int32)
            ds.SetGeoTransform((500000, 10, 0, 1000, 0, -10))
            ds.SetProjection(wkt)
            ds.GetRasterBand(1).SetNoDataValue(-9999)
            ds.GetRasterBand(1).WriteArray(src_arr)
            ds = None

            # Request [500019, 929, 500071, 971]: centers cover 5x4 (cols 2..6, rows 3..6),
            # intersecting cells cover 7x6 (cols 1..7, rows 2..7).
            bounds = [500019.0, 929.0, 500071.0, 971.0]
            ref = {"x0": 500000.0, "y0": 1000.0, "dx": 10.0, "dy": 10.0, "cols": 10, "rows": 10, "crs_wkt": wkt}
            grid = rc._window(ref, bounds)

            # 1) Legitimate ArcPy-like 6x5 snapped output within intersecting cells passes.
            ok_out = str(root / "ok_rect.tif")
            ods = gdal.GetDriverByName("GTiff").Create(ok_out, 6, 5, 1, gdal.GDT_Int32)
            ods.SetGeoTransform((500010, 10, 0, 980, 0, -10))
            ods.SetProjection(wkt)
            ods.GetRasterBand(1).SetNoDataValue(-9999)
            ods.GetRasterBand(1).WriteArray(src_arr[2:7, 1:7])
            ods = None
            checks, cov = rc._validate_output(
                src_path, ok_out, grid, None, bounds, {"value_space": "RAW"}, 1.0, str(root / "diag_ok.tif")
            )
            by_name = {c["name"]: c for c in checks}
            self.assertEqual(cov, 1.0)
            self.assertEqual(by_name["outside_aoi"]["status"], "PASSED")
            self.assertEqual(by_name["outside_aoi"]["metrics"]["valid_outside_cells"], 0)
            self.assertEqual(by_name["outside_aoi"]["metrics"]["boundary_tie_cells"], 10)
            self.assertEqual(by_name["values_preserved"]["status"], "PASSED")

            # 2) Oversized/leaking output on a wider grid + Codex P2 invalid-value filter ordering:
            #    Leaked exterior cell with value -1 (in invalid_values!) MUST still fail outside_aoi
            #    and be painted as diagnostic class 2; tampered interior cell set to -1 MUST fail values_preserved!
            leak_out = str(root / "leak_rect.tif")
            leak_arr = np.full((10, 10), -9999, dtype="int32")
            leak_arr[2:7, 1:7] = src_arr[2:7, 1:7]
            leak_arr[0, 0] = -1  # genuinely outside AOI, AND in invalid_values!
            leak_arr[3, 3] = -1  # inside AOI, tampered from original value to invalid value!
            lds = gdal.GetDriverByName("GTiff").Create(leak_out, 10, 10, 1, gdal.GDT_Int32)
            lds.SetGeoTransform((500000, 10, 0, 1000, 0, -10))
            lds.SetProjection(wkt)
            lds.GetRasterBand(1).SetNoDataValue(-9999)
            lds.GetRasterBand(1).WriteArray(leak_arr)
            lds = None
            diag_leak = str(root / "diag_leak.tif")
            checks2, _ = rc._validate_output(
                src_path,
                leak_out,
                ref,
                None,
                bounds,
                {"value_space": "RAW", "invalid_values": [-1], "minimum": 1},
                0.5,
                diag_leak,
            )
            by_name2 = {c["name"]: c for c in checks2}
            self.assertEqual(by_name2["outside_aoi"]["status"], "FAILED")
            self.assertEqual(by_name2["outside_aoi"]["metrics"]["valid_outside_cells"], 1)
            self.assertEqual(by_name2["values_preserved"]["status"], "FAILED")
            self.assertEqual(by_name2["values_preserved"]["metrics"]["changed_cells"], 1)
            dds = gdal.Open(diag_leak)
            diag_arr = dds.ReadAsArray()
            dds = None
            self.assertEqual(int(diag_arr[0, 0]), 2)  # outside_aoi_leakage class

    def test_polygon_mask_boundary_ties_checked_for_values_and_real_leakage_fails(self):
        import numpy as np
        from osgeo import gdal, ogr, osr

        sr = osr.SpatialReference()
        sr.ImportFromEPSG(32631)
        wkt = sr.ExportToWkt()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_path = str(root / "src.tif")
            src_arr = np.arange(1, 101, dtype="int32").reshape(10, 10)
            ds = gdal.GetDriverByName("GTiff").Create(src_path, 10, 10, 1, gdal.GDT_Int32)
            ds.SetGeoTransform((500000, 10, 0, 1000, 0, -10))
            ds.SetProjection(wkt)
            ds.GetRasterBand(1).SetNoDataValue(-9999)
            ds.GetRasterBand(1).WriteArray(src_arr)
            ds = None

            # Polygon [500020..500060] x [940..980] extended by 1m into row 1 (y=981) ->
            # row 1 cols 2..5 are genuine boundary-tie cells (intersect polygon, center outside).
            shp = str(root / "poly.shp")
            vds = ogr.GetDriverByName("ESRI Shapefile").CreateDataSource(shp)
            lyr = vds.CreateLayer("poly", sr, ogr.wkbPolygon)
            feat = ogr.Feature(lyr.GetLayerDefn())
            feat.SetGeometry(
                ogr.CreateGeometryFromWkt(
                    "POLYGON ((500020 940,500060 940,500060 981,500020 981,500020 940))"
                )
            )
            lyr.CreateFeature(feat)
            feat = None
            vds = None

            ref = {"x0": 500000.0, "y0": 1000.0, "dx": 10.0, "dy": 10.0, "cols": 10, "rows": 10, "crs_wkt": wkt}
            vds, lyr, vm = rc._vector(shp, "")
            try:
                # 1) Output includes row 1 col 2 (true boundary tie) with preserved source value -> PASS.
                arr_tie = np.full((10, 10), -9999, dtype="int32")
                arr_tie[2:6, 2:6] = src_arr[2:6, 2:6]
                arr_tie[1, 2] = src_arr[1, 2]
                out_tie = str(root / "out_tie.tif")
                ods = gdal.GetDriverByName("GTiff").Create(out_tie, 10, 10, 1, gdal.GDT_Int32)
                ods.SetGeoTransform((500000, 10, 0, 1000, 0, -10))
                ods.SetProjection(wkt)
                ods.GetRasterBand(1).SetNoDataValue(-9999)
                ods.GetRasterBand(1).WriteArray(arr_tie)
                ods = None
                checks, cov = rc._validate_output(
                    src_path, out_tie, ref, lyr, vm["bounds"], {"value_space": "RAW"}, 1.0, str(root / "d1.tif")
                )
                by_name = {c["name"]: c for c in checks}
                self.assertEqual(cov, 1.0)
                self.assertEqual(by_name["outside_aoi"]["status"], "PASSED")
                self.assertEqual(by_name["outside_aoi"]["metrics"]["boundary_tie_cells"], 1)
                self.assertEqual(by_name["values_preserved"]["status"], "PASSED")

                # 2) Same boundary-tie cell with tampered value -> values_preserved FAILS!
                arr_tampered = arr_tie.copy()
                arr_tampered[1, 2] = 999
                out_tamp = str(root / "out_tamp.tif")
                ods = gdal.GetDriverByName("GTiff").Create(out_tamp, 10, 10, 1, gdal.GDT_Int32)
                ods.SetGeoTransform((500000, 10, 0, 1000, 0, -10))
                ods.SetProjection(wkt)
                ods.GetRasterBand(1).SetNoDataValue(-9999)
                ods.GetRasterBand(1).WriteArray(arr_tampered)
                ods = None
                checks_t, _ = rc._validate_output(
                    src_path, out_tamp, ref, lyr, vm["bounds"], {"value_space": "RAW"}, 1.0, str(root / "d2.tif")
                )
                by_name_t = {c["name"]: c for c in checks_t}
                self.assertEqual(by_name_t["values_preserved"]["status"], "FAILED")
                self.assertEqual(by_name_t["values_preserved"]["metrics"]["changed_cells"], 1)

                # 3) Cell NOT intersecting polygon (row 0 col 2) -> outside_aoi FAILS + diag code 2!
                arr_leak = arr_tie.copy()
                arr_leak[0, 2] = src_arr[0, 2]
                out_leak = str(root / "out_leak.tif")
                ods = gdal.GetDriverByName("GTiff").Create(out_leak, 10, 10, 1, gdal.GDT_Int32)
                ods.SetGeoTransform((500000, 10, 0, 1000, 0, -10))
                ods.SetProjection(wkt)
                ods.GetRasterBand(1).SetNoDataValue(-9999)
                ods.GetRasterBand(1).WriteArray(arr_leak)
                ods = None
                d3 = str(root / "d3.tif")
                checks_l, _ = rc._validate_output(
                    src_path, out_leak, ref, lyr, vm["bounds"], {"value_space": "RAW"}, 1.0, d3
                )
                by_name_l = {c["name"]: c for c in checks_l}
                self.assertEqual(by_name_l["outside_aoi"]["status"], "FAILED")
                self.assertEqual(by_name_l["outside_aoi"]["metrics"]["valid_outside_cells"], 1)
                dds = gdal.Open(d3)
                d3_arr = dds.ReadAsArray()
                dds = None
                self.assertEqual(int(d3_arr[0, 2]), 2)
            finally:
                vds = None

    def test_polygon_mask_single_and_multi_strip_match_per_block_on_multi_block_grid(self):
        from unittest.mock import patch

        import numpy as np
        from osgeo import gdal, ogr, osr

        sr = osr.SpatialReference()
        sr.ImportFromEPSG(32631)
        wkt = sr.ExportToWkt()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = cols = 1024  # 4 blocks of 512x512
            src_path = str(root / "src.tif")
            src_arr = (np.arange(rows * cols, dtype="int32") % 1000 + 1).reshape(rows, cols)
            ds = gdal.GetDriverByName("GTiff").Create(src_path, cols, rows, 1, gdal.GDT_Int32)
            ds.SetGeoTransform((500000.0, 1.0, 0.0, 2024.0, 0.0, -1.0))
            ds.SetProjection(wkt)
            ds.GetRasterBand(1).SetNoDataValue(-9999)
            ds.GetRasterBand(1).WriteArray(src_arr)
            ds = None

            # Polygon in top-left quadrant with a hole and a 0.2m boundary-tie lip into row 99.
            shp = str(root / "poly_hole.shp")
            vds = ogr.GetDriverByName("ESRI Shapefile").CreateDataSource(shp)
            lyr = vds.CreateLayer("poly_hole", sr, ogr.wkbPolygon)
            feat = ogr.Feature(lyr.GetLayerDefn())
            feat.SetGeometry(
                ogr.CreateGeometryFromWkt(
                    "POLYGON ("
                    "(500100 1624,500400 1624,500400 1924.2,500100 1924.2,500100 1624),"
                    "(500200 1724,500250 1724,500250 1774,500200 1774,500200 1724)"
                    ")"
                )
            )
            lyr.CreateFeature(feat)
            feat = None
            vds = None

            out_arr = np.full((rows, cols), -9999, dtype="int32")
            out_arr[100:400, 100:400] = src_arr[100:400, 100:400]
            out_arr[250:300, 200:250] = -9999  # hole
            out_arr[99, 100:110] = src_arr[99, 100:110]  # boundary-tie cells
            out_path = str(root / "out.tif")
            ods = gdal.GetDriverByName("GTiff").Create(out_path, cols, rows, 1, gdal.GDT_Int32)
            ods.SetGeoTransform((500000.0, 1.0, 0.0, 2024.0, 0.0, -1.0))
            ods.SetProjection(wkt)
            ods.GetRasterBand(1).SetNoDataValue(-9999)
            ods.GetRasterBand(1).WriteArray(out_arr)
            ods = None

            grid = {"x0": 500000.0, "y0": 2024.0, "dx": 1.0, "dy": 1.0, "cols": cols, "rows": rows, "crs_wkt": wkt}
            vds, lyr, vm = rc._vector(shp, "")
            try:
                results = {}
                rasterize_counts = {}
                for label, mem_cap in (
                    ("single_strip", 64 * 1024 * 1024),
                    ("multi_strip", 512 * cols),
                    ("per_block", 256 * cols),
                ):
                    diag_path = str(root / f"diag_{label}.tif")
                    with (
                        patch.object(rc, "_MAX_MASK_MEM_BYTES", mem_cap),
                        patch.object(gdal, "RasterizeLayer", wraps=gdal.RasterizeLayer) as rast_spy,
                    ):
                        checks, cov = rc._validate_output(
                            src_path, out_path, grid, lyr, vm["bounds"], {"value_space": "RAW"}, 1.0, diag_path
                        )
                    rasterize_counts[label] = rast_spy.call_count
                    dds = gdal.Open(diag_path)
                    diag_arr = dds.ReadAsArray()
                    dds = None
                    results[label] = (checks, cov, diag_arr)

                self.assertEqual(rasterize_counts["single_strip"], 2)
                self.assertLessEqual(rasterize_counts["multi_strip"], 4)
                base_checks, base_cov, base_diag = results["per_block"]
                self.assertEqual(base_cov, 1.0)
                for label in ("single_strip", "multi_strip"):
                    checks, cov, diag_arr = results[label]
                    self.assertEqual(checks, base_checks)
                    self.assertEqual(cov, base_cov)
                    self.assertTrue(np.array_equal(diag_arr, base_diag))
            finally:
                vds = None


if __name__ == "__main__":
    unittest.main(verbosity=2)
