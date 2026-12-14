"""Fleet runs: failures propagate, READY only after verification, stale IR and resume markers (offline)."""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from . import fleet_registry as fr
from . import fleet_run as run
from .test_fleet_registry import APOLLOS, registry_data, write_group


class MarkerTests(unittest.TestCase):
    def test_done_marker_names_its_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            self.assertFalse(run.done_is_current(folder, "k"))
            (folder / "done").write_text("1")                       # run_wave.py's legacy marker
            self.assertFalse(run.done_is_current(folder, "k"))
            run.write_done(folder, "k")
            self.assertTrue(run.done_is_current(folder, "k"))
            self.assertFalse(run.done_is_current(folder, "other"))

    def test_missing_extractor_file_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(FileNotFoundError):
                run.extractor_digest("fm2", Path(tmp))

    def test_zip_only_needs_an_identical_catalogue(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b, c = (Path(tmp) / n for n in "abc")
            a.write_bytes(b"db")
            b.write_bytes(b"db")
            c.write_bytes(b"other")
            self.assertTrue(run.zip_only_allowed(a, b))
            self.assertFalse(run.zip_only_allowed(a, c))
            self.assertFalse(run.zip_only_allowed(a, Path(tmp) / "missing"))


class GroupSelectionTests(unittest.TestCase):
    def setUp(self):
        self.registry = fr.parse(registry_data(APOLLOS))

    def test_unknown_or_repeated_groups_fail(self):
        self.assertEqual(run.select_groups(self.registry, None), ["fleet-ao", "apollo-fh1"])
        with self.assertRaises(ValueError):
            run.select_groups(self.registry, ["fleet-ao", "wave-typo"])
        with self.assertRaises(ValueError):
            run.select_groups(self.registry, ["fleet-ao", "fleet-ao"])

    def test_command(self):
        data = registry_data({"m20b": ("fm2", [{"source_key": "fm2:sub_x", "source_game": "fm2", "source_id": 1,
                                                 "car_id": 9, "media_name": "EG_SUB_X", "ir": "IR"}], False)})
        data["groups"]["m20b"]["adapter_options"] = {"dash_media": "D"}
        group = fr.parse(data).groups["m20b"]
        cmd = run.group_command(group, Path("OUT"), python="py", materials="MAT")
        self.assertEqual(cmd[:7], ["py", "-B", "-m", "expanded_garage", "compile-fleet", "--adapter", "fm2"])
        self.assertIn("dash_media=D", cmd)
        self.assertNotIn("--fh4-audio-mapping", cmd)
        self.assertEqual(cmd[cmd.index("--ir") + 1], "IR")
        group = fr.parse(registry_data(APOLLOS)).groups["fleet-ao"]
        self.assertIn("--fh4-audio-mapping", run.group_command(group, Path("OUT"), python="py", materials="MAT"))


class BuildTests(unittest.TestCase):
    """build() with a stand-in compiler: the run's control flow, not the converter."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        data = registry_data(APOLLOS)
        for name, group in data["groups"].items():
            registry = self.root / f"{name}.sqlite"
            registry.write_bytes(b"")
            group["id_registry"] = str(registry)
        self.registry = fr.parse(data)
        self.logs = []
        patches = [mock.patch.object(run, "preflight", lambda *a, **k: ([], {})),
                   mock.patch.object(run, "git_state", lambda *a: {"head": "test"})]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def runner(self, fail=()):
        def compile_fleet(cmd, **kwargs):
            out = Path(cmd[cmd.index("--out") + 1]).parent
            group = self.registry.groups[out.name]
            if out.name in fail:
                return SimpleNamespace(returncode=1)
            write_group(out, [{"source_key": c.source_key, "car_id": c.car_id, "media_name": c.media_name}
                              for c in group.cars])
            (out / "fleet").rename(out / "built")      # write_group makes <out>/fleet; keep the layout explicit
            (out / "built").rename(out / "fleet")
            return SimpleNamespace(returncode=0)
        return compile_fleet

    def test_all_groups_ready(self):
        code = run.build(self.registry, self.root / "run", runner=self.runner(), log=self.logs.append)
        self.assertEqual(code, 0, self.logs)
        self.assertTrue(run.is_ready(self.root / "run"))
        manifest = json.loads((self.root / "run/run.json").read_text())
        self.assertEqual({g: r["exit"] for g, r in manifest["results"].items()}, {"fleet-ao": 0, "apollo-fh1": 0})

    def test_failed_group_fails_the_run(self):
        code = run.build(self.registry, self.root / "run", runner=self.runner(fail={"fleet-ao"}), log=self.logs.append)
        self.assertEqual(code, 1)
        self.assertFalse((self.root / "run" / run.READY).exists())
        self.assertIn("FAILED groups: fleet-ao; no READY", self.logs)

    def test_partial_run_is_not_a_full_fleet(self):
        code = run.build(self.registry, self.root / "run", ["apollo-fh1"], runner=self.runner(), log=self.logs.append)
        self.assertEqual(code, 0, self.logs)
        self.assertTrue(run.is_ready(self.root / "run", full=False))
        self.assertFalse(run.is_ready(self.root / "run"))

    def test_run_folder_is_never_reused(self):
        (self.root / "run").mkdir()
        with self.assertRaises(SystemExit):
            run.build(self.registry, self.root / "run", runner=self.runner(), log=self.logs.append)

    def test_verification_failure_blocks_ready(self):
        def wrong(cmd, **kwargs):
            result = self.runner()(cmd, **kwargs)
            out = Path(cmd[cmd.index("--out") + 1])
            (out / "validation.json").unlink()
            return result
        code = run.build(self.registry, self.root / "run", runner=wrong, log=self.logs.append)
        self.assertEqual(code, 1)
        self.assertFalse((self.root / "run" / run.READY).exists())

    def test_preflight_failure_stops_before_compiling(self):
        with mock.patch.object(run, "preflight", lambda *a, **k: (["x: IR of EG_X is stale"], {})):
            code = run.build(self.registry, self.root / "run", runner=self.runner(), log=self.logs.append)
        self.assertEqual(code, 2)
        self.assertFalse((self.root / "run").exists())


class PreflightTests(unittest.TestCase):
    def test_stale_and_unstamped_irs(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            data = registry_data(APOLLOS)
            for name, group in data["groups"].items():
                for key in group["baseline"]:
                    (tmp / f"{name}-{key}").write_bytes(b"x")
                    group["baseline"][key] = str(tmp / f"{name}-{key}")
                for car in group["cars"]:
                    ir = tmp / name / "ir"
                    ir.mkdir(parents=True)
                    (ir / "vehicle.json").write_text(json.dumps({"vehicle": {"source_game": car["source_game"],
                                                                             "source_id": car["source_id"]}}))
                    car["ir"] = str(ir)
            registry = fr.parse(data)
            with mock.patch.object(fr, "check_id_registries", lambda r: []):
                errors, _ = run.preflight(registry, list(registry.groups))
                self.assertEqual(sum("is unstamped" in e for e in errors), 2, errors)
                errors, inputs = run.preflight(registry, list(registry.groups), allow_unstamped=True)
                self.assertEqual(errors, [])
                self.assertEqual(inputs["apollo-fh1"]["irs"]["EG_GUM_ApolloS_10_FH1"]["status"], "unstamped")
                (tmp / "apollo-fh1/ir" / run.STAMP).write_text(json.dumps({"game": "fh1", "extractor": "old"}))
                errors, _ = run.preflight(registry, list(registry.groups), allow_unstamped=True)
                self.assertEqual(errors, [])                    # a v1 stamp proves nothing: unstamped
                stamp = {"schema": run.STAMP_SCHEMA, "version": run.STAMP_VERSION, "game": "fh1", "extractor": "old"}
                (tmp / "apollo-fh1/ir" / run.STAMP).write_text(json.dumps(stamp))
                errors, _ = run.preflight(registry, list(registry.groups), allow_unstamped=True)
                self.assertEqual(len(errors), 1)
                self.assertIn("is stale", errors[0])


def fake_repo(root: Path, game="fm4", text="v1") -> Path:
    repo = root / "repo"
    for relative in run.EXTRACTORS[game]:
        (repo / relative).parent.mkdir(parents=True, exist_ok=True)
        (repo / relative).write_text(text)
    return repo


def fake_ir(folder: Path, source: Path, blob=b"blob") -> Path:
    (folder / "blobs").mkdir(parents=True)
    (folder / "blobs/a").write_bytes(blob)
    (folder / "vehicle.json").write_text(json.dumps({
        "vehicle": {"source_game": "fm4", "source_id": 1, "media_name": "X"},
        "assets": {"a": {"path": "blobs/a", "sources": [{"container": str(source), "entry": "x"}]}}}))
    return folder


class StampTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = fake_repo(self.root)
        self.source = self.root / "source.zip"
        self.source.write_bytes(b"disc")
        self.ir = fake_ir(self.root / "ir", self.source)

    def tearDown(self):
        self.tmp.cleanup()

    def status(self, game="fm4"):
        return run.ir_status(self.ir, game, (self.repo,))

    def test_stamp_binds_code_content_inputs_and_dependencies(self):
        self.assertEqual(self.status(), "unstamped")
        dependency = self.root / "gauge-ir"
        dependency.mkdir()
        (dependency / "vehicle.json").write_text("{}")
        stamp = run.stamp_extraction(self.ir, "fm4", ["extract"], [dependency], (self.repo,))
        self.assertEqual(stamp["inputs"][str(self.source)]["sha256"], fr.digest(self.source))
        self.assertEqual(self.status(), "current")
        self.assertEqual(self.status("fh1"), "stale")                       # stamp of another game
        (self.ir / "blobs/a").write_bytes(b"edited")
        self.assertEqual(self.status(), "modified")
        (self.ir / "blobs/a").write_bytes(b"blob")
        self.assertEqual(self.status(), "current")
        (dependency / "vehicle.json").write_text('{"changed": 1}')
        self.assertEqual(self.status(), "dependency-changed")
        (dependency / "vehicle.json").write_text("{}")
        self.source.write_bytes(b"another disc")
        self.assertEqual(self.status(), "input-changed")
        self.source.unlink()
        self.assertEqual(self.status(), "input-missing")
        self.source.write_bytes(b"disc")
        self.assertEqual(self.status(), "current")                          # same bytes again
        (self.repo / run.EXTRACTORS["fm4"][0]).write_text("v2")
        self.assertEqual(self.status(), "stale")

    def test_legacy_stamp_is_not_current(self):
        (self.ir / run.STAMP).write_text(json.dumps({"game": "fm4", "extractor": run.extractor_digest("fm4", (self.repo,))}))
        self.assertEqual(self.status(), "unstamped")

    def test_restamping_needs_an_identical_reextraction(self):
        def extractor(blob, code=0):
            def runner(cmd, **kwargs):
                if not code:
                    fake_ir(Path(cmd[-1]), self.source, blob)
                return SimpleNamespace(returncode=code)
            return runner
        ok, reason = run.prove_ir(self.ir, "fm4", ["extract", "{out}"], roots=(self.repo,),
                                  runner=extractor(b"different"), scratch=self.root)
        self.assertEqual((ok, reason, self.status()), (False, "re-extraction differs from the IR", "unstamped"))
        ok, reason = run.prove_ir(self.ir, "fm4", ["extract", "{out}"], roots=(self.repo,),
                                  runner=extractor(b"blob", code=3), scratch=self.root)
        self.assertEqual((ok, self.status()), (False, "unstamped"))
        ok, reason = run.prove_ir(self.ir, "fm4", ["extract", "{out}"], roots=(self.repo,),
                                  runner=extractor(b"blob"), scratch=self.root)
        self.assertEqual((ok, self.status()), (True, "current"))
        self.assertEqual(run.read_stamp(self.ir)["evidence"], "reextract")

    def test_extractor_files_are_searched_in_the_main_checkout(self):
        other = self.root / "worktree"
        other.mkdir()
        self.assertEqual(run.extractor_digest("fm4", (other, self.repo)), run.extractor_digest("fm4", (self.repo,)))
        registry = SimpleNamespace(roots={"repo": str(self.repo)})
        self.assertEqual(run.code_roots(registry, other), (other, self.repo))


class ExtractStampTests(unittest.TestCase):
    def test_extract_stamps_its_ir(self):
        from . import __main__ as cli
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            source = tmp / "disc.zip"
            source.write_bytes(b"disc")

            def extract(root, dlc, car, ir_path, *rest):
                fake_ir(Path(ir_path), source)
            with mock.patch.object(cli.fm4, "build", extract),                     mock.patch.object(cli.vehicle_ir, "load", lambda p: json.loads((Path(p) / "vehicle.json").read_text())):
                cli.main(["extract", "--source", "fm4", "--car", "X", "--fm4-root", str(tmp), "--out", str(tmp / "out")])
            self.assertEqual(run.ir_status(tmp / "out", "fm4"), "current")
            stamp = run.read_stamp(tmp / "out")
            self.assertEqual((stamp["evidence"], stamp["command"][:3]), ("extraction", ["expanded_garage", "extract", "--source"]))


class CheckRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        data = registry_data(APOLLOS)
        for name, group in data["groups"].items():
            (self.root / f"{name}.sqlite").write_bytes(b"")
            group["id_registry"] = str(self.root / f"{name}.sqlite")
        path = self.root / "registry.json"
        path.write_text(json.dumps(data))
        self.registry = fr.load(path)

        def compile_fleet(cmd, **kwargs):
            out = Path(cmd[cmd.index("--out") + 1]).parent
            write_group(out, [{"source_key": c.source_key, "car_id": c.car_id, "media_name": c.media_name}
                              for c in self.registry.groups[out.name].cars])
            return SimpleNamespace(returncode=0)
        with mock.patch.object(run, "preflight", lambda *a, **k: ([], {})), \
                mock.patch.object(run, "git_state", lambda *a: {"head": "test"}):
            self.assertEqual(run.build(self.registry, self.root / "run", runner=compile_fleet, log=lambda m: None), 0)
        self.run = self.root / "run"

    def tearDown(self):
        self.tmp.cleanup()

    def test_sealed_run_is_accepted(self):
        errors, facts = run.check_run(self.registry, self.run)
        self.assertEqual(errors, [])
        self.assertEqual(facts["groups"], ["fleet-ao", "apollo-fh1"])
        self.assertIn("gamedb.sqlite", facts["outputs"]["apollo-fh1"])

    def test_changed_added_or_missing_artifacts(self):
        fleet = self.run / "apollo-fh1/fleet"
        (fleet / "gamedb.sqlite").write_bytes(b"changed")
        (fleet / "extra.txt").write_text("x")
        (fleet / "audio.json").unlink()
        errors, _ = run.check_run(self.registry, self.run, ["apollo-fh1"])
        self.assertEqual(sorted(errors), ["apollo-fh1 artifact: audio.json is missing",
                                          "apollo-fh1 artifact: extra.txt was added",
                                          "apollo-fh1 artifact: gamedb.sqlite changed"])
        self.assertEqual(run.check_run(self.registry, self.run, ["fleet-ao"])[0], [])

    def test_groups_registry_and_run_json(self):
        self.assertIn("group wave-x is not registered", run.check_run(self.registry, self.run, ["wave-x"])[0])
        self.assertIn("a group is requested twice", run.check_run(self.registry, self.run, ["fleet-ao", "fleet-ao"])[0])
        self.assertIn("no groups requested", run.check_run(self.registry, self.run, [])[0])
        (self.run / "run.json").write_text("{}")
        self.assertIn("run.json is missing or changed since READY", run.check_run(self.registry, self.run)[0])
        self.registry.path.write_text(self.registry.path.read_text() + " ")
        self.assertIn("the registry changed since the run was built", run.check_run(self.registry, self.run)[0])

    def test_unsealed_or_missing_ready(self):
        (self.run / run.READY).write_text(json.dumps({"groups": ["fleet-ao"], "partial": False}))
        self.assertIn("legacy unsealed", run.check_run(self.registry, self.run)[0][0])
        (self.run / run.READY).unlink()
        self.assertIn("has no READY", run.check_run(self.registry, self.run)[0][0])


class CliTests(unittest.TestCase):
    def test_check_fleet05(self):
        # Registry consistency only (ID registries live outside the repo and are skipped when absent).
        registry = fr.load(Path(run.PACKAGE) / "fleet" / "fleet05.json")
        self.assertEqual(fr.check(registry), [])


if __name__ == "__main__":
    unittest.main()
