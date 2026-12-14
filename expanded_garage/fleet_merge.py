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

Pure functions over sqlite connections, text and file maps, then the three steps around a publish:
  plan     a sealed READY run (fleet_run.check_run) merged into copies of the live database, mapping, English
           strings and zipmanifest; every input and output digest is pinned in plan.json
  package  build-only: wraps the merged database and manifest (readback-checked) and writes pairs.txt for
           refresh_overlay, after checking that nothing live changed since the plan
  record   after the publish: reads every shared resource and file back from the game and moves the state of all
           planned groups at once, only when everything matches the plan
Publishing itself (refresh_overlay) stays outside."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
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
    kept_files: dict = field(default_factory=dict)        # live-relative path -> live digest kept as it is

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
            result.kept_files[relative] = live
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


DB = "media/stripped/gamedbRC.slt"
MAPPING = "media/audio/cars/CarEngineEventMapping.xml"
EN = "media/stripped/stringtables/EN.zip"
MANIFEST = "media/zipmanifest.xml"
STATE_SCHEMA, STATE_VERSION = "expanded-garage-fleet-state", 2
PLAN_SCHEMA, PLAN_VERSION = "expanded-garage-fleet-plan", 2
PLAN_ARTIFACTS = ("new.sqlite", "CarEngineEventMapping.xml", "EN.zip", "zipmanifest.xml")


class Refused(ValueError):
    """A plan, package or record that must not go ahead; .errors lists why."""

    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__(f"{len(self.errors)} errors: " + "; ".join(self.errors[:5]))


class Crypto:
    """The pinned ForzaCryptoTool (fh4_installer.CRYPTO_SHA). Tests pass an object with the same two methods."""

    def __init__(self, tool):
        from .fh4_installer import CRYPTO_SHA
        from .fleet_registry import digest
        self.tool = Path(tool)
        if not self.tool.is_file() or digest(self.tool) != CRYPTO_SHA:
            raise Refused([f"{tool} is not the pinned ForzaCryptoTool"])

    def decrypt(self, source, target):
        subprocess.run([str(self.tool), "decrypt", str(source), "-o", str(target)], check=True, capture_output=True)

    def encrypt(self, plaintext, original, target):
        subprocess.run([str(self.tool), "encrypt", str(plaintext), "--original", str(original), "-o", str(target)],
                       check=True, capture_output=True)


class GroupState:
    """Per-group record of the last installed build (fleet folder and the digest of every artifact of it), written
    for all groups of a plan at once and only after their files and the shared resources read back."""

    def __init__(self, path):
        self.path = Path(path)
        if self.path.is_file():
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
            if self.data.get("schema") != STATE_SCHEMA or self.data.get("version") != STATE_VERSION:
                raise Refused([f"{self.path} is not a version {STATE_VERSION} fleet state: re-create it with "
                               f"state-init into a new file"])
        else:
            self.data = {"schema": STATE_SCHEMA, "version": STATE_VERSION, "groups": {}}

    def entry(self, group: str):
        return self.data["groups"].get(group)

    def base(self, group: str):
        entry = self.entry(group)
        return Path(entry["fleet"]) if entry else None

    def sha256(self):
        return _digest(self.path) if self.path.is_file() else None

    def drift(self, group: str) -> list:
        """Differences between the recorded base build and its folder now (baseline drift)."""
        from . import fleet_registry as fr
        entry = self.entry(group)
        if entry is None:
            return [f"{group}: no last installed build recorded"]
        fleet = Path(entry["fleet"])
        if not fleet.is_dir():
            return [f"{group}: base build {fleet} is gone"]
        return fr.compare_digests(entry["artifacts"], fr.artifact_digests(fleet), f"{group} base")

    def record_all(self, entries: dict):
        """Replace the entries of these groups in one atomic write (temporary file, fsync, rename)."""
        data = json.loads(json.dumps(self.data))
        data["groups"].update(entries)
        tmp = self.path.with_name(self.path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(data, indent=1, sort_keys=True))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, self.path)
        self.data = data


def read_sqlite(path):
    return closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True))


def _digest(path):
    from .fleet_registry import digest
    return digest(path)


def _live_digest(live_root, relative):
    path = Path(live_root) / relative
    return _digest(path) if path.is_file() else None


def _mount_key(path: str) -> str:
    return path.replace("/", "\\").casefold()


def patch_mounts(data: bytes, directories: dict) -> tuple:
    """Set the dirstart/dirsize/direntries of existing archive mounts (directories: mount path -> Directory), byte
    for byte as refresh_overlay does. Returns (manifest, mount paths that are not mounted)."""
    from xml.etree import ElementTree as ET
    mounted = {_mount_key(e.get("path", "")): e.get("path") for e in ET.fromstring(data)}
    missing, output = [], data
    for key, directory in sorted(directories.items()):
        if _mount_key(key) not in mounted:
            missing.append(key)
            continue
        pattern = rb'<Zip\b[^>]*\bpath="' + re.escape(mounted[_mount_key(key)].encode("ascii")) + rb'"[^>]*>'

        def replacement(match, directory=directory, key=key):
            tag = match[0]
            for attr, value in ((b"dirstart", directory.start), (b"dirsize", directory.size),
                                (b"direntries", directory.entries)):
                tag, count = re.subn(attr + rb'="\d+"', attr + b'="' + str(value).encode() + b'"', tag)
                if count != 1:
                    raise ValueError(f"mount {key} has no single {attr.decode()}")
            return tag
        output, count = re.subn(pattern, replacement, output)
        if count != 1:
            raise ValueError(f"mount {key} appears {count} times")
    return output, missing


def merge(registry, state: GroupState, run: Path, live_root: Path, out: Path, groups=None, crypto=None) -> dict:
    """Plan one merge (build only: nothing is installed). Refused (no output) unless the run is a sealed READY run
    of this registry holding every requested group unchanged. out gets new.sqlite, the merged mapping, the merged
    English archive, the expected zipmanifest.xml and plan.json; returns the plan. Every group's base is its own
    last installed build from `state`; a group without one, or whose base drifted, is a conflict."""
    from zipfile import ZipFile
    from . import fleet_registry as fr
    from . import fleet_run
    from . import fh4_archive
    from .fh4_presentation import StringTable
    errors, facts = fleet_run.check_run(registry, run, groups)
    if errors:
        raise Refused(errors)
    names = facts["groups"]
    live_root, out, run = Path(live_root), Path(out), Path(run)
    for relative in (DB, MAPPING, EN, MANIFEST):
        if not (live_root / relative).is_file():
            raise Refused([f"live {relative} is missing"])
    out.mkdir(parents=True)
    crypto.decrypt(live_root / DB, out / "live.sqlite")
    crypto.decrypt(live_root / MANIFEST, out / "live-manifest.xml")
    shutil.copyfile(out / "live.sqlite", out / "new.sqlite")
    live_before = {"db_wrapper": _digest(live_root / DB), "db": _digest(out / "live.sqlite"),
                   "manifest_wrapper": _digest(live_root / MANIFEST), "manifest": _digest(out / "live-manifest.xml"),
                   "mapping": _digest(live_root / MAPPING), "en": _digest(live_root / EN)}
    raw = (live_root / MAPPING).read_bytes()
    bom = b"\xef\xbb\xbf" if raw.startswith(b"\xef\xbb\xbf") else b""
    mapping = raw.decode("utf-8-sig")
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
        path = live_root / relative
        return digest(path) if path.is_file() else None

    candidates = {g: fr.output_files(run / g / "fleet") for g in names}
    with ZipFile(live_root / EN) as archive:
        english_live = {i.filename: archive.read(i) for i in archive.infolist() if not i.is_dir()}
    english = {}
    plan = {"schema": PLAN_SCHEMA, "version": PLAN_VERSION, "requested": None if groups is None else list(groups),
            "groups": names, "registry": {"path": str(registry.path), "sha256": facts["registry_sha256"]},
            "run": {k: facts[k] for k in ("path", "ready_sha256", "run_json_sha256", "partial")},
            "state": {"path": str(state.path), "sha256": state.sha256()}, "bases": {}, "live_before": live_before,
            "ship": {}, "retire": {}, "kept_files": {}, "live_files": {}, "mounts": {}}
    directories = {}
    with closing(sqlite3.connect(out / "new.sqlite")) as live:
        for group in names:
            entry = state.entry(group)
            if entry is None:
                result.conflicts.append(f"{group}: no last installed build recorded")
                continue
            drift = state.drift(group)
            if drift:
                result.conflicts += [f"baseline drift: {d}" for d in drift[:20]]
                continue
            base_root, new_root = Path(entry["fleet"]), run / group / "fleet"
            plan["bases"][group] = {"fleet": str(base_root), "label": entry.get("label")}
            with read_sqlite(base_root / "gamedb.sqlite") as base, read_sqlite(new_root / "gamedb.sqlite") as cand:
                merge_database(live, base, cand, group, result)
            owners = set(fr.audio_owners(base_root)) | set(fr.audio_owners(new_root))
            texts = [p.read_bytes().decode("utf-8-sig") if p.is_file() else None
                     for p in (base_root / MAPPING, new_root / MAPPING)]
            mapping, _ = merge_mapping(mapping, texts[0], texts[1], owners, group, registry.keep_live_mapping(), result)
            others = {}
            for other, files in candidates.items():
                if other != group:
                    for relative, path in files.items():
                        others.setdefault(relative, {})[other] = path
            ship, retire, _ = plan_files(group, fr.output_files(base_root), candidates[group], live_digest, digest,
                                         others, owner_of, result=result)
            for relative, path in ship.items():
                plan["ship"][relative] = {"group": group, "source": str(path), "sha256": digest(path)}
            for relative in retire:
                plan["retire"][relative] = live_digest(relative)
            for relative, path in candidates[group].items():
                plan["live_files"][relative] = live_digest(relative)
                if relative.startswith("media/cars/"):
                    directories[fh4_archive.mount_path(relative.rsplit("/", 1)[-1][:-4])] = \
                        fh4_archive.verify(path.read_bytes())
            pair = [p / EN for p in (base_root, new_root)]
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
    with read_sqlite(out / "live.sqlite") as before, read_sqlite(out / "new.sqlite") as after:
        added = set(after.execute("PRAGMA foreign_key_check").fetchall()) - set(before.execute("PRAGMA foreign_key_check").fetchall())
    if added:
        result.conflicts.append(f"merge adds {len(added)} foreign-key violations: {sorted(added)[:5]}")
    (out / "CarEngineEventMapping.xml").write_bytes(bom + mapping.encode("utf-8"))
    members = dict(english_live)
    for member, table in english.items():
        encoded = table.encode()
        if StringTable(encoded, member[:-4]).rows != table.rows:
            result.conflicts.append(f"string table {member} does not round-trip")
        members[member] = encoded
    if english:
        (out / "EN.zip").write_bytes(fh4_archive.pack(members)[0])
        with ZipFile(out / "EN.zip") as check:
            if {n: check.read(n) for n in check.namelist()} != members:
                result.conflicts.append("merged English archive does not read back")
    else:
        shutil.copyfile(live_root / EN, out / "EN.zip")
    # The manifest: every candidate archive's mount carries its own directory (refresh_overlay's patch, made here
    # so that the expected manifest is known before the publish). A car without a mount is a new car: that needs
    # the package install, not this merge (refresh_overlay would ship the archive and leave it unmounted).
    manifest, missing = patch_mounts((out / "live-manifest.xml").read_bytes(), directories)
    result.conflicts += [f"{m} is not mounted in the live zipmanifest (new car: install it as a package)" for m in missing]
    (out / "zipmanifest.xml").write_bytes(manifest)
    plan["mounts"] = {k: [d.start, d.size, d.entries] for k, d in sorted(directories.items())}
    plan["kept_files"] = dict(sorted(result.kept_files.items()))
    plan["artifacts"] = {name: _digest(out / name) for name in PLAN_ARTIFACTS}
    plan["expected"] = {"db": plan["artifacts"]["new.sqlite"], "mapping": plan["artifacts"]["CarEngineEventMapping.xml"],
                        "en": plan["artifacts"]["EN.zip"], "manifest": plan["artifacts"]["zipmanifest.xml"]}
    plan["changes"] = {"db": plan["expected"]["db"] != live_before["db"],
                       "mapping": plan["expected"]["mapping"] != live_before["mapping"],
                       "en": plan["expected"]["en"] != live_before["en"],
                       "manifest": plan["expected"]["manifest"] != live_before["manifest"]}
    plan.update(result.as_dict())
    (out / "plan.json").write_text(json.dumps(plan, indent=1, default=str), encoding="utf-8")
    return plan


def _plan_checks(registry, state: GroupState, run: Path, plan: dict, plan_dir: Path) -> list:
    """What package and record both require of a plan: a clean, current plan of this registry, run and state,
    with its artifacts unchanged and no base drifted since."""
    from . import fleet_run
    if not isinstance(plan, dict) or plan.get("schema") != PLAN_SCHEMA or plan.get("version") != PLAN_VERSION:
        return [f"not a version {PLAN_VERSION} fleet plan"]
    errors = []
    if plan.get("conflicts"):
        errors.append(f"the plan has {len(plan['conflicts'])} conflicts")
    if not plan.get("groups"):
        errors.append("the plan names no groups")
    run_errors, facts = fleet_run.check_run(registry, run, plan.get("requested"))
    errors += run_errors
    if facts:
        if facts["groups"] != plan.get("groups"):
            errors.append(f"plan groups {plan.get('groups')} differ from the run's {facts['groups']}")
        for key in ("ready_sha256", "run_json_sha256"):
            if facts[key] != plan.get("run", {}).get(key):
                errors.append(f"the run's {key} differs from the plan's")
        if Path(facts["path"]).resolve() != Path(plan.get("run", {}).get("path", "")).resolve():
            errors.append("the plan was made from another run folder")
        if facts["registry_sha256"] != plan.get("registry", {}).get("sha256"):
            errors.append("the registry changed since the plan")
    if state.sha256() != plan.get("state", {}).get("sha256"):
        errors.append("the fleet state changed since the plan")
    for group in plan.get("groups") or ():
        errors += [f"baseline drift: {d}" for d in state.drift(group)[:20]]
    artifacts = plan.get("artifacts", {})
    if set(artifacts) != set(PLAN_ARTIFACTS):
        errors.append("the plan does not pin every artifact")
    for name, recorded in artifacts.items():
        path = Path(plan_dir) / name
        if not path.is_file() or _digest(path) != recorded:
            errors.append(f"plan artifact {name} is missing or changed")
    return errors


def package(registry, state: GroupState, run: Path, plan: dict, plan_dir: Path, live_root: Path, crypto) -> dict:
    """Build-only: the files refresh_overlay would publish for this plan (pairs.txt). Refused when the plan is not
    clean and current, when anything live changed since the plan, or when files would have to be retired
    (refresh_overlay cannot delete)."""
    plan_dir, live_root = Path(plan_dir), Path(live_root)
    errors = _plan_checks(registry, state, run, plan, plan_dir)
    if errors and errors[0].startswith("not a version"):
        raise Refused(errors)
    before = plan.get("live_before", {})
    for key, relative in (("db_wrapper", DB), ("manifest_wrapper", MANIFEST), ("mapping", MAPPING), ("en", EN)):
        if _live_digest(live_root, relative) != before.get(key):
            errors.append(f"live {relative} changed since the plan: plan again")
    for relative, recorded in plan.get("live_files", {}).items():
        if _live_digest(live_root, relative) != recorded:
            errors.append(f"live {relative} changed since the plan: plan again")
    if plan.get("retire"):
        errors.append(f"{len(plan['retire'])} files to retire: refresh_overlay cannot remove files")
    for relative, item in plan.get("ship", {}).items():
        if not Path(item["source"]).is_file() or _digest(item["source"]) != item["sha256"]:
            errors.append(f"{item['source']} changed since the plan")
    if errors:
        raise Refused(errors)
    folder = plan_dir / "package"
    folder.mkdir()
    pairs = {relative: Path(item["source"]) for relative, item in plan["ship"].items()}
    changes = plan["changes"]
    for key, relative, plaintext in (("db", DB, "new.sqlite"), ("manifest", MANIFEST, "zipmanifest.xml")):
        if not changes[key]:
            continue
        wrapped = folder / relative
        wrapped.parent.mkdir(parents=True, exist_ok=True)
        crypto.encrypt(plan_dir / plaintext, live_root / relative, wrapped)
        readback = folder / f"{key}-readback"
        crypto.decrypt(wrapped, readback)
        if _digest(readback) != plan["expected"][key]:
            raise Refused([f"wrapped {relative} does not read back as planned"])
        pairs[relative] = wrapped
    for key, relative, name in (("mapping", MAPPING, "CarEngineEventMapping.xml"), ("en", EN, "EN.zip")):
        if changes[key]:
            pairs[relative] = plan_dir / name
    (plan_dir / "pairs.txt").write_text("".join(f"{k}={v}\n" for k, v in sorted(pairs.items())), encoding="utf-8")
    summary = {"pairs": {k: str(v) for k, v in sorted(pairs.items())}, "plan_sha256": _digest(plan_dir / "plan.json")}
    (plan_dir / "package.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    return summary


def verify_installed(registry, run: Path, plan: dict, plan_dir: Path, live_root: Path, crypto) -> list:
    """Read the game back against the plan: database (decrypted), engine mapping, English archive, zipmanifest
    (decrypted), every file each planned group builds (or the live file the plan kept), retired files gone."""
    import tempfile
    from . import fleet_registry as fr
    live_root, errors = Path(live_root), []
    expected = plan["expected"]
    with tempfile.TemporaryDirectory(prefix=".readback-", dir=plan_dir) as work:
        for key, relative in (("db", DB), ("manifest", MANIFEST)):
            if not (live_root / relative).is_file():
                errors.append(f"live {relative} is missing")
                continue
            target = Path(work) / key
            crypto.decrypt(live_root / relative, target)
            if _digest(target) != expected[key]:
                errors.append(f"live {relative} does not read back as planned")
    for key, relative in (("mapping", MAPPING), ("en", EN)):
        if _live_digest(live_root, relative) != expected[key]:
            errors.append(f"live {relative} does not read back as planned")
    kept = plan.get("kept_files", {})
    for group in plan["groups"]:
        for relative, path in fr.output_files(Path(run) / group / "fleet").items():
            want = kept.get(relative) or fr.digest(path)
            live = _live_digest(live_root, relative)
            if live != want:
                errors.append(f"{group}: live {relative} is {'missing' if live is None else 'not as planned'}")
    for relative in plan.get("retire", {}):
        if (live_root / relative).exists():
            errors.append(f"{relative} was to be retired but is still live")
    return errors


def record_installed(registry, state: GroupState, run: Path, live_root: Path, plan: dict, plan_dir: Path, label: str,
                     crypto) -> dict:
    """After publishing: moves the state of every planned group to the run, all at once, only when the plan is
    clean and current (registry, sealed run, state, bases, plan artifacts) and the game reads back exactly as
    planned. Returns {"errors": [...], "recorded": [groups]}; nothing is written when there are errors."""
    from . import fleet_run
    plan_dir = Path(plan_dir)
    errors = _plan_checks(registry, state, run, plan, plan_dir)
    if not errors:
        errors = verify_installed(registry, run, plan, plan_dir, live_root, crypto)
    if errors:
        return {"errors": errors, "recorded": []}
    _, facts = fleet_run.check_run(registry, run, plan.get("requested"))
    plan_sha = _digest(plan_dir / "plan.json")
    entries = {g: {"label": label, "fleet": str(Path(run) / g / "fleet"), "artifacts": facts["outputs"][g],
                   "run": str(run), "ready_sha256": facts["ready_sha256"], "plan_sha256": plan_sha}
               for g in plan["groups"]}
    state.record_all(entries)
    return {"errors": [], "recorded": list(plan["groups"])}


def state_init(registry, state_path: Path, outputs: dict, live_root: Path, label: str) -> list:
    """First state from the builds that are installed now (the registry's <label>_outputs): refused for an existing
    state file, and unless every file of every group reads back from the game. Returns errors (empty on success)."""
    from . import fleet_registry as fr
    state_path = Path(state_path)
    if state_path.exists():
        return [f"{state_path} exists: state-init only creates a new state"]
    errors, entries = [], {}
    errors += [f"{g}: no installed build given" for g in sorted(set(registry.groups) - set(outputs))]
    for group, fleet in outputs.items():
        fleet = Path(fleet)
        if group not in registry.groups:
            errors.append(f"{group} is not registered")
            continue
        for relative, path in fr.output_files(fleet).items():
            if _live_digest(live_root, relative) != fr.digest(path):
                errors.append(f"{group}: live {relative} is not this build's")
        entries[group] = {"label": label, "fleet": str(fleet), "artifacts": fr.artifact_digests(fleet),
                          "run": None, "ready_sha256": None, "plan_sha256": None}
    if errors:
        return errors
    GroupState(state_path).record_all(entries)
    return []


def main(argv=None):
    import argparse
    from . import fleet_registry as fr
    parser = argparse.ArgumentParser(prog="python -m expanded_garage.fleet_merge")
    sub = parser.add_subparsers(dest="action", required=True)
    crypto_default = Path(__file__).resolve().parents[1] / ".scratch/phase1/ForzaCryptoTool.exe"
    commands = {name: sub.add_parser(name, help=text) for name, text in (
        ("state-init", "record each group's installed build (from <label>_outputs), checked against the game"),
        ("plan", "three-way merge of a sealed READY run into copies of the live files (no install)"),
        ("package", "build-only: wrap the planned database and manifest and write pairs.txt for refresh_overlay"),
        ("record", "after publishing: read the game back against the plan and record every planned group"))}
    for name, p in commands.items():
        p.add_argument("--registry", type=Path, required=True)
        p.add_argument("--state", type=Path, required=True)
        p.add_argument("--live-root", type=Path, required=True, help="game folder (media/...)")
        if name != "state-init":
            p.add_argument("--run", type=Path, required=True)
            p.add_argument("--crypto", type=Path, help="ForzaCryptoTool.exe (pinned digest)")
        if name == "plan":
            p.add_argument("--out", type=Path, required=True)
            p.add_argument("--groups")
        if name in ("package", "record"):
            p.add_argument("--plan", type=Path, required=True, help="plan folder (plan.json)")
        if name in ("state-init", "record"):
            p.add_argument("--label", required=True)
    args = parser.parse_args(argv)
    registry = fr.load(args.registry)
    try:
        if args.action == "state-init":
            data = json.loads(args.registry.read_text(encoding="utf-8"))
            outputs = {g: fr.expand(f, data["roots"]) for g, f in data[f"{registry.label}_outputs"].items()}
            errors = state_init(registry, args.state, outputs, args.live_root, args.label)
            for e in errors[:60]:
                print("REFUSED", e)
            print(f"recorded {len(outputs)} groups in {args.state}" if not errors else f"{len(errors)} errors")
            return 1 if errors else 0
        state = GroupState(args.state)
        crypto = Crypto(args.crypto or crypto_default)
        if args.action == "plan":
            names = args.groups.split(",") if args.groups else None
            result = merge(registry, state, args.run, args.live_root, args.out, names, crypto)
            for c in result["conflicts"][:60]:
                print("CONFLICT", c)
            print(f"ship {len(result['ship'])}, retire {len(result['retire'])}, kept live {len(result['kept_live'])}, "
                  f"conflicts {len(result['conflicts'])}, changes {json.dumps(result['changes'])}")
            return 1 if result["conflicts"] else 0
        plan = json.loads((args.plan / "plan.json").read_text(encoding="utf-8"))
        if args.action == "package":
            summary = package(registry, state, args.run, plan, args.plan, args.live_root, crypto)
            print(f"{len(summary['pairs'])} pairs in {args.plan / 'pairs.txt'} (nothing installed)")
            return 0
        outcome = record_installed(registry, state, args.run, args.live_root, plan, args.plan, args.label, crypto)
        for e in outcome["errors"][:60]:
            print("NOT RECORDED", e)
        print(f"recorded {len(outcome['recorded'])} groups" if not outcome["errors"]
              else f"{len(outcome['errors'])} errors; state unchanged")
        return 1 if outcome["errors"] else 0
    except Refused as refused:
        for e in refused.errors[:60]:
            print("REFUSED", e)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
