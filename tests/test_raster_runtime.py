from __future__ import annotations

import os
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from arcgis_pro_mcp import raster_runtime


class _Result:
    def __init__(self, value: str) -> None:
        self.value = value

    def getOutput(self, index: int) -> str:
        return self.value


class _SavedRaster:
    def __init__(self, owner: _Arcpy, operation: str) -> None:
        self.owner = owner
        self.operation = operation

    def save(self, path: str) -> None:
        self.owner.saved.append((self.operation, path))
        self.owner.outputs.add(os.path.normpath(path))


class _SpatialAnalyst:
    def __init__(self, owner: _Arcpy) -> None:
        self.owner = owner
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def __getattr__(self, name: str):
        def call(*args: object) -> _SavedRaster:
            self.calls.append((name, args))
            if name == "FlowDirection" and len(args) > 2 and args[2]:
                self.owner.outputs.add(os.path.normpath(str(args[2])))
            return _SavedRaster(self.owner, name)

        return call


class _EnvManager:
    def __init__(self, owner: _Arcpy, values: dict[str, object]) -> None:
        self.owner = owner
        self.values = values

    def __enter__(self) -> _EnvManager:
        self.owner.env_events.append(("enter", self.values))
        return self

    def __exit__(self, *_args: object) -> None:
        self.owner.env_events.append(("exit", self.values))


class _Arcpy:
    def __init__(self, extension_status: str = "Available") -> None:
        self.status = extension_status
        self.extension_events: list[tuple[str, str]] = []
        self.env_events: list[tuple[str, dict[str, object]]] = []
        self.saved: list[tuple[str, str]] = []
        self.outputs: set[str] = set()
        self.sa = _SpatialAnalyst(self)
        self.management = SimpleNamespace(GetRasterProperties=self._get_raster_property)

    def CheckExtension(self, name: str) -> str:
        self.extension_events.append(("check", name))
        return self.status

    def CheckOutExtension(self, name: str) -> str:
        self.extension_events.append(("out", name))
        return "CheckedOut"

    def CheckInExtension(self, name: str) -> str:
        self.extension_events.append(("in", name))
        return "CheckedIn"

    def EnvManager(self, **values: object) -> _EnvManager:
        return _EnvManager(self, values)

    def Exists(self, path: str) -> bool:
        if not path:
            return False
        if os.path.normpath(path) in self.outputs:
            return True
        return os.path.basename(path) in {"surface.tif", "pour_points.shp", "coverage.tif", "imagery.tif", "dem.tif"}

    def Describe(self, _path: str) -> SimpleNamespace:
        return SimpleNamespace(
            dataType="RasterDataset",
            format="TIFF",
            bandCount=1,
            pixelType="F32",
            compressionType="LZW",
            hasRAT=False,
            meanCellWidth=10.0,
            meanCellHeight=10.0,
            noDataValue=-9999,
            extent=SimpleNamespace(XMin=0, YMin=1, XMax=100, YMax=101),
            spatialReference=SimpleNamespace(name="WGS 84 / UTM zone 50N", factoryCode=32650),
        )

    def _get_raster_property(self, _path: str, property_name: str) -> _Result:
        return _Result({"MINIMUM": "1", "MAXIMUM": "9"}.get(property_name, "1"))


class RasterRuntimeTests(unittest.TestCase):
    def test_extension_status_does_not_checkout(self) -> None:
        arcpy = _Arcpy()
        result = raster_runtime.extension_status(arcpy, ["Spatial", "Network"])
        self.assertEqual(result, {"Spatial": "Available", "Network": "Available"})
        self.assertEqual(arcpy.extension_events, [("check", "Spatial"), ("check", "Network")])

    def test_extension_scope_keeps_license_for_host_lifetime_when_body_raises(self) -> None:
        arcpy = _Arcpy()
        with self.assertRaisesRegex(ValueError, "boom"):
            with raster_runtime.checked_out_extension(arcpy, "Spatial"):
                raise ValueError("boom")
        self.assertEqual(
            arcpy.extension_events,
            [("check", "Spatial"), ("out", "Spatial")],
        )

    def test_extension_scope_keeps_network_license_case_insensitively(self) -> None:
        arcpy = _Arcpy()
        with raster_runtime.checked_out_extension(arcpy, "network"):
            pass
        self.assertEqual(arcpy.extension_events, [("check", "network"), ("out", "network")])

    def test_extension_scope_returns_other_licenses(self) -> None:
        for name in ("3D", "ImageAnalyst"):
            with self.subTest(name=name):
                arcpy = _Arcpy()
                with raster_runtime.checked_out_extension(arcpy, name):
                    pass
                self.assertEqual(arcpy.extension_events, [("check", name), ("out", name), ("in", name)])

    def test_extension_scope_rejects_unavailable_license(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "不可用"):
            with raster_runtime.checked_out_extension(_Arcpy("NotLicensed"), "Spatial"):
                pass

    def test_scoped_environment_validates_paths_and_restores_context(self) -> None:
        arcpy = _Arcpy()
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ,
            {"ARCGIS_PRO_MCP_INPUT_ROOTS": root},
            clear=True,
        ):
            snap = str(Path(root).resolve() / "snap.tif")
            with raster_runtime.scoped_environment(
                arcpy,
                {"snap_raster": snap, "cell_size": 10, "parallel_processing_factor": "50%"},
            ) as effective:
                self.assertEqual(effective["snapRaster"], os.path.realpath(snap))
                self.assertEqual(effective["cellSize"], 10.0)
        self.assertEqual(arcpy.env_events[0][0], "enter")
        self.assertEqual(arcpy.env_events[-1][0], "exit")

    def test_scoped_environment_rejects_unknown_keys(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "不支持的环境参数"):
            raster_runtime.validate_environment({"workspace": "C:\\unsafe"})

    def test_environment_raster_references_obey_input_roots(self) -> None:
        with tempfile.TemporaryDirectory() as input_root, tempfile.TemporaryDirectory() as other_root:
            with patch.dict(
                os.environ,
                {"ARCGIS_PRO_MCP_INPUT_ROOTS": input_root},
                clear=True,
            ):
                with self.assertRaisesRegex(RuntimeError, "INPUT_ROOTS"):
                    raster_runtime.validate_environment(
                        {"cell_size": str(Path(other_root) / "reference.tif")}
                    )

    def test_raster_info_returns_consolidated_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ,
            {"ARCGIS_PRO_MCP_INPUT_ROOTS": root},
            clear=True,
        ):
            result = raster_runtime.raster_info(_Arcpy(), str(Path(root) / "surface.tif"))
        self.assertEqual(result["band_count"], 1)
        self.assertEqual(result["extent"]["xmax"], 100.0)
        self.assertEqual(result["spatial_reference"]["factory_code"], 32650)
        self.assertEqual(result["properties"]["minimum"], "1")
        self.assertEqual(result["properties"]["valuetype"], "9")
        self.assertEqual(result["properties"]["bandcount"], "1")
        self.assertEqual(result["properties"]["cellsizex"], "10")
        self.assertEqual(result["properties"]["cellsizey"], "10")

    def test_raster_info_fast_path_reads_raster_attributes_without_gp_calls(self) -> None:
        gp_calls: list[str] = []

        class _FastArcpy(_Arcpy):
            def __init__(self, pixel_type: str, stats: dict[str, float | None]) -> None:
                super().__init__()
                self._pixel_type = pixel_type
                self._stats = stats

            def Raster(self, _path: str) -> SimpleNamespace:
                return SimpleNamespace(
                    pixelType=self._pixel_type,
                    bandCount=3,
                    meanCellWidth=30.0,
                    meanCellHeight=30.0,
                    minimum=self._stats.get("minimum"),
                    maximum=self._stats.get("maximum"),
                    mean=self._stats.get("mean"),
                    standardDeviation=self._stats.get("std"),
                )

            def _get_raster_property(self, _path: str, property_name: str) -> _Result:
                gp_calls.append(property_name)
                return _Result("999")

        with tempfile.TemporaryDirectory() as root, patch.dict(
            os.environ,
            {"ARCGIS_PRO_MCP_INPUT_ROOTS": root},
            clear=True,
        ):
            path = str(Path(root) / "dem.tif")
            # 1) Cached stats present: zero GetRasterProperties calls.
            cached = raster_runtime.raster_info(
                _FastArcpy("S16", {"minimum": 10.0, "maximum": 250.0, "mean": 120.5, "std": 42.25}),
                path,
            )
            self.assertEqual(gp_calls, [])
            self.assertEqual(
                cached["properties"],
                {
                    "minimum": "10",
                    "maximum": "250",
                    "mean": "120.5",
                    "std": "42.25",
                    "valuetype": "6",
                    "bandcount": "3",
                    "cellsizex": "30",
                    "cellsizey": "30",
                },
            )
            # 2) Uncached stats (None): still zero GetRasterProperties calls so stats aren't computed.
            uncached = raster_runtime.raster_info(_FastArcpy("U8", {}), path)
            self.assertEqual(gp_calls, [])
            self.assertNotIn("minimum", uncached["properties"])
            self.assertEqual(uncached["properties"]["valuetype"], "3")
            # 3) Unknown pixel type falls back ONLY for VALUETYPE.
            unknown = raster_runtime.raster_info(_FastArcpy("UNKNOWN", {}), path)
            self.assertEqual(gp_calls, ["VALUETYPE"])
            self.assertEqual(unknown["properties"]["valuetype"], "999")

    @unittest.skipUnless(find_spec("numpy"), "NumPy is supplied by ArcGIS Pro")
    def test_raster_coverage_counts_native_blocks_and_preserves_zero(self) -> None:
        import numpy as np

        arcpy = _Arcpy()
        extent = SimpleNamespace(XMin=100, YMin=200, XMax=130, YMax=260)
        raster = SimpleNamespace(
            bandCount=1, width=3, height=3, meanCellWidth=10.0, meanCellHeight=20.0,
            noDataValue=-9999.0, extent=extent,
            spatialReference=SimpleNamespace(type="Projected", metersPerUnit=0.3048),
        )
        data = np.array([[0, -9999, 1], [np.nan, 2, 3], [np.inf, 4, 5]], dtype=np.float32)
        arcpy.Raster = lambda _path: raster
        arcpy.Point = lambda x, y: (x, y)
        calls = []

        def read_block(source, lower_left, ncols, nrows):
            self.assertIs(source, raster)
            x, y = lower_left
            col = int((x - extent.XMin) / 10)
            row = int((y - extent.YMin) / 20)
            calls.append((col, row, ncols, nrows))
            return data[3 - row - nrows:3 - row, col:col + ncols]

        arcpy.RasterToNumPyArray = read_block
        with tempfile.TemporaryDirectory() as root, patch.object(raster_runtime, "_RASTER_COVERAGE_BLOCK_SIZE", 2):
            path = str(Path(root) / "coverage.tif")
            self.assertNotIn("coverage", raster_runtime.raster_info(arcpy, path))
            self.assertEqual(calls, [])
            coverage = raster_runtime.raster_info(arcpy, path, include_coverage=True)["coverage"]
            raster.spatialReference.type = "Geographic"
            geographic = raster_runtime.raster_info(arcpy, path, include_coverage=True)["coverage"]
        self.assertEqual(calls[:4], [(0, 0, 2, 2), (2, 0, 1, 2), (0, 2, 2, 1), (2, 2, 1, 1)])
        self.assertEqual(coverage["total_pixel_count"], 9)
        self.assertEqual(coverage["valid_pixel_count"], 6)
        self.assertEqual(coverage["invalid_pixel_count"], 3)
        self.assertAlmostEqual(coverage["valid_fraction"], 6 / 9)
        self.assertAlmostEqual(coverage["valid_area_km2"], 6 * 200 * 0.3048**2 / 1_000_000)
        self.assertEqual(coverage["area_method"], "projected_planar")
        self.assertEqual(geographic["valid_pixel_count"], 6)
        self.assertIsNone(geographic["valid_area_km2"])

    @unittest.skipUnless(find_spec("numpy"), "NumPy is supplied by ArcGIS Pro")
    def test_raster_coverage_rejects_ambiguous_multiband_input(self) -> None:
        arcpy = _Arcpy()
        arcpy.Raster = lambda _path: SimpleNamespace(bandCount=2)
        with tempfile.TemporaryDirectory() as root, self.assertRaisesRegex(RuntimeError, "单波段"):
            raster_runtime.raster_info(arcpy, str(Path(root) / "imagery.tif"), include_coverage=True)

    def test_hydrology_minimum_chain_uses_scoped_license_env_and_output_root(self) -> None:
        arcpy = _Arcpy()
        with tempfile.TemporaryDirectory() as input_root, tempfile.TemporaryDirectory() as output_root:
            surface = str(Path(input_root) / "surface.tif")
            pour_points = str(Path(input_root) / "pour_points.shp")
            filled = str(Path(output_root) / "filled.tif")
            flow = str(Path(output_root) / "flow.tif")
            accumulation = str(Path(output_root) / "accumulation.tif")
            snapped = str(Path(output_root) / "snapped.tif")
            watershed = str(Path(output_root) / "watershed.tif")
            with patch.dict(
                os.environ,
                {
                    "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                    "ARCGIS_PRO_MCP_INPUT_ROOTS": os.pathsep.join([input_root, output_root]),
                    "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": output_root,
                },
                clear=True,
            ):
                raster_runtime.run_fill(arcpy, surface, filled, environment={"cell_size": 10})
                raster_runtime.run_flow_direction(arcpy, filled, flow)
                raster_runtime.run_flow_accumulation(arcpy, flow, accumulation)
                raster_runtime.run_snap_pour_point(
                    arcpy, pour_points, accumulation, snapped, 25, "OBJECTID"
                )
                result = raster_runtime.run_watershed(
                    arcpy, flow, snapped, watershed, "VALUE"
                )
        self.assertEqual(result["verified"], True)
        self.assertEqual(
            [name for name, _args in arcpy.sa.calls],
            ["Fill", "FlowDirection", "FlowAccumulation", "SnapPourPoint", "Watershed"],
        )
        self.assertEqual(len(arcpy.saved), 5)
        self.assertEqual(arcpy.extension_events.count(("in", "Spatial")), 0)

    def test_hydrology_rejects_output_outside_root(self) -> None:
        with tempfile.TemporaryDirectory() as input_root, tempfile.TemporaryDirectory() as output_root:
            with patch.dict(
                os.environ,
                {
                    "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                    "ARCGIS_PRO_MCP_INPUT_ROOTS": input_root,
                    "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": output_root,
                },
                clear=True,
            ):
                with self.assertRaisesRegex(RuntimeError, "GP_OUTPUT_ROOT"):
                    raster_runtime.run_fill(
                        _Arcpy(),
                        str(Path(input_root) / "surface.tif"),
                        str(Path(input_root) / "filled.tif"),
                    )


if __name__ == "__main__":
    unittest.main()
