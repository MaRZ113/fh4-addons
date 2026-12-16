"""Regression tests for the fixes16 converter changes (synthetic inputs, no game files)."""

import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import numpy as np

from . import fh4_archive, fh4_cache, fh4_locator_patch, fh4_motion, fh4_wiper
from .fh4_model import Draw
from .fh4_vehicle_systems import wheel_basis


def draw(positions, indices, material="chrome", lod=0, normals=None):
    positions = np.asarray(positions, np.float32)
    if normals is None:
        normals = np.tile(np.float32([0, 0, 1]), (len(positions), 1))
    zeros = np.zeros((len(positions), 2), np.float32)
    return Draw("part_draw0", lod, material, "x", False, positions, np.asarray(normals, np.float32), zeros, zeros,
                np.asarray(indices, np.uint32).ravel(), {})


def tube(radius=0.04, length=0.1, segments=16, centre=(-0.5, 0.3, -2.2)):
    angles = np.linspace(0, 2 * np.pi, segments, endpoint=False)
    ring = np.column_stack((np.cos(angles) * radius, np.sin(angles) * radius))
    positions, normals = [], []
    for z in (0.0, -length):
        for (x, y), a in zip(ring, angles):
            positions.append((centre[0] + x, centre[1] + y, centre[2] + z))
            normals.append((np.cos(a), np.sin(a), 0.0))
    tris = []
    for i in range(segments):
        j = (i + 1) % segments
        tris += [(i, j, segments + i), (j, segments + j, segments + i)]
    return draw(positions, tris, normals=normals)


class ExhaustPipeTests(unittest.TestCase):
    def test_a_tube_is_a_pipe_and_a_strip_is_not(self):
        from .fh4_scene_contract import exhaust_pipes
        self.assertEqual(len(exhaust_pipes([tube()])), 1)
        strip = draw([(0, 0, 0), (0.15, 0, 0), (0.15, 0.02, -0.1), (0, 0.02, -0.1)], [(0, 1, 2), (0, 2, 3)],
                     normals=[(0, 1, 0)] * 4)
        self.assertEqual(exhaust_pipes([strip]), [])
        self.assertEqual(exhaust_pipes([replace(tube(), source_material="misc")]), [])
        self.assertEqual(exhaust_pipes([replace(tube(), lod=1)]), [])

    def test_race_pipes_switch(self):
        from .fh4_scene_contract import NativeCarSceneContract

        def ir():
            component = lambda name: {"name": name, "draws": [{"lod": 0, "material": "chrome", "count": 112}]}
            rows = [{"record": {"Id": 1, "IsStock": 1, "Level": 0, "PartsStringId": 28}},
                    {"record": {"Id": 2, "IsStock": 0, "Level": 3, "PartsStringId": 54}}]
            return {"vehicle": {"source_game": "fm2"},
                    "sections": {"geometry": {"data": {"models": [{"role": "exterior", "components": [
                        component("bumperRa"), component("bumperRrace"), component("exhaust")]}]}},
                                 "physics": {"data": {"tables": {"List_UpgradeCarBodyRearBumper": rows}}}}}
        with mock.patch("expanded_garage.fh4_scene_contract.race_bumper_pipes", return_value=[("p", 56, [0, 0, 0])]):
            contract = NativeCarSceneContract(ir(), 0, Path("."))
        stock = [p for p in contract.parts if p.family.table.endswith("RearBumper") and p.stock]
        self.assertEqual(stock[0].components, ("bumperra", "exhaust"))
        with mock.patch("expanded_garage.fh4_scene_contract.race_bumper_pipes", return_value=[]):
            contract = NativeCarSceneContract(ir(), 0, Path("."))
        stock = [p for p in contract.parts if p.family.table.endswith("RearBumper") and p.stock]
        self.assertEqual(stock[0].components, ("bumperra",))
        self.assertTrue(contract.use_component("exterior", "exhaust"))


LOCATORS = b"""<CarLocators Version="2">
%s</CarLocators>
"""
ENTRY = (b'  <Locator Version="3">\n    <Name value="%s" />\n    <SceneTransform value._11="%s" value._12="0" '
         b'value._13="0" value._14="0" value._21="0" value._22="1" value._23="0" value._24="0" value._31="0" '
         b'value._32="0" value._33="1" value._34="0" value._41="-0.7" value._42="0.3" value._43="1.2" '
         b'value._44="1" />\n    <AttachToBone BoneName="&lt;root&gt;" Snap="0" />\n  </Locator>\n')


def locators(first="1"):
    names = [b"carLocator_headlightL"] + [b"carLocator_wheel" + c for c in (b"LF", b"RF", b"RR", b"LR")]
    return LOCATORS % b"".join(ENTRY % (n, first.encode() if b"wheel" in n else b"1") for n in names)


class LocatorPatchTests(unittest.TestCase):
    def test_wheels_get_the_native_basis_and_nothing_else_changes(self):
        before = locators()
        after, found, problems = fh4_locator_patch.patch_locators(before)
        self.assertEqual(problems, [])
        self.assertEqual(set(found.values()), {"patched"})
        fh4_locator_patch.check_xml(before, after)
        again, found, problems = fh4_locator_patch.patch_locators(after)
        self.assertEqual((again, set(found.values()), problems), (after, {"already"}, []))
        lf = after.split(b"wheelLF")[1].split(b"/>")[1]
        self.assertIn(b'value._11="0"', lf)
        self.assertIn(b'value._13="1"', lf)
        self.assertIn(b'value._31="-1"', lf)
        self.assertEqual(wheel_basis(5), (0, 0, 1, 0, 1, 0, -1, 0, 0))
        self.assertEqual(wheel_basis(6), (0, 0, -1, 0, 1, 0, 1, 0, 0))
        self.assertIn(b'carLocator_headlightL" />\n    <SceneTransform value._11="1"', after)

    def test_basis_is_a_proper_outward_rotation(self):
        reference = {5: [[0, 0, 1], [0, 1, 0], [-1, 0, 0]], 8: [[0, 0, 1], [0, 1, 0], [-1, 0, 0]],
                     6: [[0, 0, -1], [0, 1, 0], [1, 0, 0]], 7: [[0, 0, -1], [0, 1, 0], [1, 0, 0]]}
        for part, rows in reference.items():
            m = np.array(wheel_basis(part), float).reshape(3, 3)
            np.testing.assert_array_equal(m, rows)
            np.testing.assert_allclose(m @ m.T, np.eye(3))
            self.assertAlmostEqual(np.linalg.det(m), 1.0)
            # The locator's Z axis (third row) points away from the car's centre line.
            self.assertEqual(np.sign(m[2, 0]), 1 if part in (6, 7) else -1)

    def test_generator_and_patcher_agree(self):
        """The patcher turns an identity-basis build into exactly what the generator now writes."""
        from types import SimpleNamespace
        from . import fh4_vehicle_systems as vs
        points = {part: SimpleNamespace(name=vs.LOCATOR_IDS[part],
                                        meters=(0.7 * (1 if part in (1, 3, 6, 7) else -1), 0.3, 1.2 - part * 0.1))
                  for part in vs.LOCATOR_IDS}
        new = vs.locator_xml("EG_TEST", points)
        with mock.patch.object(vs, "wheel_basis", lambda part: (1, 0, 0, 0, 1, 0, 0, 0, 1)):
            old = vs.locator_xml("EG_TEST", points)
        self.assertNotEqual(old, new)
        patched, found, problems = fh4_locator_patch.patch_locators(old)
        self.assertEqual((problems, set(found.values())), ([], {"patched"}))
        self.assertEqual(patched, new)
        fh4_locator_patch.check_xml(old, patched)

    def test_an_unexpected_rotation_blocks_the_patch(self):
        xml, _, problems = fh4_locator_patch.patch_locators(locators(first="0.5"))
        self.assertTrue(problems)
        self.assertEqual(xml, locators(first="0.5"))

    def test_archive_patch_keeps_every_other_member(self):
        blob, _ = fh4_archive.pack({"Locators.xml": locators(), "scene/a.modelbin": b"\x01" * 64})
        out, report = fh4_locator_patch.patch_archive(blob, "EG_TEST", 1)
        self.assertIsNotNone(out)
        members, _ = fh4_locator_patch.members(out)
        self.assertEqual(members["scene/a.modelbin"], b"\x01" * 64)
        self.assertNotEqual(members["Locators.xml"], locators())
        self.assertEqual(fh4_locator_patch.patch_archive(out, "EG_TEST", 1)[0], None)


class GaugeZeroTests(unittest.TestCase):
    TICKS = [(40 * 0.44704, 0.25), (90 * 0.44704, 0.56), (180 * 0.44704, 1.0)]

    def test_speed_runs_on_to_zero(self):
        _, values = fh4_motion.parameter_remap(self.TICKS, "speed")
        self.assertEqual(values[0][0], 0)
        self.assertLess(values[0][1], 0.01 * 65535)
        self.assertEqual(values[1][1], round(0.25 * 65535))

    def test_hold_switch(self):
        with mock.patch.dict(os.environ, {"EXPANDED_GARAGE_GAUGE_ZERO": "hold"}):
            _, values = fh4_motion.parameter_remap(self.TICKS, "speed")
        self.assertEqual(values[0], (0, round(0.25 * 65535)))

    def test_fuel_holds(self):
        _, values = fh4_motion.parameter_remap([(0.25, 0.25), (1.0, 1.0)], "fuel")
        self.assertEqual(values[0], (0, round(0.25 * 65535)))


class WiperClipOrderTests(unittest.TestCase):
    def test_tracks_in_ordinal_name_order(self):
        key = [(0.0, (0.0, 0.0, 0.0, 1.0))]
        rig = lambda side: {"bone": f"boneWiper{side}", "pivot": (0.0, 0.0, 0.0), "keys": key, "blade_model": True,
                            "blade_bone": f"boneWiperBlade{side}", "joint": (0.0, 0.0, 0.0), "blade_keys": key}
        tracks, _ = fh4_wiper.clip({"wiperl": rig("L"), "wiperr": rig("R")})
        self.assertEqual([t[0] for t in tracks],
                         ["boneWiperBladeL", "boneWiperBladeR", "boneWiperL", "boneWiperR"])


class CacheFallbackTests(unittest.TestCase):
    def test_read_only_fallback(self):
        with tempfile.TemporaryDirectory() as primary, tempfile.TemporaryDirectory() as warm:
            with mock.patch.dict(os.environ, {"EXPANDED_GARAGE_CACHE": warm, "EXPANDED_GARAGE_CACHE_FALLBACK": ""}):
                fh4_cache.cached_bytes("t16", (__name__,), (1,), lambda: b"warm")
            env = {"EXPANDED_GARAGE_CACHE": primary, "EXPANDED_GARAGE_CACHE_FALLBACK": warm}
            with mock.patch.dict(os.environ, env):
                self.assertEqual(fh4_cache.cached_bytes("t16", (__name__,), (1,), lambda: b"cold"), b"warm")
                self.assertEqual(fh4_cache.cached_bytes("t16", (__name__,), (2,), lambda: b"new"), b"new")
            self.assertEqual(len(list(Path(primary).rglob("*.bin"))), 1)
            self.assertEqual(len(list(Path(warm).rglob("*.bin"))), 1)


class LensPeakTests(unittest.TestCase):
    def test_amber_peak_is_native(self):
        from .fh4_source_atlas import LENS_TINT_PEAK, lens_peak
        self.assertEqual(lens_peak("detail_glass_amber"), 1.0)
        self.assertEqual(lens_peak("detail_glass_red"), LENS_TINT_PEAK)


class ExactCopyTests(unittest.TestCase):
    def test_permuted_copy_matches_and_offset_does_not(self):
        from .fh4 import exact_copies
        ref = np.array([[[0, 0, 0], [1, 0, 0], [0, 1, 0]]], np.float64)
        normal = np.array([[0, 0, 1.0]])
        self.assertTrue(exact_copies(ref[:, [1, 2, 0]], normal, ref)[0])
        self.assertFalse(exact_copies(ref + [0, 0, 0.001], normal, ref)[0])
        self.assertFalse(exact_copies(ref[:, [1, 2, 0]], -normal, ref)[0])


if __name__ == "__main__":
    unittest.main()
