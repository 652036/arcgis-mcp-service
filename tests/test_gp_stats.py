from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from arcgis_pro_mcp import gp_stats


class GenerateTessellationTests(unittest.TestCase):
    def test_uses_positional_spatial_reference_for_arcpy_36(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = os.path.realpath(raw_root)
            output = Path(root, "grid.gdb", "Cells")
            generate = MagicMock()
            spatial_reference = object()
            arcpy = SimpleNamespace(
                management=SimpleNamespace(GenerateTessellation=generate),
                SpatialReference=MagicMock(return_value=spatial_reference),
                EnvManager=MagicMock(),
            )
            with patch.dict(
                os.environ,
                {
                    "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                    "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT": root,
                },
                clear=True,
            ):
                result = gp_stats.run_generate_tessellation(
                    arcpy,
                    str(output),
                    "0 0 10 10",
                    spatial_reference_wkid=3857,
                )

        self.assertEqual(result, os.path.normpath(str(output)))
        generate.assert_called_once_with(
            os.path.normpath(str(output)),
            "0 0 10 10",
            "HEXAGON",
            "",
            spatial_reference,
        )


class ReadOnlyStatsGuardTests(unittest.TestCase):
    def test_read_only_stats_enforce_env_guards_and_bool_generate_report(self) -> None:
        from contextlib import contextmanager

        env_calls: list[dict[str, object]] = []
        sa_mock = MagicMock()
        ann_mock = MagicMock()

        @contextmanager
        def _env_manager(**kwargs: object):
            env_calls.append(dict(kwargs))
            yield

        arcpy = SimpleNamespace(
            stats=SimpleNamespace(
                SpatialAutocorrelation=sa_mock,
                AverageNearestNeighbor=ann_mock,
            ),
            EnvManager=_env_manager,
            GetMessageCount=lambda: 0,
            GetMessage=lambda _i: "",
        )
        with tempfile.TemporaryDirectory() as raw_root:
            root = os.path.realpath(raw_root)
            dataset = str(Path(root, "points.shp"))
            with patch.dict(
                os.environ,
                {
                    "ARCGIS_PRO_MCP_ALLOW_WRITE": "0",
                    "ARCGIS_PRO_MCP_INPUT_ROOTS": root,
                },
                clear=True,
            ):
                gp_stats.run_spatial_autocorrelation(
                    arcpy, dataset, "VAL", generate_report=False
                )
                gp_stats.run_average_nearest_neighbor(
                    arcpy, dataset, generate_report=False
                )

                self.assertEqual(
                    env_calls,
                    [
                        {"overwriteOutput": False, "addOutputsToMap": False},
                        {"overwriteOutput": False, "addOutputsToMap": False},
                    ],
                )
                self.assertEqual(sa_mock.call_args.args[2], "NO_REPORT")
                self.assertEqual(ann_mock.call_args.args[2], "NO_REPORT")

                # Non-bool generate_report values are rejected instead of coercing truthy strings.
                for bad_flag in ("false", "NO_REPORT", 0, 1, None):
                    with self.subTest(bad_flag=bad_flag):
                        with self.assertRaisesRegex(RuntimeError, "布尔值"):
                            gp_stats.run_spatial_autocorrelation(
                                arcpy, dataset, "VAL", generate_report=bad_flag  # type: ignore[arg-type]
                            )
                        with self.assertRaisesRegex(RuntimeError, "布尔值"):
                            gp_stats.run_average_nearest_neighbor(
                                arcpy, dataset, generate_report=bad_flag  # type: ignore[arg-type]
                            )


if __name__ == "__main__":
    unittest.main()
