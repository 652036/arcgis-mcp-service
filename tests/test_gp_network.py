from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from arcgis_pro_mcp import gp_network


class NetworkGeoprocessingTests(unittest.TestCase):
    def test_add_locations_resolves_localized_na_sublayer(self) -> None:
        add_locations = MagicMock()
        arcpy = SimpleNamespace(
            na=SimpleNamespace(
                GetNAClassNames=MagicMock(return_value={"Stops": "停靠点"}),
                AddLocations=add_locations,
            )
        )
        with tempfile.TemporaryDirectory() as raw_root:
            root = os.path.realpath(raw_root)
            with patch.dict(
                os.environ,
                {
                    "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                    "ARCGIS_PRO_MCP_INPUT_ROOTS": root,
                },
                clear=True,
            ):
                input_table = Path(root, "stops.shp")
                input_table.touch()
                gp_network.run_add_locations(
                    arcpy, "RouteLayer", "Stops", str(input_table)
                )

        add_locations.assert_called_once_with(
            "RouteLayer", "停靠点", os.path.normpath(str(input_table))
        )

    def test_add_locations_validates_layer_path_and_field_mappings(self) -> None:
        add_locations = MagicMock()
        solve = MagicMock(return_value=SimpleNamespace(getOutput=lambda _i: "RouteLayer"))
        arcpy = SimpleNamespace(
            na=SimpleNamespace(
                GetNAClassNames=MagicMock(return_value={"Stops": "Stops"}),
                AddLocations=add_locations,
                Solve=solve,
            )
        )
        with (
            tempfile.TemporaryDirectory() as raw_root,
            tempfile.TemporaryDirectory() as raw_outside,
        ):
            root = os.path.realpath(raw_root)
            outside = os.path.realpath(raw_outside)
            input_table = Path(root, "stops.shp")
            input_table.touch()
            allowed_layer = Path(root, "route.lyrx")
            allowed_layer.touch()
            outside_layer = Path(outside, "evil.lyrx")
            outside_layer.touch()

            with patch.dict(
                os.environ,
                {
                    "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                    "ARCGIS_PRO_MCP_INPUT_ROOTS": root,
                },
                clear=True,
            ):
                field_mappings = (
                    'Name SITE_NAME #;Attr_Minutes # 0;'
                    'TimeWindowStart # "2026-05-23 08:30:00";RouteName # "North; East / Gate"'
                )
                gp_network.run_add_locations(
                    arcpy,
                    str(allowed_layer),
                    "Stops",
                    str(input_table),
                    field_mappings=field_mappings,
                )
                add_locations.assert_called_once_with(
                    os.path.realpath(str(allowed_layer)),
                    "Stops",
                    os.path.realpath(str(input_table)),
                    field_mappings,
                )

                gp_network.run_add_locations(arcpy, "RouteLayer", "Stops", str(input_table), field_mappings="#")
                add_locations.assert_called_with("RouteLayer", "Stops", os.path.realpath(str(input_table)), "#")

                # Invalid layer paths / injection attempts are rejected before AddLocations
                for bad_layer in (
                    "",
                    "   ",
                    str(outside_layer),
                    r"\\attacker\share\route.lyrx",
                    "Route;Other",
                    "Route\nEvil",
                ):
                    with self.subTest(bad_layer=bad_layer), self.assertRaises(RuntimeError):
                        gp_network.run_add_locations(
                            arcpy, bad_layer, "Stops", str(input_table)
                        )
                    with self.subTest(solve_bad_layer=bad_layer), self.assertRaises(RuntimeError):
                        gp_network.run_solve(arcpy, bad_layer)

                # Invalid field_mappings (paths, URLs, control chars, malformed entries) are rejected
                for bad_fm in (
                    f"Name {outside_layer} #",
                    r"Name \\attacker\share\stops.shp #",
                    "Name ../escape.shp #",
                    "Name https://example.com/data #",
                    "Name SITE_NAME #\nExtra",
                    "Name SITE_NAME #;;Attr_Minutes # 0",
                    "OnlyOneToken",
                    "Name 'unclosed",
                ):
                    with self.subTest(bad_fm=bad_fm), self.assertRaises(RuntimeError):
                        gp_network.run_add_locations(
                            arcpy, "RouteLayer", "Stops", str(input_table), field_mappings=bad_fm
                        )

        self.assertEqual(add_locations.call_count, 2)
        solve.assert_not_called()


if __name__ == "__main__":
    unittest.main()
