"""Turn-lamp sides, boost and fuel needles, unshaded needles, EV and ForzaVista sound (codex/x360-gauges-sound)."""

import math
import os
import struct
import unittest
from unittest import mock

import numpy as np

from . import fh4, fh4_audio, fh4_model, fh4_motion, fh4_vertex_ao
from .fh4_granny_animation import gauge_graph, gauge_template
from .fh4_model import Draw


def panel(label, x, *, target=fh4_model.LAMP_MATERIAL, transparent=False, size=0.02, normal_x=0.0):
    """A small square in the plane x = `x` (or a flat one facing -z when normal_x is 0) at y, z in [0, size]."""
    if normal_x:
        positions = np.array([[x, 0, 0], [x, size, 0], [x, size, size], [x, 0, size]], np.float32)
        normals = np.tile(np.float32([normal_x, 0, 0]), (4, 1))
    else:
        positions = np.array([[x, 0, 0], [x + size, 0, 0], [x + size, size, 0], [x, size, 0]], np.float32)
        normals = np.tile(np.float32([0, 0, -1]), (4, 1))
    uv = np.zeros((4, 2), np.float32)
    return Draw(label, 0, label, target, transparent, positions, normals, uv, uv,
                np.array([[0, 1, 2], [0, 2, 3]], np.uint32), {})


def merged(*draws):
    """One draw holding the triangles of `draws` (same label and target as the first)."""
    first = draws[0]
    positions = np.concatenate([d.positions for d in draws])
    offsets = np.cumsum([0] + [len(d.positions) for d in draws[:-1]])
    indices = np.concatenate([d.indices + o for d, o in zip(draws, offsets)]).astype(np.uint32)
    return Draw(first.name, 0, first.source_material, first.target_material, first.transparent, positions,
                np.concatenate([d.normals for d in draws]), np.zeros((len(positions), 2), np.float32),
                np.zeros((len(positions), 2), np.float32), indices, {})


class TurnLamps(unittest.TestCase):
    def test_turn_technique_splits_by_side_and_keeps_the_centre(self):
        lamp = merged(panel("turn_light", -0.5), panel("turn_light", 0.5), panel("turn_light", -0.01))
        grouped = {"exterior": {"body": [lamp]}, "cockpit": {}}
        self.assertGreater(fh4.split_turn_lamps(grouped, "fm4"), 0)
        labels = sorted(d.source_material for d in grouped["exterior"]["body"])
        self.assertEqual(labels, ["turn_light", "turn_light_left", "turn_light_right"])
        left = next(d for d in grouped["exterior"]["body"] if d.source_material == "turn_light_left")
        self.assertTrue((left.positions[left.indices][..., 0] < 0).all())

    def test_reflector_behind_an_amber_lens_becomes_the_side_lamp(self):
        lens = [panel("detail_glass_amber", x, target="exterior_glass/gls_colored.materialbin", transparent=True,
                      normal_x=math.copysign(1, x)) for x in (-0.6, 0.6)]
        behind = [panel("reflector", x, target="exterior_misc/reflector.materialbin", normal_x=math.copysign(1, x))
                  for x in (-0.597, 0.597)]
        elsewhere = panel("reflector", 0.3, target="exterior_misc/reflector.materialbin")
        grouped = {"exterior": {"taillight": [*lens, *behind, elsewhere]}, "cockpit": {}}
        # Opt-in since fixes18: by default the reflector keeps its material (test_fixes18.TurnSignals).
        with mock.patch.dict(os.environ, {"EXPANDED_GARAGE_TURN_INFERRED": "strict"}):
            fh4.split_turn_lamps(grouped, "fm4")
        draws = grouped["exterior"]["taillight"]
        sides = {d.source_material: d for d in draws if d.source_material.startswith("turn_light")}
        self.assertEqual(set(sides), {"turn_light_left", "turn_light_right"})
        self.assertTrue(all(d.target_material == fh4_model.LAMP_MATERIAL for d in sides.values()))
        self.assertEqual(sum(d.source_material == "reflector" for d in draws), 1)   # the uncovered one stays

    def test_side_labels_take_the_fh4_turn_functions(self):
        self.assertEqual(fh4_model.LAMP_FUNCTIONS["turn_light_left"][0], 21)
        self.assertEqual(fh4_model.LAMP_FUNCTIONS["turn_light_right"][0], 20)
        from .fh4_material_contract import LAMP_SURFACES, canonical
        self.assertEqual(canonical("turn_light_left"), "turn_light_left")
        self.assertIn("turn_light_right", LAMP_SURFACES)


class Gauges(unittest.TestCase):
    COBALT_BOOST = [(-14.699991, 0.0), (0.10001, 0.42), (10.000017, 0.735), (20.000015, 1.0)]

    def test_boost_range_runs_from_vacuum(self):
        low, high, ticks = fh4_motion.parameter_range(self.COBALT_BOOST, "boost")
        self.assertAlmostEqual(low, -14.699991)
        self.assertAlmostEqual(high, 20.000015)
        self.assertEqual(ticks[0], (0, 0))
        self.assertEqual(ticks[-1], (65535, 65535))
        self.assertEqual(fh4_motion.parameter_range([(0, 0), (7000, 1)], "tach")[0], 0.0)

    def test_boost_graph_writes_a_signed_equation(self):
        gauges = [{"input": "tach", "input_max": 8.0}, {"input": "speed", "input_max": 160.0},
                  {"input": "fuel", "input_max": 1.0}, {"input": "boost", "input_min": -14.7, "input_max": 20.0}]
        blob = gauge_graph(gauges, "boost")
        offsets = gauge_template("boost")[1]["parameters"]["boost"]
        read = lambda o: struct.unpack_from("<f", blob, o)[0]
        self.assertAlmostEqual(read(offsets["min_value"]), -14.7, places=5)
        self.assertAlmostEqual(read(offsets["default_value"]), -14.7, places=5)
        for a, b in zip(offsets["a_value"], offsets["b_value"]):
            self.assertAlmostEqual(read(a), 1 / 34.7, places=6)
            self.assertAlmostEqual(read(b), 14.7 / 34.7, places=6)
        with self.assertRaises(ValueError):
            gauge_graph([{"input": "tach", "input_min": -1.0, "input_max": 8.0}, *gauges[1:]], "boost")

    def test_each_gauge_keeps_its_own_input_range(self):
        # SAA_99Turbo_78 (FM4): Fuel 0..1, Boost from -11 psi. The fuel range took the boost minimum from the last
        # needle of the loop and the graph rejected it: "Invalid fuel gauge range" (fleet05 stage 3, wave-fm4).
        saved = fh4_motion.needle_pose
        fh4_motion.needle_pose = lambda cockpit, key: ((0.0, 0.0, 0.0), [(0.0, (0, 0, 0, 1)), (1.0, (0, 0, 1, 0))], {})
        try:
            ranges = {"Fuel": [(0.0, 0.0), (1.0, 1.0)], "Speed": [(0.0, 0.0), (160.0, 1.0)],
                      "Tach": [(0.0, 0.0), (8.0, 1.0)], "Boost": [(-10.999968, 0.0), (15.0, 1.0)]}
            report = {"unresolved": []}
            resolved = fh4_motion.resolve_gauges({}, ranges, {}, {}, report)
        finally:
            fh4_motion.needle_pose = saved
        minima = {entry[1]: entry[9] for entry in resolved}
        self.assertEqual(minima, {"Fuel": 0.0, "Speed": 0.0, "Tach": 0.0, "Boost": -10.999968})
        gauges = [{"input": entry[4], "input_max": entry[10], **({"input_min": entry[9]} if entry[9] else {})}
                  for entry in resolved]
        for kind in ("boost", "popup", "gauge"):
            wanted = set(gauge_template(kind)[1]["parameters"])
            gauge_graph([g for g in gauges if g["input"] in wanted], kind)   # no "Invalid fuel gauge range"

    def test_fuel_needle_rests_at_full_tank(self):
        half = math.radians(100) / 2
        sweep = [(t / 4, (0.0, 0.0, math.sin(half * t / 4), math.cos(half * t / 4))) for t in range(5)]
        keys = fh4_motion.full_tank(sweep)
        self.assertAlmostEqual(keys[-1][1][2], sweep[-1][1][2], places=6)
        self.assertNotEqual(keys[0][1], keys[-1][1])       # verify_clip needs motion
        angle = 2 * math.atan2(keys[0][1][2], keys[0][1][3])
        self.assertAlmostEqual(angle, math.radians(100) - fh4_motion.STATIC_GAUGE_TURN, places=6)

    def test_shape_fit_ignores_repeated_points_and_finds_the_turn(self):
        rng = np.random.default_rng(3)
        needle = np.c_[np.linspace(-0.01, 0.05, 16), rng.uniform(-0.002, 0.002, 16), np.zeros(16)]
        needle[-1, 1] = 0.004                                  # a tip corner farther out than the tail
        pivot = np.array([0.3, 0.7, 0.5])

        def pose(degrees, repeats):
            t = math.radians(degrees)
            r = np.array([[math.cos(t), -math.sin(t), 0], [math.sin(t), math.cos(t), 0], [0, 0, 1]])
            points = needle @ r.T + pivot
            return np.repeat(points, repeats, axis=0)

        a = np.unique(np.round(pose(0, np.r_[np.full(8, 1), np.full(8, 5)]), 5), axis=0)
        b = np.unique(np.round(pose(110, np.r_[np.full(8, 4), np.full(8, 1)]), 5), axis=0)
        matrix, offset, error = fh4_motion.shape_rotation(a, b, np.array([0.0, 0.0, 1.0]))
        self.assertLess(error, 1e-4)
        self.assertAlmostEqual(math.degrees(math.atan2(matrix[1, 0], matrix[0, 0])), 110.0, places=1)
        np.testing.assert_allclose(matrix @ pivot + offset, pivot, atol=1e-4)

    def test_needles_and_dials_stay_out_of_the_cabin_ao(self):
        needle = panel("gauge_needle", 0.0, target="interior_misc/gauge_needle.materialbin")
        leather = panel("leather", 0.0, target="interior_misc/leather.materialbin")
        self.assertFalse(fh4_vertex_ao.eligible("cabin", needle))
        self.assertTrue(fh4_vertex_ao.eligible("cabin", leather))


EVENTS = ('﻿<?xml version="1.0" encoding="utf-8"?>\r\n<CarEvents version="1">\r\n'
          '\t<Car friendlyName="FER_F40_87"  ordinal="10" forzavistaPath="/Master/Forzavista/Templates/SportsCar_01/"'
          ' forzavistaBank="GLB_Forzavista">\r\n\t\t<ForzavistaOverrides>\r\n\t\t\t<Event animName="AV_STARTUP"'
          ' forzavistaPath="/Master/Forzavista/Components/Starters/FER_F50/" forzavistaBank="GLB_Forzavista" />\r\n'
          '\t\t</ForzavistaOverrides>\r\n\t</Car>\r\n'
          '\t<Car friendlyName="VOL_242Turbo_83" ordinal="11" forzavistaPath="/Master/Forzavista/Templates/Luxury_01/"'
          ' forzavistaBank="GLB_Forzavista" />\r\n</CarEvents>').encode("utf-8")
MAPPING = ('<Engine mediaName="FER_F40_87" engineName="FER_F40_87" />'
           '<Engine mediaName="FER_GTO_84" engineName="FER_F40_87" />'
           '<Engine mediaName="REN_5Turbo_80" engineName="VOL_242Turbo_83" />'
           '<Engine mediaName="EG_FER_F50_95" engineName="FER_F40_87">'
           '<Engine mediaName="EG_SAA_99Turbo_78" engineName="REN_5Turbo_80">'
           '<Engine mediaName="EG_X_00" engineName="UNKNOWN_00" />')


class ForzaVista(unittest.TestCase):
    def test_converted_cars_take_their_event_car_entry(self):
        ordinals = {"EG_FER_F50_95": 5001, "EG_SAA_99Turbo_78": 5002, "EG_X_00": 5003}
        out, report = fh4_audio.forzavista_entries(EVENTS, MAPPING, ordinals)
        text = out.decode("utf-8-sig")
        self.assertTrue(out.startswith(b"\xef\xbb\xbf"))
        self.assertIn('friendlyName="EG_FER_F50_95"  ordinal="5001"', text)
        self.assertIn("Starters/FER_F50/", text.split("EG_FER_F50_95")[1])
        self.assertEqual(report["no_donor"], ["EG_SAA_99Turbo_78", "EG_X_00"])   # REN_5Turbo_80 has no entry here
        import xml.dom.minidom
        xml.dom.minidom.parseString(text.encode("utf-8"))
        again, report = fh4_audio.forzavista_entries(out, MAPPING, ordinals)
        self.assertEqual(again, out)
        self.assertEqual(report["kept"], ["EG_FER_F50_95"])
        moved, _ = fh4_audio.forzavista_entries(out, MAPPING, {"EG_FER_F50_95": 6001}, replace={"eg_fer_f50_95"})
        self.assertIn('ordinal="6001"', moved.decode("utf-8-sig"))
        self.assertNotIn('ordinal="5001"', moved.decode("utf-8-sig"))


if __name__ == "__main__":
    unittest.main()
