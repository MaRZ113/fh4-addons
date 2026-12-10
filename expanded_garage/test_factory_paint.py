import unittest

from . import fh4_paint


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
