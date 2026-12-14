"""The wiper ramp cache (fh4_dirt.members): a warm entry equals a cold computation whatever input changed.

.scratch/fleet05-review/cache.py: on 6ea5d6b the ramps read the wiper parts' positions while the key did not, and a
warm run returned another car's ramps (2648 of 16384 bytes differed). The ramps now follow each rig's fitted edge;
every value they read must be part of the key."""
import os
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

from . import fh4_dirt
from .fh4_model import Draw


def pane(lift=0.0, uv1=0.0, split=False):
    u, v = np.meshgrid(np.linspace(-0.7, 0.7, 8), np.linspace(0.0, 0.8, 5))
    points = np.c_[u.ravel(), 0.8 + 0.6 * v.ravel(), -0.5 * v.ravel() + lift * v.ravel() ** 2].astype(np.float32)
    faces = []
    for j in range(4):
        for i in range(7):
            a = j * 8 + i
            faces += [(a, a + 1, a + 9), (a, a + 9, a + 8)] if not split else [(a, a + 1, a + 8), (a + 1, a + 9, a + 8)]
    normals = np.tile(np.float32([0, 0.64, 0.77]), (len(points), 1))
    uv = np.zeros((len(points), 2), np.float32)
    detail = np.c_[points[:, 0] * 2.0 + uv1, points[:, 1] * 2.0].astype(np.float32)
    return Draw("window", 0, "window", "x", True, points, normals, uv, detail, np.asarray(faces, np.uint32), {})


def rig(**change):
    edge = [(x, 0.83, -0.02) for x in np.linspace(-0.55, -0.05, 6)]
    base = {"pivot": (-0.6, 0.8, 0.0), "axis": [0.0, 0.64, 0.77], "sweep": 1.4, "reach": (0.05, 0.6), "channel": 0,
            "edge": edge, "keys": [(0.0, (0.0, 0.0, 0.0, 1.0)), (1.0, (0.0, 0.0, 0.0, 1.0))], "blade_keys": None}
    base.update(change)
    return {"wiperl": base}


class WiperRampCacheTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        wiper_rgba = fh4_dirt.wiper_rgba
        for patcher in (patch.object(fh4_dirt, "_encode", lambda rgba, *a: b"" if rgba is None else rgba.tobytes()),
                        patch.object(fh4_dirt, "splatter_rgba", lambda *a: None),
                        patch.object(fh4_dirt, "wiper_rgba", lambda *a, **k: wiper_rgba(*a, **k, size=64)),
                        patch.dict(os.environ, {"EXPANDED_GARAGE_DIRT": "on"})):
            patcher.start()
            self.addCleanup(patcher.stop)

    def ramps(self, cache, windscreen, rigs, side="L"):
        with patch.dict(os.environ, {"EXPANDED_GARAGE_CACHE": cache}):
            return fh4_dirt.members([], [windscreen], [], side, wipers=rigs)[fh4_dirt.WIPER]

    def test_warm_equals_cold_after_any_input_changes(self):
        warm = self.folder.name
        base = self.ramps(warm, pane(), rig())
        self.assertEqual(base, self.ramps("off", pane(), rig()))
        edge = [(x, 0.86, -0.05) for x in np.linspace(-0.55, 0.1, 6)]
        variants = {
            "edge": (pane(), rig(edge=edge)), "pivot": (pane(), rig(pivot=(-0.5, 0.8, 0.0))),
            "axis": (pane(), rig(axis=[0.0, 0.7, 0.71])), "sweep": (pane(), rig(sweep=0.9)),
            "reach": (pane(), rig(reach=(0.05, 0.4))), "channel": (pane(), rig(channel=1)),
            "arm keys": (pane(), rig(keys=[(0.0, (0.0, 0.0, 0.0, 1.0)), (1.0, (0.0, 0.0, 0.1, 0.995))])),
            "pane positions": (pane(lift=0.2), rig()), "pane uv1": (pane(uv1=0.3), rig()),
            "pane triangles": (pane(split=True), rig()),
        }
        changed = []
        for name, (windscreen, rigs) in variants.items():
            hot = self.ramps(warm, windscreen, rigs)
            self.assertEqual(hot, self.ramps("off", windscreen, rigs), name)    # never a stale entry
            if hot != base:
                changed.append(name)
        # The inputs the ramps are drawn from do change them (the test sees what it guards).
        for name in ("edge", "pivot", "axis", "sweep", "channel", "pane positions"):
            self.assertIn(name, changed)
        self.assertEqual(self.ramps(warm, pane(), rig(), side="R"), self.ramps("off", pane(), rig(), side="R"))


if __name__ == "__main__":
    unittest.main()
