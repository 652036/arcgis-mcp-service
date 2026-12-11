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
        initial = {"overwriteOutput": True, "addOutputsToMap": True}
        current = initial.copy()

        def _check_environment(_dataset: str, _field_or_method: str, report: str, *_rest: object) -> None:
            self.assertEqual(current, initial if report == "GENERATE_REPORT" else dict.fromkeys(initial, False))

        sa_mock = MagicMock(side_effect=_check_environment)
        ann_mock = MagicMock(side_effect=_check_environment)

        @contextmanager
        def _env_manager(**kwargs: object):
            env_calls.append(dict(kwargs))
            previous = current.copy()
            current.update(kwargs)
            try:
                yield
            finally:
                current.update(previous)

        arcpy = SimpleNamespace(
            stats=SimpleNamespace(
                SpatialAutocorrelation=sa_mock,
                AverageNearestNeighbor=ann_mock,
            ),
            EnvManager=_env_manager,
            GetMessageCount=lambda: 1,
            GetMessage=lambda _i: "Diagnostics complete",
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
                sa_messages = gp_stats.run_spatial_autocorrelation(
                    arcpy, dataset, "VAL", generate_report=False
                )
                ann_messages = gp_stats.run_average_nearest_neighbor(
                    arcpy, dataset, generate_report=False
                )
                self.assertEqual(sa_messages, ["Diagnostics complete"])
                self.assertEqual(ann_messages, sa_messages)
                self.assertEqual(current, initial)

                self.assertEqual(
                    env_calls,
                    [
                        {"overwriteOutput": False, "addOutputsToMap": False},
                        {"overwriteOutput": False, "addOutputsToMap": False},
                    ],
                )
                self.assertEqual(sa_mock.call_args.args[2], "NO_REPORT")
                self.assertEqual(ann_mock.call_args.args[2], "NO_REPORT")

                with self.assertRaises(RuntimeError):
                    gp_stats.run_spatial_autocorrelation(arcpy, dataset, "VAL", generate_report=True)
                with self.assertRaises(RuntimeError):
                    gp_stats.run_average_nearest_neighbor(arcpy, dataset, generate_report=True)
                self.assertEqual(sa_mock.call_count, 1)
                self.assertEqual(ann_mock.call_count, 1)

                with patch.dict(os.environ, {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"}):
                    self.assertEqual(gp_stats.run_spatial_autocorrelation(arcpy, dataset, "VAL", generate_report=True), sa_messages)
                    self.assertEqual(gp_stats.run_average_nearest_neighbor(arcpy, dataset, generate_report=True), ann_messages)
                self.assertEqual(len(env_calls), 2)

                sa_mock.side_effect = RuntimeError("Native analysis failed")
                with self.assertRaisesRegex(RuntimeError, "Native analysis failed"):
                    gp_stats.run_spatial_autocorrelation(arcpy, dataset, "VAL")
                self.assertEqual(current, initial)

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
