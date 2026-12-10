import unittest

import numpy as np

from . import fh4, fh4_wiper
from .fh4_model import Draw


def box(label, low, high, lod=0):
    """Closed box draw from `low` to `high` (12 triangles)."""
    (x0, y0, z0), (x1, y1, z1) = low, high
    p = np.array([[x, y, z] for x in (x0, x1) for y in (y0, y1) for z in (z0, z1)], np.float32)
    faces = [(0, 1, 3), (0, 3, 2), (4, 6, 7), (4, 7, 5), (0, 4, 5), (0, 5, 1),
             (2, 3, 7), (2, 7, 6), (0, 2, 6), (0, 6, 4), (1, 5, 7), (1, 7, 3)]
    uv = np.zeros((8, 2), np.float32)
    return Draw(label, lod, label, "x", False, p, np.tile(np.float32([0, 1, 0]), (8, 1)), uv, uv,
                np.array(faces, np.uint32), {})


def sheet(label, z, lod=0, size=1.2):
    p = np.array([[-size, 0.8, z], [size, 0.8, z], [size, 1.4, z + 0.5], [-size, 1.4, z + 0.5]], np.float32)
    uv = np.zeros((4, 2), np.float32)
    return Draw(label, lod, label, "x", True, p, np.tile(np.float32([0, 1, 0]), (4, 1)), uv, uv,
                np.array([[0, 1, 2], [0, 2, 3]], np.uint32), {})


class WiperIslandTest(unittest.TestCase):
    def test_frame_segments_along_the_blade_join_it_and_housings_do_not(self):
        # Windscreen from y 0.8 rising backwards; a 0.5 m blade lying on its foot, an arm to the pivot at x 0.1,
        # a 0.1 m frame segment beside the blade's middle, and a 0.06 m spindle housing beyond the pivot end.
        rubber = box("rubber_trim", (-0.45, 0.80, 0.70), (0.05, 0.81, 0.71))
        arm = box("matte_black", (-0.40, 0.81, 0.69), (0.10, 0.83, 0.70))
        frame = box("matte_colors", (-0.25, 0.81, 0.71), (-0.15, 0.82, 0.72))
        housing = box("matte_colors", (0.14, 0.79, 0.68), (0.20, 0.82, 0.71))
        grouped = {"exterior": {"glassf": [sheet("glass", 0.70)]},
                   "cockpit": {"a_pillar": [rubber, arm, frame, housing]}}
        wipers, _, reason = fh4_wiper.find_wipers(grouped)
        self.assertIsNone(reason)
        self.assertEqual(len(wipers), 1)
        joined = [i["triangles"].reshape(-1, 3).mean(0)[0] for i in wipers[0]["islands"]]
        self.assertTrue(any(abs(x + 0.20) < 1e-3 for x in joined), joined)       # frame segment
        self.assertFalse(any(abs(x - 0.17) < 1e-3 for x in joined), joined)      # housing stays


class BodyShellTest(unittest.TestCase):
    def test_only_triangles_on_the_body_leave_the_cabin_part(self):
        body = box("rubber_trim", (0, 0, 0), (0.2, 0.2, 0.2))
        on_body = box("rubber_trim", (0.0003, 0, 0), (0.2003, 0.2, 0.2))   # 0.3 mm off: the FM4 cabin copy
        own = box("plastic", (1, 1, 1), (1.2, 1.2, 1.2))
        shell, rest = fh4.body_shell_split([on_body, own], [body])
        self.assertEqual(sum(len(d.indices) for d in shell), 12)
        self.assertEqual(sum(len(d.indices) for d in rest), 12)
        self.assertEqual({d.source_material for d in rest}, {"plastic"})

    def test_a_busy_cell_does_not_hide_a_cabin_copy(self):
        # POR_CaymanS_06 cowl (wp01): another exterior face shared the 2 mm cell and 28 white matte_colors
        # triangles stayed on both passes (.scratch/fh4-cayman-autoshow-audit).
        body = box("matte_colors", (0, 0, 0), (0.2, 0.2, 0.2))
        fin = box("body", (0.05, 0.1999, 0.05), (0.15, 0.3, 0.0502))           # crosses the top face edge-on
        copy = box("matte_colors", (0.0002, 0.0002, 0), (0.2002, 0.2002, 0.2))
        shell, rest = fh4.body_shell_split([copy], [fin, body])
        self.assertEqual(sum(len(d.indices) for d in shell), 12)

    def test_a_frit_triangulated_otherwise_and_its_backside(self):
        # glassFint repeats glassF's outward frit with other triangles (156 crossing pairs on the Cayman); its
        # authored backside (FM3 matte_colors) faces the other way and stays in the cabin.
        def frit(offset, cells, flip=False):
            u = np.linspace(-0.5, 0.5, cells + 1)
            p = np.array([[x, 0.8 + offset, z] for z in u for x in u], np.float32)
            faces = []
            for r in range(cells):
                for c in range(cells):
                    a, b, d, e = r * (cells + 1) + c, r * (cells + 1) + c + 1, (r + 1) * (cells + 1) + c, (r + 1) * (cells + 1) + c + 1
                    faces += [(a, d, b), (b, d, e)] if (r + c) % 2 else [(a, d, e), (a, e, b)]
            faces = np.array(faces, np.uint32)
            if flip:
                faces = faces[:, [0, 2, 1]]
            uv = np.zeros((len(p), 2), np.float32)
            return Draw("black_glass", 0, "black_glass", "x", False, p, np.tile(np.float32([0, 1, 0]), (len(p), 1)),
                        uv, uv, faces, {})
        outer = frit(0.0, 3)
        same, back = frit(0.0003, 4), frit(0.0006, 4, flip=True)
        shell, rest = fh4.body_shell_split([same, back], [outer])
        self.assertEqual(sum(len(d.indices) for d in shell), len(same.indices))
        self.assertEqual(sum(len(d.indices) for d in rest), len(back.indices))
        # Pane models: the cabin frit's outward side up to WINDOW_FRIT_REACH_M off the exterior frit (FM3 Cayman
        # glassFint: P90 11 mm), against the exterior's own frit only; other materials nearby do not count.
        far, far_back = frit(0.008, 4), frit(0.009, 4, flip=True)
        import dataclasses
        crowd = dataclasses.replace(frit(0.010, 2, flip=True), source_material="body")
        shell, rest = fh4.body_shell_split([far, far_back], [outer, crowd], window=True)
        self.assertEqual(sum(len(d.indices) for d in shell), len(far.indices))
        self.assertEqual(sum(len(d.indices) for d in rest), len(far_back.indices))

if __name__ == "__main__":
    unittest.main()
