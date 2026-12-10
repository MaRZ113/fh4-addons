import sqlite3
import unittest

from .fh4_audio import branch_mismatch, donor

MAPPING = "".join(
    f'<Engine mediaName="{m}" engineName="{m}">\n<GranularEngine granularBank="b" granularAssets="a" rpmScalar="1">\n'
    for m in ("FRONT_NA", "REAR_TURBO", "FRONT_TURBO"))
EVENTS = {"front_na": {"turbo": "TURBO_Modified", "transmission": "Transmission_StickStreet_Front", "bov": []},
          "rear_turbo": {"turbo": "TURBO_ProductionSupercar", "transmission": "Transmission_StickStreet_Rear", "bov": []},
          "front_turbo": {"turbo": "TURBO_ProductionStreet", "transmission": "Transmission_StickStreet_Front",
                          "bov": []}}


def database():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE Data_Engine (MediaName, CylinderID, AspirationID_Stock, EngineGraphingMaxPower)")
    db.executemany("INSERT INTO Data_Engine VALUES (?,?,?,?)",
                   [("FRONT_NA", 6, 1, 300), ("REAR_TURBO", 6, 2, 300), ("FRONT_TURBO", 6, 2, 310)])
    return db


class SoundBranchTests(unittest.TestCase):
    def test_mismatch_reads_turbo_class_side_and_race(self):
        self.assertEqual(branch_mismatch(EVENTS["rear_turbo"], 2, 2, False), (False, False, False))
        self.assertEqual(branch_mismatch(EVENTS["rear_turbo"], 1, 1, True), (True, True, True))
        self.assertEqual(branch_mismatch(None, 1, 1, False), (1, 1, 1))

    def test_front_engined_turbo_car_gets_a_front_gearbox(self):
        db = database()
        # Without branch data the closest power wins: the mid-engined donor.
        self.assertEqual(donor(MAPPING, db, 6, 2, 300)[0], "REAR_TURBO")
        self.assertEqual(donor(MAPPING, db, 6, 2, 300, layout=(1, False), events=EVENTS, own_sound=True)[0],
                         "FRONT_TURBO")

    def test_branches_follow_the_engine_match_without_own_recordings(self):
        db = database()
        # A naturally aspirated front-engined car keeps the NA donor even though a turbo donor sits closer in power.
        self.assertEqual(donor(MAPPING, db, 6, 1, 310, layout=(1, False), events=EVENTS)[0], "FRONT_NA")


if __name__ == "__main__":
    unittest.main()


class SwapEngineSourceTests(unittest.TestCase):
    def test_own_swap_rows_in_compiler_order(self):
        from .fh4_audio import swap_engine_sources
        rows = [(470000, 224, 1, 470), (470002, 700, 0, 470), (470001, 641, 0, 470), (420001, 641, 0, 420),
                (470003, 224, 0, 470)]
        ir = {"vehicle": {"source_id": 470},
              "sections": {"physics": {"data": {"tables": {
                  "Data_Engine": [{"record": {"EngineID": 224}}],
                  "List_UpgradeEngine": [{"record": {"Id": i, "EngineID": e, "IsStock": s, "Ordinal": o}}
                                         for i, e, s, o in rows]}}}}}
        # Another car's row (420001) and a row back to the stock engine (470003) are not swaps of this car.
        self.assertEqual(swap_engine_sources(ir), [641, 700])
