import unittest
from unittest import mock

import numpy as np

from . import fh4
from .fh4_material_contract import SHARED_BRAKE, atlas_source, surface_binding


def fm2_ir(rgb, game="fm2"):
    return {"vehicle": {"source_game": game, "media_name": "X"},
            "sections": {"physics": {"data": {"tables": {"Combo_Colors": [{"record": {"Sequence": 1, "RGB": rgb}}],
                                                         "Data_Car": [{"record": {"HasRaceLivery": 0}}]}}}}}


class SharedBrakeTests(unittest.TestCase):
    def test_fm2_library_brakes_only(self):
        self.assertTrue(fh4.shared_brake_model({"role": "rotor", "member": "14_rotor_steel.rmb.carbin"}))
        self.assertTrue(fh4.shared_brake_model({"role": "caliper", "member": "13_caliper_4.rmb.carbin"}))
        # FM4/FM3/FH1 brakes are the car's own parts on its atlas.
        self.assertFalse(fh4.shared_brake_model(
            {"role": "caliper", "member": "media/cars/aud_tt_07/aud_tt_07_caliperlf_lod0.carbin"}))
        self.assertFalse(fh4.shared_brake_model({"role": "exterior", "member": "x.rmb.carbin"}))

    def test_shared_brake_samples_shared_rotor0_not_the_body_atlas(self):
        self.assertEqual(atlas_source(SHARED_BRAKE, "brake", "rotorLF"), "rotor0")
        self.assertEqual(surface_binding(SHARED_BRAKE, "brake", "rotorLF").fidelity, "source_shared_rotor0")
        self.assertEqual(atlas_source("rotor", "brake", "rotorLF"), "body")   # FM4 own brakes unchanged


class Fm2LiveryMarkerTests(unittest.TestCase):
    def test_marker_is_fm2_hot_pink_only(self):
        self.assertTrue(fh4.fm2_livery_marker(fm2_ir(0xff0090)))
        self.assertTrue(fh4.fm2_livery_marker(fm2_ir(0xffff0090)))   # alpha byte ignored
        self.assertFalse(fh4.fm2_livery_marker(fm2_ir(0xffffff)))
        self.assertFalse(fh4.fm2_livery_marker(fm2_ir(0xff0090, "fm4")))

    def test_marker_colour_becomes_the_livery_ground(self):
        ir = fm2_ir(0xffff0090)
        fh4.LIVERY_GROUND.clear(), fh4.RACE_LIVERY_CHECKED.clear()
        texels = np.array([[0, 0, 0]] * 7 + [[215, 24, 0]] * 2 + [[255, 255, 255]], np.float32)
        with mock.patch.object(fh4, "body_texels", return_value=texels), \
                mock.patch.object(fh4, "livery_tint_share", return_value=0.98):
            self.assertTrue(fh4.race_livery(ir, root=object()))
            colors = fh4.livery_colors(object(), ir, [{"Sequence": 1, "RGB": 0xffff0090}, {"Sequence": 2, "RGB": 0x123456}])
        self.assertEqual(colors, [{"Sequence": 1, "RGB": 0xff000000}, {"Sequence": 2, "RGB": 0x123456}])
        fh4.LIVERY_GROUND.clear(), fh4.RACE_LIVERY_CHECKED.clear()
