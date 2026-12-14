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

    def test_ir_stamp_follows_the_extractor_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, ir = Path(tmp) / "repo", Path(tmp) / "ir"
            for relative in run.EXTRACTORS["fm4"]:
                (repo / relative).parent.mkdir(parents=True, exist_ok=True)
                (repo / relative).write_text("v1")
            ir.mkdir()
            self.assertEqual(run.ir_status(ir, "fm4", repo), "unstamped")
            run.write_ir_stamp(ir, "fm4", repo)
            self.assertEqual(run.ir_status(ir, "fm4", repo), "current")
            self.assertEqual(run.ir_status(ir, "fh1", repo), "stale")       # stamp of another game
            (repo / run.EXTRACTORS["fm4"][0]).write_text("v2")
            self.assertEqual(run.ir_status(ir, "fm4", repo), "stale")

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
                self.assertEqual(len(errors), 1)
                self.assertIn("is stale", errors[0])


class CliTests(unittest.TestCase):
    def test_check_fleet05(self):
        # Registry consistency only (ID registries live outside the repo and are skipped when absent).
        registry = fr.load(Path(run.PACKAGE) / "fleet" / "fleet05.json")
        self.assertEqual(fr.check(registry), [])


if __name__ == "__main__":
    unittest.main()
