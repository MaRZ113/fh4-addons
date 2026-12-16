"""Front wiper plan, fit and cut (fh4_wiper): synthetic layouts, and the Xbox 360 cars of
.scratch/wiper-fit-review when their IR is on this machine."""
import json
import math
import os
import unittest
from collections import defaultdict
from pathlib import Path

import numpy as np

from . import fh4_wiper
from .fh4_model import Draw

# The windscreen: a plane rising backwards from its lower edge at y 0.8 (u across, v up the pane, h out of it).
ORIGIN = np.array([0.0, 0.8, 0.0])
U = np.array([1.0, 0.0, 0.0])
V = np.array([0.0, 0.6, 0.5]) / np.linalg.norm([0.0, 0.6, 0.5])
N = np.cross(V, U)                    # out of the pane (y up)


def at(u, v, h):
    return ORIGIN + u * U + v * V + h * N


def draw(label, points, faces, lod=0, transparent=False):
    points = np.asarray(points, np.float32)
    uv = np.zeros((len(points), 2), np.float32)
    return Draw(label, lod, label, "x", transparent, points, np.tile(np.float32(N), (len(points), 1)), uv, uv,
                np.asarray(faces, np.uint32), {})


def box(label, low, high, lod=0, offset=0.0):
    """Closed box in pane coordinates (u, v, h) from `low` to `high`."""
    (u0, v0, h0), (u1, v1, h1) = low, high
    corners = [at(u, v, h + offset) for u in (u0, u1) for v in (v0, v1) for h in (h0, h1)]
    faces = [(0, 1, 3), (0, 3, 2), (4, 6, 7), (4, 7, 5), (0, 4, 5), (0, 5, 1),
             (2, 3, 7), (2, 7, 6), (0, 2, 6), (0, 6, 4), (1, 5, 7), (1, 7, 3)]
    return draw(label, corners, faces, lod)


def pane(width=0.7, height=0.8, cells=(14, 8)):
    us, vs = np.linspace(-width, width, cells[0] + 1), np.linspace(0, height, cells[1] + 1)
    points = [at(u, v, 0) for v in vs for u in us]
    faces = []
    row = cells[0] + 1
    for j in range(cells[1]):
        for i in range(cells[0]):
            a = j * row + i
            faces += [(a, a + 1, a + row + 1), (a, a + row + 1, a + row)]
    return draw("glass", points, faces, transparent=True)


def wiper(pivot_u, direction=1.0, blade=0.5, lod=0, offset=0.0, rubber="rubber_trim"):
    """Pivot cap, arm and blade of one wiper parked along the pane's lower edge, pointing `direction` along u."""
    d = direction
    lo, hi = sorted((pivot_u - 0.015 * d, pivot_u + 0.32 * d))
    b0, b1 = sorted((pivot_u + 0.05 * d, pivot_u + (0.05 + blade) * d))
    c0, c1 = sorted((pivot_u - 0.015, pivot_u + 0.015))
    return [box("matte_black", (c0, 0.015, 0.008), (c1, 0.045, 0.03), lod, offset),      # pivot cap
            box("matte_black", (lo, 0.026, 0.011), (hi, 0.04, 0.02), lod, offset),        # arm, on the blade
            box(rubber, (b0, 0.03, 0.001), (b1, 0.038, 0.011), lod, offset)]              # blade, 1 mm off


def grouped_of(cockpit=(), exterior=(), interior=()):
    g = {"cockpit": defaultdict(list), "exterior": defaultdict(list)}
    g["exterior"]["glassf"].append(pane())
    g["cockpit"]["a_pillar"] += list(cockpit)
    g["cockpit"]["interior"] += list(interior)
    g["exterior"]["body"] += list(exterior)
    return g


def snapshot(g):
    return {(k, p): [(d.positions.tobytes(), d.indices.tobytes()) for d in ds] for k in g for p, ds in g[k].items()}


class WiperPlanTest(unittest.TestCase):
    def rig(self, g, side="L", game="fm4"):
        return fh4_wiper.rig_wipers(g, side, "EG_TEST", source_game=game)

    def test_tandem_with_copies_far_lods_and_interior_left_alone(self):
        near = wiper(-0.6) + wiper(-0.05)
        copies = wiper(-0.6, offset=0.0007) + wiper(-0.05, offset=0.0007)
        far = [box("matte_black", (-0.6, 0.026, 0.011), (-0.28, 0.04, 0.02), lod=1),
               box("matte_black", (-0.05, 0.026, 0.011), (0.27, 0.04, 0.02), lod=1)]
        # Defroster trim behind the glass under the arm (ACU_TSX_10: 18 triangles of `plastic`, 16 mm behind).
        trim = box("plastic", (-0.62, 0.02, -0.03), (-0.2, 0.05, -0.016))
        cowl = box("plastic2", (-0.7, -0.08, -0.02), (0.7, -0.03, 0.0))      # the cowl panel runs the width
        g = grouped_of(near, copies + far + [cowl], [trim])
        rigs, report = self.rig(g)
        self.assertEqual(report.get("layout"), "tandem", report)
        self.assertEqual(sorted(rigs), ["wiperl", "wiperr"])
        for rig in rigs.values():
            self.assertGreaterEqual(math.degrees(rig["sweep"]), fh4_wiper.MIN_SWEEP_DEG)
            self.assertEqual(rig["source_kind"], "cockpit")
            self.assertEqual({d.lod for d in rig["draws"]}, {0, 1})
            self.assertEqual(len(rig["keys"]), fh4_wiper.CLIP_STEPS + 1)
        # Everything of the near wipers moved, their exterior copies left, nothing doubled; trim and cowl stay.
        self.assertEqual(g["cockpit"]["a_pillar"], [])
        self.assertEqual(sum(len(d.indices) for d in g["exterior"]["body"]), 12)
        self.assertEqual(sum(len(d.indices) for d in g["cockpit"]["interior"]), 12)
        moved = sum(len(d.indices) for r in rigs.values() for d in r["draws"])
        self.assertEqual(moved, 12 * (len(near) + len(far)))
        # The first key is the parked pose.
        for rig in rigs.values():
            self.assertTrue(np.allclose(np.abs(rig["keys"][0][1]), (0, 0, 0, 1), atol=1e-9))

    def test_single_blade(self):
        g = grouped_of(wiper(-0.1, blade=0.75))
        rigs, report = self.rig(g)
        self.assertEqual(report.get("layout"), "single", report)
        self.assertEqual(list(rigs), ["wiperl"])

    def test_opposed_blades_sweep_the_other_way(self):
        g = grouped_of(wiper(-0.65, 1.0) + wiper(0.65, -1.0))
        rigs, report = self.rig(g)
        self.assertEqual(report.get("layout"), "opposed", report)
        # Each blade's outer end rises: the two arms turn in opposite senses about the glass normal.
        senses = [np.sign(np.dot(rig["axis"], N)) for _, rig in sorted(rigs.items())]
        self.assertEqual(senses[0], -senses[1])

    def test_a_short_lone_blade_is_not_a_single_layout(self):
        g = grouped_of(wiper(-0.6, blade=0.35))
        before = snapshot(g)
        rigs, report = self.rig(g)
        self.assertEqual(rigs, {})
        self.assertEqual(report["refusal"], "single-short-blade")
        self.assertEqual(snapshot(g), before)

    def test_three_blade_candidates_leave_every_wiper_parked(self):
        g = grouped_of(wiper(-0.65, blade=0.3) + wiper(-0.2, blade=0.3) + wiper(0.25, blade=0.3))
        before = snapshot(g)
        rigs, report = self.rig(g)
        self.assertEqual((rigs, report["refusal"]), ({}, "too-many-blades"))
        self.assertEqual(snapshot(g), before)

    def test_copies_that_disagree_refuse_the_whole_plan(self):
        # The exterior copy lacks the arm: cutting the cockpit copy would leave a parked arm drawn outside.
        g = grouped_of(wiper(-0.6) + wiper(-0.05), wiper(-0.6, offset=0.0007)[::2] + wiper(-0.05, offset=0.0007))
        before = snapshot(g)
        rigs, report = self.rig(g)
        self.assertEqual(rigs, {})
        self.assertIn(report["refusal"], ("copy-mismatch", "views-disagree"))
        self.assertEqual(snapshot(g), before)

    def test_a_curved_pane_lifts_the_blade_and_ends_the_sweep(self):
        # A pane rippled 30 mm across the blade's sweep above its parking band: no straight blade lies on it;
        # refused, untouched.
        g = grouped_of(wiper(-0.6) + wiper(-0.05))
        g["exterior"]["glassf"][0] = glass = pane(cells=(56, 32))
        p = glass.positions.astype(np.float64)
        v = (p - ORIGIN) @ V
        bulge = 0.015 * (1 - np.cos((p - ORIGIN) @ U * 25)) * np.clip((v - 0.06) / 0.1, 0, 1)
        g["exterior"]["glassf"][0] = Draw(glass.name, 0, glass.source_material, glass.target_material, True,
                                         np.float32(p + np.outer(bulge, N)), glass.normals, glass.uv0, glass.uv1,
                                         glass.indices, {})
        before = snapshot(g)
        rigs, report = self.rig(g)
        self.assertEqual(rigs, {})
        self.assertEqual(report["refusal"], "sweep-too-short")
        self.assertEqual(snapshot(g), before)

    def test_xbox_one_sources_are_not_touched(self):
        g = grouped_of(wiper(-0.6) + wiper(-0.05))
        rigs, report = self.rig(g, game="fm7")
        self.assertEqual((rigs, report["refusal"]), ({}, "not-x360"))

    def test_ramps_follow_the_edge_and_the_clip_phase(self):
        g = grouped_of(wiper(-0.6) + wiper(-0.05))
        rigs, _ = self.rig(g)
        rig = rigs["wiperl"]
        # Texels on the pane: one the parked edge already covers, one the arm reaches half way.
        pivot, axis, edge = np.asarray(rig["pivot"]), np.asarray(rig["axis"]), np.asarray(rig["edge"])
        from scipy.spatial.transform import Rotation
        half = Rotation.from_rotvec(axis * rig["sweep"] / 2).apply(edge[len(edge) // 2] - pivot) + pivot
        grid = np.array([[edge[len(edge) // 2], half]])
        ramps = fh4_wiper.sweep_ramps(grid, np.ones((1, 2), bool), {"wiperl": rig})
        self.assertAlmostEqual(float(ramps[0, 0, rig["channel"]]), 0.0, places=3)
        self.assertAlmostEqual(float(ramps[0, 1, rig["channel"]]), 0.5, places=2)

    def test_pitched_tracks_use_native_granny_lookup_order(self):
        from .fh4_granny_animation import animation_clip, verify_clip_tracks
        rigs, _ = self.rig(grouped_of(wiper(-0.6) + wiper(-0.05)))
        for rig in rigs.values():
            rig.update(blade_model="blade", joint=rig["blade_centre"], blade_keys=rig["keys"])
        tracks, scalars = fh4_wiper.clip(rigs)
        blob = animation_clip("wiperFront", *tracks[0], tracks=tracks[1:], scalars=scalars,
                              duration=fh4_wiper.WIPER_CLIP_SECONDS)
        actual = verify_clip_tracks(blob, "wiperFront", cycle=True)
        self.assertEqual([name for name, _ in actual],
                         ["boneWiperBladeL", "boneWiperBladeR", "boneWiperL", "boneWiperR"])

    def test_clip_carries_every_arm_and_the_scalar(self):
        g = grouped_of(wiper(-0.6) + wiper(-0.05))
        rigs, _ = self.rig(g)
        tracks, scalars = fh4_wiper.clip(rigs)
        bones = [t[0] for t in tracks]
        self.assertIn("boneWiperL", bones)
        self.assertIn("boneWiperR", bones)
        self.assertEqual(scalars[0][1], fh4_wiper.WIPER_TRACK_KEY)
        for bone, pivot, keys in tracks:
            self.assertEqual(keys[0][1], keys[-1][1])                     # out and back
            self.assertNotEqual(keys[0][1], keys[len(keys) // 2][1])


# The Xbox 360 cars measured in .scratch/wiper-fit-review (IR on this machine only).
REPO = Path(__file__).resolve().parents[1]
SOURCES = [Path(os.environ.get("EXPANDED_GARAGE_WIPER_SOURCES", r"C:\Forza_Research")), REPO]


def source_ir(name):
    for root in SOURCES:
        for game in ("fm2", "fm3", "fm4", "fh1"):
            for ir in (root / ".scratch/waves" / game / name / "ir", root / ".scratch/waves" / game / name / "work/ir"):
                if (ir / "vehicle.json").is_file():
                    return ir
        if name == "POR_CaymanS_06":
            ir = root / "FM3_Cayman_Pilot/output/fleet11-regression-local/work/ir"
            if (ir / "vehicle.json").is_file():
                return ir
    return None


def load(name):
    from . import fh4
    ir = source_ir(name)
    data = json.loads((ir / "vehicle.json").read_bytes())
    game = data["vehicle"]["source_game"]
    g = {"cockpit": defaultdict(list), "exterior": defaultdict(list)}
    for model in data["sections"]["geometry"]["data"]["models"]:
        if model["role"] == "cockpit" or model["role"].startswith("exterior"):
            for key, d in fh4.load_draws(ir, model, source_game=game):
                g[model["role"].split("-")[0]][key.casefold()].append(d)
    return g, game, fh4.driver_side_from(g)


def needs(*names):
    return unittest.skipUnless(all(source_ir(n) for n in names), "source IR not on this machine")


class SourceCarTest(unittest.TestCase):
    def plan(self, name):
        g, game, side = load(name)
        before = snapshot(g)
        plan, report = fh4_wiper.plan_wipers(g, side, game)
        self.assertEqual(snapshot(g), before)          # planning changes nothing
        return g, plan, report

    def assert_clean(self, plan):
        for m in plan.mechanisms:
            # Only the a_pillar wiper parts: no interior trim (ACU_TSX_10 18, AST_Virage_12 36/42 triangles before).
            self.assertEqual({(i.kind, i.key) for i in m.islands}, {("cockpit", "a_pillar")})
            self.assertEqual(len(m.copies), len(m.islands))
            stats = m.fit["stats"]
            self.assertGreaterEqual(stats["edge_mm"][0], -fh4_wiper.PEN_MM)
            self.assertLessEqual(stats["edge_mm"][2], fh4_wiper.LIFT_MM)

    @needs("ACU_TSX_10")
    def test_tsx_tandem_without_interior_parts(self):
        _, plan, report = self.plan("ACU_TSX_10")
        self.assertIsNotNone(plan, report)
        self.assertEqual(plan.layout, "tandem")
        self.assert_clean(plan)

    @needs("AST_Virage_12")
    def test_virage_tandem_without_interior_parts(self):
        _, plan, report = self.plan("AST_Virage_12")
        self.assertIsNotNone(plan, report)
        self.assertEqual(plan.layout, "tandem")
        self.assert_clean(plan)

    @needs("POR_CaymanS_06")
    def test_cayman_edges_stay_on_the_glass(self):
        # tilt.py: a fixed axis took the edge 26.5 mm into the glass; the fit keeps it within PEN_MM..LIFT_MM.
        g, plan, report = self.plan("POR_CaymanS_06")
        self.assertIsNotNone(plan, report)
        self.assert_clean(plan)
        driver = plan.mechanisms[0]
        self.assertGreaterEqual(driver.fit["stats"]["sweep_deg"], 80)
        self.assertTrue(all(m.far for m in plan.mechanisms))           # LOD1-3 arms and blades sweep too
        moving = [i for m in plan.mechanisms for i in m.islands]
        rigs = fh4_wiper.apply_plan(g, plan)
        self.assertTrue(any(r["blade_model"] for r in rigs.values()))
        # No copy of a moving part stays parked in either view (the blades swept over parked twins before).
        for kind in ("cockpit", "exterior"):
            rest = [fh4_wiper._describe(i, None) for i in fh4_wiper.view_islands(g, kind, 0)
                    if not i.key.startswith("wiper")]
            self.assertEqual(fh4_wiper._match_copies(moving, rest), {}, kind)

    @needs("LAM_Gallardo_05")
    def test_gallardo_is_refused_before_cutting(self):
        # Its left wiper hangs on two parallel rods with their own pivots: no single turn moves it.
        g, plan, report = self.plan("LAM_Gallardo_05")
        self.assertIsNone(plan)
        self.assertEqual(report["refusal"], "linkage")

    @needs("ACU_42_NSX_02")
    def test_nsx_finds_both_blades_without_reporting_a_single_one(self):
        _, plan, report = self.plan("ACU_42_NSX_02")
        self.assertIsNone(plan)
        self.assertNotIn(report["refusal"], ("single-short-blade", "no-blade"))

    @needs("ACU_RLAspec_06")
    def test_rl_one_island_wipers_without_rubber_are_found(self):
        g, game, _ = load("ACU_RLAspec_06")
        glass = fh4_wiper.Glass(fh4_wiper._glass(g))
        islands = [i for i in fh4_wiper.view_islands(g, "exterior", 0) if fh4_wiper._candidate(i, glass)]
        mechanisms = fh4_wiper.view_mechanisms(islands, glass)
        self.assertEqual(len(mechanisms), 2)
        self.assertFalse(any(m.blade.rubber for m in mechanisms))
        for m in mechanisms:
            fh4_wiper._pivot(m, glass)                                  # the box end, not ambiguous


if __name__ == "__main__":
    unittest.main()
