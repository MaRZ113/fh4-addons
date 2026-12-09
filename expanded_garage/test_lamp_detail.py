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

    def pixels(self, suffix):
        return self.atlas


@unittest.skipUnless(LIBRARY.is_file(), "needs the FH4 material library")
class TexturedLampTest(unittest.TestCase):
    def run_pilot(self, draws, front=()):
        from .fh4 import lamp_texture_parameters  # noqa: F401  (module import for lamp_glow_path)
        version = tuple(fh4_model.lamp_donor()["version"])
        lamp = fh4_model.lamp_parameters("tail_light_lod0", fh4_model.LAMP_MATERIAL)
        car = {("tail_light_lod0", fh4_model.LAMP_MATERIAL): (version, lamp)}
        grouped = {"exterior": {"trunk": draws, "bumperf": list(front)}}
        with mock.patch.object(fh4_source_atlas, "Textures", Atlas), \
                mock.patch.dict(os.environ, {"EXPANDED_GARAGE_LAMP_DETAIL": "on"}):
            return grouped, fh4_source_atlas.textured_lamps(None, None, "EG_TEST_Lamp_00", grouped, car, LIBRARY)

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
