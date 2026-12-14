"""Source-game adapters in the shared CLI: hooks installed, checked against the fleet's games, and undone.
Parity with the pilot entry points is checked on real builds when they are present (EXPANDED_GARAGE_PARITY)."""

import hashlib
import os
import tempfile
import unittest
from pathlib import Path

from . import adapters, fh4, fh4_db_compiler, fh4_digital_dash, fh4_motion, fh4_scene_contract
from .fh4_db_compiler import Source
from .fh4_dynamics import NativeDynamicsCompiler
from .fh4_scene_contract import NativeCarSceneContract


def hooks():
    return (fh4_db_compiler.NativeDynamicsCompiler, fh4_scene_contract.FAMILIES, fh4_db_compiler.FAMILIES,
            fh4_digital_dash.dash_media, Source.__dict__["raw_records"], Source.__dict__["record"], fh4.load_draws,
            NativeDynamicsCompiler.__dict__["analyze"], fh4_motion.needle_pose,
            NativeCarSceneContract.__dict__["use_component"])


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.media = Path(self.tmp.name) / "dash-media"
        (self.media / "fonts").mkdir(parents=True)
        (self.media / "fonts/fontmap.xml").write_text("<fonts/>")
        self.before = hooks()

    def tearDown(self):
        self.assertEqual(hooks(), self.before, "adapter hooks leaked")
        self.tmp.cleanup()

    def test_native_changes_nothing(self):
        adapters.install("native", {"fm4", "fh1"})()

    def test_fm2_hooks_and_undo(self):
        undo = adapters.install("fm2", {"fm2"})
        try:
            self.assertEqual(fh4_db_compiler.NativeDynamicsCompiler.__name__, "FM2DynamicsCompiler")
            race = {f.part_type: f.race_label for f in fh4_db_compiler.FAMILIES}
            self.assertEqual(race[35], 54)
            self.assertIs(fh4_scene_contract.FAMILIES, fh4_db_compiler.FAMILIES)
        finally:
            undo()

    def test_fm3_hooks_and_undo(self):
        undo = adapters.install("fm3", {"fm3"}, {"dash_media": self.media})
        try:
            self.assertEqual(fh4_digital_dash.dash_media(), self.media.resolve())
            contract = object.__new__(NativeCarSceneContract)
            self.assertFalse(NativeCarSceneContract.use_component(contract, "exterior", "wingUp"))
        finally:
            undo()

    def test_mixed_fleets_are_refused(self):
        with self.assertRaises(ValueError):
            adapters.install("fm2", {"fm2", "fm4"})
        with self.assertRaises(ValueError):
            adapters.install("fm3", {"fm4"}, {"dash_media": self.media})

    def test_fm3_inputs_are_explicit(self):
        with self.assertRaises(ValueError):
            adapters.install("fm3", {"fm3"})                                  # no dash media
        with self.assertRaises(ValueError):
            adapters.install("fm3", {"fm3"}, {"dash_media": self.media, "audio_donor": "cayman"})
        empty = Path(self.tmp.name) / "empty"
        empty.mkdir()
        with self.assertRaises(ValueError):
            adapters.install("fm3", {"fm3"}, {"dash_media": empty})
        with self.assertRaises(ValueError):
            adapters.install("fm3", {"fm3"}, {"dash_media": self.media, "dash_media_sha256": "0" * 64})
        from .adapters.fm3 import dash_media_digest
        adapters.install("fm3", {"fm3"}, {"dash_media": self.media, "dash_media_sha256": dash_media_digest(self.media)})()

    def test_options(self):
        self.assertEqual(adapters.parse_options(["dash_media=a/b", "audio_donor=native"]),
                         {"dash_media": Path("a/b"), "audio_donor": "native"})
        for bad in (["nokey"], ["=x"], ["a=1", "a=2"]):
            with self.assertRaises(ValueError):
                adapters.parse_options(bad)
        with self.assertRaises(ValueError):
            adapters.install("fm2", {"fm2"}, {"dash_media": self.media})
        with self.assertRaises(ValueError):
            adapters.install("fm9", {"fm9"})


PARITY = os.environ.get("EXPANDED_GARAGE_PARITY")      # "<new runs root>;<old rebuild-pilots root>"


@unittest.skipUnless(PARITY, "set EXPANDED_GARAGE_PARITY=<new root>;<reference root> to compare real builds")
class ParityTests(unittest.TestCase):
    def test_groups_match_the_pilot_builds(self):
        new_root, old_root = (Path(p) for p in PARITY.split(";"))
        groups = [g.name for g in new_root.iterdir() if (g / "fleet/validation.json").is_file()]
        self.assertTrue(groups)
        for group in groups:
            new, old = new_root / group / "fleet", old_root / group / "fleet"
            for name in ("gamedb.sqlite", "database-graph.json"):
                self.assertEqual(digest(new / name), digest(old / name), f"{group}/{name}")
            archives = sorted(p.relative_to(old) for p in old.glob("cars/*/*.zip"))
            self.assertEqual(archives, sorted(p.relative_to(new) for p in new.glob("cars/*/*.zip")))
            for archive in archives:
                self.assertEqual(digest(new / archive), digest(old / archive), f"{group}/{archive}")


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


if __name__ == "__main__":
    unittest.main()
