"""Fleet builds from the registry: extract, compile, merge and publish are separate steps, and a build is only
ready when every group of it compiled and verified.

  python -m expanded_garage.fleet_run check    --registry R
  python -m expanded_garage.fleet_run ir-status --registry R [--groups a,b]
  python -m expanded_garage.fleet_run verify   --registry R --run DIR          (or --registry-outputs)
  python -m expanded_garage.fleet_run build    --registry R --run DIR [--groups a,b] [--allow-unstamped-ir]
  python -m expanded_garage.fleet_run prove-ir --game fm4 --ir IR [--ir-subdir ir] -- <extract command with {out}>

A build run lives in its own folder (DIR/<group>/fleet, one per group, never reused: an existing DIR is refused).
run.json records the revision plus a digest of local changes, the registry, baselines, ID registries, adapter
inputs, IR digests and the environment; READY is written last, only when every group exited 0 and
fleet_registry.verify_outputs found nothing, and it seals the run: the digest of run.json and of every artifact of
every group. `check_run` is what plan and record use to accept a run.

IR stamps (extract-stamp.json, version 2) are written by the extraction itself after it succeeded
(`stamp_extraction`: `expanded_garage extract/import` do so; external stagers must call it), never by hand. A stamp
binds the extractor code, the IR's own content, the source files it was read from (vehicle.json asset sources)
and declared dependencies. An IR is current only while all four still match; a legacy IR (no stamp, or a v1
stamp without content binding) is unstamped and becomes current only through `prove-ir`, which re-extracts into a
new folder and stamps the existing IR only when the result is byte-identical."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from hashlib import sha256
from pathlib import Path

from . import fleet_registry as fr

PACKAGE = Path(__file__).resolve().parent
REPO = PACKAGE.parent
STAMP = "extract-stamp.json"
STAMP_SCHEMA = "expanded-garage-ir-stamp"
STAMP_VERSION = 2
READY = "READY"
READY_SCHEMA = "expanded-garage-fleet-ready"
# Code that turns a source game's files into Vehicle IR (repo-relative). Pilot stagers live outside the package
# (untracked pilot folders of the main checkout: the registry's {repo} root is searched after this checkout); a
# missing file makes the stamp unknowable and is an error.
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


def tree_digest(folder, exclude=()) -> str:
    h = sha256()
    folder = Path(folder)
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        relative = path.relative_to(folder).as_posix()
        if relative in exclude:
            continue
        h.update(relative.encode() + b"\0" + bytes.fromhex(file_digest(path)))
    return h.hexdigest()


def code_roots(registry=None, repo=REPO) -> tuple:
    roots = [Path(repo)]
    if registry is not None and registry.roots.get("repo"):
        roots.append(Path(registry.roots["repo"]))
    return tuple(roots)


def code_digest(files, roots=(REPO,)) -> str:
    roots = (roots,) if isinstance(roots, (str, Path)) else tuple(roots)
    h = sha256()
    for relative in files:
        path = next((Path(r) / relative for r in roots if (Path(r) / relative).is_file()), None)
        if path is None:
            raise FileNotFoundError(f"extractor file {relative} is missing (searched {', '.join(map(str, roots))})")
        h.update(relative.encode() + b"\0" + path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return h.hexdigest()


def extractor_digest(game: str, roots=(REPO,)) -> str:
    return code_digest(EXTRACTORS[game], roots)


def ir_content_digest(ir) -> str:
    """The IR's own content (vehicle.json, blobs, geometry, ...), its stamp excluded."""
    return tree_digest(ir, exclude=(STAMP,))


def source_inputs(ir) -> list:
    """Source files the IR was read from, as its vehicle.json records them (asset source containers)."""
    vehicle = json.loads((Path(ir) / "vehicle.json").read_text(encoding="utf-8"))
    found = set()
    for asset in vehicle.get("assets", {}).values():
        for source in asset.get("sources", ()):
            if source.get("container"):
                found.add(str(source["container"]))
    return sorted(found)


def fingerprint(path) -> dict:
    stat = Path(path).stat()
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, "sha256": file_digest(path)}


def dependency_digest(path) -> str:
    path = Path(path)
    if path.is_dir():
        return "tree:" + tree_digest(path, exclude=(STAMP,))
    if path.is_file():
        return "file:" + file_digest(path)
    raise FileNotFoundError(f"IR dependency {path} is missing")


def stamp_extraction(ir, game: str, command, dependencies=(), roots=(REPO,), evidence="extraction") -> dict:
    """Write the stamp of an IR an extraction has just produced successfully. Call it only after the extractor
    returned without error: the stamp is the proof that this content came from this code and these inputs."""
    ir = Path(ir)
    if not (ir / "vehicle.json").is_file():
        raise ValueError(f"{ir} is not an IR")
    vehicle = json.loads((ir / "vehicle.json").read_text(encoding="utf-8"))["vehicle"]
    inputs = {}
    for source in source_inputs(ir):
        if not Path(source).is_file():
            raise FileNotFoundError(f"{ir}: source input {source} is missing")
        inputs[source] = fingerprint(source)
    stamp = {"schema": STAMP_SCHEMA, "version": STAMP_VERSION, "game": game, "evidence": evidence,
             "source": f'{vehicle["source_game"]}:{vehicle["media_name"]}',
             "extractor": extractor_digest(game, roots), "extractor_files": list(EXTRACTORS[game]),
             "ir_sha256": ir_content_digest(ir), "inputs": inputs,
             "dependencies": {str(Path(d)): dependency_digest(d) for d in dependencies},
             "command": [str(c) for c in command]}
    (ir / STAMP).write_text(json.dumps(stamp, indent=1), encoding="utf-8")
    return stamp


def read_stamp(ir):
    path = Path(ir) / STAMP
    if not path.is_file():
        return None
    try:
        stamp = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    return stamp if stamp.get("schema") == STAMP_SCHEMA and stamp.get("version") == STAMP_VERSION else None


def ir_status(ir, game: str, roots=(REPO,)) -> str:
    """current | stale (extractor code changed, or a stamp of another game) | modified (IR content differs from
    what was extracted) | input-changed | input-missing | dependency-changed | unstamped (no stamp, or a legacy
    stamp that binds nothing but the code)."""
    stamp = read_stamp(ir)
    if stamp is None:
        return "unstamped"
    if stamp.get("game") != game or stamp.get("extractor") != extractor_digest(game, roots):
        return "stale"
    if stamp.get("ir_sha256") != ir_content_digest(ir):
        return "modified"
    for path, digest in stamp.get("dependencies", {}).items():
        try:
            if dependency_digest(path) != digest:
                return "dependency-changed"
        except FileNotFoundError:
            return "dependency-changed"
    for path, recorded in stamp.get("inputs", {}).items():
        source = Path(path)
        if not source.is_file():
            return "input-missing"
        stat = source.stat()
        if (stat.st_size, stat.st_mtime_ns) == (recorded["size"], recorded["mtime_ns"]):
            continue                                  # unchanged on disk: no rehash
        if file_digest(source) != recorded["sha256"]:
            return "input-changed"
    return "current"


def prove_ir(ir, game: str, command, ir_subdir=None, roots=(REPO,), runner=subprocess.run, scratch=None,
             env=None) -> tuple[bool, str]:
    """Re-extract `ir` with `command` (a list in which "{out}" names a new folder) and stamp the existing IR only
    when the re-extraction is byte-identical to it. Returns (stamped, reason)."""
    ir = Path(ir)
    scratch = Path(scratch) if scratch else ir.parent
    with tempfile.TemporaryDirectory(prefix=".prove-ir-", dir=scratch) as work:
        out = Path(work) / "out"
        cmd = [str(c).replace("{out}", str(out)) for c in command]
        with open(Path(work) / "extract.log", "w", encoding="utf-8") as log:
            code = runner(cmd, cwd=str(REPO), env=env, stdout=log, stderr=subprocess.STDOUT).returncode
        if code:
            return False, f"re-extraction exited {code}"
        produced = out / ir_subdir if ir_subdir else out
        if not (produced / "vehicle.json").is_file():
            return False, f"re-extraction produced no IR in {produced.relative_to(work).as_posix()}"
        if ir_content_digest(produced) != ir_content_digest(ir):
            return False, "re-extraction differs from the IR"
        stamp_extraction(ir, game, command, roots=roots, evidence="reextract")
        return True, "identical re-extraction"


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


# Converter switches read from the environment: none may leak in from the operator's shell (rebuild_pilots.sh
# exported FM3_AUDIO_DONOR=native for every pilot and blanked it for cayman by hand); only BASE_ENV and the group's
# registered env reach a compile.
CONVERTER_ENV = ("EXPANDED_GARAGE_", "FM2_", "FM3_", "FM4_", "FH1_")


def group_env(group: fr.Group, base=None) -> dict:
    tools = REPO / "tools/ForzaStudioEVO_0.0.7"
    env = {k: v for k, v in (base if base is not None else os.environ).items()
           if not k.upper().startswith(CONVERTER_ENV)}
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
    roots = code_roots(registry)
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
            status = ir_status(car.ir, car.source_game, roots)
            if status != "current" and not (status == "unstamped" and allow_unstamped):
                errors.append(f"{name}: IR of {car.media_name} is {status}: re-extract it (or prove it with "
                              f"prove-ir); legacy unstamped IRs need --allow-unstamped-ir")
            ir = json.loads(vehicle.read_text(encoding="utf-8"))["vehicle"]
            if (ir["source_game"], int(ir["source_id"])) != (car.source_game, car.source_id):
                errors.append(f"{name}: IR {car.ir} is {ir['source_game']}:{ir['source_id']}, registered "
                              f"{car.source_game}:{car.source_id}")
            stamp = read_stamp(car.ir) if status == "current" else None
            record["irs"][car.media_name] = {"status": status,
                                             "ir_sha256": stamp["ir_sha256"] if stamp else ir_content_digest(car.ir)}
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
    sub = fr.subset(registry, groups) if manifest["partial"] else registry
    report = fr.verify_outputs(sub, {g: run / g / "fleet" for g in groups})
    (run / "verify.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    if report["errors"]:
        for e in report["errors"][:60]:
            log(f"VERIFY {e}")
        log("verification failed; no READY")
        return 1
    seal = {"schema": READY_SCHEMA, "groups": groups, "partial": manifest["partial"], "cars": len(report["cars"]),
            "registry_sha256": manifest["registry"]["sha256"], "run_json_sha256": file_digest(run / "run.json"),
            "verify_sha256": file_digest(run / "verify.json"),
            "outputs": {g: fr.artifact_digests(run / g / "fleet") for g in groups}}
    (run / READY).write_text(json.dumps(seal, indent=1), encoding="utf-8")
    log(f"READY: {len(report['cars'])} cars in {len(groups)} groups" + (" (partial run)" if manifest["partial"] else ""))
    return 0


def read_ready(run: Path):
    path = Path(run) / READY
    if not path.is_file():
        return None
    try:
        seal = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    return seal if isinstance(seal, dict) and seal.get("schema") == READY_SCHEMA else None


def is_ready(run: Path, full=True) -> bool:
    seal = read_ready(run)
    return seal is not None and not (full and seal.get("partial"))


def check_run(registry: fr.Registry, run: Path, groups=None) -> tuple[list, dict]:
    """Accept a run for a merge or a record: sealed READY, built from this registry file, holding every requested
    group (all of them when `groups` is None, which also needs a full run), every artifact exactly as sealed.
    Returns (errors, facts) with the digests a plan pins."""
    run = Path(run)
    seal = read_ready(run)
    if seal is None:
        legacy = (run / READY).is_file()
        return [f"{run} has {'a legacy unsealed' if legacy else 'no'} READY: rebuild it with fleet_run build"], {}
    errors = []
    if groups is None:
        if seal.get("partial"):
            errors.append(f"{run} is a partial run; a full fleet was requested")
        groups = list(registry.groups)
    groups = list(groups)
    if not groups:
        errors.append("no groups requested")
    if len(set(groups)) != len(groups):
        errors.append("a group is requested twice")
    errors += [f"group {g} is not registered" for g in groups if g not in registry.groups]
    errors += [f"group {g} is not in the run" for g in groups if g not in seal.get("groups", ())]
    registry_sha = file_digest(registry.path) if registry.path else None
    if seal.get("registry_sha256") != registry_sha:
        errors.append("the registry changed since the run was built")
    run_json = run / "run.json"
    if not run_json.is_file() or file_digest(run_json) != seal.get("run_json_sha256"):
        errors.append("run.json is missing or changed since READY")
    outputs = seal.get("outputs", {})
    for group in groups:
        if group not in outputs:
            continue
        actual = fr.artifact_digests(run / group / "fleet")
        errors += fr.compare_digests(outputs[group], actual, f"{group} artifact")[:40]
    facts = {"path": str(run), "ready_sha256": file_digest(run / READY), "run_json_sha256": seal.get("run_json_sha256"),
             "partial": bool(seal.get("partial")), "groups": groups, "registry_sha256": registry_sha,
             "outputs": {g: outputs.get(g, {}) for g in groups}}
    return errors, facts


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m expanded_garage.fleet_run")
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("check", "verify", "build", "ir-status"):
        p = sub.add_parser(action)
        p.add_argument("--registry", type=Path, required=True)
        if action in ("verify", "build", "ir-status"):
            p.add_argument("--groups", help="comma-separated subset")
        if action in ("verify", "build"):
            p.add_argument("--run", type=Path, help="run folder (<run>/<group>/fleet)")
        if action == "verify":
            p.add_argument("--registry-outputs", action="store_true",
                           help="verify the outputs recorded in the registry (<label>_outputs)")
        if action == "build":
            p.add_argument("--allow-unstamped-ir", action="store_true")
    prove = sub.add_parser("prove-ir", help="re-extract an IR and stamp it only if the result is identical")
    prove.add_argument("--game", required=True, choices=sorted(EXTRACTORS))
    prove.add_argument("--ir", type=Path, required=True)
    prove.add_argument("--ir-subdir", help="where the command writes the IR inside {out}")
    prove.add_argument("--code-root", type=Path, action="append", default=[], help="extra root for extractor files")
    prove.add_argument("command", nargs=argparse.REMAINDER, help="-- extract command; {out} is a new folder")
    args = parser.parse_args(argv)
    if args.action == "prove-ir":
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not any("{out}" in c for c in command):
            raise SystemExit("the command must write to {out}")
        ok, reason = prove_ir(args.ir, args.game, command, args.ir_subdir, (REPO, *args.code_root))
        print(("STAMPED " if ok else "NOT STAMPED ") + f"{args.ir}: {reason}")
        return 0 if ok else 1
    registry = fr.load(args.registry)
    if args.action == "check":
        errors = fr.check(registry) + fr.check_id_registries(registry)
        for e in errors:
            print(e)
        print(f"{registry.label}: {len(registry.cars)} cars in {len(registry.groups)} groups, {len(errors)} errors")
        return 1 if errors else 0
    names = select_groups(registry, args.groups.split(",") if args.groups else None)
    if args.action == "ir-status":
        roots, counts = code_roots(registry), {}
        for name in names:
            for car in registry.groups[name].cars:
                status = ir_status(car.ir, car.source_game, roots) if (Path(car.ir) / "vehicle.json").is_file() else "missing"
                counts[status] = counts.get(status, 0) + 1
                if status != "current":
                    print(f"{name} {car.media_name}: {status}")
        print(json.dumps(counts, sort_keys=True))
        return 0 if set(counts) <= {"current"} else 1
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
    sub = registry if not args.groups else fr.subset(registry, names)
    report = fr.verify_outputs(sub, outputs)
    for e in report["errors"]:
        print(e)
    print(f"{len(report['cars'])} cars verified, {len(report['audio_owners'])} audio owners, {len(report['errors'])} errors")
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
