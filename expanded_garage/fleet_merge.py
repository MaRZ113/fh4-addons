"""Three-way merge of one fleet group into the live game: the group's last installed build (base), the live state
(which holds every group plus later overlays and manual edits) and the candidate build.

Rules, for database rows (as multisets, so repeated identical rows keep their count), engine-mapping entries (one
per MediaName the group's audio graph owns, exact names, never derived from folder names) and shipped files:
  live == candidate            -> already applied, nothing to do
  live == base                 -> take the candidate
  base == candidate != live    -> changed live since the last build: the live state stays, reported as kept
  otherwise                    -> conflict, unless the registry's exception journal says to keep the live state
Files that the base shipped and the candidate no longer does are planned for retirement only when their owner
(per registry) is the group itself and no other group ships them.

Pure functions over sqlite connections, text and file maps: the installer (decrypt, encrypt, refresh_overlay) stays
outside and calls these."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

ENTRY = re.compile(r'    <Engine mediaName="(EG_[^"]+)"[^\r\n]*?(?:/>\r\n|>\r\n.*?\r\n    </Engine>\r\n)', re.S)


@dataclass
class Result:
    applied: dict = field(default_factory=dict)
    already: dict = field(default_factory=dict)
    kept_live: list = field(default_factory=list)
    conflicts: list = field(default_factory=list)

    def as_dict(self):
        return {"applied": self.applied, "already": self.already, "kept_live": self.kept_live,
                "conflicts": self.conflicts}


def _columns(db, table):
    return [r[1] for r in db.execute(f"PRAGMA table_info([{table}])")]


def _rows(db, table, columns):
    return Counter(db.execute(f"SELECT {', '.join(f'[{c}]' for c in columns)} FROM [{table}]"))


def _live_count(live, table, columns, row):
    match = " AND ".join(f"[{c}] IS ?" for c in columns)
    return live.execute(f"SELECT COUNT(*) FROM [{table}] WHERE {match}", row).fetchone()[0]


def merge_database(live: sqlite3.Connection, base: sqlite3.Connection, candidate: sqlite3.Connection,
                   group: str, result: Result | None = None) -> Result:
    """Apply candidate - base to live, row multiplicities included. Conflicts leave live untouched for that table."""
    result = result or Result()
    tables = [r[0] for r in candidate.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    base_tables = {r[0] for r in base.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in sorted(base_tables - set(tables)):
        result.conflicts.append(f"{group}: table {table} disappeared from the candidate")
    for table in tables:
        columns = _columns(candidate, table)
        if table not in base_tables or _columns(base, table) != columns:
            result.conflicts.append(f"{group}: schema of {table} differs from the base")
            continue
        if _columns(live, table) != columns:
            result.conflicts.append(f"{group}: schema of {table} differs from the live database")
            continue
        old, new = _rows(base, table, columns), _rows(candidate, table, columns)
        gone, came = old - new, new - old
        if not gone and not came:
            continue
        # Live counts beyond what other groups hold are unknowable; what this group changes is checked exactly:
        # each removed copy must be live, and an applied candidate shows every added copy and no removed one.
        counts = {row: _live_count(live, table, columns, row) for row in gone | came}
        if all(counts[r] >= n for r, n in came.items()) and all(counts[r] == 0 for r in gone if r not in came):
            result.already[f"{group}:{table}"] = [sum(gone.values()), sum(came.values())]
            continue
        missing = [r for r, n in gone.items() if counts[r] < n]
        if missing:
            # A row the base installed is no longer live as built: changed in the game since the last build.
            result.conflicts += [f"{group}: {table} row to replace is not live as last built: {r[:4]}"
                                 for r in missing[:20]]
            continue
        match = " AND ".join(f"[{c}] IS ?" for c in columns)
        savepoint = f"merge_{abs(hash((group, table)))}"
        live.execute(f"SAVEPOINT {savepoint}")
        failed = []
        for row, n in gone.items():
            for _ in range(n):
                live.execute(f"DELETE FROM [{table}] WHERE rowid IN (SELECT rowid FROM [{table}] WHERE {match} LIMIT 1)", row)
        for row, n in came.items():
            for _ in range(n):
                try:
                    live.execute(f"INSERT INTO [{table}] ({', '.join(f'[{c}]' for c in columns)}) "
                                 f"VALUES ({', '.join('?' * len(columns))})", row)
                except sqlite3.IntegrityError as error:
                    failed.append(f"{group}: {table} new row {row[:4]}: {error}")
        if failed:
            live.execute(f"ROLLBACK TO {savepoint}")
            result.conflicts += failed
        else:
            result.applied[f"{group}:{table}"] = [sum(gone.values()), sum(came.values())]
        live.execute(f"RELEASE {savepoint}")
    return result


def entries(text: str) -> dict:
    """MediaName (casefolded) -> list of entry blocks (a list: a name mapped twice is a defect to report)."""
    found = {}
    for m in ENTRY.finditer(text):
        found.setdefault(m.group(1).casefold(), []).append(m.group(0))
    return found


def merge_mapping(live_text: str, base_text: str | None, candidate_text: str | None, owners: set, group: str,
                  keep_live: set = frozenset(), result: Result | None = None) -> tuple[str, Result]:
    """Three-way merge of the engine-mapping entries `owners` (casefolded MediaNames from the base's and the
    candidate's audio graphs) into the live mapping text."""
    result = result or Result()
    if (base_text is None) != (candidate_text is None):
        result.conflicts.append(f"{group}: engine mapping present in only one of base and candidate")
        return live_text, result
    if base_text is None:
        return live_text, result
    live, base, cand = entries(live_text), entries(base_text), entries(candidate_text)
    keep_live = {m.casefold() for m in keep_live}
    text = live_text
    additions = []
    for media in sorted(owners):
        for name, table in (("live", live), ("base", base), ("candidate", cand)):
            if len(table.get(media, ())) > 1:
                result.conflicts.append(f"{group}: {media} is mapped {len(table[media])} times in the {name} mapping")
        l, b, c = (table.get(media, [None])[0] for table in (live, base, cand))
        if l == c:
            if c is not None:
                result.already.setdefault(f"{group}:mapping", []).append(media)
            continue
        if l == b:
            if l is not None:
                text = text.replace(l, "", 1)
            if c is not None:
                additions.append(c)
            result.applied.setdefault(f"{group}:mapping", []).append(media)
            continue
        if b == c or media in keep_live:
            result.kept_live.append(f"{group}: {media}")
            continue
        result.conflicts.append(f"{group}: live mapping entry of {media} was changed since the last build")
    if additions:
        end = text.rindex("</Engines>")
        text = text[:end] + "".join(additions) + text[end:]
    return text, result


def plan_files(group: str, base_files: dict, candidate_files: dict, live_digest, digest, other_groups: dict,
               owner_of, keep_live: set = frozenset(), result: Result | None = None) -> tuple[dict, list, Result]:
    """Files to ship and to retire for one group.

    base_files / candidate_files: live-relative path -> built file; live_digest(path) -> digest or None;
    other_groups: path -> {group: built file} of the other groups' candidates; owner_of(path) -> owning group or
    None (for car archives the registry's group of the MediaName)."""
    result = result or Result()
    ship, retire = {}, []
    for relative, path in sorted(candidate_files.items()):
        new = digest(path)
        for other, other_path in other_groups.get(relative, {}).items():
            if digest(other_path) != new:
                result.conflicts.append(f"{group}: {relative} is built differently by {other}")
        owner = owner_of(relative)
        if owner not in (None, group):
            result.conflicts.append(f"{group}: {relative} belongs to {owner}")
        live = live_digest(relative)
        if live == new:
            continue
        old = digest(base_files[relative]) if relative in base_files else None
        if live is not None and old is not None and live != old and old == new:
            # Not rebuilt differently, but changed live since the last build (a later overlay): keep it.
            result.kept_live.append(f"{group}: {relative}")
            continue
        if live is not None and old is not None and live != old and relative not in keep_live:
            result.conflicts.append(f"{group}: {relative} was changed live since the last build")
            continue
        ship[relative] = path
    for relative in sorted(base_files.keys() - candidate_files.keys()):
        if owner_of(relative) not in (group, None) or relative in other_groups:
            continue
        if live_digest(relative) not in (None, digest(base_files[relative])):
            result.conflicts.append(f"{group}: {relative} to retire was changed live since the last build")
            continue
        if live_digest(relative) is not None:
            retire.append(relative)
    return ship, retire, result


def merge_keyed(live: dict, base: dict, candidate: dict, group: str, what: str, result: Result | None = None):
    """Three-way merge of keyed rows (string tables): edits `live` in place for keys the build changes."""
    result = result or Result()
    for key in sorted(base.keys() | candidate.keys(), key=str):
        b, c, l = base.get(key), candidate.get(key), live.get(key)
        if b == c:
            continue
        if l == c:
            result.already.setdefault(f"{group}:{what}", []).append(key)
        elif l == b:
            if c is None:
                live.pop(key)
            else:
                live[key] = c
            result.applied.setdefault(f"{group}:{what}", []).append(key)
        else:
            result.conflicts.append(f"{group}: {what} {key} was changed live since the last build")
    return result


class GroupState:
    """Per-group record of the last installed build: written for a group only after its files read back."""

    def __init__(self, path):
        self.path = Path(path)
        self.data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.is_file() else {"groups": {}}

    def base(self, group: str):
        entry = self.data["groups"].get(group)
        return Path(entry["fleet"]) if entry else None

    def record(self, group: str, label: str, fleet, digests: dict):
        self.data["groups"][group] = {"label": label, "fleet": str(fleet), "files": digests}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)


def read_sqlite(path):
    return closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True))


def merge(registry, state: GroupState, run: Path, live_db: Path, live_mapping: Path, live_root: Path, out: Path,
          groups=None) -> dict:
    """Plan and assemble one merge (build only: nothing is installed). out gets new.sqlite, the merged mapping,
    an English archive when strings change, and plan.json; returns the plan. Every group's base is its own last
    installed build from `state`; a group without one is a conflict (record it first with `state-init`)."""
    import shutil
    from zipfile import ZipFile
    from . import fleet_registry as fr
    from .fh4_presentation import StringTable
    out = Path(out)
    out.mkdir(parents=True)
    shutil.copyfile(live_db, out / "new.sqlite")
    raw = Path(live_mapping).read_bytes()
    bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    mapping = raw.decode("utf-8-sig")
    names = list(groups or registry.groups)
    result = Result()
    owner_of_media = {c.archive.casefold(): c.group for c in registry.cars}

    def owner_of(relative):
        return owner_of_media.get(relative.rsplit("/", 1)[-1].casefold()) if relative.startswith("media/cars/") else None

    cache = {}

    def digest(path):
        path = Path(path)
        if path not in cache:
            cache[path] = fr.digest(path)
        return cache[path]

    def live_digest(relative):
        path = Path(live_root) / relative
        return digest(path) if path.is_file() else None

    candidates = {g: fr.output_files(Path(run) / g / "fleet") for g in names}
    english_live, english = {}, {}
    en = "media/stripped/stringtables/EN.zip"
    with ZipFile(Path(live_root) / en) as archive:
        english_live = {i.filename: archive.read(i) for i in archive.infolist() if not i.is_dir()}
    plan = {"groups": names, "ship": {}, "retire": [], "bases": {}}
    with closing(sqlite3.connect(out / "new.sqlite")) as live:
        for group in names:
            base_root = state.base(group)
            if base_root is None:
                result.conflicts.append(f"{group}: no last installed build recorded")
                continue
            new_root = Path(run) / group / "fleet"
            plan["bases"][group] = str(base_root)
            with read_sqlite(base_root / "gamedb.sqlite") as base, read_sqlite(new_root / "gamedb.sqlite") as cand:
                merge_database(live, base, cand, group, result)
            owners = set(fr.audio_owners(base_root)) | set(fr.audio_owners(new_root))
            texts = [p.read_bytes().decode("utf-8-sig") if p.is_file() else None
                     for p in (base_root / "media/audio/cars/CarEngineEventMapping.xml",
                               new_root / "media/audio/cars/CarEngineEventMapping.xml")]
            mapping, _ = merge_mapping(mapping, texts[0], texts[1], owners, group, registry.keep_live_mapping(), result)
            others = {}
            for other, files in candidates.items():
                if other != group:
                    for relative, path in files.items():
                        others.setdefault(relative, {})[other] = path
            ship, retire, _ = plan_files(group, fr.output_files(base_root), candidates[group], live_digest, digest,
                                         others, owner_of, result=result)
            for relative, path in ship.items():
                plan["ship"][relative] = str(path)
            plan["retire"] += retire
            pair = [p / en for p in (base_root, new_root)]
            if all(p.is_file() for p in pair) and digest(pair[0]) != digest(pair[1]):
                with ZipFile(pair[0]) as zb, ZipFile(pair[1]) as zc:
                    for member in zc.namelist():
                        if not member.endswith(".str") or member not in zb.namelist() or zb.read(member) == zc.read(member):
                            continue
                        table = member[:-4]
                        target = english.setdefault(member, StringTable(english_live[member], table))
                        merge_keyed(target.rows, StringTable(zb.read(member), table).rows,
                                    StringTable(zc.read(member), table).rows, group, f"string {table}", result)
            elif pair[0].is_file() != pair[1].is_file():
                result.conflicts.append(f"{group}: English archive present in only one of base and candidate")
        live.commit()
        violations = live.execute("PRAGMA integrity_check").fetchone()[0]
        if violations != "ok":
            result.conflicts.append(f"merged database integrity: {violations}")
    with read_sqlite(live_db) as before, read_sqlite(out / "new.sqlite") as after:
        added = set(after.execute("PRAGMA foreign_key_check").fetchall()) - set(before.execute("PRAGMA foreign_key_check").fetchall())
    if added:
        result.conflicts.append(f"merge adds {len(added)} foreign-key violations: {sorted(added)[:5]}")
    (out / "CarEngineEventMapping.xml").write_bytes(bom + mapping.encode("utf-8"))
    if english:
        from . import fh4_archive
        members = dict(english_live)
        for member, table in english.items():
            encoded = table.encode()
            if StringTable(encoded, member[:-4]).rows != table.rows:
                result.conflicts.append(f"string table {member} does not round-trip")
            members[member] = encoded
        (out / "EN.zip").write_bytes(fh4_archive.pack(members)[0])
    plan.update(result.as_dict())
    (out / "plan.json").write_text(json.dumps(plan, indent=1, default=str), encoding="utf-8")
    return plan


def record_installed(registry, state: GroupState, run: Path, live_root: Path, plan: dict, label: str) -> dict:
    """After publishing: a group's state moves to the run only when every file it builds reads back from the game
    byte for byte (files the plan kept live excepted). Returns {group: [mismatched paths]}."""
    from . import fleet_registry as fr
    kept = {k.split(": ", 1)[1] for k in plan.get("kept_live", ())}
    bad = {}
    for group in plan["groups"]:
        files = fr.output_files(Path(run) / group / "fleet")
        digests = {relative: fr.digest(path) for relative, path in files.items()}
        wrong = [r for r, d in digests.items() if r not in kept and not ((Path(live_root) / r).is_file()
                                                                      and fr.digest(Path(live_root) / r) == d)]
        if wrong:
            bad[group] = wrong
        else:
            state.record(group, label, Path(run) / group / "fleet", digests)
    return bad


def main(argv=None):
    import argparse
    from . import fleet_registry as fr
    parser = argparse.ArgumentParser(prog="python -m expanded_garage.fleet_merge")
    sub = parser.add_subparsers(dest="action", required=True)
    init = sub.add_parser("state-init", help="record each group's installed build (from <label>_outputs)")
    init.add_argument("--registry", type=Path, required=True)
    init.add_argument("--state", type=Path, required=True)
    plan = sub.add_parser("plan", help="three-way merge of a READY run into copies of the live files (no install)")
    rec = sub.add_parser("record", help="after publishing: read back each group and record it as installed")
    rec.add_argument("--registry", type=Path, required=True)
    rec.add_argument("--state", type=Path, required=True)
    rec.add_argument("--run", type=Path, required=True)
    rec.add_argument("--plan", type=Path, required=True)
    rec.add_argument("--live-root", type=Path, required=True)
    rec.add_argument("--label", required=True)
    for p in (plan,):
        p.add_argument("--registry", type=Path, required=True)
        p.add_argument("--state", type=Path, required=True)
        p.add_argument("--run", type=Path, required=True)
        p.add_argument("--live-db", type=Path, required=True, help="decrypted live gamedb")
        p.add_argument("--live-mapping", type=Path, required=True)
        p.add_argument("--live-root", type=Path, required=True, help="game folder (media/...)")
        p.add_argument("--out", type=Path, required=True)
        p.add_argument("--groups")
    args = parser.parse_args(argv)
    registry = fr.load(args.registry)
    state = GroupState(args.state)
    if args.action == "state-init":
        data = json.loads(args.registry.read_text(encoding="utf-8"))
        for group, fleet in data[f"{registry.label}_outputs"].items():
            fleet = Path(fr.expand(fleet, data["roots"]))
            state.record(group, registry.label, fleet, {k: fr.digest(v) for k, v in fr.output_files(fleet).items()})
        print(f"recorded {len(registry.groups)} groups in {args.state}")
        return 0
    if args.action == "record":
        plan_data = json.loads(args.plan.read_text(encoding="utf-8"))
        bad = record_installed(registry, state, args.run, args.live_root, plan_data, args.label)
        for group, paths in bad.items():
            print(f"MISMATCH {group}: {len(paths)} files, e.g. {paths[:3]}")
        print(f"recorded {len(plan_data['groups']) - len(bad)} groups, {len(bad)} not installed as built")
        return 1 if bad else 0
    from .fleet_run import is_ready
    names = args.groups.split(",") if args.groups else None
    if not is_ready(args.run, full=names is None):
        raise SystemExit(f"{args.run} is not a READY{' full' if names is None else ''} run")
    result = merge(registry, state, args.run, args.live_db, args.live_mapping, args.live_root, args.out, names)
    for c in result["conflicts"][:60]:
        print("CONFLICT", c)
    print(f"ship {len(result['ship'])}, retire {len(result['retire'])}, kept live {len(result['kept_live'])}, "
          f"conflicts {len(result['conflicts'])}")
    return 1 if result["conflicts"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
