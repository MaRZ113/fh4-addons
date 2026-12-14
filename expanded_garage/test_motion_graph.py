"""The motion graph follows every channel a car drives (fh4_motion.motion_graph): a working fuel needle keeps its
slot whether the wipers move, stay parked or are switched off (.scratch/fleet05-review: 115 cars lost it)."""
import json
import os
import unittest
from collections import defaultdict
from unittest.mock import patch

from . import fh4_motion
from .fh4_granny_animation import template_slots
from .fh4_model import Bone
from .test_wiper_fit import needs, source_ir


class MotionGraphTest(unittest.TestCase):
    def test_the_graph_holds_every_driven_channel(self):
        graph = fh4_motion.motion_graph
        self.assertEqual(graph({"tachometer", "speedometer"}, False, False, False, "fm4"), "gauge")
        for wipers in (True, False):       # fuel keeps its slot with the wipers driven or parked
            self.assertEqual(graph({"tachometer", "speedometer", "fuel"}, False, wipers, False, "fm4"), "popup")
        self.assertEqual(graph(set(), True, False, False, "fh1"), "popup")
        self.assertEqual(graph({"fuel"}, False, False, True, "fm3"), "aero")
        self.assertEqual(graph({"fuel"}, False, False, False, "fm7"), "gauge")     # Xbox One as before
        with patch.dict(os.environ, {"EXPANDED_GARAGE_FUEL_GRAPH": "wipers"}):
            self.assertEqual(graph({"fuel"}, False, False, False, "fm4"), "gauge")
        for kind in ("popup", "aero"):
            self.assertIn("fuel", template_slots(kind))
        self.assertNotIn("fuel", template_slots("gauge"))


def source(name):
    """(ir, grouped) with the converter's section spelling (needle poses are looked up by name)."""
    from . import fh4
    root = source_ir(name)
    ir = json.loads((root / "vehicle.json").read_bytes())
    game = ir["vehicle"]["source_game"]
    grouped = {"cockpit": defaultdict(list), "exterior": defaultdict(list)}
    for model in ir["sections"]["geometry"]["data"]["models"]:
        if model["role"] == "cockpit" or model["role"].startswith("exterior"):
            for key, draw in fh4.load_draws(root, model, source_game=game):
                grouped[model["role"].split("-")[0]][key].append(draw)
    return ir, grouped, game


class FuelNeedleTest(unittest.TestCase):
    @needs("ACU_TSX_10")
    def test_fuel_moves_alike_with_wipers_driven_parked_or_off(self):
        from . import fh4, fh4_wiper
        runs = {}
        for mode in ("animate", "off"):
            ir, grouped, game = source("ACU_TSX_10")
            with patch.dict(os.environ, {"EXPANDED_GARAGE_WIPERS": mode}):
                wipers, report = fh4_wiper.rig_wipers(grouped, fh4.driver_side_from(grouped), "EG_ACU_TSX_10", game)
            self.assertEqual(bool(wipers), mode == "animate", report.get("reason"))
            bones = [Bone("GrannyRootBone", -1), Bone("boneChassis", 0)]
            attachments, payloads, motion = fh4_motion.compile_motion("EG_ACU_TSX_10", ir, bones, {}, grouped,
                                                                      wipers=wipers)
            runs[mode] = (attachments, payloads, motion, bones)
        driven = {}
        for mode, (attachments, payloads, motion, bones) in runs.items():
            self.assertEqual(motion["graph"], "popup", mode)
            gauges = {g["clip"]: g for g in motion["gauges"] if not g.get("static")}
            self.assertIn("fuel", gauges, mode)
            self.assertIn("animations/EG_ACU_TSX_10.gsf", payloads)
            self.assertNotIn("fuel", {u["role"] for u in motion["unresolved"]})
            driven[mode] = {clip: payloads[g["member"]] for clip, g in gauges.items()}
            # Driven wipers are no unresolved role; parked ones are.
            self.assertEqual("wipers" in {u["role"] for u in motion["unresolved"]}, mode == "off")
        self.assertEqual(driven["animate"], driven["off"])          # every needle clip byte for byte
        # Parked, wiperFront is a stub on a bone no geometry hangs on.
        attachments, payloads, motion, bones = runs["off"]
        stub = next(i for i, b in enumerate(bones) if b.name == "boneExpandedGarageStub")
        self.assertIn("animations/wiperFront.gr2", payloads)
        self.assertNotIn(stub, {a.index for a in attachments.values()})
        self.assertFalse(any(b.parent == stub for b in bones))

    @needs("ACU_TSX_10")
    def test_the_fleet05_rule_still_loses_fuel_without_wipers(self):
        ir, grouped, _ = source("ACU_TSX_10")
        with patch.dict(os.environ, {"EXPANDED_GARAGE_FUEL_GRAPH": "wipers"}):
            _, _, motion = fh4_motion.compile_motion("EG_ACU_TSX_10", ir, [Bone("GrannyRootBone", -1),
                                                                          Bone("boneChassis", 0)], {}, grouped)
        self.assertEqual(motion["graph"], "gauge")
        self.assertIn({"role": "fuel", "reason": "Native gauge graph template has no slot"}, motion["unresolved"])


if __name__ == "__main__":
    unittest.main()
