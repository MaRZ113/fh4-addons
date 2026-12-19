"""fixes18: lamp glass moved as one, inferred turn lamps, body lamp layers, partial needle poses, gauge diagnostics."""
import math
import os
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

import numpy as np

from . import fh4, fh4_geometry_guard, fh4_granny_animation, fh4_lamp_layers, fh4_lamp_lift, fh4_model, fh4_motion

GLASS = "exterior_glass/gls_colored.materialbin"


def draw(tris, material="detail_glass_red", target=GLASS, transparent=True, normals=None, lod=0, name="x"):
    """Every triangle with its own three vertices, normals its face normal unless given."""
    p = np.asarray(tris, np.float32).reshape(-1, 3)
    t = p.reshape(-1, 3, 3).astype(float)
    n = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
    n = np.repeat(n / np.linalg.norm(n, axis=1, keepdims=True), 3, axis=0) if normals is None else normals
    return fh4_model.Draw(name, lod, material, target, transparent, p, n.astype(np.float32), np.zeros((len(p), 2), np.float32),
                          np.zeros((len(p), 2), np.float32), np.arange(len(p), dtype=np.uint32).reshape(-1, 3), {})


def sheet(zs, x0=0.0, step=0.004, height=0.02):
    """A strip over x whose columns stand at depth zs (ribs), facing -Z (the rear), as separate triangles."""
    out = []
    for i, (a, b) in enumerate(zip(zs, zs[1:])):
        x, w = x0 + i * step, x0 + (i + 1) * step
        p, q, r, s = (x, 0, a), (w, 0, b), (w, height, b), (x, height, a)
        out += [(p, r, q), (p, s, r)]
    return np.array(out)


RIBS = [-2.0 - 0.004 * (i % 2) for i in range(21)]


def gaps(tris, y=0.0101, x0=0.001, x1=0.079, count=391):
    tris = np.asarray(tris, float)
    miss = 0
    for x in np.linspace(x0, x1, count):
        t = fh4_lamp_lift.ray_offsets(np.repeat([[x, y, -3.0]], len(tris), axis=0), np.array([0.0, 0.0, 1.0]), tris)
        miss += not np.isfinite(t).any()
    return miss


class LampLift(unittest.TestCase):
    def test_ribs_keep_their_surface(self):
        lens = draw(sheet(RIBS))
        with mock.patch.dict(os.environ, {"EXPANDED_GARAGE_LAMP_LIFT_MODE": "plain"}):
            torn = [[lens]]
            fh4.lift_lamp_glass(torn, 0.002)
        self.assertGreater(gaps(torn[0][0].positions[lens.indices]), 20)
        wall = draw(sheet([-2.001] * 21), "reflector", "mfr_emblems/m_002.materialbin", False)
        parts, report = [[lens]], []
        fh4.lift_lamp_glass(parts, 0.002, report, [wall, lens])
        shift = parts[0][0].positions.astype(float) - lens.positions
        self.assertLess(np.ptp(shift, axis=0).max(), 1e-6)
        self.assertEqual(gaps(parts[0][0].positions[lens.indices]), 0)
        self.assertEqual(report[0]["lod"], 0)

    def test_clearance_enough_means_no_move(self):
        parts = [[draw(sheet(RIBS))]]
        fh4.lift_lamp_glass(parts, 0.002, None, [draw(sheet([-1.9] * 21), "reflector", "m", False)])
        np.testing.assert_allclose(parts[0][0].positions, sheet(RIBS).reshape(-1, 3), atol=1e-7)

    def test_smooth_lens_keeps_the_plain_lift(self):
        parts = [[draw(sheet([-2.0] * 21))]]
        fh4.lift_lamp_glass(parts, 0.002)
        np.testing.assert_allclose(parts[0][0].positions[:, 2], -2.002, atol=1e-6)

    def test_layers_of_a_torn_lamp_keep_their_order(self):
        red, clear = draw(sheet(RIBS)), draw(sheet(np.array(RIBS) - 0.0008), "detail_glass_clear")
        parts = [[red], [clear]]
        fh4.lift_lamp_glass(parts, 0.002, None, [draw(sheet([-2.0005] * 21), "reflector", "m", False)])
        a, b = parts[0][0], parts[1][0]
        self.assertEqual(len(fh4_lamp_layers.crossings(a.positions[a.indices].astype(float),
                                                       b.positions[b.indices].astype(float))[0]), 0)
        np.testing.assert_allclose(a.positions - red.positions, (b.positions - clear.positions), atol=1e-6)

    def test_closed_shell_direction_is_not_noise(self):
        front, back = sheet([-2.0] * 5), sheet([-1.99] * 5)[:, ::-1]
        shell = draw(np.concatenate([front, back]))
        d = fh4_lamp_lift.outward(shell.positions.astype(float), shell.normals.astype(float), shell.indices)
        np.testing.assert_allclose(d, (0, 0, -1), atol=1e-6)

    def test_copy_goes_only_where_the_housing_lens_shows(self):
        copy = draw(sheet([-2.001] * 21))
        whole = draw(sheet([-2.0] * 21, -0.02, 0.006, 0.06) - (0, 0.02, 0))
        args = dict(reach=fh4.COINCIDENT_LENS_M, islands=True, near=0.0, lens_cover=True)
        self.assertIsNone(fh4.uncovered_lamp_glass(copy, [], under=[whole], **args))
        half = fh4.subset_draw(whole, whole.positions[whole.indices].mean(axis=1)[:, 0] < 0.04)
        left = fh4.uncovered_lamp_glass(copy, [], under=[half], **args)
        self.assertTrue(0 < len(left.indices) < len(copy.indices))
        both = np.concatenate([left.positions[left.indices], half.positions[half.indices]])
        self.assertEqual(gaps(both), 0)


class TurnSignals(unittest.TestCase):
    def grouped(self):
        out = []
        for sign in (-1, 1):
            x0 = 0.5 if sign > 0 else -0.58
            out.append(draw(sheet([-2.0] * 21, x0), "detail_glass_amber"))
            out.append(draw(sheet([-1.99] * 21, x0), "textured_reflector", "mfr_emblems/m_002.materialbin", False))
        return {"exterior": {"taillight": out}, "cockpit": {}}

    def test_inferred_keeps_the_reflector_by_default(self):
        grouped, report = self.grouped(), []
        before = list(grouped["exterior"]["taillight"])
        self.assertEqual(fh4.split_turn_lamps(grouped, "fm4", report), 0)
        self.assertEqual([id(d) for d in grouped["exterior"]["taillight"]], [id(d) for d in before])
        self.assertEqual({r["origin"] for r in report}, {"inferred"})
        self.assertFalse(any(r["bound"] for r in report))

    def test_strict_binding_records_its_rest_surface(self):
        grouped = self.grouped()
        with mock.patch.dict(os.environ, {"EXPANDED_GARAGE_TURN_INFERRED": "strict"}):
            self.assertEqual(fh4.split_turn_lamps(grouped, "fm4"), 80)
        signals = {d.signal.side: d.signal for d in grouped["exterior"]["taillight"] if d.signal}
        self.assertEqual((signals["left"].function, signals["right"].function), (21, 20))
        self.assertEqual(signals["left"].rest_label, "textured_reflector")
        self.assertEqual(signals["left"].rest_target, "mfr_emblems/m_002.materialbin")
        self.assertEqual(signals["left"].origin, "inferred")

    def test_reflector_beside_the_lens_is_not_seen_through_it(self):
        lens = sheet([-2.0] * 3).astype(float)
        points = np.array([[0.004, 0.01, -1.99], [0.02, 0.01, -1.99]])
        seen = fh4.seen_through(points, lens, np.repeat([[0.0, 0.0, -1.0]], 2, axis=0))
        self.assertEqual(seen.tolist(), [True, False])


class BodyLamp(unittest.TestCase):
    def test_pierced_lens_clears_by_the_least_step(self):
        lens = sheet([2.0] * 11, 0.5)[:, ::-1]
        # A textured reflector 5 mm behind whose ribs reach 0.1 mm through the lens.
        back = sheet([2.0001 if i % 2 else 1.995 for i in range(11)], 0.501)[:, ::-1]
        exterior = {"body": [draw(lens, "detail_glass_amber"),
                             draw(back, "textured_reflector", "mfr_emblems/m_002.materialbin", False)]}
        report = []
        fh4.separate_body_lamp_layers(exterior, report)
        self.assertEqual(report[0]["left_over"], 0)
        self.assertAlmostEqual(report[0]["lens_out_mm"], 0.25)
        a, b = exterior["body"]
        self.assertEqual(len(fh4_lamp_layers.crossings(a.positions[a.indices].astype(float),
                                                       b.positions[b.indices].astype(float))[0]), 0)


def needle(angle, keep=slice(None)):
    """A tapered needle turning in the XY plane about the origin, with points along its length."""
    out = []
    for x, w in ((-0.008, 0.003), (-0.004, 0.0028), (0.004, 0.002), (0.015, 0.0016), (0.03, 0.001), (0.042, 0.0004)):
        out += [(x, w, 0.0), (x, -w, 0.0), (x, w, 0.001), (x, -w, 0.001)]
    p = np.array(out)[keep]
    c, s = math.cos(angle), math.sin(angle)
    return p @ np.array([[c, s, 0], [-s, c, 0], [0, 0, 1.0]])


def pose(points):
    return SimpleNamespace(source_material="gauge_needle", lod=0, positions=points, origin={},
                           indices=np.arange(len(points) // 3 * 3).reshape(-1, 3))


class PartialNeedle(unittest.TestCase):
    def test_pose_without_a_tail(self):
        cockpit = {"speed_min": [pose(needle(0))], "speed_mid": [pose(needle(1.5, slice(8, None)))],
                   "speed_max": [pose(needle(3.0))]}
        pivot, keys, report = fh4_motion.partial_needle_pose(cockpit, "speed")
        np.testing.assert_allclose(pivot[:2], (0, 0), atol=2e-5)
        self.assertAlmostEqual(report["mid_degrees"], math.degrees(1.5), places=1)
        self.assertAlmostEqual(report["sweep_degrees"], math.degrees(3.0), places=1)
        self.assertEqual(report["pose_points"], [24, 16, 24])

    def test_symmetric_needle_is_refused(self):
        bar = np.array([(x, y, z) for x in (-0.03, -0.015, 0.0, 0.015, 0.03) for y in (-0.002, 0.002) for z in (0, 0.001)])
        c, s = math.cos(1), math.sin(1)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            fh4_motion.partial_rotation(bar, bar @ np.array([[c, s, 0], [-s, c, 0], [0, 0, 1.0]]), (0, 0, 1.0))


class GaugeDiagnostics(unittest.TestCase):
    GAUGES = [{"input": "boost", "input_min": -14.7, "input_max": 20.0}, {"input": "fuel", "input_max": 1.0},
              {"input": "speed", "input_max": 160.0}, {"input": "tach", "input_max": 8.0}]

    def test_input_swap_changes_names_and_ranges_only(self):
        a = fh4_granny_animation.gauge_graph(self.GAUGES, "boost")
        b = fh4_granny_animation.gauge_graph(self.GAUGES, "boost", ("speed", "tach"))
        changed = {i // 4 * 4 for i in range(len(a)) if a[i] != b[i]}
        record = fh4_granny_animation.gauge_template("boost")[1]["parameters"]
        ranges = {record[n]["max_value"] for n in ("speed", "tach")} | {o for n in ("speed", "tach") for o in record[n]["a_value"]}
        names = {a.index(b"speed\0\0\0tach\0") + i for i in (0, 4, 8, 12)}
        self.assertEqual(changed - {40}, ranges | names)

    def test_baked_needle_turns_and_stops(self):
        d = draw(needle(0)[:24].reshape(-1, 3, 3), "gauge_needle", "x", False, normals=np.tile([0, 0, 1.0], (24, 1)))
        cockpit = {"speed_min": [d]}
        row = ("speed", "Speed", "speedometer", "boneSpeed", "speed", (0.0, 0.0, 0.0), [], {"axis": [0, 0, 1.0]})
        with mock.patch.dict(os.environ, {"EXPANDED_GARAGE_GAUGE_BAKE": "speed:90"}):
            out, = fh4_motion.bake_gauges(cockpit, [row], {})
        np.testing.assert_allclose(cockpit["speed_min"][0].positions, needle(math.pi / 2), atol=1e-6)
        self.assertEqual(sum(x.name.endswith("|marker") for x in cockpit["speed_min"]), 2)
        self.assertLess(abs(out[6][-1][1][2]), 1e-3)


if __name__ == "__main__":
    unittest.main()
