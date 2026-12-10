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
