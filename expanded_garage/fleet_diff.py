"""What a fleet run would change against the installed fleet, per car and channel (offline, read-only).

  python -m expanded_garage.fleet_diff --registry R --run RUN --live-root GAME --out DIR [--groups a,b] [--crypto T]

For every car of the requested groups the built archive is compared with the installed one (media/cars) member by
member, and each changed member is put in a channel:
  animation  animations/, Granny clips (.gr2: track names and rest poses), graphs (.gsf: their names), skeletons,
             IK anchors, locators
  materials  per model, the MatI name -> library material list; textures (.swatchbin), livery masks, maker colours
  lod        per model, meshes and triangles by LOD mask and draw range (first, last LOD)
  geometry   model bytes that changed with the same materials and LOD table
  lights, rig (carbin, physics definition), ao (avpins, AO volume), other
Audio compares the car's engine-mapping entries (exact owners from audio.json) and its engine packs with the live
ones; upgrades compares the car's List_Upgrade* rows (by Ordinal, CarID, and the car's engine, drivetrain and body
ids) and its Data_Car row with the installed database (decrypted with the pinned tool). Nothing is written to the
game."""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import struct
import tempfile
from collections import Counter
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

from . import fleet_registry as fr

MESH = struct.Struct("<5hHBBH5BH")
MESH_COUNTS = struct.Struct("<6ifIii")
NAMES = re.compile(rb"[A-Za-z_][A-Za-z0-9_.]{2,}")
KEY_COLUMNS = {"ordinal": "car", "carid": "car", "engineid": "engine", "drivetrainid": "drivetrain",
               "carbodyid": "body"}


def channel(member: str) -> str:
    m = member.casefold()
    name = m.rsplit("/", 1)[-1]
    if m.startswith("animations/") or name.endswith((".gr2", ".gsf")) or "skeleton" in name or \
            name in ("ikanchorbones.xml", "locators.xml"):
        return "animation"
    if name.endswith(".swatchbin") or m.startswith("liverymasks/") or name == "manufacturercolors.bin":
        return "materials"
    if name.endswith(".modelbin"):
        return "models"
    if name in ("lights.bin", "lightpresets.bin"):
        return "lights"
    if name.endswith(".carbin") or name == "physicsdefinition.bin":
        return "rig"
    if name.endswith(".avpins") or name == "aovolumetexture.bin":
        return "ao"
    return "other"


def model_summary(data: bytes) -> dict:
    """{"materials": {MatI: library}, "lod": {"mask/first-last": [meshes, triangles]}} of a Modelbin."""
    from . import fh4
    _, geometry = fh4.previous_readers()
    blocks = geometry.maps(data)[0]
    materials = {}
    try:
        materials = dict(fh4.modelbin_materials(data))
    except (ValueError, KeyError, struct.error):
        materials = {b["name"]: "?" for b in blocks if b["tag"] == "MatI"}
    lod = Counter()
    triangles = Counter()
    for block in blocks:
        if block["tag"] != "Mesh" or block["name"] == "Shadow":
            continue
        fields = MESH.unpack_from(data, block["offset"])
        counts = MESH_COUNTS.unpack_from(data, block["offset"] + MESH.size)
        key = f"mask {fields[5]} lod {fields[6]}-{fields[7]}"
        lod[key] += 1
        triangles[key] += counts[5]
    return {"materials": materials, "lod": {k: [lod[k], triangles[k]] for k in sorted(lod)}}


def animation_summary(member: str, data: bytes) -> dict:
    """Names in the blob (graph slots, bones, clips) and, for a Granny clip that parses with the current
    schema, its tracks (bone, rest position)."""
    out = {"names": sorted({n.decode() for n in NAMES.findall(data)})}
    if member.casefold().endswith(".gr2") and member.casefold().startswith("animations/"):
        from .fh4_granny_animation import verify_clip_tracks
        try:
            out["tracks"] = [[name, [round(v, 5) for v in pivot]]
                             for name, pivot in verify_clip_tracks(data, member.rsplit("/", 1)[-1][:-4])]
        except (ValueError, KeyError, IndexError, struct.error):
            out["tracks"] = None                      # older clip layout (written before the current schema)
    return out


def compare_archives(old: bytes, new: bytes) -> dict:
    """Per channel: added, removed and changed members, with material, LOD and animation detail."""
    from io import BytesIO
    with ZipFile(BytesIO(old)) as a, ZipFile(BytesIO(new)) as b:
        before = {i.filename: a.read(i) for i in a.infolist() if not i.is_dir()}
        after = {i.filename: b.read(i) for i in b.infolist() if not i.is_dir()}
    report = {}

    def add(name, kind, value):
        report.setdefault(name, {}).setdefault(kind, []).append(value)

    def totals(members):
        triangles, materials = Counter(), set()
        for member, data in members.items():
            if channel(member) != "models":
                continue
            try:
                summary = model_summary(data)
            except (ValueError, KeyError, IndexError, struct.error):
                continue
            for key, (_, count) in summary["lod"].items():
                triangles[key.split(" lod ")[0]] += count           # by LOD mask, whatever the draw range
            materials |= {f"{name} -> {library}" for name, library in summary["materials"].items()}
        return triangles, materials

    if before.keys() != after.keys() or any(before[m] != after[m] for m in before.keys() & after.keys()
                                             if channel(m) == "models"):
        (t0, m0), (t1, m1) = totals(before), totals(after)
        names0, names1 = ({pair.split(" -> ")[0] for pair in m} for m in (m0, m1))
        report["_totals"] = {"triangles": {k: [t0.get(k, 0), t1.get(k, 0)] for k in sorted(t0.keys() | t1.keys())
                                           if t0.get(k, 0) != t1.get(k, 0)},
                             "materials_lost": sorted(names0 - names1), "materials_new": sorted(names1 - names0),
                             "materials_remapped": sorted(p for p in m0 - m1 if p.split(" -> ")[0] in names1)}
    for member in sorted(after.keys() - before.keys()):
        add(channel(member).replace("models", "geometry"), "added", member)
    for member in sorted(before.keys() - after.keys()):
        add(channel(member).replace("models", "geometry"), "removed", member)
    for member in sorted(before.keys() & after.keys()):
        if before[member] == after[member]:
            continue
        kind = channel(member)
        if kind == "models":
            try:
                x, y = model_summary(before[member]), model_summary(after[member])
            except (ValueError, KeyError, IndexError, struct.error) as error:
                add("geometry", "changed", {"member": member, "unparsed": str(error)})
                continue
            moved = False
            if x["materials"] != y["materials"]:
                changed = {k: [x["materials"].get(k), y["materials"].get(k)]
                           for k in sorted(x["materials"].keys() | y["materials"].keys())
                           if x["materials"].get(k) != y["materials"].get(k)}
                add("materials", "changed", {"member": member, "matI": changed})
                moved = True
            if x["lod"] != y["lod"]:
                changed = {k: [x["lod"].get(k), y["lod"].get(k)] for k in sorted(x["lod"].keys() | y["lod"].keys())
                           if x["lod"].get(k) != y["lod"].get(k)}
                add("lod", "changed", {"member": member, "lod": changed})
                moved = True
            if not moved:
                add("geometry", "changed", member)
        elif kind == "animation":
            x, y = animation_summary(member, before[member]), animation_summary(member, after[member])
            detail = {"member": member, "names_added": sorted(set(y["names"]) - set(x["names"]))[:40],
                      "names_removed": sorted(set(x["names"]) - set(y["names"]))[:40]}
            if "tracks" in x or "tracks" in y:
                detail["tracks"] = "same tracks, other curves" if x.get("tracks") == y.get("tracks") and                     x.get("tracks") is not None else {"installed": x.get("tracks"), "built": y.get("tracks")}
            add("animation", "changed", detail)
        else:
            add(kind, "changed", member)
    return report


FALLBACK = re.compile(r"missing|unresolved|unclassified|without|shared_base|diagnostic")
OWN_PACK = re.compile(r"<(Engine|Exhaust|Intake|InternalL|InternalR)>([^<]+)</")


def receipt_fallbacks(receipt: dict) -> dict:
    """Fallback signals of one car's build.json: material fidelities that are not the source's own art (missing
    masks, generic shared bases, unresolved surfaces), diagnostic material fallbacks, unresolved motion roles,
    upgrade variants kept in the IR only, and the motion graph's clips."""
    render = receipt.get("render", {})
    fidelity = Counter(m.get("fidelity") for m in render.get("material_contract", ())
                       if FALLBACK.search(str(m.get("fidelity"))))
    rig = render.get("runtime_rig", {})
    return {"fidelity": dict(fidelity),
            "components": sorted({f'{m.get("component")}:{m.get("role")}:{m.get("fidelity")}'
                                  for m in render.get("material_contract", ()) if FALLBACK.search(str(m.get("fidelity")))}),
            "diagnostic": sorted(map(str, render.get("materials_with_diagnostic_fallback", ()))),
            "unresolved_motion": sorted({u.get("role") for u in rig.get("motion_contract", {}).get("unresolved", ())}),
            "retained_variants": sorted({f'{r["table"]}:{r.get("id")}:{r.get("label")}' if r.get("table")
                                         else f'component {r.get("component")}: {r.get("reason")}'
                                         for r in render.get("scene_contract", {}).get("retained_in_ir", ())}),
            "gsf_clips": sorted(rig.get("gsf", {}).get("clips", ()))}


def new_fallbacks(old: dict, new: dict) -> dict:
    """What the candidate falls back on that the installed build did not."""
    a, b = receipt_fallbacks(old), receipt_fallbacks(new)
    out = {}
    grown = {k: [a["fidelity"].get(k, 0), n] for k, n in b["fidelity"].items() if n > a["fidelity"].get(k, 0)}
    if grown:
        out["fidelity"] = grown
        out["components"] = sorted(set(b["components"]) - set(a["components"]))[:40]
    for key in ("diagnostic", "unresolved_motion", "retained_variants"):
        added = sorted(set(b[key]) - set(a[key]))
        if added:
            out[key] = added
    lost = sorted(set(a["gsf_clips"]) - set(b["gsf_clips"]))
    if lost:
        out["gsf_clips_lost"] = lost
    return out


def losses(entry: dict) -> dict:
    """Losses of one car against the installed fleet, by kind (geometry, materials, animation, audio, upgrades)."""
    out = {}
    archive = entry.get("archive")
    if isinstance(archive, dict):
        # Car-level: geometry and materials move between models (a_pillar -> a_pillar_bodyshell); a loss is fewer
        # triangles at a LOD mask (beyond 1%) or a MatI -> library pair the car no longer has anywhere.
        totals = archive.get("_totals", {})
        geometry = [f"models removed: {m}" for m in archive.get("geometry", {}).get("removed", ())
                    if m.casefold().endswith(".modelbin")]
        geometry += [f"{mask}: {old} -> {new} triangles" for mask, (old, new) in totals.get("triangles", {}).items()
                     if new < old * 0.99]
        if geometry:
            out["geometry"] = geometry
        materials = [m for m in archive.get("materials", {}).get("removed", ())]
        materials += [f"MatI {name} no longer on any model" for name in totals.get("materials_lost", [])]
        if materials:
            out["materials"] = materials
        animation = list(archive.get("animation", {}).get("removed", ()))
        for change in archive.get("animation", {}).get("changed", ()):
            tracks = change.get("tracks")
            if isinstance(tracks, dict) and tracks.get("installed") and not tracks.get("built"):
                animation.append(f'{change["member"]}: tracks no longer parse')
            if change.get("names_removed"):
                animation.append(f'{change["member"]}: names removed {change["names_removed"][:10]}')
        if animation:
            out["animation"] = animation
    audio = []
    for owner, change in entry.get("audio", {}).items():
        if isinstance(change, str):
            continue
        if change["live"] and not change["built"]:
            audio.append(f"{owner}: mapping entry dropped")
        elif change["live"] and change["built"]:
            own = lambda block: {name for _, name in OWN_PACK.findall(block) if name.casefold().startswith(owner.casefold())}
            if own(change["live"]) - own(change["built"]):
                audio.append(f"{owner}: own packs replaced {sorted(own(change['live']) - own(change['built']))}")
    audio += [f"{pack}: engine pack missing from the build" for pack in entry.get("audio_packs_lost", ())]
    if audio:
        out["audio"] = audio
    upgrades = {t: v for t, v in entry.get("upgrades", {}).items() if v["removed"] > v["added"]}
    if upgrades:
        out["upgrades"] = upgrades
    return out


def car_ids(db, car_id: int) -> dict:
    """Ids of the car's own parts: {"car": {id}, "engine": {...}, "drivetrain": {...}, "body": {...}}."""
    ids = {"car": {car_id}, "engine": set(), "drivetrain": set(), "body": set()}
    for kind, table, column in (("engine", "List_UpgradeEngine", "EngineID"),
                                ("drivetrain", "List_UpgradeDrivetrain", "DrivetrainID"),
                                ("body", "List_UpgradeCarBody", "CarBodyID")):
        try:
            ids[kind] = {r[0] for r in db.execute(f"SELECT [{column}] FROM [{table}] WHERE Ordinal = ?", (car_id,))}
        except sqlite3.Error:
            pass
    return ids


def upgrade_rows(db, car_id: int) -> dict:
    """{table: Counter(rows)} of the car's upgrade rows."""
    ids = car_ids(db, car_id)
    out = {}
    tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE '%Upgrade%'")]
    for table in sorted(tables):
        columns = [r[1] for r in db.execute(f"PRAGMA table_info([{table}])")]
        keys = [(c, KEY_COLUMNS[c.casefold()]) for c in columns if c.casefold() in KEY_COLUMNS]
        if not keys:
            continue
        column, kind = keys[0]
        values = sorted(ids[kind])
        if not values:
            continue
        rows = db.execute(f"SELECT * FROM [{table}] WHERE [{column}] IN ({', '.join('?' * len(values))})", values)
        out[table] = (columns, Counter(rows))
    return out


def compare_upgrades(live, candidate, car_id: int) -> dict:
    a, b = upgrade_rows(live, car_id), upgrade_rows(candidate, car_id)
    report = {}
    for table in sorted(a.keys() | b.keys()):
        columns, old = a.get(table, (None, Counter()))
        columns, new = b.get(table, (columns, Counter()))
        if old == new:
            continue
        gone, came = old - new, new - old
        entry = {"removed": sum(gone.values()), "added": sum(came.values())}
        if columns and columns[0].casefold() == "id":
            by_id_old = {r[0]: r for r in gone}
            changed = Counter()
            for row in came:
                if row[0] in by_id_old:
                    for name, x, y in zip(columns, by_id_old[row[0]], row):
                        if x != y:
                            changed[name] += 1
            if changed:
                entry["changed_columns"] = dict(sorted(changed.items()))
        report[table] = entry
    return report


def data_car_changes(live, candidate, car_id: int) -> dict:
    columns = [r[1] for r in candidate.execute("PRAGMA table_info(Data_Car)")]
    new = candidate.execute("SELECT * FROM Data_Car WHERE Id = ?", (car_id,)).fetchone()
    try:
        old = live.execute(f"SELECT {', '.join(f'[{c}]' for c in columns)} FROM Data_Car WHERE Id = ?", (car_id,)).fetchone()
    except sqlite3.Error:
        old = None
    if old is None:
        return {"row": "new"}
    return {c: [x, y] for c, x, y in zip(columns, old, new) if x != y}


def base_receipts(base_fleet) -> dict:
    """MediaName (casefolded) -> build.json of an installed group build."""
    out = {}
    if base_fleet:
        for path in Path(base_fleet).glob("cars/*/build.json"):
            receipt = json.loads(path.read_text(encoding="utf-8"))
            out[receipt["identity"]["media_name"].casefold()] = receipt
    return out


def diff(registry, run: Path, live_root: Path, live_db: Path, groups=None, bases=None) -> dict:
    from .fleet_merge import ENTRY, MAPPING
    run, live_root = Path(run), Path(live_root)
    names = list(groups or registry.groups)
    live_text = (live_root / MAPPING).read_bytes().decode("utf-8-sig") if (live_root / MAPPING).is_file() else ""
    live_entries = {m.group(1).casefold(): m.group(0) for m in ENTRY.finditer(live_text)}
    report = {"groups": names, "cars": {}, "summary": Counter(), "losses": {}, "new_fallbacks": {}}
    bases = bases or {}
    with closing(sqlite3.connect(Path(live_db).as_uri() + "?mode=ro", uri=True)) as live:
        for group in names:
            fleet = run / group / "fleet"
            files = fr.output_files(fleet)
            audio = json.loads((fleet / "audio.json").read_text(encoding="utf-8")) if (fleet / "audio.json").is_file() else {"cars": []}
            built_audio = {c["media_name"].casefold(): c for c in audio["cars"]}
            text = (fleet / MAPPING).read_bytes().decode("utf-8-sig") if (fleet / MAPPING).is_file() else ""
            built_entries = {m.group(1).casefold(): m.group(0) for m in ENTRY.finditer(text)}
            installed = base_receipts(bases.get(group))
            built_receipts = base_receipts(fleet)
            with closing(sqlite3.connect((fleet / "gamedb.sqlite").as_uri() + "?mode=ro", uri=True)) as candidate:
                for car in registry.groups[group].cars:
                    relative = f"media/cars/{car.archive}"
                    entry = {"group": group, "car_id": car.car_id}
                    live_path = live_root / relative
                    if relative not in files:
                        entry["archive"] = "not built"
                    elif not live_path.is_file():
                        entry["archive"] = "new"
                    elif fr.digest(live_path) == fr.digest(files[relative]):
                        entry["archive"] = "unchanged"
                    else:
                        entry["archive"] = compare_archives(live_path.read_bytes(), files[relative].read_bytes())
                        for name in entry["archive"]:
                            if not name.startswith("_"):
                                report["summary"][name] += 1
                    owners = [car.media_name]
                    owners += [s["media_name"] for s in built_audio.get(car.media_name.casefold(), {}).get("engine_swaps", ())]
                    sound = {}
                    for owner in owners:
                        old, new = live_entries.get(owner.casefold()), built_entries.get(owner.casefold())
                        if old != new and owner.casefold() in registry.keep_live_mapping():
                            entry.setdefault("audio_kept_live", []).append(owner)      # exception journal
                        elif old != new:
                            sound[owner] = {"live": old, "built": new}
                    packs = [r for r in files if "/enginesynth/" in r and car.media_name.casefold() in r.casefold()]
                    for pack in packs:
                        live_pack = live_root / pack
                        if not live_pack.is_file() or fr.digest(live_pack) != fr.digest(files[pack]):
                            sound[pack] = "new" if not live_pack.is_file() else "changed"
                    pack = re.compile(re.escape(car.media_name) + r"(_E\d+)?_(Eng|Exh|Int|InL|InR)\.zip", re.I)
                    synth = live_root / "media/stripped/mediaoverride"
                    live_packs = [p.relative_to(live_root).as_posix() for p in synth.rglob("*.zip")
                                  if pack.fullmatch(p.name)] if synth.is_dir() else []
                    lost_packs = sorted(r for r in live_packs if r not in files)
                    if lost_packs and car.media_name.casefold() in registry.keep_live_mapping():
                        entry["audio_packs_kept_live"] = lost_packs           # installed outside builds (journal)
                    elif lost_packs:
                        entry["audio_packs_lost"] = lost_packs
                    if sound:
                        entry["audio"] = sound
                        report["summary"]["audio"] += 1
                    upgrades = compare_upgrades(live, candidate, car.car_id)
                    if upgrades:
                        entry["upgrades"] = upgrades
                        report["summary"]["upgrades"] += 1
                    catalogue = data_car_changes(live, candidate, car.car_id)
                    if catalogue:
                        entry["data_car"] = catalogue
                        report["summary"]["data_car"] += 1
                    old_receipt = installed.get(car.media_name.casefold())
                    new_receipt = built_receipts.get(car.media_name.casefold())
                    if old_receipt and new_receipt:
                        fallback = new_fallbacks(old_receipt, new_receipt)
                        if fallback:
                            entry["new_fallbacks"] = fallback
                            report["new_fallbacks"][car.media_name] = fallback
                    elif bases.get(group):
                        entry["new_fallbacks"] = {"receipt": "no installed build.json to compare"}
                    lost = losses(entry)
                    if lost:
                        entry["losses"] = lost
                        report["losses"][car.media_name] = lost
                    report["cars"][car.media_name] = entry
    report["summary"] = dict(sorted(report["summary"].items()))
    return report


def markdown(report: dict) -> str:
    lines = [f"# Fleet diff: {', '.join(report['groups'])}", "",
             "Cars with changes per channel: " + (", ".join(f"{k} {v}" for k, v in report["summary"].items()) or "none"), ""]
    kinds = Counter(k for lost in report.get("losses", {}).values() for k in lost)
    lines += ["## Losses against the installed fleet", "",
              "Cars per kind: " + (", ".join(f"{k} {v}" for k, v in sorted(kinds.items())) or "none"), ""]
    for media, lost in report.get("losses", {}).items():
        lines.append(f"- **{media}**: " + "; ".join(f"{k}: " + ", ".join(map(str, v if isinstance(v, list) else v))[:300]
                                                   for k, v in lost.items()))
    kinds = Counter(k for fallback in report.get("new_fallbacks", {}).values() for k in fallback)
    lines += ["", "## New fallbacks", "", "Cars per kind: " + (", ".join(f"{k} {v}" for k, v in sorted(kinds.items())) or "none"), ""]
    for media, fallback in report.get("new_fallbacks", {}).items():
        lines.append(f"- **{media}**: " + "; ".join(f"{k}: {json.dumps(v)[:300]}" for k, v in fallback.items()))
    lines += ["", "## Per car", ""]
    for media, entry in report["cars"].items():
        archive = entry["archive"]
        parts = []
        if isinstance(archive, dict):
            for name, kinds in archive.items():
                if name.startswith("_"):
                    continue
                parts.append(f"{name}: " + ", ".join(f"{k} {len(v)}" for k, v in kinds.items()))
        else:
            parts.append(f"archive {archive}")
        if "audio" in entry:
            parts.append("audio: " + ", ".join(entry["audio"]))
        if "audio_kept_live" in entry:
            parts.append("audio kept live (exception journal): " + ", ".join(entry["audio_kept_live"]))
        if "upgrades" in entry:
            parts.append("upgrades: " + ", ".join(f"{t} -{v['removed']}/+{v['added']}" for t, v in entry["upgrades"].items()))
        if "data_car" in entry:
            parts.append("Data_Car: " + ", ".join(entry["data_car"]))
        lines.append(f"- **{media}** ({entry['group']}): " + "; ".join(parts))
    return "\n".join(lines) + "\n"


def main(argv=None):
    from .fleet_merge import DB, Crypto
    parser = argparse.ArgumentParser(prog="python -m expanded_garage.fleet_diff")
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--live-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--groups")
    parser.add_argument("--crypto", type=Path)
    parser.add_argument("--state", type=Path, help="fleet state: each group's installed build, for fallbacks")
    args = parser.parse_args(argv)
    registry = fr.load(args.registry)
    bases = {}
    if args.state:
        from .fleet_merge import GroupState
        state = GroupState(args.state)
        bases = {g: state.base(g) for g in registry.groups if state.base(g)}
    crypto = Crypto(args.crypto or Path(__file__).resolve().parents[1] / ".scratch/phase1/ForzaCryptoTool.exe")
    args.out.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix=".diff-", dir=args.out) as work:
        live_db = Path(work) / "live.sqlite"
        crypto.decrypt(args.live_root / DB, live_db)
        report = diff(registry, args.run, args.live_root, live_db, args.groups.split(",") if args.groups else None,
                      bases)
    (args.out / "diff.json").write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    (args.out / "diff.md").write_text(markdown(report), encoding="utf-8")
    print(json.dumps(report["summary"]), f'losses {len(report["losses"])} cars, new fallbacks {len(report["new_fallbacks"])} cars')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
