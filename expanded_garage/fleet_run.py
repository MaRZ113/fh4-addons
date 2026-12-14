"""Fleet builds from the registry: extract, compile, merge and publish are separate steps, and a build is only
ready when every group of it compiled and verified.

  python -m expanded_garage.fleet_run check   --registry R
  python -m expanded_garage.fleet_run verify  --registry R --run DIR          (or --outputs from the registry)
  python -m expanded_garage.fleet_run build   --registry R --run DIR [--groups a,b] [--allow-unstamped-ir]
  python -m expanded_garage.fleet_run stamp-ir --game fm4 IR...

A build run lives in its own folder (DIR/<group>/fleet, one per group, never reused: an existing DIR is refused).
run.json records the revision plus a digest of local changes, the registry, baselines, ID registries, adapter
inputs, IR digests and the environment; READY is written last, only when every group exited 0 and
fleet_registry.verify_outputs found nothing. Any failed or skipped step exits non-zero.

IR stamps: an extraction writes extract-stamp.json (the digest of the extractor code for its source game) beside
vehicle.json. A compile refuses IRs whose stamp is stale (extractor changed since) and, unless
--allow-unstamped-ir is given, IRs without a stamp; the run records which it accepted."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

from . import fleet_registry as fr

PACKAGE = Path(__file__).resolve().parent
REPO = PACKAGE.parent
STAMP = "extract-stamp.json"
READY = "READY"
# Code that turns a source game's files into Vehicle IR (repo-relative). Pilot stagers live outside the package
# (untracked pilot folders); a missing file makes the stamp unknowable and is an error.
EXTRACTORS = {
    "fm4": ("expanded_garage/fm4.py", "expanded_garage/vehicle_ir.py", "expanded_garage/__main__.py"),
    "fh1": ("expanded_garage/fm4.py", "expanded_garage/vehicle_ir.py", "expanded_garage/__main__.py",
            "expanded_garage/fh1_effects.py"),
    "fm2": ("expanded_garage/fm4.py", "expanded_garage/vehicle_ir.py", "FM2_M20b_Pilot/stage_fm2.py",
            "FM2_M20b_Pilot/geometry_fm2.py"),
    "fm3": ("expanded_garage/fm4.py", "expanded_garage/vehicle_ir.py", "FM3_Cayman_Pilot/extract_cayman.py",
            "FM3_Cayman_Pilot/stage_dash.py", "FM3_Cayman_Pilot/stage_wing_and_gear.py"),
}
# Same for every group (rebuild_rims.py / rebuild_pilots.sh); group env adds to it.
BASE_ENV = {"EXPANDED_GARAGE_PAINT_MATI": "source", "EXPANDED_GARAGE_TRACEBACK": "1", "PYTHONUNBUFFERED": "1"}


def file_digest(path) -> str:
    return fr.digest(path)


def tree_digest(folder) -> str:
    h = sha256()
    folder = Path(folder)
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        h.update(path.relative_to(folder).as_posix().encode() + b"\0" + bytes.fromhex(file_digest(path)))
    return h.hexdigest()


def code_digest(files, repo=REPO) -> str:
    h = sha256()
    for relative in files:
        path = Path(repo) / relative
        if not path.is_file():
            raise FileNotFoundError(f"extractor file {relative} is missing")
        h.update(relative.encode() + b"\0" + path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return h.hexdigest()


def extractor_digest(game: str, repo=REPO) -> str:
    return code_digest(EXTRACTORS[game], repo)


def write_ir_stamp(ir, game: str, repo=REPO):
    stamp = {"game": game, "extractor": extractor_digest(game, repo), "files": list(EXTRACTORS[game])}
    (Path(ir) / STAMP).write_text(json.dumps(stamp, indent=1), encoding="utf-8")
    return stamp


def ir_status(ir, game: str, repo=REPO) -> str:
    """current | stale | unstamped (a stamp of another game counts as stale)."""
    path = Path(ir) / STAMP
    if not path.is_file():
        return "unstamped"
    stamp = json.loads(path.read_text(encoding="utf-8"))
    return "current" if stamp.get("game") == game and stamp.get("extractor") == extractor_digest(game, repo) else "stale"


def write_done(folder, key: str):
    """Resume marker that names what it was made from (run_wave.py's bare `done` trusted any earlier result)."""
    (Path(folder) / "done").write_text(json.dumps({"key": key}), encoding="utf-8")


def done_is_current(folder, key: str) -> bool:
    path = Path(folder) / "done"
    if not path.is_file():
        return False
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("key") == key
    except (json.JSONDecodeError, AttributeError):
        return False                                  # legacy marker ("1"): no key, so never current


def git_state(repo=REPO) -> dict:
    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=True).stdout
    head = git("rev-parse", "HEAD").decode().strip()
    diff = git("diff", "HEAD", "--binary", "--", "expanded_garage")
    untracked = git("ls-files", "--others", "--exclude-standard", "-z", "--", "expanded_garage").split(b"\0")
    h = sha256(diff)
    for name in sorted(u for u in untracked if u):
        h.update(name + b"\0" + (Path(repo) / name.decode()).read_bytes())
    return {"head": head, "dirty": bool(diff.strip() or any(untracked)), "local_changes_sha256": h.hexdigest()}


def zip_only_allowed(installed_db, candidate_db) -> bool:
    """Shipping archives without the database is only safe when the catalogue is byte-identical."""
    return Path(installed_db).is_file() and Path(candidate_db).is_file() and \
        file_digest(installed_db) == file_digest(candidate_db)


def group_command(group: fr.Group, out: Path, python=sys.executable, materials=None) -> list:
    materials = materials or REPO / "game/ForzaHorizon4/media/cars/_library/Materials.zip"
    cmd = [python, "-B", "-m", "expanded_garage", "compile-fleet", "--adapter", group.adapter]
    for key, value in sorted(group.adapter_options.items()):
        cmd += ["--adapter-option", f"{key}={value}"]
    cmd += ["--target", "fh4", "--fh4-db", group.baseline["db"], "--fh4-manifest", group.baseline["manifest"],
            "--fh4-materials", str(materials), "--fh4-strings", group.baseline["strings"]]
    if group.baseline.get("audio_mapping"):
        cmd += ["--fh4-audio-mapping", group.baseline["audio_mapping"]]
    cmd += ["--registry", str(out / "registry.sqlite")]
    for car in group.cars:
        cmd += ["--ir", car.ir]
    cmd += ["--out", str(out / "fleet")]
    return [str(c) for c in cmd]


def group_env(group: fr.Group, base=None) -> dict:
    tools = REPO / "tools/ForzaStudioEVO_0.0.7"
    env = dict(base if base is not None else os.environ)
    env.update(BASE_ENV)
    env.update({"PYTHONPATH": os.pathsep.join([str(REPO), str(REPO / "tools")]),
                "EXPANDED_GARAGE_TEXCONV": str(tools / "texconv.exe"),
                "EXPANDED_GARAGE_VGMSTREAM": str(tools / "vgmstream/vgmstream-cli.exe"),
                "EXPANDED_GARAGE_AUDIO_GLOBALS": str(REPO / "game/ForzaHorizon4/media/audio/AudioGlobals.xml")})
    env.update(group.env)
    return env


def select_groups(registry: fr.Registry, names) -> list:
    if not names:
        return list(registry.groups)
    unknown = [n for n in names if n not in registry.groups]
    if unknown:
        raise ValueError(f"unknown groups: {', '.join(unknown)} (known: {', '.join(registry.groups)})")
    if len(set(names)) != len(names):
        raise ValueError("a group is named twice")
    return list(names)


def preflight(registry: fr.Registry, groups, allow_unstamped=False) -> tuple[list, dict]:
    """Registry, ID registries, inputs and IR freshness. Returns (errors, inputs record)."""
    errors = fr.check(registry) + fr.check_id_registries(registry)
    inputs = {}
    for name in groups:
        group = registry.groups[name]
        record = {"id_registry": None, "baseline": {}, "adapter_options": {}, "irs": {}}
        if Path(group.id_registry).is_file():
            record["id_registry"] = file_digest(group.id_registry)
        for key, path in group.baseline.items():
            if not Path(path).is_file():
                errors.append(f"{name}: baseline {key} {path} is missing")
            else:
                record["baseline"][key] = file_digest(path)
        media = group.adapter_options.get("dash_media")
        if media:
            if not Path(media).is_dir():
                errors.append(f"{name}: dash_media {media} is missing")
            else:
                from .adapters.fm3 import dash_media_digest
                actual = dash_media_digest(Path(media))
                pinned = group.adapter_options.get("dash_media_sha256")
                if pinned and actual != pinned:
                    errors.append(f"{name}: dash_media {media} differs from its pinned digest")
                record["adapter_options"]["dash_media"] = actual
        for car in group.cars:
            vehicle = Path(car.ir) / "vehicle.json"
            if not vehicle.is_file():
                errors.append(f"{name}: IR {car.ir} is missing")
                continue
            status = ir_status(car.ir, car.source_game)
            if status == "stale" or (status == "unstamped" and not allow_unstamped):
                errors.append(f"{name}: IR of {car.media_name} is {status} (extractor changed or never stamped): "
                              f"re-extract it, or pass --allow-unstamped-ir for legacy IRs")
            ir = json.loads(vehicle.read_text(encoding="utf-8"))["vehicle"]
            if (ir["source_game"], int(ir["source_id"])) != (car.source_game, car.source_id):
                errors.append(f"{name}: IR {car.ir} is {ir['source_game']}:{ir['source_id']}, registered "
                              f"{car.source_game}:{car.source_id}")
            record["irs"][car.media_name] = {"status": status, "vehicle_json": file_digest(vehicle)}
        inputs[name] = record
    return errors, inputs


def build(registry: fr.Registry, run: Path, names=None, allow_unstamped=False, runner=subprocess.run,
          python=sys.executable, log=print) -> int:
    run = Path(run)
    groups = select_groups(registry, names)
    if run.exists():
        raise SystemExit(f"run folder {run} exists: every run gets a new one")
    errors, inputs = preflight(registry, groups, allow_unstamped)
    if errors:
        for e in errors[:60]:
            log(f"PREFLIGHT {e}")
        log(f"preflight failed: {len(errors)} errors")
        return 2
    run.mkdir(parents=True)
    manifest = {"registry": {"label": registry.label, "path": str(registry.path),
                             "sha256": file_digest(registry.path) if registry.path else None},
                "git": git_state(), "python": sys.version, "groups": groups, "partial": groups != list(registry.groups),
                "inputs": inputs, "allow_unstamped_ir": allow_unstamped, "results": {}}
    (run / "run.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    failed = []
    for name in groups:
        group = registry.groups[name]
        out = run / name
        out.mkdir()
        shutil.copyfile(group.id_registry, out / "registry.sqlite")
        cmd, env = group_command(group, out, python), group_env(group)
        manifest["results"][name] = {"command": cmd, "env": {k: env[k] for k in sorted(set(BASE_ENV) | set(group.env))}}
        with open(out / "build.log", "w", encoding="utf-8") as stream:
            code = runner(cmd, cwd=str(REPO), env=env, stdout=stream, stderr=subprocess.STDOUT).returncode
        manifest["results"][name]["exit"] = code
        log(f"{name} exit {code}")
        if code:
            failed.append(name)
        (run / "run.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    if failed:
        log(f"FAILED groups: {', '.join(failed)}; no READY")
        return 1
    if manifest["partial"]:
        sub = fr.Registry(registry.label, registry.version, {g: registry.groups[g] for g in groups}, registry.path)
    else:
        sub = registry
    report = fr.verify_outputs(sub, {g: run / g / "fleet" for g in groups})
    (run / "verify.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    if report["errors"]:
        for e in report["errors"][:60]:
            log(f"VERIFY {e}")
        log("verification failed; no READY")
        return 1
    (run / READY).write_text(json.dumps({"groups": groups, "partial": manifest["partial"],
                                         "cars": len(report["cars"])}), encoding="utf-8")
    log(f"READY: {len(report['cars'])} cars in {len(groups)} groups" + (" (partial run)" if manifest["partial"] else ""))
    return 0


def is_ready(run: Path, full=True) -> bool:
    ready = Path(run) / READY
    if not ready.is_file():
        return False
    return not (full and json.loads(ready.read_text(encoding="utf-8")).get("partial"))


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m expanded_garage.fleet_run")
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("check", "verify", "build"):
        p = sub.add_parser(action)
        p.add_argument("--registry", type=Path, required=True)
        if action != "check":
            p.add_argument("--run", type=Path, help="run folder (<run>/<group>/fleet)")
            p.add_argument("--groups", help="comma-separated subset")
        if action == "verify":
            p.add_argument("--registry-outputs", action="store_true",
                           help="verify the outputs recorded in the registry (<label>_outputs)")
        if action == "build":
            p.add_argument("--allow-unstamped-ir", action="store_true")
    stamp = sub.add_parser("stamp-ir")
    stamp.add_argument("--game", required=True, choices=sorted(EXTRACTORS))
    stamp.add_argument("ir", nargs="+", type=Path)
    args = parser.parse_args(argv)
    if args.action == "stamp-ir":
        for ir in args.ir:
            if not (ir / "vehicle.json").is_file():
                raise SystemExit(f"{ir} is not an IR")
            write_ir_stamp(ir, args.game)
        return 0
    registry = fr.load(args.registry)
    if args.action == "check":
        errors = fr.check(registry) + fr.check_id_registries(registry)
        for e in errors:
            print(e)
        print(f"{registry.label}: {len(registry.cars)} cars in {len(registry.groups)} groups, {len(errors)} errors")
        return 1 if errors else 0
    names = select_groups(registry, args.groups.split(",") if args.groups else None)
    if args.action == "build":
        if not args.run:
            raise SystemExit("--run is required")
        return build(registry, args.run, names if args.groups else None, args.allow_unstamped_ir)
    if args.registry_outputs:
        data = json.loads(args.registry.read_text(encoding="utf-8"))
        outputs = {g: fr.expand(p, data["roots"]) for g, p in data[f"{registry.label}_outputs"].items() if g in names}
    elif args.run:
        outputs = {g: args.run / g / "fleet" for g in names}
    else:
        raise SystemExit("--run or --registry-outputs is required")
    sub = registry if not args.groups else fr.Registry(registry.label, registry.version,
                                                       {g: registry.groups[g] for g in names}, registry.path)
    report = fr.verify_outputs(sub, outputs)
    for e in report["errors"]:
        print(e)
    print(f"{len(report['cars'])} cars verified, {len(report['audio_owners'])} audio owners, {len(report['errors'])} errors")
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
