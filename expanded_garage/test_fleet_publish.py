"""Plan, package and record around a publish (offline): synthetic registry, sealed run, state and game folder.
The crypto tool is a stand-in whose wrapper is the plaintext itself."""

import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from . import fh4_archive
from . import fleet_merge as fm
from . import fleet_registry as fr
from . import fleet_run as run

FM4 = {"source_key": "fm4:gum_apollos_10", "source_game": "fm4", "source_id": 1237, "car_id": 12004,
       "media_name": "EG_GUM_ApolloS_10", "ir": "ir"}
FH1 = {"source_key": "fh1:gum_apollos_10", "source_game": "fh1", "source_id": 1237, "car_id": 12041,
       "media_name": "EG_GUM_ApolloS_10_FH1", "ir": "ir"}
MAP = "media/audio/cars/CarEngineEventMapping.xml"


class FakeCrypto:
    def __init__(self):
        self.calls = []

    def decrypt(self, source, target):
        self.calls.append(("decrypt", Path(source).name))
        shutil.copyfile(source, target)

    def encrypt(self, plaintext, original, target):
        self.calls.append(("encrypt", Path(original).name))
        shutil.copyfile(plaintext, target)


def entry(media, engine):
    return f'    <Engine mediaName="{media}" engineName="{engine}" />\r\n'


def mapping(*blocks):
    return ("<Engines>\r\n" + "".join(blocks) + "</Engines>\r\n").encode()


def archive(tag: str) -> bytes:
    return fh4_archive.pack({"scene/body.modelbin": tag.encode() * 40})[0]


def manifest(mounts: dict) -> bytes:
    lines = "".join(f'  <Zip version="1" path="{fh4_archive.mount_path(m)}" priority="80" dirstart="{d.start}" '
                    f'dirsize="{d.size}" direntries="{d.entries}" />\r\n' for m, d in mounts.items())
    return b'<?xml version="1.0"?>\r\n<ZipFiles version="3">\r\n' + lines.encode() + b"</ZipFiles>\r\n"


def fleet(root: Path, cars: list, engines: dict, rows: list) -> Path:
    """A group build: cars/<folder>/{build.json, <media>.zip}, gamedb, audio.json, engine mapping, validation."""
    out = root / "fleet"
    (out / "cars").mkdir(parents=True)
    for c, tag in cars:
        folder = out / "cars" / c["source_key"].split(":", 1)[1]
        folder.mkdir()
        data = archive(tag)
        (folder / f"{c['media_name']}.zip").write_bytes(data)
        (folder / "build.json").write_text(json.dumps({
            "archive": f"{c['media_name']}.zip", "archive_sha256": sha256(data).hexdigest(),
            "identity": {"car_id": c["car_id"], "media_name": c["media_name"]}}))
    with closing(sqlite3.connect(out / "gamedb.sqlite")) as db:
        db.execute("CREATE TABLE Data_Car (Id INTEGER PRIMARY KEY, MediaName TEXT, Rating INTEGER)")
        db.executemany("INSERT INTO Data_Car VALUES (?, ?, ?)", rows)
        db.commit()
    (out / "validation.json").write_text(json.dumps({"cars": [{} for _ in cars]}))
    (out / "audio.json").write_text(json.dumps({"cars": [{"media_name": c["media_name"], "engine_swaps": []}
                                                         for c, _ in cars]}))
    (out / MAP).parent.mkdir(parents=True)
    (out / MAP).write_bytes(mapping(*(entry(m, e) for m, e in engines.items())))
    return out


class Fixture:
    """Two groups (fleet-ao holds the FM4 Apollo, apollo-fh1 the FH1 one), both installed as `base`; the FH1
    Apollo is rebuilt with a new archive, rating and engine donor."""

    def __init__(self, root: Path):
        self.root = root
        data = {"schema": fr.SCHEMA, "version": fr.VERSION, "label": "test", "roots": {}, "groups": {}}
        for name, c in (("fleet-ao", FM4), ("apollo-fh1", FH1)):
            reg = root / f"{name}.sqlite"
            reg.write_bytes(b"")
            data["groups"][name] = {"kind": "pilot", "adapter": "native", "id_registry": str(reg),
                                    "baseline": {"db": "db", "manifest": "xml", "strings": "en", "audio_mapping": "m"},
                                    "cars": [c]}
        self.registry_path = root / "registry.json"
        self.registry_path.write_text(json.dumps(data))
        self.registry = fr.load(self.registry_path)
        self.base = {"fleet-ao": fleet(root / "base/fleet-ao", [(FM4, "fm4")], {FM4["media_name"]: "MCL_720S_18"},
                                       [(12004, FM4["media_name"], 700)]),
                     "apollo-fh1": fleet(root / "base/apollo-fh1", [(FH1, "fh1-old")], {FH1["media_name"]: "OLD"},
                                         [(12041, FH1["media_name"], 600)])}
        self.candidate = {"fleet-ao": self.base["fleet-ao"],
                          "apollo-fh1": fleet(root / "new/apollo-fh1", [(FH1, "fh1-rebuilt")], {FH1["media_name"]: "NEW"},
                                              [(12041, FH1["media_name"], 650)])}
        # The game: both groups' files and rows, the Saab entry no build owns, mounts of both Apollos.
        self.live = root / "game"
        cars = self.live / "media/cars"
        cars.mkdir(parents=True)
        mounts = {}
        for group, c in (("fleet-ao", FM4), ("apollo-fh1", FH1)):
            source = next((self.base[group] / "cars").glob(f"*/{c['media_name']}.zip"))
            shutil.copyfile(source, cars / source.name)
            mounts[c["media_name"]] = fh4_archive.verify(source.read_bytes())
        (self.live / fm.MANIFEST).write_bytes(manifest(mounts))
        (self.live / fm.DB).parent.mkdir(parents=True)
        with closing(sqlite3.connect(self.live / fm.DB)) as db:
            db.execute("CREATE TABLE Data_Car (Id INTEGER PRIMARY KEY, MediaName TEXT, Rating INTEGER)")
            db.executemany("INSERT INTO Data_Car VALUES (?, ?, ?)",
                           [(1, "SAA_99Turbo_78", 1), (12004, FM4["media_name"], 700), (12041, FH1["media_name"], 600)])
            db.commit()
        (self.live / MAP).parent.mkdir(parents=True)
        (self.live / MAP).write_bytes(mapping(entry("EG_SAA_99Turbo_78", "EG_SAA_99Turbo_78"),
                                              entry(FM4["media_name"], "MCL_720S_18"), entry(FH1["media_name"], "OLD")))
        (self.live / fm.EN).parent.mkdir(parents=True)
        (self.live / fm.EN).write_bytes(fh4_archive.pack({"T.str": b"x"})[0])
        # ForzaVista events of two native cars: NEW (the FH1 Apollo's new engine) and MCL_720S_18.
        (self.live / fm.EVENTS).write_bytes(b'<CarEvents>\r\n  <Car friendlyName="NEW" ordinal="5" template="a" />\r\n'
                                            b'  <Car friendlyName="MCL_720S_18" ordinal="6" template="b" />\r\n'
                                            b'</CarEvents>\r\n')
        self.state_path = root / "state.json"
        errors = fm.state_init(self.registry, self.state_path, self.base, self.live, "fleet05")
        assert errors == [], errors
        self.crypto = FakeCrypto()

    def build(self, name="run", groups=("apollo-fh1",)):
        """A sealed READY run through fleet_run.build, the compiler replaced by a copy of the candidate."""
        def compile_fleet(cmd, **kwargs):
            out = Path(cmd[cmd.index("--out") + 1])
            shutil.copytree(self.candidate[out.parent.name], out)
            return SimpleNamespace(returncode=0)
        with mock.patch.object(run, "preflight", lambda *a, **k: ([], {})), \
                mock.patch.object(run, "git_state", lambda *a: {"head": "test"}):
            code = run.build(self.registry, self.root / name, list(groups), runner=compile_fleet, log=lambda m: None)
        assert code == 0
        return self.root / name

    def state(self):
        return fm.GroupState(self.state_path)

    def plan(self, run_path, out="plan", groups=("apollo-fh1",)):
        return fm.merge(self.registry, self.state(), run_path, self.live, self.root / out, list(groups), self.crypto)

    def publish(self, plan_dir):
        """What refresh_overlay does with pairs.txt (the stand-in wrapper is the plaintext)."""
        for line in (Path(plan_dir) / "pairs.txt").read_text(encoding="utf-8").splitlines():
            relative, source = line.split("=", 1)
            (self.live / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, self.live / relative)

    def record(self, run_path, plan_dir, plan=None):
        plan = plan if plan is not None else json.loads((Path(plan_dir) / "plan.json").read_text(encoding="utf-8"))
        return fm.record_installed(self.registry, self.state(), run_path, self.live, plan, plan_dir, "next",
                                   self.crypto)


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Fixture(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def state_bytes(self):
        return self.f.state_path.read_bytes()

    def test_p0_mock_plan_records_nothing(self):
        # Codex's reproduction: no run, no live root, a plan with a conflict used to record apollo-fh1 with no files.
        before = self.state_bytes()
        outcome = fm.record_installed(self.f.registry, self.f.state(), self.f.root / "missing-run",
                                      self.f.root / "missing-live", {"groups": ["apollo-fh1"], "conflicts": ["test"]},
                                      self.f.root / "missing-plan", "next", self.f.crypto)
        self.assertEqual(outcome["recorded"], [])
        self.assertTrue(outcome["errors"])
        self.assertEqual(self.state_bytes(), before)
        # Even a well-formed but conflicting plan is refused before anything is read back.
        outcome = fm.record_installed(self.f.registry, self.f.state(), self.f.root / "missing-run", self.f.live,
                                      {"schema": fm.PLAN_SCHEMA, "version": fm.PLAN_VERSION, "groups": ["apollo-fh1"],
                                       "conflicts": ["test"]}, self.f.root, "next", self.f.crypto)
        self.assertIn("the plan has 1 conflicts", outcome["errors"])
        self.assertEqual(self.state_bytes(), before)

    def test_plan_package_publish_record(self):
        run_path = self.f.build()
        plan = self.f.plan(run_path)
        self.assertEqual(plan["conflicts"], [])
        self.assertEqual(list(plan["ship"]), ["media/cars/EG_GUM_ApolloS_10_FH1.zip"])
        self.assertEqual(plan["changes"], {"db": True, "mapping": True, "en": False, "manifest": True, "events": True})
        self.assertEqual((plan["forzavista"]["added"], plan["forzavista"]["replaced"]), (1, [FH1["media_name"]]))
        summary = fm.package(self.f.registry, self.f.state(), run_path, plan, self.f.root / "plan", self.f.live,
                             self.f.crypto)
        self.assertEqual(sorted(summary["pairs"]),
                         sorted([fm.DB, fm.MANIFEST, MAP, fm.EVENTS, "media/cars/EG_GUM_ApolloS_10_FH1.zip"]))
        before = self.state_bytes()
        self.assertTrue(self.f.record(run_path, self.f.root / "plan")["errors"])     # not published yet
        self.assertEqual(self.state_bytes(), before)
        self.f.publish(self.f.root / "plan")
        outcome = self.f.record(run_path, self.f.root / "plan")
        self.assertEqual(outcome, {"errors": [], "recorded": ["apollo-fh1"]})
        state = self.f.state()
        self.assertEqual(state.base("apollo-fh1"), run_path / "apollo-fh1/fleet")
        self.assertEqual(state.base("fleet-ao"), self.f.base["fleet-ao"])           # untouched
        self.assertEqual(state.drift("apollo-fh1"), [])
        # The FM4 Apollo: entry, mount, row and archive as they were.
        text = (self.f.live / MAP).read_bytes()
        self.assertIn(entry(FM4["media_name"], "MCL_720S_18").encode(), text)
        self.assertIn(entry(FH1["media_name"], "NEW").encode(), text)
        self.assertIn(entry("EG_SAA_99Turbo_78", "EG_SAA_99Turbo_78").encode(), text)
        events = (self.f.live / fm.EVENTS).read_bytes()
        self.assertIn(b'<Car friendlyName="EG_GUM_ApolloS_10_FH1" ordinal="12041" template="a" />', events)
        self.assertNotIn(b'friendlyName="EG_GUM_ApolloS_10"', events)                # fleet-ao was not planned
        live_manifest = (self.f.live / fm.MANIFEST).read_bytes()
        fm4_mount = fh4_archive.verify(next((self.f.base["fleet-ao"] / "cars").glob("*/*.zip")).read_bytes())
        self.assertIn(f'dirstart="{fm4_mount.start}" dirsize="{fm4_mount.size}"'.encode(), live_manifest)
        with closing(sqlite3.connect(self.f.live / fm.DB)) as db:
            self.assertEqual(sorted(db.execute("SELECT * FROM Data_Car")),
                             [(1, "SAA_99Turbo_78", 1), (12004, FM4["media_name"], 700), (12041, FH1["media_name"], 650)])
        # The same plan cannot be recorded twice: the state it was made against has moved.
        self.assertIn("the fleet state changed since the plan", self.f.record(run_path, self.f.root / "plan")["errors"])

    def test_record_rejects_changed_inputs(self):
        run_path = self.f.build()
        self.f.plan(run_path)
        fm.package(self.f.registry, self.f.state(), run_path,
                   json.loads((self.f.root / "plan/plan.json").read_text()), self.f.root / "plan", self.f.live,
                   self.f.crypto)
        self.f.publish(self.f.root / "plan")
        before = self.state_bytes()
        plan = json.loads((self.f.root / "plan/plan.json").read_text())
        cases = {
            "groups": dict(plan, groups=["fleet-ao", "apollo-fh1"]),
            "run": dict(plan, run=dict(plan["run"], ready_sha256="0" * 64)),
            "registry": dict(plan, registry=dict(plan["registry"], sha256="0" * 64)),
            "artifacts": dict(plan, artifacts=dict(plan["artifacts"], **{"new.sqlite": "0" * 64})),
            "version": dict(plan, version=1),
        }
        for name, bad in cases.items():
            with self.subTest(name):
                self.assertTrue(self.f.record(run_path, self.f.root / "plan", bad)["errors"])
        # A run artifact changed after the plan (the archive the plan shipped is no longer the sealed one).
        receipt = next((run_path / "apollo-fh1/fleet/cars").glob("*/build.json"))
        original = receipt.read_bytes()
        receipt.write_bytes(original + b" ")
        errors = self.f.record(run_path, self.f.root / "plan")["errors"]
        self.assertTrue(any("artifact" in e and "changed" in e for e in errors), errors)
        receipt.write_bytes(original)
        # Live state that does not read back as planned: a live archive, the database, a missing mount.
        live_archive = self.f.live / "media/cars/EG_GUM_ApolloS_10_FH1.zip"
        data = live_archive.read_bytes()
        live_archive.unlink()
        self.assertIn("apollo-fh1: live media/cars/EG_GUM_ApolloS_10_FH1.zip is missing",
                      self.f.record(run_path, self.f.root / "plan")["errors"])
        live_archive.write_bytes(data)
        with closing(sqlite3.connect(self.f.live / fm.DB)) as db:
            db.execute("UPDATE Data_Car SET Rating = 1 WHERE Id = 12004")
            db.commit()
        self.assertIn(f"live {fm.DB} does not read back as planned", self.f.record(run_path, self.f.root / "plan")["errors"])
        self.assertEqual(self.state_bytes(), before)

    def test_baseline_drift(self):
        run_path = self.f.build()
        (self.f.base["apollo-fh1"] / "gamedb.sqlite").write_bytes(b"rebuilt in place")
        plan = self.f.plan(run_path)
        self.assertTrue(any(c.startswith("baseline drift: apollo-fh1 base: gamedb.sqlite changed") for c in plan["conflicts"]),
                        plan["conflicts"])

    def test_plan_refuses_runs_it_cannot_trust(self):
        run_path = self.f.build()
        with self.assertRaises(fm.Refused):                     # partial run as a full fleet
            fm.merge(self.f.registry, self.f.state(), run_path, self.f.live, self.f.root / "p1", None, self.f.crypto)
        with self.assertRaises(fm.Refused):                     # group not in the run
            self.f.plan(run_path, "p2", ("fleet-ao",))
        with self.assertRaises(fm.Refused):                     # unknown group
            self.f.plan(run_path, "p3", ("wave-typo",))
        (run_path / run.READY).write_text(json.dumps({"groups": ["apollo-fh1"], "partial": True}))
        with self.assertRaises(fm.Refused) as refused:          # legacy unsealed READY
            self.f.plan(run_path, "p4")
        self.assertIn("legacy unsealed READY", refused.exception.errors[0])
        self.assertFalse((self.f.root / "p4").exists())

    def test_registry_changed_since_the_run(self):
        run_path = self.f.build()
        self.f.registry_path.write_text(self.f.registry_path.read_text() + " ")
        with self.assertRaises(fm.Refused) as refused:
            self.f.plan(run_path)
        self.assertIn("the registry changed since the run was built", refused.exception.errors)

    def test_package_refuses_live_changes_since_the_plan(self):
        run_path = self.f.build()
        plan = self.f.plan(run_path)
        (self.f.live / MAP).write_bytes((self.f.live / MAP).read_bytes() + b"\r\n")
        with self.assertRaises(fm.Refused) as refused:
            fm.package(self.f.registry, self.f.state(), run_path, plan, self.f.root / "plan", self.f.live, self.f.crypto)
        self.assertIn(f"live {MAP} changed since the plan: plan again", refused.exception.errors)

    def test_new_car_without_a_mount_is_a_conflict(self):
        (self.f.live / fm.MANIFEST).write_bytes(manifest({}))
        plan = self.f.plan(self.f.build())
        self.assertTrue(any("not mounted" in c for c in plan["conflicts"]), plan["conflicts"])

    def test_kept_live_file_must_stay_as_kept(self):
        # A later overlay replaced the FH1 archive live; the candidate rebuilds nothing new for it -> kept.
        self.f.candidate["apollo-fh1"] = self.f.base["apollo-fh1"]
        run_path = self.f.build()
        live_archive = self.f.live / "media/cars/EG_GUM_ApolloS_10_FH1.zip"
        live_archive.write_bytes(archive("overlay"))
        (self.f.live / fm.MANIFEST).write_bytes(manifest({FM4["media_name"]: fh4_archive.verify(archive("fm4")),
                                                          FH1["media_name"]: fh4_archive.verify(archive("overlay"))}))
        plan = self.f.plan(run_path)
        self.assertEqual(plan["kept_files"], {"media/cars/EG_GUM_ApolloS_10_FH1.zip": fr.digest(live_archive)})
        self.assertEqual(plan["ship"], {})


class JournalTests(unittest.TestCase):
    def test_journal_entries_survive_and_their_packs_are_not_shipped(self):
        registry = SimpleNamespace(keep_live_mapping=lambda: {"eg_saa_99turbo_78", "eg_sal_s281_06"})
        saab = entry("EG_SAA_99Turbo_78", "EG_SAA_99Turbo_78")
        s281 = entry("EG_SAL_S281_06", "GRANULAR")
        live = mapping(saab, s281).decode()
        result = fm.Result()
        report = fm.journal_kept(registry, live, live, {"media/cars/EG_X.zip": {}}, result)
        self.assertEqual((result.conflicts, report["eg_saa_99turbo_78"]), ([], {"mapping": "kept", "shipped": []}))
        result = fm.Result()
        fm.journal_kept(registry, live, mapping(saab, entry("EG_SAL_S281_06", "DONOR")).decode(),
                        {"media/stripped/mediaoverride/rc0/audio/enginesynth/pc/EG_SAL_S281_06_Eng.zip": {},
                         "media/audio/MasterBank.strings.bank": {}}, result)
        self.assertEqual(len(result.conflicts), 4, result.conflicts)   # entry changed, pack, and the bank twice
        result = fm.Result()
        fm.journal_kept(registry, live, mapping(s281).decode(), {}, result)
        self.assertIn("journal: eg_saa_99turbo_78 engine-mapping entry would be dropped", result.conflicts)


class PackageIntegrityTests(unittest.TestCase):
    """record against a package that does not match its plan (published or not)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.f = Fixture(Path(self.tmp.name))
        self.run = self.f.build()
        self.plan_dir = self.f.root / "plan"
        self.f.plan(self.run)
        fm.package(self.f.registry, self.f.state(), self.run, self.plan(), self.plan_dir, self.f.live, self.f.crypto)
        self.f.publish(self.plan_dir)
        self.before = self.f.state_path.read_bytes()

    def tearDown(self):
        self.tmp.cleanup()

    def plan(self):
        return json.loads((self.plan_dir / "plan.json").read_text())

    def errors(self, plan=None):
        outcome = self.f.record(self.run, self.plan_dir, plan)
        self.assertEqual(self.f.state_path.read_bytes(), self.before)
        return outcome["errors"]

    def test_missing_audio_mapping_pair(self):
        package = json.loads((self.plan_dir / "package.json").read_text())
        del package["pairs"][MAP]
        (self.plan_dir / "package.json").write_text(json.dumps(package))
        lines = [l for l in (self.plan_dir / "pairs.txt").read_text().splitlines() if not l.startswith(MAP)]
        (self.plan_dir / "pairs.txt").write_text("".join(l + "\n" for l in lines))
        self.assertIn(f"package lacks {MAP}", self.errors())

    def test_missing_audio_mapping_artifact(self):
        (self.plan_dir / "CarEngineEventMapping.xml").unlink()
        self.assertIn("plan artifact CarEngineEventMapping.xml is missing or changed", self.errors())

    def test_changed_expected(self):
        plan = self.plan()
        # Claim the mapping stays as it was: expected and changes edited together, as a hand edit would.
        plan["expected"]["mapping"] = plan["live_before"]["mapping"]
        plan["changes"]["mapping"] = False
        errors = self.errors(plan)
        self.assertIn("the plan's expected digests do not follow from its artifacts", errors)
        (self.plan_dir / "plan.json").write_text(json.dumps(plan))
        errors = self.errors()
        self.assertIn("package.json was made for another plan.json", errors)

    def test_changed_changes(self):
        plan = self.plan()
        plan["changes"]["events"] = False
        self.assertIn("the plan's changes do not follow from its expected and live_before digests", self.errors(plan))

    def test_pair_file_changed_or_relisted(self):
        pairs = (self.plan_dir / "pairs.txt").read_text()
        (self.plan_dir / "pairs.txt").write_text(pairs.replace("EN.zip", "EN2.zip") + f"{fm.EN}=x\n")
        self.assertIn("pairs.txt differs from package.json", self.errors())
        (self.plan_dir / "pairs.txt").write_text(pairs)
        events = self.plan_dir / "CarEventMapping.xml"
        events.write_bytes(events.read_bytes() + b" ")
        errors = self.errors()
        self.assertIn(f"pair {fm.EVENTS} is missing or differs from package.json", errors)

    def test_ship_not_from_the_sealed_run(self):
        plan = self.plan()
        item = plan["ship"]["media/cars/EG_GUM_ApolloS_10_FH1.zip"]
        item["source"] = str(next((self.f.base["apollo-fh1"] / "cars").glob("*/*.zip")))
        self.assertIn("ship media/cars/EG_GUM_ApolloS_10_FH1.zip is not the sealed build's file", self.errors(plan))

    def test_unpackaged_plan(self):
        (self.plan_dir / "package.json").unlink()
        self.assertTrue(any("package the plan first" in e for e in self.errors()))


class StateTests(unittest.TestCase):
    def test_state_init_reads_the_game_back_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Fixture(Path(tmp))
            errors = fm.state_init(f.registry, f.state_path, f.base, f.live, "again")
            self.assertEqual(errors, [f"{f.state_path} exists: state-init only creates a new state"])
            (f.live / "media/cars/EG_GUM_ApolloS_10.zip").write_bytes(b"manual")
            errors = fm.state_init(f.registry, Path(tmp) / "other.json", f.base, f.live, "again")
            self.assertEqual(errors, ["fleet-ao: live media/cars/EG_GUM_ApolloS_10.zip is not this build's"])
            self.assertFalse((Path(tmp) / "other.json").exists())

    def test_legacy_state_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text(json.dumps({"groups": {"m20b": {"label": "fleet05", "fleet": "x", "files": {}}}}))
            with self.assertRaises(fm.Refused):
                fm.GroupState(path)

    def test_record_all_is_one_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = fm.GroupState(Path(tmp) / "state.json")
            state.record_all({"a": {"fleet": "A", "artifacts": {}}, "b": {"fleet": "B", "artifacts": {}}})
            again = fm.GroupState(Path(tmp) / "state.json")
            self.assertEqual((again.base("a"), again.base("b")), (Path("A"), Path("B")))
            self.assertFalse((Path(tmp) / "state.json.tmp").exists())


class MountTests(unittest.TestCase):
    def test_patch_is_byte_exact_and_reports_missing(self):
        old, new = fh4_archive.verify(archive("a")), fh4_archive.verify(archive("bbbb"))
        data = manifest({"EG_A": old, "EG_B": old})
        patched, missing = fm.patch_mounts(data, {fh4_archive.mount_path("EG_A"): new,
                                                  fh4_archive.mount_path("EG_C"): new})
        self.assertEqual(patched, manifest({"EG_A": new, "EG_B": old}))
        self.assertEqual(missing, [fh4_archive.mount_path("EG_C")])


if __name__ == "__main__":
    unittest.main()
