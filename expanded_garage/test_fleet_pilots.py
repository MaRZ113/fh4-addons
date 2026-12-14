"""The one build path against the old pilot scripts (rebuild_pilots.sh, rebuild_apollo_fh1.sh) and the two Apollos
(offline: commands and environments from fleet05.json, nothing is compiled)."""

import os
import unittest
from pathlib import Path
from unittest import mock

from . import fleet_registry as fr
from . import fleet_run as run

FLEET05 = Path(__file__).resolve().parent / "fleet" / "fleet05.json"
R0 = "C:/Forza_Research"
REPRO = f"{R0}/.scratch/reproduce"
V = f"{R0}/.scratch/expanded-garage-v1.4.6"
# What each old script passed (rebuild_pilots.sh, rebuild_apollo_fh1.sh at fleet05): adapter (the wrapper script),
# baseline, extra environment, IRs.
OLD_SCRIPTS = {
    "fleet-ao": {"adapter": "native", "db": f"{REPRO}/gamedbRC.pristine.sqlite",
                 "manifest": f"{REPRO}/zipmanifest.pristine.plain.xml", "strings": f"{REPRO}/EN.pristine.zip",
                 "mapping": f"{REPRO}/CarEngineEventMapping.pristine.xml",
                 "env": {"FM3_AUDIO_DONOR": "native", "EXPANDED_GARAGE_THUMBNAILS": "off"},
                 "irs": 9},
    "cayman": {"adapter": "fm3", "db": f"{REPRO}/gamedbRC.pristine.sqlite",
               "manifest": f"{REPRO}/zipmanifest.pristine.plain.xml", "strings": f"{REPRO}/EN.pristine.zip",
               "mapping": None, "dash": f"{R0}/FM3_Cayman_Pilot/output/fleet11-regression-local/work/dash-media",
               # FM3_AUDIO_DONOR was blanked for cayman ("FM3_AUDIO_DONOR= ...").
               "env": {"EXPANDED_GARAGE_EXTERIOR_AO": "smooth", "EXPANDED_GARAGE_CACHE": f"{R0}/FM3_Cayman_Pilot/cache",
                       "EXPANDED_GARAGE_THUMBNAILS": "off"},
               "irs": 1},
    "fm3-unique": {"adapter": "fm3", "db": f"{R0}/FM3_Cayman_Pilot/output/fm3-unique-08/preimages/base.sqlite",
                   "manifest": f"{R0}/FM3_Cayman_Pilot/output/fm3-unique-08/preimages/base.xml",
                   "strings": f"{R0}/FM3_Cayman_Pilot/output/fm3-unique-08/preimages/EN.zip",
                   "mapping": f"{R0}/FM3_Cayman_Pilot/output/fm3-unique-08/preimages/CarEngineEventMapping.xml",
                   "dash": f"{R0}/.scratch/fm3-cars/SAL_11_S7R_02/dash-media",
                   "env": {"EXPANDED_GARAGE_EXTERIOR_AO": "smooth",
                           "EXPANDED_GARAGE_CACHE": f"{R0}/FM3_Cayman_Pilot/output/fm3-unique-03/cache",
                           "EXPANDED_GARAGE_THUMBNAILS": "off"},
                   "irs": 4},
    "m20b": {"adapter": "fm2", "db": f"{R0}/FM2_M20b_Pilot/output/m20b-03/preimages/base.sqlite",
             "manifest": f"{R0}/FM2_M20b_Pilot/output/m20b-03/preimages/base.xml",
             "strings": f"{R0}/FM2_M20b_Pilot/output/m20b-03/preimages/EN.zip",
             "mapping": f"{R0}/FM2_M20b_Pilot/output/m20b-03/preimages/CarEngineEventMapping.xml",
             "env": {"EXPANDED_GARAGE_CACHE": "F:/Forza_Folder/.scratch/waves/cache", "EXPANDED_GARAGE_THUMBNAILS": "off"},
             "irs": 1},
    "apollo-fh1": {"adapter": "native", "db": f"{R0}/FH1_Apollo_Pilot/output/preimages/base.sqlite",
                   "manifest": f"{R0}/FH1_Apollo_Pilot/output/preimages/base.xml",
                   "strings": f"{R0}/FH1_Apollo_Pilot/output/preimages/EN.zip",
                   "mapping": f"{R0}/FH1_Apollo_Pilot/output/preimages/CarEngineEventMapping.xml",
                   "env": {"EXPANDED_GARAGE_THUMBNAILS": "off"}, "irs": 1},
}


def arg(cmd, flag):
    return cmd[cmd.index(flag) + 1] if flag in cmd else None


class PilotCommandTests(unittest.TestCase):
    def setUp(self):
        self.registry = fr.load(FLEET05)

    def test_each_pilot_is_built_as_its_script_did(self):
        for name, old in OLD_SCRIPTS.items():
            with self.subTest(name):
                group = self.registry.groups[name]
                cmd = run.group_command(group, Path("OUT"), python="py", materials="MAT")
                self.assertEqual(arg(cmd, "--adapter"), old["adapter"])
                self.assertEqual((arg(cmd, "--fh4-db"), arg(cmd, "--fh4-manifest"), arg(cmd, "--fh4-strings"),
                                  arg(cmd, "--fh4-audio-mapping")),
                                 (old["db"], old["manifest"], old["strings"], old["mapping"]))
                self.assertEqual(cmd.count("--ir"), old["irs"])
                options = [cmd[i + 1] for i, c in enumerate(cmd) if c == "--adapter-option"]
                if "dash" in old:
                    self.assertIn(f"dash_media={old['dash']}", options)
                    self.assertTrue(any(o.startswith("dash_media_sha256=") for o in options), options)
                else:
                    self.assertEqual(options, [])
                env = run.group_env(group, base={})
                self.assertEqual({k: v for k, v in env.items() if k.startswith(("EXPANDED_GARAGE_", "FM3_"))
                                  and k not in ("EXPANDED_GARAGE_TEXCONV", "EXPANDED_GARAGE_VGMSTREAM",
                                                "EXPANDED_GARAGE_AUDIO_GLOBALS", "EXPANDED_GARAGE_PAINT_MATI",
                                                "EXPANDED_GARAGE_TRACEBACK")}, old["env"])
                self.assertEqual(env["EXPANDED_GARAGE_PAINT_MATI"], "source")

    def test_shell_switches_never_reach_a_compile(self):
        leaked = {"FM3_AUDIO_DONOR": "native", "EXPANDED_GARAGE_LOD_RANGE": "open", "EXPANDED_GARAGE_THUMBNAILS": "on",
                  "PATH": "kept"}
        env = run.group_env(self.registry.groups["cayman"], base=leaked)
        self.assertNotIn("FM3_AUDIO_DONOR", env)                  # cayman builds with the native-free default
        self.assertNotIn("EXPANDED_GARAGE_LOD_RANGE", env)
        self.assertEqual((env["EXPANDED_GARAGE_THUMBNAILS"], env["PATH"]), ("off", "kept"))
        with mock.patch.dict(os.environ, leaked):
            self.assertNotIn("EXPANDED_GARAGE_LOD_RANGE", run.group_env(self.registry.groups["m20b"]))


class TwoApollosTests(unittest.TestCase):
    def test_registry_keeps_both_apollos_apart(self):
        registry = fr.load(FLEET05)
        cars = {c.media_name: c for c in registry.cars}
        fm4, fh1 = cars["EG_GUM_ApolloS_10"], cars["EG_GUM_ApolloS_10_FH1"]
        self.assertEqual((fm4.group, fm4.car_id, fm4.source_key), ("fleet-ao", 12004, "fm4:gum_apollos_10"))
        self.assertEqual((fh1.group, fh1.car_id, fh1.source_key), ("apollo-fh1", 12041, "fh1:gum_apollos_10"))
        self.assertNotEqual(Path(fm4.ir), Path(fh1.ir))
        # Each group's command carries only its own Apollo.
        for car, other in ((fm4, fh1), (fh1, fm4)):
            cmd = run.group_command(registry.groups[car.group], Path("OUT"), python="py", materials="MAT")
            irs = [cmd[i + 1] for i, c in enumerate(cmd) if c == "--ir"]
            self.assertIn(car.ir, irs)
            self.assertNotIn(other.ir, irs)

    def test_fh1_apollo_is_no_longer_outside_the_registry(self):
        registry = fr.load(FLEET05)
        self.assertEqual(len(registry.cars), 488)
        self.assertIn("apollo-fh1", registry.groups)
        self.assertEqual(fr.check(registry), [])


if __name__ == "__main__":
    unittest.main()
