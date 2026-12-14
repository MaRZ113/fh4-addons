"""Per-channel diff of a run against the installed fleet (offline, synthetic archives and databases)."""

import json
import os
import sqlite3
import tempfile
import unittest
from collections import Counter
from contextlib import closing
from pathlib import Path

from . import fh4_archive
from . import fleet_diff as fd
from . import fleet_registry as fr


def archive(members: dict) -> bytes:
    return fh4_archive.pack(members)[0]


class ChannelTests(unittest.TestCase):
    def test_channels(self):
        cases = {"animations/speedometer.gr2": "animation", "animations/eg_x.gsf": "animation",
                 "scene/eg_x_skeleton.modelbin": "animation", "IKAnchorBones.xml": "animation",
                 "Textures/AO/ground_AO.swatchbin": "materials", "LiveryMasks/Masks.xml": "materials",
                 "scene/exterior/body.modelbin": "models", "Lights.bin": "lights", "eg_x.carbin": "rig",
                 "physicsdefinition.bin": "rig", "eg_x.avpins": "ao", "UI/EG_X.xaml": "other"}
        self.assertEqual({m: fd.channel(m) for m in cases}, cases)

    def test_archive_members_by_channel(self):
        old = archive({"animations/x.gsf": b"slot_speed needle", "Lights.bin": b"a", "t.swatchbin": b"1",
                       "gone.xml": b"x"})
        new = archive({"animations/x.gsf": b"slot_speed slot_tach", "Lights.bin": b"b", "t.swatchbin": b"1",
                       "Textures/new.swatchbin": b"2"})
        report = fd.compare_archives(old, new)
        self.assertEqual(report["lights"], {"changed": ["Lights.bin"]})
        self.assertEqual(report["materials"], {"added": ["Textures/new.swatchbin"]})
        self.assertEqual(report["other"], {"removed": ["gone.xml"]})
        animation, = report["animation"]["changed"]
        self.assertEqual((animation["names_added"], animation["names_removed"]), (["slot_tach"], ["needle"]))


def upgrade_db(path, rows_engine, body_rows):
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE Data_Car (Id INTEGER, MediaName TEXT, Rating INTEGER)")
        db.execute("INSERT INTO Data_Car VALUES (12041, 'EG_X', ?)", (rows_engine[0][3],))
        db.execute("CREATE TABLE List_UpgradeEngine (Id INTEGER, Ordinal INTEGER, EngineID INTEGER, Level INTEGER)")
        db.executemany("INSERT INTO List_UpgradeEngine VALUES (?, ?, ?, ?)", rows_engine)
        db.execute("CREATE TABLE List_UpgradeCarBody (Id INTEGER, Ordinal INTEGER, CarBodyID INTEGER)")
        db.execute("INSERT INTO List_UpgradeCarBody VALUES (1, 12041, 12041000)")
        db.execute("CREATE TABLE List_UpgradeCarBodyChassisStiffness (Id INTEGER, CarbodyId INTEGER, Level INTEGER)")
        db.executemany("INSERT INTO List_UpgradeCarBodyChassisStiffness VALUES (?, ?, ?)", body_rows)
        db.commit()


class UpgradeTests(unittest.TestCase):
    def test_rows_of_the_car_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            live, new = Path(tmp) / "live.sqlite", Path(tmp) / "new.sqlite"
            upgrade_db(live, [(1, 12041, 12041, 0), (2, 99, 99, 0)], [(7, 12041000, 1), (8, 99000, 1)])
            upgrade_db(new, [(1, 12041, 12041, 0), (2, 99, 99, 5)], [(7, 12041000, 2), (8, 99000, 9), (9, 12041000, 3)])
            with closing(sqlite3.connect(live)) as a, closing(sqlite3.connect(new)) as b:
                report = fd.compare_upgrades(a, b, 12041)
                self.assertEqual(report, {"List_UpgradeCarBodyChassisStiffness": {
                    "removed": 1, "added": 2, "changed_columns": {"Level": 1}}})
                self.assertEqual(fd.data_car_changes(a, b, 12041), {})


@unittest.skipUnless(os.environ.get("EXPANDED_GARAGE_DIFF_CAR"), "set EXPANDED_GARAGE_DIFF_CAR=<old.zip>;<new.zip>")
class RealArchiveTests(unittest.TestCase):
    """Material and LOD tables of real archives (e.g. the installed and a rebuilt FH1 Apollo)."""

    def test_models_parse(self):
        old, new = (Path(p).read_bytes() for p in os.environ["EXPANDED_GARAGE_DIFF_CAR"].split(";"))
        report = fd.compare_archives(old, new)
        for change in report.get("lod", {}).get("changed", ()):
            self.assertTrue(change["lod"])
        self.assertNotIn("unparsed", json.dumps(report))


if __name__ == "__main__":
    unittest.main()
