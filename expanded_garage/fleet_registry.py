"""One versioned registry of the converted fleet: every group, its cars and their FH4 identities.

The fleet used to be described by five wave folders, rebuild_pilots.sh and separate one-off scripts (the FH1 Apollo
S, EG_GUM_ApolloS_10_FH1, lived only in rebuild_apollo_fh1.sh): nothing said which 488 cars a build must produce.
The registry (expanded_garage/fleet/<label>.json) names each group's adapter, ID registry, baseline preimages and
IRs, and each car's source key, source id, CarID and MediaName. Groups keep their own ID registry and baseline so
the IDs stay as installed; the registry pins what those must contain.

`check` validates the registry itself, `verify_outputs` a build of it: expected and actual CarIDs, MediaNames,
archives (the literal archive name is the identity's MediaName + .zip), archive hashes, audio owners and file
owners must agree exactly, with every group present."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path

SCHEMA = "expanded-garage-fleet-registry"
VERSION = 1
KINDS = ("wave", "pilot")
MEDIA = re.compile(r"EG_[A-Za-z0-9_]+")
SHARED_FILES = ("media/stripped/RC*.zip",)        # per build, listed by owner below


@dataclass(frozen=True)
class Car:
    group: str
    source_key: str            # <source game>:<source media name casefolded>, the ID registry's key
    source_game: str
    source_id: int
    car_id: int
    media_name: str            # FH4 MediaName, EG_...
    ir: str

    @property
    def archive(self) -> str:
        return f"{self.media_name}.zip"


@dataclass(frozen=True)
class Group:
    name: str
    kind: str
    adapter: str
    id_registry: str
    baseline: dict
    cars: tuple
    adapter_options: dict = field(default_factory=dict)
    env: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Registry:
    label: str
    version: int
    groups: dict
    path: Path | None = None
    # Live state the builds do not produce and the merge must keep: {"audio_mapping": {MediaName: reason}}.
    exceptions: dict = field(default_factory=dict)
    roots: dict = field(default_factory=dict)

    def keep_live_mapping(self) -> set:
        return {m.casefold() for m in self.exceptions.get("audio_mapping", {})}

    @property
    def cars(self):
        return [car for group in self.groups.values() for car in group.cars]

    def group_of(self, media_name: str) -> str:
        return {c.media_name.casefold(): c.group for c in self.cars}[media_name.casefold()]


ROOT = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def expand(value: str, roots: dict) -> str:
    """Replace {root} placeholders of the registry's roots; every other brace is part of the path (str.format
    failed on a literal "{" or "}" and read "{{" as an escape)."""
    if not isinstance(value, str):
        return value
    return ROOT.sub(lambda m: roots[m.group(1)] if m.group(1) in roots else m.group(0), value)


def load(path) -> Registry:
    path = Path(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    return parse(data, path)


def parse(data: dict, path=None) -> Registry:
    if data.get("schema") != SCHEMA:
        raise ValueError(f"not a fleet registry: schema {data.get('schema')!r}")
    if data.get("version") != VERSION:
        raise ValueError(f"fleet registry version {data.get('version')} is not supported (want {VERSION})")
    roots = data.get("roots", {})
    groups = {}
    for name, g in data["groups"].items():
        cars = tuple(Car(group=name, source_key=c["source_key"], source_game=c["source_game"],
                         source_id=int(c["source_id"]), car_id=int(c["car_id"]), media_name=c["media_name"],
                         ir=expand(c["ir"], roots)) for c in g["cars"])
        groups[name] = Group(name=name, kind=g["kind"], adapter=g["adapter"], id_registry=expand(g["id_registry"], roots),
                             baseline={k: expand(v, roots) for k, v in g["baseline"].items()}, cars=cars,
                             adapter_options={k: expand(v, roots) for k, v in g.get("adapter_options", {}).items()},
                             env={k: expand(v, roots) for k, v in g.get("env", {}).items()})
    return Registry(label=data["label"], version=data["version"], groups=groups, path=path,
                    exceptions=data.get("exceptions", {}), roots=dict(roots))


def subset(registry: Registry, names) -> Registry:
    """The registry restricted to `names` (a partial run or merge)."""
    return Registry(registry.label, registry.version, {g: registry.groups[g] for g in names}, registry.path,
                    registry.exceptions, registry.roots)


def check(registry: Registry) -> list[str]:
    """Errors in the registry itself (empty when it is consistent)."""
    errors = []
    if not registry.groups:
        errors.append("registry has no groups")
    for group in registry.groups.values():
        if group.kind not in KINDS:
            errors.append(f"{group.name}: unknown kind {group.kind!r}")
        if not group.cars:
            errors.append(f"{group.name}: no cars")
        for key in ("db", "manifest", "strings"):
            if key not in group.baseline:
                errors.append(f"{group.name}: baseline lacks {key}")
        games = {c.source_game for c in group.cars}
        if group.adapter != "native" and games != {group.adapter}:
            errors.append(f"{group.name}: adapter {group.adapter} with {sorted(games)} cars")
        names = Counter(c.source_key for c in group.cars)
        errors += [f"{group.name}: source {k} twice" for k, n in names.items() if n > 1]
        # compile-fleet folders cars by source MediaName: two cars of one group may not share it.
        folders = Counter(c.source_key.split(":", 1)[1] for c in group.cars)
        errors += [f"{group.name}: two cars share the source folder {k}" for k, n in folders.items() if n > 1]
    for attribute in ("car_id", "media_name", "source_key"):
        counts = Counter((getattr(c, attribute).casefold() if isinstance(getattr(c, attribute), str)
                          else getattr(c, attribute)) for c in registry.cars)
        for value, n in counts.items():
            if n > 1:
                owners = [c.group for c in registry.cars
                          if (getattr(c, attribute).casefold() if isinstance(getattr(c, attribute), str)
                              else getattr(c, attribute)) == value]
                errors.append(f"{attribute} {value} is registered {n} times ({', '.join(owners)})")
    for car in registry.cars:
        if not MEDIA.fullmatch(car.media_name):
            errors.append(f"{car.group}: MediaName {car.media_name!r} is not EG_<name>")
        if not car.source_key.startswith(car.source_game + ":"):
            errors.append(f"{car.group}: source key {car.source_key} is not of {car.source_game}")
    return errors


def id_registry_rows(path) -> dict:
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as db:
        return {k: (sid, cid, media) for k, sid, cid, media in
                db.execute("SELECT source_key, source_id, car_id, media_name FROM identity")}


def check_id_registries(registry: Registry) -> list[str]:
    """Each group's own ID registry must hold its cars with the registered identities (IDs stay as installed)."""
    errors = []
    for group in registry.groups.values():
        path = Path(group.id_registry)
        if not path.is_file():
            errors.append(f"{group.name}: ID registry {path} is missing")
            continue
        rows = id_registry_rows(path)
        for car in group.cars:
            row = rows.get(car.source_key)
            if row is None:
                # A car new to the group would get the next free ID: the fleet registry must be updated first.
                errors.append(f"{group.name}: {car.source_key} is not in its ID registry")
            elif (row[0], row[1], row[2].casefold()) != (car.source_id, car.car_id, car.media_name.casefold()):
                errors.append(f"{group.name}: {car.source_key} is {row} in its ID registry, registered "
                              f"{(car.source_id, car.car_id, car.media_name)}")
    return errors


def digest(path) -> str:
    h = sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def audio_owners(fleet: Path) -> dict:
    """Engine-mapping MediaNames a build owns, exactly as its audio graph names them: each car's identity
    MediaName and its engine swaps' (EG_<car>_E<n>). Maps owner MediaName (casefolded) -> car MediaName."""
    path = Path(fleet) / "audio.json"
    if not path.is_file():
        return {}
    owners = {}
    for car in json.loads(path.read_text(encoding="utf-8"))["cars"]:
        for media in [car["media_name"], *(s["media_name"] for s in car.get("engine_swaps", ()))]:
            if media.casefold() in owners:
                raise ValueError(f"{fleet}: audio owner {media} twice")
            owners[media.casefold()] = car["media_name"]
    return owners


def artifact_digests(fleet: Path) -> dict:
    """Every file of a group build (shipped files, gamedb.sqlite, audio.json, the engine mapping, EN.zip,
    zipmanifest.xml, receipts, reports): fleet-relative path -> sha256. A sealed run records these so that a
    later plan or record can tell a missing, added or changed artifact."""
    fleet = Path(fleet)
    return {p.relative_to(fleet).as_posix(): digest(p) for p in sorted(fleet.rglob("*")) if p.is_file()}


def compare_digests(expected: dict, actual: dict, what: str) -> list[str]:
    errors = [f"{what}: {r} is missing" for r in sorted(expected.keys() - actual.keys())]
    errors += [f"{what}: {r} was added" for r in sorted(actual.keys() - expected.keys())]
    errors += [f"{what}: {r} changed" for r in sorted(expected.keys() & actual.keys()) if expected[r] != actual[r]]
    return errors


def output_files(fleet: Path) -> dict:
    """Live-relative path -> built file, for everything a group build ships."""
    fleet = Path(fleet)
    files = {f"media/cars/{p.name}": p for p in sorted((fleet / "cars").glob("*/EG_*.zip"))}
    for p in sorted((fleet / "media/stripped").glob("RC*.zip")):
        files[f"media/stripped/{p.name}"] = p
    for folder in ("media/stripped/mediaoverride", "media/expanded_garage"):
        for p in sorted((fleet / folder).rglob("*")):
            if p.is_file():
                files[p.relative_to(fleet).as_posix()] = p
    return files


def verify_outputs(registry: Registry, outputs: dict, *, hashes=True) -> dict:
    """Check one build of the registry: outputs maps group -> its fleet folder. Returns a report whose `errors` is
    empty only when every group and car is present exactly once with the registered identity."""
    errors, cars, files = [], {}, defaultdict(dict)
    unknown = sorted(set(outputs) - set(registry.groups))
    errors += [f"output for unregistered group {g}" for g in unknown]
    missing = sorted(set(registry.groups) - set(outputs))
    errors += [f"group {g} has no output" for g in missing]
    audio = {}
    for name, group in registry.groups.items():
        if name not in outputs:
            continue
        fleet = Path(outputs[name])
        validation = fleet / "validation.json"
        if not validation.is_file():
            errors.append(f"{name}: {validation} is missing (incomplete build)")
            continue
        report = json.loads(validation.read_text(encoding="utf-8"))
        if len(report.get("cars", ())) != len(group.cars):
            errors.append(f"{name}: validation lists {len(report.get('cars', ()))} cars, registry {len(group.cars)}")
        built = {}
        for path in sorted((fleet / "cars").glob("*/build.json")):
            receipt = json.loads(path.read_text(encoding="utf-8"))
            identity = receipt["identity"]
            media = identity["media_name"]
            if media.casefold() in built:
                errors.append(f"{name}: {media} built twice")
            built[media.casefold()] = (path.parent, receipt)
        expected = {c.media_name.casefold(): c for c in group.cars}
        errors += [f"{name}: {expected[m].media_name} was not built" for m in sorted(expected.keys() - built.keys())]
        errors += [f"{name}: {built[m][1]['identity']['media_name']} is built but not registered"
                   for m in sorted(built.keys() - expected.keys())]
        for media in sorted(expected.keys() & built.keys()):
            car, (folder, receipt) = expected[media], built[media]
            identity = receipt["identity"]
            if identity["media_name"] != car.media_name or int(identity["car_id"]) != car.car_id:
                errors.append(f"{name}: built {identity['media_name']}/{identity['car_id']}, "
                              f"registered {car.media_name}/{car.car_id}")
            if receipt["archive"] != car.archive:
                errors.append(f"{name}: archive {receipt['archive']} is not {car.archive}")
            archive = folder / car.archive
            if not archive.is_file():
                errors.append(f"{name}: {archive} is missing")
            elif hashes and digest(archive) != receipt["archive_sha256"]:
                errors.append(f"{name}: {archive.name} does not match its build.json hash")
            cars[car.media_name] = {"group": name, "car_id": car.car_id,
                                    "sha256": receipt["archive_sha256"], "path": str(archive)}
        database = fleet / "gamedb.sqlite"
        if database.is_file():
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
                rows = Counter((i, (m or "").casefold()) for i, m in db.execute("SELECT Id, MediaName FROM Data_Car"))
            for car in group.cars:
                if rows[(car.car_id, car.media_name.casefold())] != 1:
                    errors.append(f"{name}: Data_Car holds {car.car_id}/{car.media_name} "
                                  f"{rows[(car.car_id, car.media_name.casefold())]} times")
        else:
            errors.append(f"{name}: gamedb.sqlite is missing")
        try:
            owners = audio_owners(fleet)
        except ValueError as error:
            errors.append(str(error))
            owners = {}
        for owner, car_media in owners.items():
            if car_media.casefold() not in expected:
                errors.append(f"{name}: audio entry {owner} belongs to unregistered {car_media}")
            if owner in audio:
                errors.append(f"audio owner {owner} in {audio[owner]} and {name}")
            audio[owner] = name
        if group.baseline.get("audio_mapping") and not owners:
            errors.append(f"{name}: built with an engine mapping but has no audio graph")
        for relative, path in output_files(fleet).items():
            files[relative][name] = path
    # Every shipped path has one owner, unchanged files included; identical shared files are reported.
    shared = {}
    for relative, by_group in sorted(files.items()):
        if len(by_group) > 1:
            digests = {g: digest(p) for g, p in by_group.items()} if hashes else {}
            if len(set(digests.values())) > 1:
                errors.append(f"{relative} is built differently by {', '.join(sorted(by_group))}")
            shared[relative] = sorted(by_group)
    expected_total = len(registry.cars)
    if not errors and len(cars) != expected_total:
        errors.append(f"{len(cars)} cars verified, registry holds {expected_total}")
    return {"label": registry.label, "groups": sorted(outputs), "cars": cars, "audio_owners": audio,
            "shared_files": shared, "errors": errors}


def compare_installed(registry: Registry, live_rows, live_archives) -> list[str]:
    """Registry against an installed state: live_rows (Id, MediaName) of EG_ cars, live_archives names of
    media/cars/EG_*.zip. Every installed converted car must be registered and every registered car installed."""
    errors = []
    rows = Counter((int(i), m.casefold()) for i, m in live_rows if (m or "").upper().startswith("EG_"))
    errors += [f"live Data_Car {i}/{m} appears {n} times" for (i, m), n in rows.items() if n > 1]
    expected = {(c.car_id, c.media_name.casefold()) for c in registry.cars}
    errors += [f"live car {i}/{m} is not registered" for i, m in sorted(rows.keys() - expected)]
    errors += [f"registered car {i}/{m} is not live" for i, m in sorted(expected - rows.keys())]
    archives = {Path(a).name.casefold() for a in live_archives}
    want = {c.archive.casefold() for c in registry.cars}
    errors += [f"live archive {a} is not registered" for a in sorted(archives - want)]
    errors += [f"registered archive {a} is not live" for a in sorted(want - archives)]
    return errors


def check_live_mapping(registry: Registry, audio: dict, live_text: str) -> list[str]:
    """Every EG_ entry of the live engine mapping must be owned by a build (audio graph) or be listed in the
    registry's exception journal; none may be mapped twice; every owned entry must be live."""
    import re as _re
    live = Counter(m.casefold() for m in _re.findall(r'<Engine mediaName="(EG_[^"]+)"', live_text))
    errors = [f"live mapping holds {m} {n} times" for m, n in sorted(live.items()) if n > 1]
    keep = registry.keep_live_mapping()
    errors += [f"live mapping entry {m} has no owner and no exception" for m in sorted(live.keys() - audio.keys() - keep)]
    errors += [f"audio owner {m} is not in the live mapping" for m in sorted(audio.keys() - live.keys())]
    return errors


def from_builds(label: str, specs: dict, roots: dict) -> dict:
    """Registry data from existing group builds. specs: group -> {kind, adapter, id_registry, baseline, irs,
    fleet, adapter_options?, env?}; paths may use {root} placeholders. Each IR is matched to its built car by
    the build folder (the source MediaName) and the identity is read from build.json."""
    def real(value):
        return Path(expand(value, roots))

    def portable(value):
        value = str(value).replace("\\", "/")
        for key, root in sorted(roots.items(), key=lambda kv: -len(kv[1])):
            root = root.replace("\\", "/").rstrip("/")
            if value.casefold().startswith(root.casefold() + "/"):
                return "{" + key + "}" + value[len(root):]
        return value

    groups = {}
    for name, spec in specs.items():
        cars = []
        for ir in spec["irs"]:
            vehicle = json.loads((real(ir) / "vehicle.json").read_text(encoding="utf-8"))["vehicle"]
            folder = real(spec["fleet"]) / "cars" / vehicle["media_name"]
            identity = json.loads((folder / "build.json").read_text(encoding="utf-8"))["identity"]
            cars.append({"source_key": f"{vehicle['source_game']}:{vehicle['media_name'].casefold()}",
                         "source_game": vehicle["source_game"], "source_id": vehicle["source_id"],
                         "car_id": identity["car_id"], "media_name": identity["media_name"], "ir": portable(ir)})
        groups[name] = {"kind": spec["kind"], "adapter": spec["adapter"], "id_registry": portable(spec["id_registry"]),
                        "baseline": {k: portable(v) for k, v in spec["baseline"].items()},
                        **({"adapter_options": {k: portable(v) for k, v in spec["adapter_options"].items()}}
                           if spec.get("adapter_options") else {}),
                        **({"env": {k: portable(v) for k, v in spec["env"].items()}} if spec.get("env") else {}),
                        "cars": sorted(cars, key=lambda c: c["media_name"].casefold())}
    return {"schema": SCHEMA, "version": VERSION, "label": label, "roots": roots, "groups": groups}
