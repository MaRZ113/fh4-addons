"""Fleet registry: identities, completeness of a build and exact audio owners (offline, synthetic fleets)."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from . import fleet_registry as fr

FLEET05 = Path(__file__).resolve().parent / "fleet" / "fleet05.json"


def car(game, folder, source_id, car_id, media, ir="ir"):
    return {"source_key": f"{game}:{folder.casefold()}", "source_game": game, "source_id": source_id,
            "car_id": car_id, "media_name": media, "ir": ir}


def registry_data(groups, exceptions=None):
    data = {"schema": fr.SCHEMA, "version": fr.VERSION, "label": "test", "roots": {}, "groups": {}}
    for name, (adapter, cars, mapping) in groups.items():
        baseline = {"db": "db", "manifest": "xml", "strings": "en"}
        if mapping:
            baseline["audio_mapping"] = "map"
        data["groups"][name] = {"kind": "pilot", "adapter": adapter, "id_registry": "reg", "baseline": baseline,
                                "cars": cars}
    if exceptions:
        data["exceptions"] = exceptions
    return data


APOLLOS = {"fleet-ao": ("native", [car("fm4", "GUM_ApolloS_10", 1237, 12004, "EG_GUM_ApolloS_10")], True),
           "apollo-fh1": ("native", [car("fh1", "GUM_ApolloS_10", 1237, 12041, "EG_GUM_ApolloS_10_FH1")], True)}


def write_group(root: Path, cars, swaps=None, archive_name=None, corrupt=False):
    """A minimal compile-fleet output: cars/<folder>/{build.json, <media>.zip}, validation, gamedb, audio."""
    fleet = root / "fleet"
    (fleet / "cars").mkdir(parents=True)
    audio = []
    with closing(sqlite3.connect(fleet / "gamedb.sqlite")) as db:
        db.execute("CREATE TABLE Data_Car (Id INTEGER PRIMARY KEY, MediaName TEXT)")
        for c in cars:
            folder = fleet / "cars" / c["source_key"].split(":", 1)[1]
            folder.mkdir()
            name = archive_name or f"{c['media_name']}.zip"
            payload = c["media_name"].encode()
            (folder / name).write_bytes(payload)
            digest = sha256(payload).hexdigest() if not corrupt else "0" * 64
            (folder / "build.json").write_text(json.dumps({
                "archive": name, "archive_sha256": digest,
                "identity": {"car_id": c["car_id"], "media_name": c["media_name"]}}))
            db.execute("INSERT INTO Data_Car VALUES (?, ?)", (c["car_id"], c["media_name"]))
            audio.append({"media_name": c["media_name"], "engine_swaps": [
                {"media_name": s} for s in (swaps or {}).get(c["media_name"], ())]})
        db.commit()
    (fleet / "validation.json").write_text(json.dumps({"cars": [{} for _ in cars]}))
    (fleet / "audio.json").write_text(json.dumps({"cars": audio}))
    return fleet


class ExpandTests(unittest.TestCase):
    def test_only_known_roots_are_replaced(self):
        roots = {"repo": "C:/R", "waves": "F:/W"}
        self.assertEqual(fr.expand("{repo}/a/{waves}/b", roots), "C:/R/a/F:/W/b")
        for literal in ("{repo}/out/{x}/ir", "C:/odd {name/ir", "C:/odd}/ir", "C:/{{double}}/ir", "C:/{}/ir"):
            with self.subTest(literal):
                self.assertEqual(fr.expand(literal, roots), literal.replace("{repo}", "C:/R"))
        self.assertEqual(fr.expand("{repo}", {"repo": "C:/{braced}"}), "C:/{braced}")   # no second pass
        self.assertEqual(fr.expand(5, roots), 5)

    def test_registry_with_braced_paths_loads(self):
        data = registry_data(APOLLOS)
        data["roots"] = {"repo": "C:/R"}
        data["groups"]["apollo-fh1"]["cars"][0]["ir"] = "{repo}/FH1 {pilot}/ir}"
        registry = fr.parse(data)
        self.assertEqual(registry.groups["apollo-fh1"].cars[0].ir, "C:/R/FH1 {pilot}/ir}")


class RegistryTests(unittest.TestCase):
    def test_two_apollos_are_two_identities(self):
        registry = fr.parse(registry_data(APOLLOS))
        self.assertEqual(fr.check(registry), [])
        self.assertEqual(registry.group_of("eg_gum_apollos_10_fh1"), "apollo-fh1")
        self.assertEqual(registry.group_of("EG_GUM_ApolloS_10"), "fleet-ao")

    def test_duplicates_fail(self):
        groups = {**APOLLOS, "again": ("native", [car("fm4", "Other", 1, 12004, "EG_GUM_ApolloS_10_FH1")], False)}
        errors = fr.check(fr.parse(registry_data(groups)))
        self.assertTrue(any(e.startswith("car_id 12004") for e in errors), errors)
        self.assertTrue(any(e.startswith("media_name eg_gum_apollos_10_fh1") for e in errors), errors)

    def test_same_source_folder_in_one_group_fails(self):
        both = APOLLOS["fleet-ao"][1] + APOLLOS["apollo-fh1"][1]
        errors = fr.check(fr.parse(registry_data({"g": ("native", both, True)})))
        self.assertTrue(any("share the source folder gum_apollos_10" in e for e in errors), errors)

    def test_adapter_must_match_games(self):
        errors = fr.check(fr.parse(registry_data({"g": ("fm3", APOLLOS["fleet-ao"][1], False)})))
        self.assertTrue(any("adapter fm3" in e for e in errors), errors)

    def test_version_is_checked(self):
        data = registry_data(APOLLOS)
        data["version"] = 99
        with self.assertRaises(ValueError):
            fr.parse(data)


class VerifyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.registry = fr.parse(registry_data(APOLLOS))

    def tearDown(self):
        self.tmp.cleanup()

    def outputs(self, **kwargs):
        return {name: write_group(self.root / name, [c.__dict__ | {"source_key": c.source_key} for c in g.cars],
                                  **kwargs.get(name, {}))
                for name, g in self.registry.groups.items()}

    def test_complete_build_verifies(self):
        report = fr.verify_outputs(self.registry, self.outputs())
        self.assertEqual(report["errors"], [])
        self.assertEqual(set(report["cars"]), {"EG_GUM_ApolloS_10", "EG_GUM_ApolloS_10_FH1"})
        self.assertEqual(report["audio_owners"], {"eg_gum_apollos_10": "fleet-ao", "eg_gum_apollos_10_fh1": "apollo-fh1"})

    def test_missing_group_fails(self):
        outputs = self.outputs()
        del outputs["apollo-fh1"]
        self.assertIn("group apollo-fh1 has no output", fr.verify_outputs(self.registry, outputs)["errors"])

    def test_unregistered_group_fails(self):
        outputs = self.outputs()
        outputs["stray"] = outputs["fleet-ao"]
        self.assertIn("output for unregistered group stray", fr.verify_outputs(self.registry, outputs)["errors"])

    def test_incomplete_group_fails(self):
        outputs = self.outputs()
        (outputs["fleet-ao"] / "validation.json").unlink()
        errors = fr.verify_outputs(self.registry, outputs)["errors"]
        self.assertTrue(any("incomplete build" in e for e in errors), errors)

    def test_archive_name_must_be_the_identity(self):
        errors = fr.verify_outputs(self.registry, self.outputs(**{"apollo-fh1": {"archive_name": "EG_GUM_ApolloS_10.zip"}}))["errors"]
        self.assertTrue(any("archive EG_GUM_ApolloS_10.zip is not EG_GUM_ApolloS_10_FH1.zip" in e for e in errors), errors)

    def test_archive_hash_is_checked(self):
        errors = fr.verify_outputs(self.registry, self.outputs(**{"fleet-ao": {"corrupt": True}}))["errors"]
        self.assertTrue(any("does not match its build.json hash" in e for e in errors), errors)

    def test_audio_owner_claimed_twice_fails(self):
        outputs = self.outputs(**{"fleet-ao": {"swaps": {"EG_GUM_ApolloS_10": ["EG_GUM_ApolloS_10_FH1"]}}})
        errors = fr.verify_outputs(self.registry, outputs)["errors"]
        self.assertTrue(any("audio owner eg_gum_apollos_10_fh1 in" in e for e in errors), errors)

    def test_audio_owners_are_exact_names_not_folders(self):
        # The FH1 Apollo builds into folder GUM_ApolloS_10, like the FM4 one: its owner is its identity only.
        fleet = self.outputs()["apollo-fh1"]
        self.assertEqual(fr.audio_owners(fleet), {"eg_gum_apollos_10_fh1": "EG_GUM_ApolloS_10_FH1"})
        swaps = write_group(self.root / "swaps", [car("fm4", "HON_IntegraR_00", 370, 12002, "EG_HON_IntegraR_00")],
                            swaps={"EG_HON_IntegraR_00": ["EG_HON_IntegraR_00_E1", "EG_HON_IntegraR_00_E10"]})
        self.assertEqual(set(fr.audio_owners(swaps)), {"eg_hon_integrar_00", "eg_hon_integrar_00_e1", "eg_hon_integrar_00_e10"})

    def test_installed_state_comparison(self):
        rows = [(12004, "EG_GUM_ApolloS_10"), (12041, "EG_GUM_ApolloS_10_FH1"), (12999, "EG_Stray_01"), (1, "ABC_Stock")]
        errors = fr.compare_installed(self.registry, rows, ["EG_GUM_ApolloS_10.zip", "EG_GUM_ApolloS_10_FH1.zip"])
        self.assertEqual(errors, ["live car 12999/eg_stray_01 is not registered"])
        errors = fr.compare_installed(self.registry, rows[:1], ["EG_GUM_ApolloS_10.zip"])
        self.assertIn("registered car 12041/eg_gum_apollos_10_fh1 is not live", errors)
        self.assertIn("registered archive eg_gum_apollos_10_fh1.zip is not live", errors)

    def test_live_mapping_owners(self):
        owners = {"eg_gum_apollos_10": "fleet-ao", "eg_gum_apollos_10_fh1": "apollo-fh1"}
        live = '<Engine mediaName="EG_GUM_ApolloS_10" />\n<Engine mediaName="EG_GUM_ApolloS_10_FH1" />\n' \
               '<Engine mediaName="EG_POR_CaymanS_06" />\n'
        self.assertEqual(fr.check_live_mapping(self.registry, owners, live),
                         ["live mapping entry eg_por_caymans_06 has no owner and no exception"])
        data = registry_data(APOLLOS, {"audio_mapping": {"EG_POR_CaymanS_06": "deployed outside builds"}})
        self.assertEqual(fr.check_live_mapping(fr.parse(data), owners, live), [])
        twice = live + '<Engine mediaName="EG_GUM_ApolloS_10" />\n'
        self.assertIn("live mapping holds eg_gum_apollos_10 2 times", fr.check_live_mapping(fr.parse(data), owners, twice))


class Fleet05Tests(unittest.TestCase):
    def test_registry_file(self):
        registry = fr.load(FLEET05)
        self.assertEqual(fr.check(registry), [])
        self.assertEqual(len(registry.cars), 488)
        counts = {name: len(g.cars) for name, g in registry.groups.items()}
        self.assertEqual(counts, {"wave-fm4": 246, "wave-fm3": 64, "wave-fm2": 80, "wave-fh1": 61, "wave-fh1-b": 21,
                                  "fleet-ao": 9, "cayman": 1, "fm3-unique": 4, "m20b": 1, "apollo-fh1": 1})
        apollos = {c.media_name: (c.group, c.car_id, c.source_key) for c in registry.cars if "ApolloS_10" in c.media_name}
        self.assertEqual(apollos, {"EG_GUM_ApolloS_10": ("fleet-ao", 12004, "fm4:gum_apollos_10"),
                                   "EG_GUM_ApolloS_10_FH1": ("apollo-fh1", 12041, "fh1:gum_apollos_10")})
        self.assertEqual(registry.keep_live_mapping(), {"eg_saa_99turbo_78", "eg_sal_s281_06", "eg_por_caymans_06"})


if __name__ == "__main__":
    unittest.main()
