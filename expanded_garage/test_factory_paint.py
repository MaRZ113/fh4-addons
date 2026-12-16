import unittest

from . import fh4_paint


class FleetPaintRegressionTests(unittest.TestCase):
    def test_unpigmented_chrome_is_never_a_red_match(self):
        for stem in ("chromesatin", "chrometrim", "chromemirror"):
            self.assertFalse(fh4_paint.paint(f"carcolors/{stem}.materialbin"))
        self.assertTrue(fh4_paint.paint("carcolors/chromeorangemet.materialbin"))
        member = fh4_paint.nearest_material((196, 0, 11), False, set(fh4_paint.palette()))
        red, green, blue = fh4_paint.palette()[member]["rgb"]
        self.assertGreater(red, max(green, blue) + 90)

    def test_fm4_exceptions_follow_sequence_not_the_shared_atlas(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from . import fh1_effects, fh4_db_compiler
        ir = {"vehicle": {"source_game": "fm4"}}
        panels = {"body": [SimpleNamespace(source_material="stripe_badge")]}
        rows = [{"record": {"Sequence": i, "HasStripe": bool(rgb), "ColorStripe": rgb}}
                for i, rgb in ((3, 0), (2, 0xffffff), (1, 0x2b3889))]
        with patch.object(fh4_db_compiler, "Source") as source:
            source.return_value.raw_records.return_value = rows
            self.assertEqual(fh1_effects.authored_stripes(None, ir, panels),
                             {1: (43, 56, 137), 2: (255, 255, 255)})
            self.assertEqual(fh1_effects.stripe_atlases(None, ir), [])
            source.return_value.raw_records.assert_called_once()
            ir["vehicle"]["source_game"] = "fm2"
            self.assertIsNone(fh1_effects.authored_stripes(None, ir, panels))

    def test_fm2_keeps_the_entire_fixed_art_alpha(self):
        import numpy as np
        from . import fh4, fh4_source_atlas, fh4_stripe_masks
        ir = {"vehicle": {"source_game": "fm2", "media_name": "test_fixed_art"}}
        self.assertIsNone(fh4.single_atlas_tone(None, ir, {}))
        images = fh4_source_atlas.Textures(None, ir, "test_fixed_art")
        pixels = np.zeros((8, 8, 4), np.uint8)
        pixels[2:6, 2:6, 3] = 128
        images.decoded["/nodamage.xds"] = pixels
        images.swatch("/nodamage.xds", "opac_art")
        _, _, fmt, chain = fh4_stripe_masks.read_swatch(next(iter(images.payloads.values())))
        self.assertEqual(fmt, 3)
        np.testing.assert_array_equal(chain[0], pixels[..., 3])


class RelativePaintScaleTests(unittest.TestCase):
    def setUp(self):
        self.available = set(fh4_paint.palette())

    def pick(self, row):
        return fh4_paint.manufacturer_colors([row], self.available)[1][0]["material"]

    def test_metallic_default_and_brighter_scales_keep_the_swatch_paint(self):
        plain = {"Sequence": 1, "RGB": 0xffe11e, "Metallic": 1}
        # FH1 writes 0.5 into plain metallics; FM4 LAM_Gallardo_05 Giallo Fly's 0.8 draws it brighter.
        for scale in (0.5, 0.8):
            self.assertEqual(self.pick({**plain, "PaintScale": scale}), self.pick(plain))

    def test_darker_scales_still_darken(self):
        solid = {"Sequence": 1, "RGB": 0xbf051a, "Metallic": 0}
        darker = fh4_paint.manufacturer_colors([{**solid, "PaintScale": 0.7}], self.available)[1][0]
        self.assertEqual(darker["relative_scale"], 0.7)
        self.assertLess(sum(darker["rgb"]), sum(fh4_paint.unpack_rgb(0xbf051a)))
        metallic = fh4_paint.manufacturer_colors([{**solid, "Metallic": 1, "PaintScale": 0.3}], self.available)[1][0]
        self.assertEqual(metallic["relative_scale"], 0.6)


class MattePaintTests(unittest.TestCase):
    def test_matte_colour_takes_a_matte_paint(self):
        available = set(fh4_paint.palette())
        member = fh4_paint.nearest_material((63, 67, 72), True, available, matte=True)
        self.assertTrue(fh4_paint.matte_paint(member), member)
        self.assertFalse(fh4_paint.matte_paint(fh4_paint.nearest_material((63, 67, 72), True, available)))

    def test_matte_detection_reads_fresnel_scalar(self):
        files = {"/colorshadersettings1.xml": b'<ShaderSettings><body><FresnelScalar value="0.000000"/></body></ShaderSettings>',
                 "/colorshadersettings2.xml": b'<ShaderSettings><body><FresnelScalar value="0.4"/></body></ShaderSettings>'}
        self.assertEqual(fh4_paint.matte_colors(files.get), {1})


class AuthoredStripeTests(unittest.TestCase):
    def test_authored_colours_only_with_overlays(self):
        from unittest import mock
        from types import SimpleNamespace
        from . import fh1_effects
        rows = {2: {"ColorStripe": 0x171919, "HasStripe": 1}}
        with mock.patch.object(fh1_effects, "stripe_rows", return_value=rows):
            stripe = {"body": [SimpleNamespace(source_material="stripe_badge")]}
            self.assertEqual(fh1_effects.authored_stripes(None, None, stripe), {2: (23, 25, 25)})
            self.assertEqual(fh1_effects.authored_stripes(None, None, {"body": []}), {})
        with mock.patch.object(fh1_effects, "stripe_rows", return_value={}):
            self.assertIsNone(fh1_effects.authored_stripes(None, None, {}))


class OwnFinishMaterialTests(unittest.TestCase):
    LIBRARY = "C:/Forza_Research/game/ForzaHorizon4/media/cars/_library/Materials.zip"

    def test_relative_finish(self):
        giallo = {"Metallic": 1, "Finish": {"PaintScale": 0.8, "FresnelScale": 2.0}}
        blue = {"Metallic": 1, "Finish": {"PaintScale": 0.8, "SpecularAmount2": 2.0}}
        self.assertEqual(fh4_paint.relative_finish(giallo), (1.6, 1.0))
        self.assertAlmostEqual(fh4_paint.relative_finish(blue)[1], 8 / 13)
        self.assertEqual(fh4_paint.relative_finish({"Metallic": 1, "Finish": {"PaintScale": 0.5}}), (1.0, 1.0))
        self.assertEqual(fh4_paint.relative_finish({"Metallic": 0, "Finish": {"SpecularAmount2": 3.0}}), (1.0, 1.0))

    def test_own_material_scales_paint_and_flake_only(self):
        import os
        if not os.path.exists(self.LIBRARY):
            self.skipTest("FH4 material library not present")
        from . import fh4_mtpr
        from .fh4 import library_mtpr, previous_readers
        old_library, fh4_paint.LIBRARY = fh4_paint.LIBRARY, self.LIBRARY
        try:
            member = "carcolors/imperialblue03focusrs.materialbin"
            data, receipt = fh4_paint.local_material(member, 1.6, 0.5)
            block, version = library_mtpr(self.LIBRARY, member)
            before = fh4_mtpr.values(block, version)
            _, geometry = previous_readers()
            b = next(b for b in geometry.blobs(data) if b["tag"] == "MTPR")
            after = fh4_mtpr.values(data[b["offset"]:b["offset"] + b["size"]], b["version"])
            self.assertEqual({k for k in before if before[k] != after[k]}, {fh4_paint.PAINT_COLOR, fh4_paint.FLAKE_AMOUNT})
            for old, new in zip(before[fh4_paint.PAINT_COLOR][:3], after[fh4_paint.PAINT_COLOR][:3]):
                self.assertAlmostEqual(new, old * 1.6, places=5)
            self.assertAlmostEqual(after[fh4_paint.FLAKE_AMOUNT], before[fh4_paint.FLAKE_AMOUNT] / 2, places=5)
            # A bright paint is capped at 1 in its strongest channel.
            _, capped = fh4_paint.local_material("carcolors/gialloflyyellow.materialbin", 1.6, 1.0)
            self.assertLess(capped["brightness_applied"], 1.6)

            payloads = {}
            rows = [{"Sequence": 4, "RGB": 0x12288e, "Metallic": 1, "Finish": {"PaintScale": 0.8}, "PaintScale": 0.8},
                    {"Sequence": 5, "RGB": 0xa5a3aa, "Metallic": 1}]
            data, receipt = fh4_paint.manufacturer_colors(rows, set(fh4_paint.palette()), owner="EG_X", payloads=payloads)
            self.assertEqual(list(payloads), ["materials/carcolors/factory_004.materialbin"])
            parsed = fh4_paint.read_manufacturer_colors(data, owner="eg_x")
            self.assertEqual(parsed[0][1], "self:materials/carcolors/factory_004.materialbin")
            self.assertFalse(parsed[1][1].startswith("self:"))
            with self.assertRaises(ValueError):
                fh4_paint.read_manufacturer_colors(data)   # a foreign path without the owner
        finally:
            fh4_paint.LIBRARY = old_library
