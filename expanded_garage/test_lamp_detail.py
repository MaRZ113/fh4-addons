import os
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from . import fh4_model, fh4_mtpr, fh4_source_atlas
from .fh4 import LAMP_DETAIL_MATERIAL
from .fh4_model import Draw

LIBRARY = Path(__file__).resolve().parents[1] / "game/ForzaHorizon4/media/cars/_library/Materials.zip"


def quad(label, z, u0, transparent=False, lod=0):
    positions = np.array([[0, 0, z], [0.1, 0, z], [0.1, 0.1, z], [0, 0.1, z]], dtype=np.float32)
    uv = np.array([[u0, 0.0], [u0 + 0.25, 0.0], [u0 + 0.25, 0.25], [u0, 0.25]], dtype=np.float32)
    normals = np.tile(np.float32([0, 0, -1]), (4, 1))
    target = "exterior_glass/gls_colored.materialbin" if transparent else fh4_model.LAMP_MATERIAL
    return Draw(label, lod, label, target, transparent, positions, normals, uv, uv,
                np.array([[0, 1, 2], [0, 2, 3]], dtype=np.uint32), {})


class Atlas:
    def __init__(self, *_):
        pixels = np.zeros((64, 64, 4), np.uint8)
        pixels[..., 0] = 140
        yy, xx = np.mgrid[:64, :64]
        honeycomb = (xx < 32) & ((xx // 2 + yy // 2) % 2 == 0)   # patterned left half, flat right half
        pixels[honeycomb, 0] = 40
        pixels[..., 3] = 90
        self.atlas = pixels
        self.payloads = {}

    def pixels(self, suffix):
        return self.atlas


@unittest.skipUnless(LIBRARY.is_file(), "needs the FH4 material library")
class TexturedLampTest(unittest.TestCase):
    def run_pilot(self, draws, front=(), shader="lbk"):
        from .fh4 import lamp_texture_parameters  # noqa: F401  (module import for lamp_glow_path)
        version = tuple(fh4_model.lamp_donor()["version"])
        lamp = fh4_model.lamp_parameters("tail_light_lod0", fh4_model.LAMP_MATERIAL)
        car = {("tail_light_lod0", fh4_model.LAMP_MATERIAL): (version, lamp)}
        grouped = {"exterior": {"trunk": draws, "bumperf": list(front)}}
        with mock.patch.object(fh4_source_atlas, "Textures", Atlas), \
                mock.patch.dict(os.environ, {"EXPANDED_GARAGE_LAMP_DETAIL": "on",
                                             "EXPANDED_GARAGE_LAMP_DETAIL_SHADER": shader}):
            return grouped, fh4_source_atlas.textured_lamps(None, None, "EG_TEST_Lamp_00", grouped, car, LIBRARY)

    def test_patterned_rear_lamp_faces_draw_the_atlas_as_their_diffuse_base(self):
        # Golf GTI '06: the wing ring on lbk (atlas only in the Fresnel F0) read unlike its trunk half (diffuse
        # atlas); the default lamp face takes the atlas as diffuse and the `*_lite` glow as the lit image.
        draws = [quad("tail_light_lod0", -2.0, 0.0)]
        grouped, (entries, payloads, report) = self.run_pilot(draws, shader="diffuse")
        member = fh4_source_atlas.LAMP_DIFFUSE_MATERIAL
        self.assertEqual(grouped["exterior"]["trunk"][0].target_material, member)
        version, block = entries["exterior", "trunk"][("tail_light_lod0", member)]
        values = fh4_mtpr.values(block, version)
        self.assertEqual(values[fh4_source_atlas.BASE_SWITCH], 1)
        self.assertEqual(values[fh4_source_atlas.LIT_SWITCH], 1)
        self.assertEqual(values[fh4_source_atlas.EMISSIVE_FUNCTION], 69)
        lamp = fh4_mtpr.values(fh4_model.lamp_parameters("tail_light_lod0", fh4_model.LAMP_MATERIAL),
                               tuple(fh4_model.lamp_donor()["version"]))
        strength = lamp[fh4_source_atlas.LAMP_SCALE_A] * lamp[fh4_source_atlas.LAMP_SCALE_B]
        self.assertAlmostEqual(values[fh4_source_atlas.EMISSIVE_SCALE] * fh4_source_atlas.EMISSIVE_GAIN, strength,
                               places=3)
        self.assertIn(b"_lights_surface_", block)
        # Lit image: the lite red channel x the lamp colour, not the lite RGB, which clipped pink at the x32 glow
        # (owner, optics01); no red lens over this face, so the colour is filtered as a red lens would (the
        # green of 1, 0.0086, 0.0012 clipped white: owner, optics02).
        self.assertIn(b"_lights_lit_ff0000_", block)
        self.assertNotIn(b"_lights_lite_", block)
        self.assertEqual(len(payloads), 2)                         # surface + lit

    def test_red_lamps_under_a_red_lens_keep_their_colour(self):
        # Behind red glass the lens filters the glow (NSX '02 trunk): the lamp colour is not filtered twice.
        draws = [quad("tail_light_lod0", -2.0, 0.0), quad("detail_glass_red", -2.0, 0.0, transparent=True)]
        grouped, (entries, payloads, report) = self.run_pilot(draws, shader="diffuse")
        version, block = entries["exterior", "trunk"][("tail_light_lod0", fh4_source_atlas.LAMP_DIFFUSE_MATERIAL)]
        self.assertIn(b"_lights_lit_ff0200_", block)

    def test_front_cover_keeps_rear_payloads_and_skips_internal_glass(self):
        from dataclasses import replace
        clear = "exterior_glass/gls_clear.materialbin"
        draw = quad("detail_glass_clear", 2., 0., transparent=True)
        front = replace(draw, target_material=clear, indices=np.tile(draw.indices, (8, 1)))
        rear = replace(front, positions=-front.positions)
        flat = replace(front, uv0=np.full_like(front.uv0, 0.75))

        def build(mode):
            grouped = {"exterior": {"glassLHL": [front], "glassLTL": [rear],
                                    "headlightL": [front], "glassRHL": [flat]}}
            with mock.patch.object(fh4_source_atlas, "Textures", Atlas), mock.patch.dict(
                    os.environ, {"EXPANDED_GARAGE_FRONT_DETAIL": mode, "EXPANDED_GARAGE_LAMP_DETAIL": "on"}):
                entries, payloads, _ = fh4_source_atlas.textured_lenses(None, None, "EG_TEST_Lamp_00",
                                                                        grouped, LIBRARY)
            return entries, payloads

        old, original = build("off")
        new, combined = build("on")
        key = ("exterior", "glasslhl")
        self.assertEqual(set(new) - set(old), {key})
        self.assertEqual(old["exterior", "glassltl"], new["exterior", "glassltl"])
        for path, data in original.items():
            self.assertEqual(data, combined[path])
        block = next(iter(new[key].values()))[1]
        self.assertIn(b"_lights_lens_front_opacity_", block)
        self.assertIn(b"_lights_black_", block)
        profile = fh4_source_atlas.front_transmission(np.array([[[0., 0., 0.], [1., 1., 1.]]]),
                                                      np.array([[0, 0, 0], [255, 255, 255]]))
        np.testing.assert_allclose(profile.ravel(), [.62, .98])

    def test_special_rim_uses_its_own_uv_island(self):
        from dataclasses import replace
        member = "wheelmaterials/metalicpaint_lightgrey.materialbin"
        draw = replace(quad("rim_bump_metal", 0., 0.), target_material=member)
        grouped = {"wheel": {"wheel": [draw]}}
        with mock.patch.object(fh4_source_atlas, "Textures", Atlas):
            out, _, _ = fh4_source_atlas.parameters(None, {"vehicle": {"source_game": "fm4"}},
                                                    "EG_TEST_Lamp_00", LIBRARY, grouped)
        version, block = out["rim_bump_metal", member]
        rgb = fh4_mtpr.values(block, version)[0xc0cb2820]
        self.assertGreater(rgb[0], 0)
        self.assertEqual(tuple(rgb[1:]), (0., 0., 1.))

    def test_patterned_lenses_take_their_texels_as_transmission(self):
        # NSX '02: the grid under the lens UVs; flat lenses keep gls_colored and their single tint.
        lenses = [quad("detail_glass_red", -2.0, 0.0, transparent=True),
                  quad("detail_glass_red", -2.0, 0.6, transparent=True, lod=1),
                  quad("detail_glass_red", 2.0, 0.0, transparent=True)]                  # front: untouched
        grouped = {"exterior": {"trunk": lenses}}
        with mock.patch.object(fh4_source_atlas, "Textures", Atlas),                 mock.patch.dict(os.environ, {"EXPANDED_GARAGE_LAMP_DETAIL": "on"}):
            entries, payloads, report = fh4_source_atlas.textured_lenses(None, None, "EG_TEST_Lamp_00", grouped,
                                                                         LIBRARY)
        member = fh4_source_atlas.LENS_DETAIL_MATERIAL
        out = grouped["exterior"]["trunk"]
        self.assertEqual([d.target_material for d in out], [member] + ["exterior_glass/gls_colored.materialbin"] * 2)
        self.assertTrue(out[0].transparent)
        version, block = entries["exterior", "trunk"][("detail_glass_red", member)]
        values = fh4_mtpr.values(block, version)
        self.assertEqual(tuple(values[fh4_source_atlas.LENS_GLOW_COLOUR])[:3], (0.0, 0.0, 0.0))
        self.assertIn(b"_lights_lens_detail_glass_red_", block)
        # The UV0 placeholders go as on native lenses (glow "CH_1" through the NSX '02 lenses: optics01); the
        # detail-UV opacity and normal stay the template's (white drew the lenses opaque: optics02).
        self.assertNotIn(b"ch1_mfr_lite", block)
        self.assertNotIn(b"ch1_normao_diffopac_opac", block)
        self.assertNotIn(b"carpacktypes", block)          # "CH_2" from the detail-UV placeholders (optics03)
        self.assertIn(fh4_source_atlas.FLAT_NORMAL.encode(), block)
        self.assertIn(b"_lights_black_", block)
        self.assertIn(b"_lights_lens_opacity_", block)
        self.assertEqual(len(payloads), 3)                         # lens + black + opacity
        # Mean transmission as the flat tint: the patterned half's mean red at LENS_TINT_PEAK.
        texels = fh4_source_atlas._lamp_texels(lenses[0], Atlas().atlas).astype(float) / 255
        self.assertAlmostEqual(report["lenses"][0]["scale"] * float((texels[:, 0] ** 2.2).mean()),
                               fh4_source_atlas.LENS_TINT_PEAK, places=2)

    def test_patterned_rear_lamp_faces_take_the_atlas_and_keep_their_glow(self):
        draws = [quad("tail_light_lod0", -2.0, 0.0), quad("detail_glass_red", -2.0, 0.0, transparent=True)]
        front = [quad("tail_light_lod0", 2.0, 0.0)]
        grouped, (entries, payloads, report) = self.run_pilot(draws, front)
        out = grouped["exterior"]["trunk"]
        self.assertEqual(out[0].target_material, LAMP_DETAIL_MATERIAL)
        self.assertEqual(out[1].target_material, draws[1].target_material)   # lens glass untouched
        self.assertEqual(grouped["exterior"]["bumperf"][0].target_material, fh4_model.LAMP_MATERIAL)  # front
        version, block = entries["exterior", "trunk"][("tail_light_lod0", LAMP_DETAIL_MATERIAL)]
        values = fh4_mtpr.values(block, version)
        self.assertEqual(values[fh4_source_atlas.TINT_SWITCH], 1)
        self.assertEqual(values[fh4_source_atlas.GLOW_SWITCH], 1)
        self.assertEqual(values[fh4_source_atlas.GLOW_FUNCTION], 69)
        self.assertEqual(values[fh4_source_atlas.DETAIL_NORMAL], 0)
        lamp = fh4_mtpr.values(fh4_model.lamp_parameters("tail_light_lod0", fh4_model.LAMP_MATERIAL),
                               tuple(fh4_model.lamp_donor()["version"]))
        self.assertEqual(values[fh4_source_atlas.GLOW_COLOUR], lamp[fh4_source_atlas.LAMP_COLOUR])
        self.assertIn(b"_lights_surface_", block)
        self.assertIn(b"_lights_lite_", block)
        self.assertEqual(len(payloads), 1)
        self.assertEqual([d["textured"] for d in report["draws"]], [True])

    def test_flat_lamp_faces_keep_the_fix10_colour(self):
        grouped, (entries, payloads, report) = self.run_pilot([quad("tail_light_lod0", -2.0, 0.6)])
        self.assertEqual(grouped["exterior"]["trunk"][0].target_material, fh4_model.LAMP_MATERIAL)
        self.assertEqual((entries, payloads), ({}, {}))
        self.assertFalse(report["draws"][0]["textured"])


    def test_lamp_atlas_keeps_the_reflector_blocks(self):
        # lamp01 reused `member` for the glow swatch and lost textured_reflector/reflector: the library default
        # (mfr_emblems stripes) on the Golf lamps, the MiTo red cells chrome (owner, lamp01).
        from . import fh4
        from .fh4_material_contract import EXTERIOR_ATLAS_MATERIAL
        atlas = np.zeros((8, 8, 4), np.uint8)
        codec = (lambda data: (8, 8, atlas.tobytes()),)
        ir = {"vehicle": {"source_game": "fm4"}}
        with mock.patch.object(fh4, "raw_member", lambda root, ir, suffix: b"xds"),                 mock.patch("expanded_garage.fh4_presentation.xds_codec", lambda _: codec),                 mock.patch("expanded_garage.fh4_presentation.swatch_bc7", lambda *a: b"swatch"),                 mock.patch.object(fh4, "unmasked_headlights", lambda root, ir, pixels, far=False: pixels):
            out, payloads = fh4.lamp_texture_parameters(None, ir, "EG_TEST_Lamp_00", LIBRARY)
        member = EXTERIOR_ATLAS_MATERIAL + ".materialbin"
        for label in ("textured_reflector", "reflector", "textured_reflector_lod15", "reflector_lod15"):
            self.assertIn((label, member), out)
        self.assertEqual(len(payloads), 2)
        self.assertFalse(any(key[1].endswith(".swatchbin") for key in out))


if __name__ == "__main__":
    unittest.main()


class TailLampLayerTest(unittest.TestCase):
    """fix13 (2026-12-10): one translucent layer per pixel of a tail lamp built from two models."""

    @staticmethod
    def glass(label, z, target):
        draw = quad(label, z, 0.0, transparent=True)
        return Draw(label, 0, label, target, True, draw.positions, draw.normals, draw.uv0, draw.uv1, draw.indices, {})

    def test_cover_lens_lying_on_the_housing_lens_goes(self):
        from .fh4 import COINCIDENT_LENS_M, uncovered_lamp_glass
        housing = self.glass("lights_glass", 0.0, "exterior_glass/gls_colored.materialbin")
        cover = self.glass("detail_glass_red", -0.001, "exterior_glass/gls_colored.materialbin")   # DB7 Zagato 1 mm
        self.assertIsNone(uncovered_lamp_glass(cover, [cover, housing], reach=COINCIDENT_LENS_M, under=[housing],
                                               islands=True, near=0.0, lens_cover=True))
        apart = self.glass("detail_glass_red", -0.004, "exterior_glass/gls_colored.materialbin")   # Cayman 3+ mm
        self.assertIs(uncovered_lamp_glass(apart, [apart, housing], reach=COINCIDENT_LENS_M, under=[housing],
                                           islands=True, near=0.0, lens_cover=True), apart)

    def test_clear_cover_far_over_the_housing_lens_goes(self):
        from .fh4 import COVER_HOUSING_REACH_M, uncovered_lamp_glass
        housing = self.glass("detail_glass_red", 0.0, "exterior_glass/gls_colored.materialbin")
        cover = self.glass("glass", -0.044, "exterior_glass/gls_clear.materialbin")                # S5 44 mm
        self.assertIsNone(uncovered_lamp_glass(cover, [cover, housing], reach=COVER_HOUSING_REACH_M,
                                               under=[housing], islands=True))
        self.assertIs(uncovered_lamp_glass(cover, [cover, housing], reach=0.015, under=[housing], islands=True), cover)
