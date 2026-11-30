from __future__ import annotations

import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from arcgis_pro_mcp import server, symbology


class _Symbology:
    def __init__(self) -> None:
        self.renderer = SimpleNamespace(
            type="SimpleRenderer",
            symbol=_Symbol(),
        )

    def updateColorizer(self, name: str) -> None:
        if name == "RasterStretchColorizer":
            self.colorizer = SimpleNamespace(type=name)
        elif name == "RasterClassifyColorizer":
            self.colorizer = SimpleNamespace(type=name, classBreaks=[])
        elif name == "RasterUniqueValueColorizer":
            self.colorizer = SimpleNamespace(type=name, groups=[])
        else:
            raise AssertionError(name)
        if hasattr(self, "renderer"):
            del self.renderer


class _Symbol:
    name = "Default"

    def applySymbolFromGallery(self, wildcard: str, index: int) -> None:
        self.name = f"{wildcard}:{index}"


class _Layer:
    def __init__(self) -> None:
        self.symbology = _Symbology()


class ExtendedSymbologyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.write_gate = patch.dict(
            os.environ, {"ARCGIS_PRO_MCP_ALLOW_WRITE": "1"}, clear=True
        )
        self.write_gate.start()
        self.project = SimpleNamespace(
            listColorRamps=lambda wildcard: [SimpleNamespace(name=wildcard)]
        )

    def tearDown(self) -> None:
        self.write_gate.stop()

    def test_stretch_colorizer_is_typed_and_reported(self) -> None:
        layer = _Layer()
        result = symbology.set_raster_stretch_colorizer(
            self.project,
            layer,
            stretch_type="PercentClip",
            gamma=2,
            min_percent=1,
            max_percent=1,
            color_ramp_name="Bathymetry #2",
        )
        self.assertEqual(result["type"], "RasterStretchColorizer")
        self.assertEqual(result["stretchType"], "PercentClip")
        self.assertEqual(result["gamma"], 2.0)

    def test_classify_and_unique_value_colorizers(self) -> None:
        layer = _Layer()
        classified = symbology.set_raster_classify_colorizer(
            self.project,
            layer,
            "Value",
            break_count=7,
            color_ramp_name="Cyan to Purple",
        )
        self.assertEqual(classified["breakCount"], 7)
        layer = _Layer()
        unique = symbology.set_raster_unique_value_colorizer(
            self.project, layer, "Class_name"
        )
        self.assertEqual(unique["field"], "Class_name")

    def test_apply_gallery_symbol_requires_simple_symbol(self) -> None:
        layer = _Layer()
        result = symbology.apply_gallery_symbol(layer, "Airport", 1)
        self.assertEqual(result["symbol_name"], "Airport:1")

    def test_invalid_stretch_values_fail_before_assignment(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "gamma"):
            symbology.set_raster_stretch_colorizer(
                self.project,
                _Layer(),
                gamma=0,
            )

    def test_label_font_updates_cim_text_symbol_and_inner_color_layer(self) -> None:
        color = SimpleNamespace(values=[])
        text_symbol = SimpleNamespace(
            fontFamilyName="Arial",
            fontStyleName="Regular",
            height=10.0,
            symbol=SimpleNamespace(
                symbolLayers=[SimpleNamespace(color=color)],
            ),
        )
        text_symbol_reference = SimpleNamespace(symbol=text_symbol)
        label_class = SimpleNamespace(name="Default")
        cim = SimpleNamespace(
            labelClasses=[
                SimpleNamespace(name="Default", textSymbol=text_symbol_reference)
            ],
        )
        layer = SimpleNamespace(
            listLabelClasses=lambda: [label_class],
            getDefinition=lambda version: cim,
            setDefinition=lambda value: setattr(layer, "written_cim", value),
        )
        with patch.dict(
            os.environ,
            {
                "ARCGIS_PRO_MCP_ALLOW_WRITE": "1",
                "ARCGIS_PRO_MCP_ALLOW_CIM_WRITE": "1",
            },
            clear=True,
        ):
            symbology.set_label_font(
                object(),
                layer,
                font_name="Aptos",
                font_size=12,
                font_color="1,2,3",
                bold=True,
                italic=True,
            )
        self.assertEqual(text_symbol.fontFamilyName, "Aptos")
        self.assertEqual(text_symbol.height, 12.0)
        self.assertEqual(text_symbol.fontStyleName, "Bold Italic")
        self.assertEqual(color.values, [1, 2, 3, 100])
        self.assertIs(layer.written_cim, cim)

    def test_list_layer_renderers_distinguishes_raster_group_broken_and_errors(self) -> None:
        class _RasterSymbology:
            colorizer = SimpleNamespace(
                type="RasterStretchColorizer",
                stretchType="MinimumMaximum",
                band=0,
                gamma=1.0,
            )

        class _BrokenSymLayer:
            name = "损坏图层"
            longName = "损坏图层"
            URI = "layer://broken"
            isGroupLayer = False
            isFeatureLayer = True
            isBroken = True

            def supports(self, cap: str) -> bool:
                return cap == "SYMBOLOGY"

            @property
            def symbology(self):
                raise RuntimeError("")

        class _ErrorSymLayer:
            name = "异常图层"
            longName = "异常图层"
            URI = "layer://err"
            isGroupLayer = False
            isFeatureLayer = True
            isBroken = False

            def supports(self, cap: str) -> bool:
                return cap == "SYMBOLOGY"

            @property
            def symbology(self):
                raise RuntimeError("")

        feature_layer = SimpleNamespace(
            name="道路",
            longName="道路",
            URI="layer://roads",
            isGroupLayer=False,
            isFeatureLayer=True,
            isBroken=False,
            supports=lambda cap: cap == "SYMBOLOGY",
            symbology=_Symbology(),
        )
        raster_layer = SimpleNamespace(
            name="示例栅格",
            longName="示例栅格",
            URI="layer://rain",
            isGroupLayer=False,
            isRasterLayer=True,
            isBroken=False,
            supports=lambda cap: cap == "SYMBOLOGY",
            symbology=_RasterSymbology(),
        )
        group_layer = SimpleNamespace(
            name="资料组",
            longName="资料组",
            URI="layer://group",
            isGroupLayer=True,
            isBroken=False,
            supports=lambda cap: False,
        )
        basemap_layer = SimpleNamespace(
            name="World Imagery",
            longName="World Imagery",
            URI="layer://basemap",
            isGroupLayer=False,
            isBasemapLayer=True,
            isBroken=False,
            supports=lambda cap: False,
        )
        fake_map = SimpleNamespace(
            name="Map",
            URI="map://1",
            listLayers=lambda: [
                feature_layer,
                raster_layer,
                group_layer,
                basemap_layer,
                _BrokenSymLayer(),
                _ErrorSymLayer(),
            ],
        )
        fake_project = SimpleNamespace(listMaps=lambda: [fake_map])

        with patch.object(server, "_open_project", return_value=(None, fake_project, "demo.aprx")):
            feat = json.loads(server.arcgis_pro_list_layer_renderers("demo.aprx", "Map", "道路"))
            self.assertTrue(feat["ok"])
            self.assertTrue(feat["supported"])
            self.assertEqual(feat["status"], "ok")
            self.assertEqual(feat["kind"], "renderer")
            self.assertEqual(feat["type"], "SimpleRenderer")

            rst = json.loads(server.arcgis_pro_list_layer_renderers("demo.aprx", "Map", "示例栅格"))
            self.assertTrue(rst["ok"])
            self.assertTrue(rst["supported"])
            self.assertEqual(rst["status"], "ok")
            self.assertEqual(rst["kind"], "colorizer")
            self.assertEqual(rst["type"], "RasterStretchColorizer")

            grp = json.loads(server.arcgis_pro_list_layer_renderers("demo.aprx", "Map", "资料组"))
            self.assertTrue(grp["ok"])
            self.assertFalse(grp["supported"])
            self.assertEqual(grp["status"], "unsupported")
            self.assertIn("组图层", grp["reason"])

            bm = json.loads(server.arcgis_pro_list_layer_renderers("demo.aprx", "Map", "World Imagery"))
            self.assertTrue(bm["ok"])
            self.assertFalse(bm["supported"])
            self.assertEqual(bm["status"], "unsupported")
            self.assertIn("底图图层", bm["reason"])

            brk = json.loads(server.arcgis_pro_list_layer_renderers("demo.aprx", "Map", "损坏图层"))
            self.assertFalse(brk["ok"])
            self.assertEqual(brk["status"], "broken_source")
            self.assertIn("RuntimeError", brk["reason"])

            err = json.loads(server.arcgis_pro_list_layer_renderers("demo.aprx", "Map", "异常图层"))
            self.assertFalse(err["ok"])
            self.assertEqual(err["status"], "inspection_error")
            self.assertIn("RuntimeError", err["reason"])


if __name__ == "__main__":
    unittest.main()
