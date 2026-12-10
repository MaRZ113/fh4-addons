import math
import struct
import unittest

from .fh4_aero import granny_dll, wing_events
from .fh4_granny_animation import (ALWAYS_BRAKE, COMPARE_OPERATIONS, aero_graph, animation_clip, gauge_template,
                                   verify_clip_tracks, verify_gauge_graph)

TT_EVENTS = b"""<CarAnimationEvents><Part Name="RearWing" DefaultState="Off">
<State Name="Off"><Trigger Target="DownforceOne" Animation="Off_to_Downforce1" Duration="2">
<Condition InputType="SpeedMPH" Operator="GreaterOrEqual" Value="74"/></Trigger></State>
<State Name="DownforceOne"><Trigger Target="Off" Animation="Downforce1_to_Off" Duration="2">
<Condition InputType="SpeedMPH" Operator="StrictlyLess" Value="50"/></Trigger></State>
</Part></CarAnimationEvents>"""
GAUGES = [{"input": "tach", "input_max": 8000.0}, {"input": "speed", "input_max": 160.0},
          {"input": "fuel", "input_max": 1.0}]


class WingEventTests(unittest.TestCase):
    def test_one_step_rear_wing_maps_to_compare_operations(self):
        self.assertEqual(wing_events(TT_EVENTS), ((COMPARE_OPERATIONS["GreaterOrEqual"], 74.0),
                                                  (COMPARE_OPERATIONS["StrictlyLess"], 50.0), 2.0))

    def test_reverse_speed_flaps_are_declined(self):
        flaps = TT_EVENTS.replace(b'Operator="GreaterOrEqual" Value="74"', b'Operator="LessOrEqual" Value="-40"')
        self.assertIsInstance(wing_events(flaps), str)

    def test_other_parts_or_inputs_are_declined_with_a_reason(self):
        self.assertIsInstance(wing_events(TT_EVENTS.replace(b"RearWing", b"Spoiler")), str)
        self.assertIsInstance(wing_events(TT_EVENTS.replace(b'"SpeedMPH" Operator="StrictlyLess"',
                                                            b'"Brake" Operator="StrictlyLess"')), str)


class AeroGraphTests(unittest.TestCase):
    def setUp(self):
        try:
            gauge_template("aero")
        except FileNotFoundError:
            self.skipTest("aero graph template not extracted")

    def test_thresholds_are_patched_and_brake_is_neutral(self):
        blob = aero_graph(GAUGES, (3, 74.0), (0, 50.0))
        _, record = gauge_template("aero")
        for name, expected in (("engageActiveAero", (3, 74.0)), ("disengageActiveAero", (0, 50.0))):
            for compares in record["conditions"][name]:
                for compare in compares:
                    got = (struct.unpack_from("<i", blob, compare["operation"])[0],
                           struct.unpack_from("<f", blob, compare["reference"])[0])
                    self.assertEqual(got, expected if compare["input"] == "speed" else ALWAYS_BRAKE)

    def test_verifier_rejects_a_changed_brake_compare(self):
        blob = bytearray(aero_graph(GAUGES, (3, 74.0), (0, 50.0)))
        _, record = gauge_template("aero")
        brake = next(c for cs in record["conditions"]["engageActiveAero"] for c in cs if c["input"] == "brake")
        struct.pack_into("<f", blob, brake["reference"], 0.5)
        from .fh4_runtime_rig import HEADER_SIZE
        import zlib
        struct.pack_into("<I", blob, 40, zlib.crc32(blob[HEADER_SIZE:]))
        with self.assertRaisesRegex(ValueError, "brake"):
            verify_gauge_graph(bytes(blob), lambda p: b"", {}, set())

    def test_invalid_threshold_is_refused(self):
        with self.assertRaises(ValueError):
            aero_graph(GAUGES, (3, math.nan), (0, 50.0))


class MovingClipTests(unittest.TestCase):
    def test_rising_spoiler_binds_at_the_close_clip_end(self):
        pivot, raised, still = (0.0, 0.55, -1.96), (0.0, 0.61, -2.0), (0.0, 0.0, 0.0, 1.0)
        turn = (math.sin(0.01), 0.0, 0.0, math.cos(0.01))
        down = [(0.0, still, raised), (0.5, turn, (0.0, 0.58, -1.98)), (1.0, still, pivot)]
        (_, bind), = verify_clip_tracks(animation_clip("wing_close", "boneWing_winga", pivot, down), "wing_close")
        self.assertTrue(all(math.isclose(a, b, abs_tol=1e-6) for a, b in zip(bind, pivot)))

    def test_moving_track_binds_at_its_rest_key(self):
        pivot = (0.0, 0.75, -1.75)
        turn = (math.sin(0.25), 0.0, 0.0, math.cos(0.25))
        up = [(0.0, (0.0, 0.0, 0.0, 1.0), pivot), (0.5, turn, (0.0, 0.78, -1.77)), (1.0, turn, (0.0, 0.8, -1.79))]
        down = [(0.0, turn, (0.0, 0.8, -1.79)), (0.5, turn, (0.0, 0.78, -1.77)), (1.0, (0.0, 0.0, 0.0, 1.0), pivot)]
        for name, keys in (("wing_open", up), ("wing_close", down)):
            (bone, bind), = verify_clip_tracks(animation_clip(name, "boneWing_winga", pivot, keys, duration=2.0), name)
            self.assertEqual(bone, "boneWing_winga")
            self.assertTrue(all(math.isclose(a, b, abs_tol=1e-6) for a, b in zip(bind, pivot)))


@unittest.skipIf(granny_dll() is None, "granny2_x64.dll not found")
class GrannyDllTests(unittest.TestCase):
    def test_dll_loads(self):
        self.assertIsNotNone(granny_dll())


if __name__ == "__main__":
    unittest.main()


class AutovistaDoorAndWingTests(unittest.TestCase):
    POINTS = None

    def build(self, **kwargs):
        import json
        import xml.etree.ElementTree as ET
        from importlib.resources import files
        from . import fh4_driver_rig, fh4_vehicle_systems as systems
        record = json.loads(files("expanded_garage").joinpath(fh4_driver_rig.AUTOVISTA_FILE).read_text("utf-8"))
        names = ("headlightL", "headlightR", "taillightL", "taillightR")
        points = {i: systems.Hardpoint(n, tuple(record["fit_points"]["carLocator_" + n]), "test", i)
                  for i, n in enumerate(names)}
        root = ET.fromstring(record["avpins"])
        locators = {n.get("Locator") for n in root.iter() if (n.get("Locator") or "").strip()}
        data, report = fh4_driver_rig.autovista(points, locators | {"carLocator_seatCamLF", "carLocator_seatCamRF"},
                                                record["driver_side"], **kwargs)
        return ET.fromstring(data.decode("utf-8-sig")), report

    def enabled(self, root):
        return {p.get("Name"): p.find("Visibility").get("Enabled") for p in root.iter("PointOfInterest")
                if p.find("Visibility") is not None}

    def test_two_door_cars_switch_off_rear_door_pins_only(self):
        four, _ = self.build()
        two, report = self.build(rear_doors=False)
        before, after = self.enabled(four), self.enabled(two)
        self.assertEqual(after["ExteriorOpenLeftRearDoor"], "0")
        self.assertEqual(after["GetInRightRearSide"], "0")
        self.assertEqual(after["ExteriorOpenLeftFrontDoor"], before["ExteriorOpenLeftFrontDoor"])
        self.assertEqual(after["OpenTrunk"], before["OpenTrunk"])
        self.assertIn("InteriorTourRear", report["hidden_rear_pins"])

    def test_wing_pins_sit_beside_the_wing_and_start_closed(self):
        root, report = self.build(rear_doors=False, aero_anchor=(0.0, 0.8, -1.8))
        self.assertEqual(sorted(report["aero_pins"]), ["CloseActiveAero", "OpenActiveAero"])
        self.assertTrue(any(n.get("State") == "ActiveAeroClosed" for n in root.find("InitialStates")))
        pin = next(p for p in root.iter("PointOfInterest") if p.get("Name") == "OpenActiveAero")
        self.assertAlmostEqual(float(pin.find("Visibility/Pos").get("Z")), -1.8 + 0.00024, places=3)
        self.assertIsNone(pin.find(".//PartVisibilityAffects"))   # the donor's own wing part id

    def test_door_list(self):
        from .fh4_driver_rig import four_door
        self.assertTrue(four_door("vol_s60r_04"))
        self.assertFalse(four_door("AUD_TT_07"))


class WingGroupBoneTests(unittest.TestCase):
    def test_wing_bones_hang_under_root_bone_wing(self):
        from .fh4_model import Bone
        from .fh4_runtime_rig import granny_bones
        bones = granny_bones([Bone("GrannyRootBone", -1), Bone("root", 0), Bone("boneWing_winga", 1, (0., .8, -1.8)),
                              Bone("boneHeadlightL", 1)])
        names = [b.name for b in bones]
        self.assertEqual(names[bones[names.index("boneWing_winga")].parent], "root_boneWing")
        self.assertEqual(names[bones[names.index("boneHeadlightL")].parent], "root_boneHeadlightL")
