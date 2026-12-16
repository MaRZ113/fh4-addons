"""Offline patch of built car archives: the four synthesized wheel locators get the native outward basis.

FH4 pause and Autoshow cameras (Cinematics PGC0595/0596/0597, Cinematics_pri_150 PGC0540/0661) put dollies on
car:player1:carLocator_wheelLF/LR/RF/RR and look along the locator's axes. Every native Locators.xml (796 of 796
with wheelRR) turns them outboard; every converted car carried identity rotations
(.scratch/camera-audit-1215). New builds write the basis in fh4_vehicle_systems.locator_xml; this command fixes
archives already built, without converting a car again.

    python -m expanded_garage.fh4_locator_patch --registry <fleet.json> --run <sealed run> --live-root <game>
        --out <new staging folder> [--apply]

Dry run by default: the inventory and what would change, nothing written. --apply writes the patched archives under
<out>/media/cars, pairs.txt for refresh_overlay (which also patches the live zipmanifest.xml directories) and
receipt.json. Only the rotation attributes of identity wheel locators change; every other byte of Locators.xml and
every other member is kept, and the archive is re-packed by fh4_archive.pack, which must reproduce the input
byte for byte before the change. Any unexpected input blocks the whole patch."""

import argparse
import hashlib
import json
import re
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from . import fh4_archive
from .fh4_vehicle_systems import CORNER_IDS, wheel_basis

VERSION = 1
WHEELS = {f"carLocator_wheel{corner}": part for part, corner in CORNER_IDS.items()}
ROTATION_KEYS = ("11", "12", "13", "21", "22", "23", "31", "32", "33")
IDENTITY = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
LOCATOR = re.compile(rb'<Locator Version="3">.*?</Locator>', re.S)
NAME = re.compile(rb'<Name value="([^"]+)"')
TRANSFORM = re.compile(rb'<SceneTransform\b[^>]*/>')


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def text(value):
    """Native-style number: integers without a decimal point."""
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def patch_locators(xml: bytes):
    """(patched xml, {locator: 'patched' | 'already' }, problems). Only the nine rotation attributes of the four
    wheel locators are rewritten, in place; problems list unexpected input (then the xml is returned unchanged)."""
    found, problems, edits = {}, [], []
    for block in LOCATOR.finditer(xml):
        name = NAME.search(block[0])
        if not name or name[1].decode() not in WHEELS:
            continue
        label = name[1].decode()
        if label in found:
            problems.append(f"{label} appears twice")
            continue
        transforms = list(TRANSFORM.finditer(block[0]))
        if len(transforms) != 1:
            problems.append(f"{label}: {len(transforms)} SceneTransform elements")
            continue
        element = transforms[0][0]
        values = {}
        for key in ROTATION_KEYS:
            matches = re.findall(rb'value\._' + key.encode() + rb'="([^"]*)"', element)
            if len(matches) != 1:
                problems.append(f"{label}: value._{key} appears {len(matches)} times")
                break
            values[key] = float(matches[0])
        else:
            rotation = tuple(values[k] for k in ROTATION_KEYS)
            target = tuple(float(v) for v in wheel_basis(WHEELS[label]))
            if rotation == target:
                found[label] = "already"
                continue
            if rotation != IDENTITY:
                problems.append(f"{label}: unexpected rotation {rotation}")
                continue
            new = element
            for key, value in zip(ROTATION_KEYS, target, strict=True):
                new, count = re.subn(rb'value\._' + key.encode() + rb'="[^"]*"',
                                     b'value._' + key.encode() + b'="' + text(value).encode() + b'"', new)
                assert count == 1
            start = block.start() + transforms[0].start()
            edits.append((start, start + len(element), new))
            found[label] = "patched"
    missing = sorted(set(WHEELS) - set(found) - {p.split(":")[0].split(" ")[0] for p in problems})
    problems += [f"{label} missing" for label in missing]
    if problems:
        return xml, found, problems
    out = xml
    for start, end, new in sorted(edits, reverse=True):
        out = out[:start] + new + out[end:]
    return out, found, []


def members(blob):
    with ZipFile(BytesIO(blob)) as archive:
        return {i.filename: archive.read(i.filename) for i in archive.infolist()}, [i.filename for i in archive.infolist()]


def patch_archive(blob: bytes, media: str, car_id: int, validate=None):
    """(new blob or None when nothing changes, report). Refuses (ValueError) unexpected input."""
    fh4_archive.verify(blob)
    payloads, order = members(blob)
    repacked, _ = fh4_archive.pack(payloads)
    if repacked != blob:
        raise ValueError(f"{media}: fh4_archive.pack does not reproduce the built archive")
    names = [n for n in payloads if n.casefold() == "locators.xml"]
    if len(names) != 1:
        raise ValueError(f"{media}: {len(names)} Locators.xml members")
    xml = payloads[names[0]]
    patched, found, problems = patch_locators(xml)
    if problems:
        raise ValueError(f"{media}: " + "; ".join(problems))
    report = {"locators": found, "locators_sha256": [sha256(xml), sha256(patched)]}
    if patched == xml:
        return None, report
    out, directory = fh4_archive.pack({**payloads, names[0]: patched})
    new_payloads, new_order = members(out)
    if new_order != order or any(new_payloads[n] != payloads[n] for n in order if n != names[0]):
        raise ValueError(f"{media}: members other than Locators.xml changed")
    check_xml(xml, patched)
    if validate is not None and validate(out, media, car_id) != directory:
        raise ValueError(f"{media}: validate_zip disagrees with the archive writer")
    report["directory"] = [directory.start, directory.size, directory.entries]
    return out, report


def check_xml(before: bytes, after: bytes):
    """Only rotation attribute values of the wheel locators differ."""
    a, b = LOCATOR.findall(before), LOCATOR.findall(after)
    if len(a) != len(b) or before[:before.find(b"<Locator")] != after[:after.find(b"<Locator")]:
        raise ValueError("locator list changed")
    for x, y in zip(a, b, strict=True):
        if x == y:
            continue
        name = NAME.search(x)[1].decode()
        if name not in WHEELS:
            raise ValueError(f"{name} changed")
        strip = lambda s: re.sub(rb'value\._(?:1[123]|2[123]|3[123])="[^"]*"', b"", s)
        if strip(x) != strip(y):
            raise ValueError(f"{name}: more than its rotation changed")


def inventory(registry, run: Path, groups=None):
    """([(group, car, built archive)], run errors) of a sealed run (fleet_run.check_run), every registered car of
    the chosen groups once."""
    from . import fleet_registry as fr
    from .fleet_run import check_run
    errors, _ = check_run(registry, run, groups)
    out = []
    for name in groups or registry.groups:
        outputs = fr.output_files(run / name / "fleet")
        for car in registry.groups[name].cars:
            out.append((name, car, outputs.get(f"media/cars/{car.archive}")))
    return out, errors


def main(argv=None):
    from . import fleet_registry as fr
    parser = argparse.ArgumentParser(prog="python -m expanded_garage.fh4_locator_patch", description=__doc__.split("\n")[0])
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--run", type=Path, required=True, help="sealed run folder (<run>/<group>/fleet)")
    parser.add_argument("--live-root", type=Path, required=True, help="game folder; each live archive must be the run's")
    parser.add_argument("--out", type=Path, required=True, help="new staging folder")
    parser.add_argument("--apply", action="store_true", help="write the staging (default: dry run)")
    parser.add_argument("--groups", help="comma-separated subset")
    args = parser.parse_args(argv)
    registry = fr.load(args.registry)
    groups = args.groups.split(",") if args.groups else None
    if args.out.exists():
        print(f"REFUSED: {args.out} exists")
        return 2
    from .fh4 import validate_zip
    cars, errors = inventory(registry, args.run, groups)
    receipt = {"schema": "expanded-garage-locator-patch", "version": VERSION, "registry": str(args.registry),
               "registry_sha256": sha256(args.registry.read_bytes()), "run": str(args.run),
               "run_ready_sha256": sha256((args.run / "READY").read_bytes()) if (args.run / "READY").is_file() else None,
               "cars": [], "by_game": {}}
    # Patched archives go to disk one at a time (488 archives held in memory starved a parallel build), into a
    # partial folder that becomes `out` only when no car is blocked.
    partial = args.out.with_name(args.out.name + ".partial")
    if args.apply:
        if partial.exists():
            print(f"REFUSED: {partial} exists")
            return 2
        (partial / "media/cars").mkdir(parents=True)
    pairs, staged = {}, []
    for group, car, path in cars:
        entry = {"group": group, "media_name": car.media_name, "car_id": car.car_id, "game": car.source_game}
        receipt["cars"].append(entry)
        tally = receipt["by_game"].setdefault(car.source_game, {"checked": 0, "patched": 0, "already": 0, "problem": 0})
        tally["checked"] += 1
        live = args.live_root / "media/cars" / car.archive
        if path is None or not Path(path).is_file():
            entry["problem"] = "no built archive in the run"
        elif not live.is_file() or sha256(live.read_bytes()) != sha256(Path(path).read_bytes()):
            entry["problem"] = "live archive is not this run's build"
        if "problem" in entry:
            tally["problem"] += 1
            continue
        blob = Path(path).read_bytes()
        entry["sha256_before"] = sha256(blob)
        try:
            out, report = patch_archive(blob, car.media_name, car.car_id, validate_zip)
        except ValueError as error:
            entry["problem"] = str(error)
            tally["problem"] += 1
            continue
        entry.update(report)
        if out is None:
            tally["already"] += 1
            continue
        tally["patched"] += 1
        entry["sha256_after"] = sha256(out)
        staged.append(car.archive)
        if args.apply:
            (partial / "media/cars" / car.archive).write_bytes(out)
        del out
    problems = [c for c in receipt["cars"] if "problem" in c] + [{"run": e} for e in errors]
    receipt["blocked"] = bool(problems)
    for game, tally in sorted(receipt["by_game"].items()):
        print(f"{game}: checked {tally['checked']}, patched {tally['patched']}, already {tally['already']}, "
              f"problems {tally['problem']}")
    for p in problems[:40]:
        print("PROBLEM", p.get("media_name", ""), p.get("problem", p.get("run")))
    if not args.apply or problems:
        if args.apply:
            import shutil
            shutil.rmtree(partial)
        print("dry run: nothing written" if not args.apply else "blocked: nothing written")
        return 1 if problems else 0
    partial.rename(args.out)
    cars_dir = args.out / "media/cars"
    for archive in staged:
        pairs[f"media/cars/{archive}"] = str((cars_dir / archive).resolve())
    (args.out / "pairs.txt").write_text("".join(f"{k}={v}\n" for k, v in sorted(pairs.items())), encoding="utf-8")
    (args.out / "receipt.json").write_text(json.dumps(receipt, indent=1), encoding="utf-8")
    print(f"{len(staged)} archives and pairs.txt in {args.out} (nothing installed)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
