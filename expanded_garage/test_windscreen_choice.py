"""Near exterior windscreen choice (fh4_pane): synthetic cabins, the wiper working zone, and the Xbox 360 cars of
.scratch/cayman-pane-check when their IR is on this machine."""
import unittest
from collections import defaultdict

import numpy as np

from . import fh4_pane, fh4_wiper
from .fh4_material_contract import surface_binding
from .fh4_model import Draw
from .test_wiper_fit import load, needs, snapshot

ORIGIN = np.array([0.0, 0.8, 0.0])
U = np.array([1.0, 0.0, 0.0])
V = np.array([0.0, 0.6, -0.5]) / np.linalg.norm([0.0, 0.6, 0.5])   # rising toward the back (-z)
N = np.cross(U, V)                    # out of the pane: up and forward


def at(u, v, h):
    return ORIGIN + u * U + v * V + h * N


def sheet(label, target, u, v, h, lod=0, transparent=False, cells=(12, 6), inward=False):
    """A pane-parallel sheet over u x v at height h, wound to face out (or in)."""
    us, vs = np.linspace(*u, cells[0] + 1), np.linspace(*v, cells[1] + 1)
    points = np.asarray([at(a, b, h) for b in vs for a in us], np.float32)
    row, faces = cells[0] + 1, []
    for j in range(cells[1]):
        for i in range(cells[0]):
            a = j * row + i
            faces += [(a, a + 1, a + row), (a + 1, a + row + 1, a + row)]
    faces = np.asarray(faces, np.uint32)
    normal = -N if inward else N
    if inward:
        faces = faces[:, ::-1]
    uv = np.zeros((len(points), 2), np.float32)
    return Draw(f"{label}_{lod}", lod, label, target, transparent, points,
                np.tile(np.float32(normal), (len(points), 1)), uv, uv, np.ascontiguousarray(faces), {})


def car(dash_h=0.005, cockpit_u=(-0.7, 0.7), cockpit_h=0.008, exterior_lod=1):
    """Exterior windscreen at its LOD `exterior_lod` (pane over a frit band at h 0), the cockpit's LOD0 pane and frit
    at `cockpit_h`, a dash whose top reaches `dash_h` under the lower band, cowl and roof meeting the outline."""
    g = {"cockpit": defaultdict(list), "exterior": defaultdict(list)}
    for lod in (exterior_lod, exterior_lod + 1):
        g["exterior"]["glassF"] += [
            sheet("window", "exterior_glass/gls_windsheild.materialbin", (-0.7, 0.7), (0.06, 0.8), 0.0, lod, True),
            sheet("black_glass", "wheelmaterials/paint_glossblack.materialbin", (-0.7, 0.7), (0.0, 0.06), 0.0, lod)]
    g["cockpit"]["glassF"] += [
        sheet("window", "interior_glass/gls_windsheild_interior.materialbin", cockpit_u, (0.06, 0.8), cockpit_h, 0, True),
        sheet("black_glass", "wheelmaterials/paint_glossblack.materialbin", cockpit_u, (0.0, 0.06), cockpit_h),
        # The frit's authored back side faces the cabin: no part of the outer surface.
        sheet("matte_colors", "exterior_misc/carpaint.materialbin", cockpit_u, (0.0, 0.06), cockpit_h - 0.001, inward=True)]
    if dash_h is not None:
        g["cockpit"]["interior"].append(
            sheet("plastic", "interior_plastic/plastic.materialbin", (-0.6, 0.6), (-0.04, 0.035), dash_h))
    g["exterior"]["body"] += [
        sheet("body", "exterior_misc/carpaint.materialbin", (-0.8, 0.8), (-0.2, -0.003), 0.012),
        sheet("body", "exterior_misc/carpaint.materialbin", (-0.8, 0.8), (0.803, 1.0), 0.012)]
    return g


class WindscreenChoiceTest(unittest.TestCase):
    def test_the_cockpit_pane_replaces_a_raised_lod1_the_cabin_stands_out_of(self):
        g = car()
        cockpit = snapshot({"cockpit": g["cockpit"]})
        far = [(d.lod, d.source_material, d.positions.tobytes()) for d in g["exterior"]["glassF"]]
        report = fh4_pane.choose_windscreen(g, "fm3")
        self.assertEqual((report["choice"], report["reason"]), ("cockpit", "cockpit-clears-cabin"))
        self.assertGreater(report["metrics"]["exterior"]["exceed_mm"], 4.9)
        self.assertLessEqual(report["metrics"]["cockpit"]["exceed_mm"], fh4_pane.EXCEED_MM)
        self.assertEqual(snapshot({"cockpit": g["cockpit"]}), cockpit)          # the cabin copy stays as it was
        draws = g["exterior"]["glassF"]
        self.assertEqual([(d.lod, d.source_material, d.positions.tobytes()) for d in draws if d.lod], far)  # LOD1+ kept
        near = [d for d in draws if d.lod == 0]
        self.assertEqual(sorted(d.source_material for d in near), ["black_glass", "window"])   # no back side
        window = next(d for d in near if d.source_material == "window")
        self.assertEqual(window.target_material, surface_binding("window", "exterior", "glassF").member)
        self.assertTrue(window.transparent)
        source = next(d for d in g["cockpit"]["glassF"] if d.source_material == "window")
        for field in ("positions", "normals", "uv0", "uv1", "indices"):                  # facing out, as authored
            np.testing.assert_array_equal(getattr(window, field), getattr(source, field))

    def test_a_cockpit_pane_covering_less_keeps_the_exterior(self):
        g = car(cockpit_u=(-0.6, 0.6))
        before = snapshot(g)
        report = fh4_pane.choose_windscreen(g, "fm4")
        self.assertEqual(report["choice"], "exterior")
        self.assertTrue(report["reason"].startswith("cockpit-covers-less"), report["reason"])
        self.assertEqual(snapshot(g), before)

    def test_a_cockpit_pane_the_cabin_also_stands_out_of_is_ambiguous(self):
        g = car(cockpit_h=-0.001)
        before = snapshot(g)
        report = fh4_pane.choose_windscreen(g, "fm4")
        self.assertEqual(report["choice"], "exterior")
        self.assertTrue(report["reason"].startswith("ambiguous"), report["reason"])
        self.assertEqual(snapshot(g), before)

    def test_a_double_sided_cockpit_pane_is_not_taken_outside(self):
        # AUD_8_R10_06: a glassF sheet wound both ways faces neither side (its summed normal was zero: NaN).
        g = car()
        g["cockpit"]["glassF"].append(sheet("window", "interior_glass/gls_windsheild_interior.materialbin",
                                            (-0.7, 0.7), (0.06, 0.8), 0.008, 0, True, inward=True))
        before = snapshot(g)
        report = fh4_pane.choose_windscreen(g, "fm4")
        self.assertEqual(report["choice"], "exterior")
        self.assertTrue(report["reason"].startswith("cockpit-pane-faces-in"), report["reason"])
        self.assertEqual(snapshot(g), before)

    def test_a_failure_while_measuring_keeps_the_exterior(self):
        g = car()
        before = snapshot(g)
        broken = fh4_pane.measure
        fh4_pane.measure = lambda *args: 1 / 0
        try:
            report = fh4_pane.choose_windscreen(g, "fm3")
        finally:
            fh4_pane.measure = broken
        self.assertEqual(report["choice"], "exterior")
        self.assertTrue(report["reason"].startswith("pane-error"), report["reason"])
        self.assertEqual(snapshot(g), before)

    def test_an_exterior_the_cabin_stays_under_is_left_alone(self):
        g = car(dash_h=-0.02)
        before = snapshot(g)
        self.assertEqual(fh4_pane.choose_windscreen(g, "fh1")["reason"], "exterior-clear")
        self.assertEqual(snapshot(g), before)

    def test_an_exterior_lod0_and_xbox_one_sources_are_not_measured(self):
        for g, game, reason in ((car(exterior_lod=0), "fm4", "exterior-lod0"), (car(), "fm7", "not-x360")):
            before = snapshot(g)
            self.assertEqual(fh4_pane.choose_windscreen(g, game)["reason"], reason)
            self.assertEqual(snapshot(g), before)

    def test_the_wiper_working_zone_is_the_transparent_pane(self):
        g = car()
        fh4_pane.choose_windscreen(g, "fm3")
        glass = fh4_wiper.Glass(fh4_wiper._glass(g), fh4_wiper._glass(g, zone=True))
        over_frit, over_pane = at(0.0, 0.03, 0.01), at(0.0, 0.4, 0.01)
        self.assertTrue(np.isfinite(glass.clearance(over_frit[None]))[0])   # the frit is still the outer surface
        self.assertFalse(glass.in_zone(over_frit[None])[0])                 # but no part of the working zone
        self.assertTrue(glass.in_zone(over_pane[None])[0])
        self.assertAlmostEqual(float(glass.lower_edge(np.array([0.0]))[0]), float(at(0.0, 0.06, 0.0) @ glass.up), places=3)
        self.assertTrue(glass.below_edge(over_frit[None])[0])               # the band below it parks the blades


class SourceWindscreenTest(unittest.TestCase):
    """Offline A/B of .scratch/cayman-pane-check: the cabin over the near windscreen, before and after."""

    def choose(self, name):
        g, game, _ = load(name)
        return fh4_pane.choose_windscreen(g, game)

    @needs("POR_CaymanS_06")
    def test_cayman_takes_its_cockpit_windscreen(self):
        report = self.choose("POR_CaymanS_06")
        self.assertEqual(report["choice"], "cockpit")
        self.assertGreater(report["metrics"]["exterior"]["exceed_mm"], 10.0)      # plastic over the LOD1 frit
        self.assertLessEqual(report["metrics"]["cockpit"]["exceed_mm"], fh4_pane.EXCEED_MM)
        self.assertEqual(report["copied"], {"window": 270, "black_glass": 146})

    @needs("POR_CaymanS_06")
    def test_cayman_wipers_fit_the_chosen_windscreen(self):
        # Fitted to the raised LOD1 the edge sank 7.4 mm into the near pane over 97 poses (wiper-dev poses97);
        # fitted to the pane drawn, it stays within PEN_MM..LIFT_MM of it, and the working zone is its pane.
        from . import fh4
        g, game, side = load("POR_CaymanS_06")
        self.assertEqual(fh4_pane.choose_windscreen(g, game)["choice"], "cockpit")
        fh4.lift_coplanar_frit(g)
        plan, report = fh4_wiper.plan_wipers(g, side, game)
        self.assertIsNotNone(plan, report)
        glass = fh4_wiper.Glass(fh4_wiper._glass(g), fh4_wiper._glass(g, zone=True))
        self.assertEqual(len(glass.zone.tris), 270)                      # the cockpit LOD0 pane, no frit
        for m in plan.mechanisms:
            stats = m.fit["stats"]
            self.assertGreaterEqual(stats["edge_mm"][0], -fh4_wiper.PEN_MM)
            self.assertLessEqual(stats["edge_mm"][2], fh4_wiper.LIFT_MM)
            self.assertGreaterEqual(stats["sweep_deg"], fh4_wiper.MIN_SWEEP_DEG)

    @needs("AUD_TT_07", "AST_Virage_12")
    def test_tt_and_virage_take_theirs(self):
        for name in ("AUD_TT_07", "AST_Virage_12"):
            report = self.choose(name)
            self.assertEqual(report["choice"], "cockpit", name)
            self.assertLess(report["metrics"]["cockpit"]["exceed_mm"], report["metrics"]["exterior"]["exceed_mm"] - 1)

    @needs("LAM_Gallardo_05", "LEX_CT200h_11")
    def test_gallardo_and_ct200h_keep_the_exterior(self):
        self.assertEqual(self.choose("LAM_Gallardo_05")["reason"], "exterior-clear")
        self.assertTrue(self.choose("LEX_CT200h_11")["reason"].startswith("ambiguous"))


if __name__ == "__main__":
    unittest.main()
