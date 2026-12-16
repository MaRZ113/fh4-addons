"""fixes17 (owner review A of fixes16-01): geometry guards, lamp layer lift, needle matching, glass UV1, cabin
decals, bumper-bound exhaust locators, and an end-to-end check of built archives."""
import math
import os
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import numpy as np

from expanded_garage import fh4, fh4_geometry_guard as guard, fh4_lamp_layers, fh4_model, fh4_motion
from expanded_garage import fh4_vehicle_systems as systems
from expanded_garage.fh4_model import Draw


def grid_draw(name, z, *, size=0.1, n=6, tilt=0.0, transparent=True, normal=(0.0, 0.0, 1.0)):
    """A flat n x n grid at height z (tilted about X by `tilt` rad), triangulated, normals `normal`."""
    xs = np.linspace(-size / 2, size / 2, n)
    p = np.array([(x, y, z + y * math.tan(tilt)) for y in xs for x in xs], dtype=np.float32)
    tri = []
    for r in range(n - 1):
        for c in range(n - 1):
            a = r * n + c
            tri += [(a, a + 1, a + n), (a + 1, a + n + 1, a + n)]
    normals = np.tile(np.asarray(normal, np.float32), (len(p), 1))
    uv = np.zeros((len(p), 2), np.float32)
    return Draw(name, 0, name, "exterior_glass/x.materialbin", transparent, p, normals, uv, uv,
                np.asarray(tri, np.uint32).reshape(-1, 3), {})


class GeometryGuard(unittest.TestCase):
    def test_island_fault_and_revert(self):
        d = grid_draw("a", 0.0)
        broken = d.positions.astype(np.float64).copy()
        broken[7] += (0, -4015.0, 3242.0)   # the Saab glassLHL vertex
        faults = guard.island_faults(d.positions, broken, d.indices, 0.0025)
        self.assertEqual(len(faults), 1)
        restored = guard.revert_islands(d.positions, broken, d.indices, faults)
        np.testing.assert_allclose(restored, d.positions)

    def test_flip_and_stretch(self):
        d = grid_draw("a", 0.0)
        mirrored = d.positions.astype(np.float64) * (1, -1, 1)
        self.assertIn("face flipped", guard.island_faults(d.positions, mirrored, d.indices, 1.0).values())
        stretched = d.positions.astype(np.float64).copy()
        stretched[0] += (-0.05, 0, 0)
        self.assertTrue(guard.island_faults(d.positions, stretched, d.indices, 1.0))

    def test_scene_extent(self):
        box = (np.array([-1.0, 0.0, -2.2]), np.array([1.0, 1.2, 2.3]))
        self.assertEqual(guard.scene_extent_faults(box, [("ok", np.array([[1.3, 0.5, 2.6]]))]), [])
        faults = guard.scene_extent_faults(box, [("bad", np.array([[-353.6, 0.0, 3242.8]]))])
        self.assertEqual(len(faults), 1)
        self.assertEqual(len(guard.scene_extent_faults(box, [("nan", np.array([[np.nan, 0, 0]]))])), 1)


class LampLift(unittest.TestCase):
    def setUp(self):
        # A housing lens (z = 0, facing +Z) and a cover folded 90 degrees down from its y = -0.05 edge (facing -Y),
        # sharing that edge: the NSX amber/red seam.
        lens = grid_draw("lens", 0.0)
        cover = grid_draw("cover", 0.0, normal=(0.0, -1.0, 0.0))
        p = cover.positions.astype(np.float64)
        p = np.c_[p[:, 0], np.full(len(p), -0.05), -(p[:, 1] + 0.05)]
        self.parts = [[lens], [replace(cover, positions=p.astype(np.float32))]]

    def lifted(self, parts, env):
        with mock.patch.dict(os.environ, env):
            out = [list(p) for p in parts]
            report = []
            fh4.lift_lamp_glass(out, fh4.LAMP_GLASS_LIFT_M, report)
            return out, report

    def test_plain_lift_is_bounded(self):
        out, _ = self.lifted(self.parts, {"EXPANDED_GARAGE_LAMP_LAYER_SEPARATE": "off"})
        for p, q in zip(self.parts, out):
            move = np.linalg.norm(q[0].positions - p[0].positions, axis=1)
            self.assertLessEqual(move.max(), fh4.LAMP_GLASS_LIFT_M + 1e-6)

    def test_seam_moves_along_mean_normal(self):
        lens, cover = self.parts[0][0], self.parts[1][0]
        shared = [i for i, v in enumerate(lens.positions) if np.any(np.all(np.isclose(cover.positions, v), axis=1))]
        self.assertTrue(shared)
        out, _ = self.lifted(self.parts, {})
        step = out[0][0].positions[shared[0]] - lens.positions[shared[0]]
        np.testing.assert_allclose(step / np.linalg.norm(step), np.array([0, -1, 1]) / math.sqrt(2), atol=1e-5)

    def test_bounded_separation_limit_and_order(self):
        a = grid_draw("inner", 0.0)
        b = grid_draw("outer", 0.0012, tilt=0.03)   # crosses `inner` after both are lifted along different normals
        b = replace(b, normals=np.tile(np.array([0, -0.3, 0.954], np.float32), (len(b.positions), 1)))
        env = {"EXPANDED_GARAGE_LAMP_LAYER_SEPARATE": "bounded", "EXPANDED_GARAGE_LAMP_SEAM_LIFT": "off"}
        first, _ = self.lifted([[a], [b]], env)
        second, _ = self.lifted([[b], [a]], env)
        for source, lifted in ((a, first[0][0]), (b, first[1][0])):
            move = np.linalg.norm(lifted.positions - source.positions, axis=1)
            self.assertLessEqual(move.max(), fh4.LAMP_GLASS_LIFT_M + fh4.LAMP_LAYER_EXTRA_M + 1e-6)
        np.testing.assert_allclose(first[0][0].positions, second[1][0].positions, atol=1e-7)
        np.testing.assert_allclose(first[1][0].positions, second[0][0].positions, atol=1e-7)

    def test_paired_crossings(self):
        t = np.array([[[0, 0, 0], [1, 0, 0], [0, 1, 0]]], float)
        through = np.array([[[0.2, 0.2, -1], [0.2, 0.2, 1], [0.3, 0.25, 1]]], float)
        apart = through + (5, 5, 0)
        self.assertTrue(fh4_lamp_layers.paired_crossings(t, through)[0])
        self.assertFalse(fh4_lamp_layers.paired_crossings(t, apart)[0])


class NeedleMatch(unittest.TestCase):
    @staticmethod
    def needle(angle, order):
        rng = np.random.default_rng(3)
        base = np.c_[rng.uniform(0.0, 0.06, 34), rng.uniform(-0.003, 0.003, 34), rng.uniform(0, 0.002, 34)]
        c, s = math.cos(angle), math.sin(angle)
        turned = base @ np.array([[c, -s, 0], [s, c, 0], [0, 0, 1]]).T + (-0.32, 0.62, 0.35)
        return turned[order]

    def test_reordered_points(self):
        rng = np.random.default_rng(5)
        a = self.needle(0.0, np.arange(34))
        b = self.needle(math.radians(166.9), rng.permutation(34))
        with self.assertRaises(ValueError):
            fh4_motion.fit_rotation(a, b)
        matrix, _, error = fh4_motion.matched_rotation(a, b)
        self.assertLess(error, 2e-5)   # points deduplicated at 10 um
        self.assertAlmostEqual(math.degrees(math.atan2(matrix[1, 0], matrix[0, 0])), 166.9, places=2)

    def test_linear_sweep_for_off_centre_mid(self):
        draws = {}
        for state, angle in (("min", 0.0), ("mid", 166.9), ("max", 236.4)):
            p = self.needle(math.radians(angle), np.arange(34)).astype(np.float32)
            tri = (np.arange(33 * 3, dtype=np.uint32) % 34).reshape(-1, 3)
            draws[f"speed_{state}"] = [Draw("n", 0, "gauge_needle", "x", False, p, np.zeros_like(p),
                                            np.zeros((34, 2), np.float32), np.zeros((34, 2), np.float32), tri, {})]
        _, keys, report = fh4_motion.needle_pose(draws, "speed")
        self.assertEqual(report["sweep_interpolation"], "linear")
        half = keys[8][1]
        self.assertAlmostEqual(math.degrees(2 * math.atan2(np.linalg.norm(half[:3]), half[3])), 236.4 / 2, places=3)
        with mock.patch.dict(os.environ, {"EXPANDED_GARAGE_NEEDLE_MID": "pose"}):
            _, keys, report = fh4_motion.needle_pose(draws, "speed")
        half = keys[8][1]
        self.assertAlmostEqual(math.degrees(2 * math.atan2(np.linalg.norm(half[:3]), half[3])), 166.9, places=3)


class GlassDetail(unittest.TestCase):
    def test_stretched_unwrap_replaced(self):
        d = grid_draw("glassF", 0.0, size=1.0, n=8)
        stretched = np.c_[d.positions[:, 0] * 10, d.positions[:, 1] * 1.0]
        tri = d.indices.reshape(-1, 3)
        self.assertGreater(fh4_model.uv_stretch(d.positions, stretched, tri), fh4_model.GLASS_UV1_STRETCH)
        detail = fh4_model.glass_channels(d.positions, stretched, tri)[0]
        self.assertAlmostEqual(fh4_model.uv_stretch(d.positions, detail, tri), 1.0, places=5)
        self.assertAlmostEqual(fh4_model.uv_density(d.positions, detail, tri), fh4_model.GLASS_DETAIL_DENSITY, places=4)

    def test_conformal_unwrap_kept(self):
        d = grid_draw("glassF", 0.0, size=1.0, n=8)
        uv = d.positions[:, :2] * 1.4
        tri = d.indices.reshape(-1, 3)
        np.testing.assert_allclose(fh4_model.glass_channels(d.positions, uv, tri)[0], uv)


class CabinDecal(unittest.TestCase):
    def test_decal_a_few_mm_under_exterior(self):
        exterior = replace(grid_draw("bodylivery", 0.0, size=0.1, n=11, transparent=True), source_material="badge")
        cabin = replace(grid_draw("a_pillar", -0.006, size=0.06, n=5, transparent=True), source_material="badge")
        with mock.patch.dict(os.environ, {"EXPANDED_GARAGE_CABIN_DECAL_DEPTH": "off"}):
            copies, _ = fh4.cabin_badge_split([cabin], [exterior])
        self.assertFalse(copies)
        copies, rest = fh4.cabin_badge_split([cabin], [exterior])
        self.assertEqual(sum(len(d.indices) for d in copies), len(cabin.indices))
        far = replace(cabin, positions=np.asarray(cabin.positions - (0, 0, 0.02), np.float32))
        self.assertFalse(fh4.cabin_badge_split([far], [exterior])[0])


class ExhaustLocators(unittest.TestCase):
    def test_bumper_bound_tips(self):
        donor = [{"name": "carLocator_Exhaust_001", "matrix": [1.0] + [0.0] * 15,
                  "upgrade": {"IsUpgradable": "1", "PartType": "CarBody", "UpgradeLevel": "4294967295",
                              "PartId": "-1", "ParentUpgradeId": "-1"}},
                 {"name": "Audio_Exhaust", "matrix": [1.0] + [0.0] * 15, "upgrade": None}]
        tips = [(-0.353, 0.177, -2.140), (-0.490, 0.325, -2.226)]
        upgrades = [systems.bumper_upgrade(0, 12009000, 12009000), systems.bumper_upgrade(3, 12009001, 12009000)]
        extra, names = systems.exhaust_locators([dict(x) for x in donor], tips, upgrades)
        self.assertEqual(names, ["carLocator_Exhaust_001", "carLocator_Exhaust_002"])
        added = {x["name"]: x for x in extra}
        self.assertEqual(added["carLocator_Exhaust_002"]["upgrade"]["PartId"], "12009001")
        self.assertEqual(added["carLocator_Exhaust_002"]["upgrade"]["ParentUpgradeId"], "12009000")
        self.assertEqual(added["Audio_Exhaust"]["matrix"][12:15], list(tips[0]))


@unittest.skipUnless(os.environ.get("EXPANDED_GARAGE_TEST_ARCHIVES"), "EXPANDED_GARAGE_TEST_ARCHIVES: built run")
class BuiltArchives(unittest.TestCase):
    """End to end: every car archive of a built run decodes inside its body, collision included."""

    def test_archives(self):
        from expanded_garage.fh4_archive_guard import check_archive
        cars = sorted(Path(os.environ["EXPANDED_GARAGE_TEST_ARCHIVES"]).glob("*/fleet/cars/*/*.zip"))
        self.assertTrue(cars)
        for path in cars:
            with self.subTest(path.name):
                faults, _ = check_archive(path)
                self.assertEqual(faults, [])


if __name__ == "__main__":
    unittest.main()
