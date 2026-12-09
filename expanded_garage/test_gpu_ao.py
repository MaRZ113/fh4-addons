import unittest

import numpy as np

from expanded_garage import fh4_ao_volume as vol, fh4_gpu, fh4_gpu_ao as gao, fh4_part_ao as ao


def box(low, high):
    """Triangles of an axis-aligned box surface."""
    x0, y0, z0 = low
    x1, y1, z1 = high
    c = np.array([(x, y, z) for x in (x0, x1) for y in (y0, y1) for z in (z0, z1)], float)
    faces = [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)]
    return np.array([c[[a, b, d]] for a, b, cc, d in faces] + [c[[b, cc, d]] for a, b, cc, d in faces])


@unittest.skipIf(fh4_gpu.device() is None, "no Direct3D 11 GPU")
class GpuAoTests(unittest.TestCase):
    def setUp(self):
        # A closed shell (the "cabin"), a slab inside it and a glass pane in one wall.
        self.opaque = np.concatenate([box((-1, 0, -2), (1, 1.2, 2)), box((-0.5, 0.2, -0.5), (0.5, 0.25, 0.5))])
        self.glass = box((0.99, 0.5, -0.5), (1.01, 1.0, 0.5))
        rng = np.random.default_rng(3)
        self.points = np.c_[rng.uniform(-0.9, 0.9, 3000), rng.uniform(0.05, 1.1, 3000), rng.uniform(-1.9, 1.9, 3000)]
        normals = rng.normal(size=(3000, 3))
        self.normals = normals / np.linalg.norm(normals, axis=1, keepdims=True)

    def test_visibility_matches_cpu(self):
        occluders = ao.Occluders(self.opaque, self.glass)
        cpu = occluders.visibility(self.points, self.normals)
        gpu = gao.visibility(occluders, self.points, self.normals)
        values = lambda v: np.rint(255 * (ao.FLOOR + (1 - ao.FLOOR) * np.clip(v, 0, 1) ** ao.GAMMA))
        diff = np.abs(values(cpu) - values(gpu))
        self.assertLess(np.mean(diff > 0), 0.002)
        self.assertLessEqual(np.mean(diff), 0.05)

    def test_volume_and_ground_match_cpu(self):
        occupancy, low = vol.solid(self.opaque)
        rays, distances = vol.directions(), np.arange(vol.STEP, vol.REACH + 1e-9, vol.STEP)
        points = self.points * 1.6
        cpu = vol.occlusion(points, occupancy, low)
        gpu = gao.occlusion(points, occupancy, low, vol.CELL, rays, distances)
        self.assertTrue(np.array_equal(cpu[2], gpu[2]))
        self.assertLess(np.mean(np.abs(cpu[0] - gpu[0]) > 1e-9), 0.002)
        up = vol.directions(64)
        up = up[up[:, 1] > 0.05]
        ground = np.c_[points[:, 0], np.full(len(points), -0.02), points[:, 2]]
        expected = np.zeros(len(ground))
        for ray in up:
            hit = np.zeros(len(ground), bool)
            for distance in distances:
                index = np.floor((ground + ray * distance - low) / vol.CELL).astype(int)
                ok = np.all((index >= 0) & (index < occupancy.shape), axis=1)
                found = np.zeros(len(ground), bool)
                found[ok] = occupancy[index[ok, 0], index[ok, 1], index[ok, 2]]
                hit |= found
            expected += hit * ray[1]
        result = gao.ground(ground, occupancy, low, vol.CELL, up, distances)
        self.assertLess(np.mean(np.abs(expected - result) > 1e-4), 0.002)


if __name__ == "__main__":
    unittest.main()
