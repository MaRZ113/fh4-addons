"""Compile stock FM4 catalogue records into a separate FH4 SQLite snapshot."""

from collections import Counter, defaultdict
from contextlib import closing, nullcontext
from dataclasses import dataclass
from pathlib import Path
import os
import sqlite3
from zipfile import ZipFile

from .database_graph import DatabaseGraph, ident
from .fh4_data_car import NativeDataCarContract, wheel_load_contract
from .fh4_db import snapshot
from .fh4_dynamics import NativeDynamicsCompiler, shift_accepted, TARGET_FIELDS, aero_offsets, drive_class, localized_rows, ratios, clear_stale_slots
from .fh4_trial_dynamics import TrialDynamics
from .fh4_presentation import NativeLocalization, generate_art
from .fh4_scene_contract import CAGE, FAMILIES, NativeCarSceneContract
from .fh4_thumbnail import thumbnail_catalogue_path
from .fh4_tires import NativeTireCompiler, UnknownTire, WIDTH_TABLES, dimensions
from .vehicle_ir import read_asset, write_json


GRAPHICS = {
    "List_UpgradeCarBody": 2,
    "List_UpgradeRearWing": 9,
    "List_UpgradeCarBodyFrontBumper": 34,
    "List_UpgradeCarBodyRearBumper": 35,
    "List_UpgradeCarBodyHood": 36,
    "List_UpgradeCarBodySideSkirt": 37,
    "List_UpgradeCarBodyChassisStiffness": 41,
}
TUNED_SOURCE = {
    "FrontSpringDamperPhysicsID": "List_SpringDamperPhysics",
    "RearSpringDamperPhysicsID": "List_SpringDamperPhysics",
    "AntiSwayPhysicsID": "List_AntiSwayPhysics",
    "AeroPhysicsID": "List_AeroPhysics",
    "TorqueCurveFullThrottleID": "List_TorqueCurve",
}


# Performance upgrades with no model of their own (the stock brake models stay, as on native cars, whose
# brake rows all carry RequiresGraphics=1 over fixed brake models). FM4 ships these levels per car; only the
# stock rows were converted and the cars could not be upgraded beyond tyres, rims and aero (owner, visual-53).
# Body kits and roll cage (ChassisStiffness) need models, engine/drivetrain swaps their own engine and drivetrain
# chains: still stock only.
# EXPANDED_GARAGE_UPGRADES=stock: stock rows only.
PERFORMANCE_UPGRADES = frozenset({
    *(f"List_UpgradeEngine{part}" for part in (
        "Camshaft", "CSC", "DSC", "Displacement", "Exhaust", "Flywheel", "FuelSystem", "Ignition", "Intake",
        "Intercooler", "Manifold", "OilCooling", "PistonsCompression", "RestrictorPlate", "TurboSingle",
        "TurboTwin", "TurboQuad", "Valves")),
    *(f"List_UpgradeDrivetrain{part}" for part in ("Clutch", "Differential", "Driveline", "Transmission")),
    "List_UpgradeCarBodyWeight", "List_UpgradeAntiSwayFront", "List_UpgradeAntiSwayRear",
    "List_UpgradeSpringDamper", "List_UpgradeBrakes", "List_UpgradeMotorParts",
    # Rim diameters: native rows all carry RequiresGraphics=0 (2,936 front rows); the game resizes the wheel model
    # itself through its morph targets (fh4_model wheel MBuf). FM4 ships 584 front / 636 rear levels.
    "List_UpgradeRimSizeFront", "List_UpgradeRimSizeRear",
    # Chassis stiffening levels: native street levels carry RequiresGraphics=0; the race level owns the cage model
    # (fh4_scene_contract roll cage family).
    "List_UpgradeCarBodyChassisStiffness",
})


# Source CarTypeID 2 (FM2-FH1 tuner and special editions: Mines, Top Secret, HKS, Mugen, VIP, Pre-Order,
# Showcase) reads as a road car: FH4 files tuned versions such as HON_CRXMugen_84 as CarTypeID 1 and keeps
# type 2 for three oddities (FER_360Challenge_03, FER_F430Scuderia_07, DOD_Dart_68).
SOURCE_TUNER = 2


class Source:
    def __init__(self, root, ir):
        self.root, self.ir = root, ir
        self.tables = ir["sections"]["physics"]["data"]["tables"]
        self.id = ir["vehicle"]["source_id"]

    def entries(self, table):
        return self.tables.get(table, [])

    def record(self, table):
        entry, = self.entries(table)
        record = entry["record"]
        if table == "Data_Car" and record.get("CarTypeID") == SOURCE_TUNER:
            record = {**record, "CarTypeID": 1}
        return record

    def stock(self, table):
        matches = [e for e in self.entries(table) if e["record"].get("IsStock") == 1]
        if len(matches) > 1:
            raise ValueError(f"Ambiguous source stock row in {table}")
        return matches[0] if matches else None

    def raw_records(self, table, key, value):
        groups = []
        for digest, item in self.ir["assets"].items():
            entries = [loc["entry"].casefold() for loc in item["sources"] if loc["entry"].lower().endswith(".slt")]
            if not entries:
                continue
            with closing(snapshot(self.root / item["path"])) as db:
                if db.execute("SELECT 1 FROM sqlite_schema WHERE name=? AND type='table'", (table,)).fetchone():
                    rows = db.execute(f"SELECT * FROM {ident(table)} WHERE {ident(key)}=?", (value,)).fetchall()
                    if rows:
                        groups.append((any("merge" in e for e in entries), digest, rows))
        if not groups:
            return []
        precedence = max(layer for layer, _, _ in groups)
        chosen = [(digest, rows) for layer, digest, rows in groups if layer == precedence]
        if len(chosen) != 1:
            raise ValueError(f"Ambiguous source snapshot for {table}.{key}={value}")
        digest, rows = chosen[0]
        return [{"record": dict(row), "provenance": {"asset": digest, "locator": f"{table}.{key}={value}"}}
                for row in rows]

    def localization(self, key):
        return self.ir["presentation"]["strings_en"].get(key, {}).get("value")


@dataclass(frozen=True)
class Vehicle:
    root: Path
    ir: dict
    identity: dict


# Source makes FH4 files under another make, with no logo of their own in the source game: FH1's "VIP"
# (DOD_ViperSRT10ACRX_12, SRT Viper) is Dodge in FH4 (native DOD_ViperSRT10ACR_08).
MAKE_ALIASES = {"VIP": "DOD"}


# FM2 makes that FH4 and FM4 lack, by media-name prefix.
FM2_MAKE_NAMES = {"PRO": "Proto Motors"}


def register_manufacturer(graph, src, locale):
    make = src.record("List_CarMake")
    code = MAKE_ALIASES.get(make["ManufacturerCode"].upper(), make["ManufacturerCode"])
    vehicle = src.ir.get("vehicle", {})
    prefix = str(vehicle.get("media_name", "")).split("_")[0].upper()
    if vehicle.get("source_game") == "fm2" and prefix and prefix != code.upper() and os.environ.get(
            "EXPANDED_GARAGE_FM2_MAKE") != "source":
        # The FM2 catalogue's make rows are those of another ID space: POR_997GT2_DLC came out RUF, ACU_RLAspec_06
        # Audi, SEA_5_CupraGT_05 and PRO_Spirra_06 Koenigsegg (owner, 2026-12-08). FM2 media names start with
        # the make code.
        known = graph.db.execute("SELECT ID FROM List_CarMake WHERE ManufacturerCode=? COLLATE NOCASE",
                                 (prefix,)).fetchall() or [r for r in graph.rows.values() if r.key.table == "List_CarMake"
                                                           and r.values["ManufacturerCode"].casefold() == prefix.casefold()]
        if known or prefix in FM2_MAKE_NAMES:
            code = prefix
            if not known:
                name = FM2_MAKE_NAMES[prefix]
                logo = f"game:\\media\\expanded_garage\\manufacturers\\{code}"
                return graph.add("List_CarMake", 20000 + sum(map(ord, code)), code,
                                 {"DisplayName": locale.encode("List_CarMake", "DisplayName", code, name),
                                  "ManufacturerCode": code, "CountryID": make["CountryID"], "IconPathBase": name,
                                  "Profile": locale.encode("List_CarMake", "Profile", code, ""),
                                  "IconPath": logo + "_small.swatchbin", "IconPathLarge": logo + "_large.swatchbin"},
                                 "FM2 make by media-name prefix", (graph.key("List_Country", make["CountryID"]),))
    matches = graph.db.execute("SELECT ID FROM List_CarMake WHERE ManufacturerCode=? COLLATE NOCASE",
                               (code,)).fetchall()
    if len(matches) > 1:
        raise ValueError(f"Ambiguous manufacturer code {code}")
    if matches:
        return graph.key("List_CarMake", matches[0][0])
    for row in graph.rows.values():
        if row.key.table == "List_CarMake" and row.values["ManufacturerCode"].casefold() == code.casefold():
            return row.key
    ordinal = 20000 + make["ID"]
    country = graph.key("List_Country", make["CountryID"])
    name = src.localization("list_carmake.str/DisplayName")
    if not name:
        raise ValueError(f"Missing source manufacturer text for {code}")
    logo = f"game:\\media\\expanded_garage\\manufacturers\\{code}"
    return graph.add("List_CarMake", ordinal, code,
                     {"DisplayName": locale.encode("List_CarMake", "DisplayName", code, name),
                      "ManufacturerCode": code, "CountryID": country.value, "IconPathBase": make.get("IconPathBase") or name,  # FM3 rows have no IconPathBase
                      "Profile": locale.encode("List_CarMake", "Profile", code,
                                               src.localization("list_carmake.str/Profile") or ""),
                      "IconPath": logo + "_small.swatchbin", "IconPathLarge": logo + "_large.swatchbin"},
                     "FM4 manufacturer identity and English text", (country,))


RACE_SLICK_COMPOUND = 8
# Buckets the vote may give a race car although FH4 files such cars with the track toys.
ROAD_BUCKETS = {"modern supercars", "retro supercars", "modern sports cars", "retro sports cars", "hot hatch",
                "retro hot hatch", "super hot hatch", "modern muscle", "retro muscle", "super saloons", "retro saloons",
                "cult cars", "rare classics", "classic sports cars", "hypercars"}


def stock_slicks(tires):
    """The stock tyre compound is a race slick (List_UpgradeTireCompound IsStock, TireCompoundID 8): BMW_Z4GT3_10,
    AUD_R8LMS_09, FER_458Challenge_11, DOD_ViperSRT10ACRX_12, RAD_SR8LM_10; road tuners run 5-7."""
    rows = [r.get("record", r) for r in tires or ()]
    return any(int(r.get("IsStock") or 0) and int(r.get("TireCompoundID") or 0) == RACE_SLICK_COMPOUND for r in rows)


def catalogue_bucket(car, drive, tires=None):
    """FH4 CarBucket name for an FM4 car: the hand rules of the first fleet, then a nearest-neighbour vote over
    the cars both games ship (fm4-fh4-bucket-map-v1.json, research/extract_bucket_map.py). Race cars on stock
    slicks among road classes go to the track toys: FM files them with the tuner editions (CarTypeID 2), and the
    vote put BMW_Z4GT3_10 in Modern Supercars (owner, 2026-12-10). EXPANDED_GARAGE_SLICK_BUCKET=off: the vote."""
    bucket = hand_bucket(car, drive) or learned_bucket(car)
    if (stock_slicks(tires) and os.environ.get("EXPANDED_GARAGE_SLICK_BUCKET") != "off"
            and (bucket or "").casefold() in ROAD_BUCKETS | {""}):
        return "Classic Racers" if int(car.get("Year") or 0) < 1990 else "Extreme Track Toys"
    return bucket


def learned_bucket(car, k=5):
    if os.environ.get("EXPANDED_GARAGE_BUCKETS") == "hand":
        return None
    import json
    from importlib.resources import files
    table = json.loads(files(__package__).joinpath("fm4-fh4-bucket-map-v1.json").read_text(encoding="utf-8"))

    def distance(row):
        return ((row["CarTypeID"] != car["CarTypeID"]) * 10 + (row["FamilyBodyID"] != car["FamilyBodyID"]) * 4
                + abs(row["Year"] - car["Year"]) / 5 + abs(row["PerformanceIndex"] - car["PerformanceIndex"]) / 0.06
                + abs(row["CurbWeight"] - car["CurbWeight"]) / 1.5
                + (row["EnginePlacementID"] != car["EnginePlacementID"]) * 0.7)
    rows = [r for r in table["cars"] if r["media_name"].casefold() != str(car.get("MediaName", "")).casefold()]
    votes = Counter()
    for row in sorted(rows, key=lambda r: (distance(r), r["media_name"]))[:k]:
        votes[row["bucket"]] += 1 / (1 + distance(row))
    return votes.most_common(1)[0][0] if votes else None


def hand_bucket(car, drive):
    if car["CarTypeID"] != 1:
        return None
    if car["FamilyBodyID"] == 4 and car["EnginePlacementID"] == 1:
        return "Retro Hot Hatch" if car["Year"] < 2005 else "Hot Hatch"
    if (car["FamilyBodyID"] == 10 and drive["DrivetypeID"] == 1 and car["EnginePlacementID"] == 1
            and 1990 <= car["Year"] < 2005):
        return "Retro Hot Hatch"
    if car["FamilyBodyID"] == 11:
        return "Retro Supercars" if car["Year"] < 2006 else "Modern Supercars"
    return None


# Tables that every native car (or car body) owns although FM4 has no source rows.
# Each gets the most common native row pattern, keyed like the native rows.
COMPANION_TABLES = {
    "List_UpgradeCarBodyTrackSpacingFront": "CarBodyId",
    "List_UpgradeCarBodyTrackSpacingRear": "CarBodyId",
    "CarExceptions": "CarID",
}


def native_pattern(db, table, owner_column, pk):
    """Most common per-owner row set (owner and key columns removed) over the native rows."""
    cols = [r[1] for r in db.execute(f"PRAGMA table_info({ident(table)})")]
    rest = [c for c in cols if c not in (owner_column, pk)]
    groups = defaultdict(list)
    for row in db.execute(f"SELECT {ident(owner_column)}, {', '.join(map(ident, rest))} FROM {ident(table)}"):
        groups[row[0]].append(tuple(row[1:]))
    if not groups:
        raise ValueError(f"No native rows in {table}")
    pattern, _ = Counter(tuple(sorted(v, key=repr)) for v in groups.values()).most_common(1)[0]
    return rest, pattern


def companion_rows(graph, alias, car_id, body_id, car, body):
    for table, owner_column in COMPANION_TABLES.items():
        pk, cols = graph.schema(table)
        owner, link = (body_id, body) if owner_column.casefold() == "carbodyid" else (car_id, car)
        staged = [k for k in graph.rows if k.table == table and graph.rows[k].values.get(owner_column) == owner]
        if staged or graph.db.execute(f"SELECT 1 FROM {ident(table)} WHERE {ident(owner_column)}=?", (owner,)).fetchone():
            continue
        rest, pattern = native_pattern(graph.db, table, owner_column, pk)
        for index, values in enumerate(pattern):
            fields = dict(zip(rest, values))
            fields[owner_column] = owner
            key = owner if pk == owner_column else owner + int(fields.get("Level", index) or 0)
            graph.add(table, key, alias, {k: v for k, v in fields.items() if k != pk},
                      "Most common native row pattern; FM4 has no source rows for this native table", (link,))


RIDE_HEIGHT_FIELDS = ("DefRideHeight", "MinRideHeight", "MaxRideHeight", "MaxCompressHeight")


def align_ride_heights(src, source_game):
    """FM2 cars borrow their suspension from an FM4 donor (FM2_M20b_Pilot stage_fm2), with the donor's ride
    height: TOY_SupraVeilside99_98 springs at 0.1822 m under a body modelled at 0.070 m stood 11 cm tall
    (owner, 2026-12-09). FM4 springs ride at the modelled height (TOY_TopSecretSupra_98 0.166 / 0.166): each
    axle's springs scale so the stock default meets Data_CarBody Model<axle>StockRideHeight; upgrade rows keep
    their drop. Returns {axle: scale}. EXPANDED_GARAGE_FM2_RIDE_HEIGHT=donor keeps the donor's."""
    if source_game != "fm2" or os.environ.get("EXPANDED_GARAGE_FM2_RIDE_HEIGHT") == "donor":
        return {}
    stock = src.stock("List_UpgradeSpringDamper")
    body = src.entries("Data_CarBody")
    springs = {e["record"]["SpringDamperPhysicsID"]: e for e in src.entries("List_SpringDamperPhysics")}
    if stock is None or len(body) != 1 or not springs:
        return {}
    scales = {}
    for axle in ("Front", "Rear"):
        model = body[0]["record"].get(f"Model{axle}StockRideHeight") or 0
        default = springs.get(stock["record"][axle + "SpringDamperPhysicsID"], {}).get("record", {}).get("DefRideHeight") or 0
        if not (model > 0 and default > 0):
            continue
        scale = model / default
        ids = {e["record"][axle + "SpringDamperPhysicsID"] for e in src.entries("List_UpgradeSpringDamper")}
        for spring in ids & springs.keys():
            entry = springs[spring]
            entry["record"] = {**entry["record"], **{f: round(entry["record"][f] * scale, 4)
                                                     for f in RIDE_HEIGHT_FIELDS if f in entry["record"]}}
        scales[axle] = round(scale, 4)
    return scales


def compile_vehicle(graph, vehicle, locale, tires, dynamics, buckets, families, car_contract):
    src = Source(vehicle.root, vehicle.ir)
    align_ride_heights(src, vehicle.ir["vehicle"].get("source_game"))
    car_id = vehicle.identity["car_id"]
    body_id = vehicle.identity["body_id"]
    alias = vehicle.identity["media_name"]
    make = register_manufacturer(graph, src, locale)
    old_make = src.record("List_CarMake")["ID"]
    actual_schema = {r[0] for r in graph.db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    trial_proof = []

    def unresolved(table, detail):
        graph.unresolved.append({"owner": alias, "dependency": table, "detail": detail})

    def borrow(table, number):
        return graph.key(table, number)

    def insert(table, key, source, overrides, rule, links=(), trial_fields=(), evidence=None, keep=()):
        pk, columns = graph.schema(table)
        lookup = {k.casefold(): v for k, v in source.items()}
        projected = {c: lookup[c.casefold()] for c in columns if c != pk and c.casefold() in lookup}
        projected.update(overrides)
        missing = set(columns) - projected.keys() - {pk}
        if table == "List_TorqueCurve":
            missing = {c for c in missing if not c.startswith("v") or not c[1:].isdigit()
                       or int(c[1:]) < source["NumTorqueValues"]}
        if missing:
            unresolved(table, {"target_columns_unmapped": sorted(missing)})
        if trial_fields:
            trial_proof.append({"table":table,"pk":pk,"id":key,"fields":dict(trial_fields),"evidence":evidence})
        return graph.add(table, key, alias, projected, rule, links, keep)

    original = src.record("Data_Car")
    layout = src.record("Data_CarBody")
    engine = src.record("Data_Engine") if src.entries("Data_Engine") else None
    motor = src.record("Data_Motor") if src.entries("Data_Motor") else None
    if engine is None and motor is None:
        raise ValueError("Source has neither an engine nor an electric motor")
    drive = src.record("Data_Drivetrain")
    bucket_name = catalogue_bucket(original,drive,src.entries("List_UpgradeTireCompound"))
    bucket = buckets.get(bucket_name.casefold()) if bucket_name else None
    load_fields, load_provenance = car_contract.road_fields(src,bucket,families)
    mechanical = dynamics.analyze(src)
    shift = dynamics.shift(src)
    trial = TrialDynamics(graph.db, src, shift)
    car_settings, car_evidence = trial.car_fields()
    spring_settings, spring_sources = {}, {}
    stock_spring = src.stock("List_UpgradeSpringDamper")["record"]
    for axle in ("Front","Rear"):
        spring_id = stock_spring[axle+"SpringDamperPhysicsID"]
        spring_sources[axle] = spring_id
        source_spring, = src.raw_records("List_SpringDamperPhysics","SpringDamperPhysicsID",spring_id)
        source_type, = src.raw_records("List_SuspensionPhysicsType","SuspensionPhysicsTypeID",
                                       source_spring["record"]["SuspensionPhysicsTypeID"])
        spring_settings[axle] = trial.spring(axle,source_type["record"]["Name"])
    tire_dimensions = dimensions(original)
    tire_rows = []
    unsupported_tires = []
    physical_unmapped = []
    for table, fields in TARGET_FIELDS.items():
        physical_unmapped.extend({"table": table, "field": field, "classification": status,
                                  "drive_class": drive_class(table, field)}
                                 for field, status in fields.items()
                                 if status in ("unmapped", "native_default_unverified"))
    if not shift_accepted(shift):
        physical_unmapped.append({"table":"Data_Drivetrain","field":"ShiftSystemID",
                                  "classification":"missing_authoritative_shift_mode",
                                  "drive_class":"physics_startup"})
    brake_proof = None
    steering = mechanical["steering_target_fields"]
    # FM4 stock PI is a source measure. The target class is an offline threshold projection.
    pi = original["PerformanceIndex"]
    chosen_class = graph.db.execute("SELECT Id FROM CarClasses WHERE MaxPerformanceIndex>=? "
                                    "ORDER BY MaxPerformanceIndex,Id LIMIT 1", (pi,)).fetchone()
    if chosen_class is None:
        raise ValueError(f"Source performance index lies outside the target class grid: {pi}")
    country = borrow("List_Country", original["CountryID"])
    class_key = borrow("CarClasses", chosen_class[0])
    car_type = borrow("List_CarType", original["CarTypeID"])
    drive_type = borrow("List_DriveType", drive["DrivetypeID"])
    # Electric cars take the motor's configuration (FM4 and FH4 ConfigID 6, e.g. RIM_Concept2_19).
    engine_config = borrow("List_EngineConfig", (engine or motor)["ConfigID"])
    placement = borrow("List_EnginePlacement", original["EnginePlacementID"])
    steering_override = borrow("AutoSteerOverrides", original["AutoSteerOverrideID"])
    for table, key, field in (("List_DriveType", drive_type, "DriveType"), ("List_EngineConfig", engine_config, "Config")):
        _, cols = graph.schema(table)
        if field not in cols:
            field = cols[1]
        native = graph.db.execute(f"SELECT {ident(field)} FROM {ident(table)} WHERE {ident(key.field)}=?",
                                  (key.value,)).fetchone()
        source, = src.raw_records(table, key.field, key.value)
        aliases = {k.casefold(): v for k, v in source["record"].items()}
        if native is None or str(aliases[field.casefold()]).casefold() != str(native[0]).casefold():
            raise ValueError(f"Semantic mismatch for common catalogue key {key}")

    source_wheel = src.record("List_Wheels")
    # The owned stock assembly is the mass reference. Use the observed unit
    # coefficient when FM4 supplies mass without an FH4 relative mass tier.
    wheel_load = wheel_load_contract(source_wheel["Mass"],0)
    wheel = insert("List_Wheels", car_id, source_wheel,
                   {"MediaName": alias, "IconPath": alias, "DisplayName": "NULL",
                    "PartManufacturerID": 0, "Price": 0, "IsStock": 1, "Type": "", "MassLevel":0},
                   "Own FM4 wheel mass and native unit mass coefficient for its stock reference")
    name = src.localization("data_car.str/DisplayName")
    short = src.localization("data_car.str/ModelShort")
    if not name or not short:
        raise ValueError(f"Missing source vehicle display strings for {alias}")
    native_make_name = (graph.rows[make].values["DisplayName"] if make in graph.rows else
                        graph.db.execute("SELECT DisplayName FROM List_CarMake WHERE ID=?", (make.value,)).fetchone()[0])
    # FM2 marker liveries (fh4.fm2_livery_marker) decide the livery flags, not the FM4 donor's copy: the Porsche
    # Cups' donors carry 0 and their livery never showed.
    from .fh4 import fm2_livery_marker, livery_colors, race_livery
    livery_flags = ({"HasLivery": 1, "HasRaceLivery": 1}
                    if fm2_livery_marker(vehicle.ir) and race_livery(vehicle.ir, vehicle.root) else {})
    car = insert("Data_Car", car_id, original,
                 {**livery_flags, "ModelId": car_id, "MediaName": alias, "MakeID": make.value, "ClassID": class_key.value,
                  "StockWheelID": wheel.value, "ContentId": 0, "IsPurchased": 1, "IsInstalled": 1,
                  "IsDrivable": 1, "NotAvailableInAutoshow": 0, "VisibleOnlyIfOwned": 0,
                  **steering, **car_settings, **load_fields,
                  "DisplayName": locale.encode("Data_Car", "DisplayName", alias, name),
                  "ModelShort": locale.encode("Data_Car", "ModelShort", alias, short), "MakeName": native_make_name,
                  "Thumbnail": thumbnail_catalogue_path(car_id)},
                 "FM4 stock values plus independent FH4 identity, on-disc availability and provisional class",
                 (make, wheel, country, class_key, car_type, drive_type, engine_config, placement, steering_override,
                  borrow("List_FamilyBody",load_fields["FamilyBodyID"])),
                 car_settings,car_evidence)
    load_contract = car_contract.audit({"Id":car_id,**graph.rows[car].values})
    load_contract.update(field_provenance=load_provenance, converted_fields=load_fields,
                         stock_wheel=wheel_load)
    unresolved("Data_Car", "Source PI and projected class require target PI measurement.")
    unresolved("presentation", "Wheel icon, non-English locales and native frontend behavior are pending.")
    insert("OnDiscContent", car_id, {}, {"ContentId": car_id, "ContentType": 1, "ReleaseOrder": 0},
           "Base on-disc car relation", (car,))
    insert("CarRarities", car_id, {}, {"Rarity": 0}, "Common catalogue rarity", (car,))
    if bucket is not None:
        insert("Data_Car_Buckets", car_id, {}, {"CarBucket": bucket, "BucketHero": 0},
               f"FH4 catalogue leaf {bucket_name} classified from FM4 body family, era and drivetrain",
               (car, borrow("CarBuckets", bucket)))
    else:
        unresolved("Data_Car_Buckets", "No supported native road-car bucket for the source body and era.")
    body = insert("Data_CarBody", body_id, layout, {
        "Wheelbase": layout["ModelWheelbase"],
        **{label: layout[f"PristineBoundingBoxMax{axis}"] - layout[f"PristineBoundingBoxMin{axis}"]
           for label, axis in zip(("Width", "Height", "Length"), ("X", "Y", "Z"), strict=True)},
    }, "FM4 body measurements and extent spans in meters")
    own_engine = insert("Data_Engine", car_id, engine, {"MediaName": alias},
                        "Own FM4-derived engine identity, audio awaiting binding", (engine_config,)) if engine else None
    shift_fields = {"ShiftSystemID": shift["id"]} if shift else {}
    shift_links = (borrow("List_ShiftSystem", shift["id"]),) if shift else ()
    own_drive = insert("Data_Drivetrain", car_id, drive, shift_fields,
                       "FM4 drivetype and mounting orientation; shift mode from source rig and gearing",
                       (drive_type, *shift_links))
    owners = {"ordinal": car, "carbodyid": body, "drivetrainid": own_drive}
    if own_engine is not None:
        owners["engineid"] = own_engine

    if src.entries("CameraOverrides"):
        # Cockpit camera offsets derived from the car's own seating (fh4.cockpit_camera_offsets).
        camera = dict(vehicle.identity.get("cockpit_camera") or {})
        insert("CameraOverrides", car_id, src.record("CameraOverrides"), camera,
               "FM4 camera offsets; cockpit offsets from the converted seating", (car,), keep=tuple(camera))
    if "Combo_Colors" in src.tables:
        for item in sorted(src.raw_records("Combo_Colors", "Ordinal", src.id), key=lambda i: i["record"]["Sequence"]):
            row = item["record"]
            ground, = livery_colors(vehicle.root, vehicle.ir, [row])   # FM2 pink livery marker -> livery ground
            insert("Combo_Colors", car_id * 1000 + row["Sequence"], row, {"Ordinal": car_id, "RGB": ground["RGB"]},
                   "FM4 stock manufacturer colour; swatches and paint materials in ManufacturerColors.bin", (car,))
    companion_rows(graph, alias, car_id, body_id, car, body)
    for item in src.raw_records("CarPartPositions", "Ordinal", src.id):
        row = item["record"]
        insert("CarPartPositions", body_id + row["PartId"], row, {"Ordinal": car_id},
               f'FM4 authored position {item["provenance"]["asset"]}, native field frame retained', (car,))

    mapped = {}
    if motor is not None:
        # FH4 electric cars (RIM_Concept2_19, JAG_IPACE_18, RAE_Tachyon_19, VW_94_IDR_18): Data_Motor with its own
        # full-throttle curve, List_UpgradeMotor on the car, List_UpgradeMotorParts levels on the motor.
        old_curve = motor["TorqueCurveFullThrottleID"]
        curve_entry, = [e for e in src.entries("List_TorqueCurve") if e["record"]["TorqueCurveID"] == old_curve]
        curve_key = insert("List_TorqueCurve", body_id, curve_entry["record"], {},
                           f'FM4 source {curve_entry["provenance"]["asset"]} {curve_entry["provenance"]["locator"]}')
        mapped["List_TorqueCurve", old_curve] = curve_key
        own_motor = insert("Data_Motor", car_id, motor, {"MediaName": alias, "TorqueCurveFullThrottleID": curve_key.value},
                           "Own FM4-derived electric motor", (engine_config, curve_key))
        owners["motorid"] = own_motor
    contract = NativeCarSceneContract(vehicle.ir, body_id, vehicle.root)
    variant_tables = {family.table for family in FAMILIES}
    variant_keys = {(part.family.table, part.source_key) for part in contract.parts}
    modelled_keys = {(part.family.table, part.source_key) for part in contract.parts if part.components}

    def selected_upgrades():
        for table, entries in sorted(src.tables.items()):
            if not table.startswith("List_Upgrade"):
                continue
            if table.startswith("List_UpgradeMotor") and not src.entries("Data_Motor"):
                # Electric motors (TOY_Prius_11 hybrid, NIS_Leaf_11) are not converted yet: no Data_Motor row.
                unresolved(table, "Electric motor upgrades need Data_Motor, not converted yet.")
                continue
            for entry in entries:
                row = entry["record"]
                if (row["IsStock"] or (table, row["Id"]) in variant_keys or table in WIDTH_TABLES
                        or table == "List_UpgradeTireCompound"
                        or table in PERFORMANCE_UPGRADES and os.environ.get("EXPANDED_GARAGE_UPGRADES") != "stock"):
                    yield table, entry, None
        yield from drivetrain_swaps()
        yield from engine_swaps()

    swap_report, engine_report = [], []

    def engine_swaps():
        """Engine swaps (FM4 AUD_8_TTR_04: V8 224 -> R15 TDI V10 641, own camshaft and torque curve, 5,500 rpm
        redline): the car's own List_UpgradeEngine rows past stock, each with its own Data_Engine and every engine
        part family under it, as native FH4 cars carry them (FOR_FiestaST_14: 2139 stock, 2154 swap). The swap
        engine's MediaName (<alias>_E<n>) gets its own sound mapping (fh4_audio.compile_fleet).
        EXPANDED_GARAGE_SWAPS=off: stock engine only."""
        if (engine is None or os.environ.get("EXPANDED_GARAGE_SWAPS") == "off"
                or os.environ.get("EXPANDED_GARAGE_UPGRADES") == "stock"):
            return
        rows = sorted((e for e in src.entries("List_UpgradeEngine")
                       if e["record"].get("Ordinal") == src.id and not e["record"]["IsStock"]
                       and e["record"]["EngineID"] != engine["EngineID"]),
                      key=lambda e: e["record"]["Id"])
        families = sorted(t for t in actual_schema if t.startswith("List_UpgradeEngine") and t != "List_UpgradeEngine")
        for number, entry in enumerate(rows, start=1):
            row = entry["record"]
            if number > 9:
                raise ValueError("More than nine engine swaps")
            source_engine, = src.raw_records("Data_Engine", "EngineID", row["EngineID"])
            data = source_engine["record"]
            media = f"{alias}_E{number}"
            swap_engine = insert("Data_Engine", car_id * 10 + number, data, {"MediaName": media},
                                 f'FM4 swap engine {source_engine["provenance"]["asset"]} '
                                 f'{source_engine["provenance"]["locator"]}',
                                 (borrow("List_EngineConfig", data["ConfigID"]),))
            parts = {}
            for table in families:
                children = src.raw_records(table, "EngineID", row["EngineID"])
                if not children:
                    continue
                # Add-on induction (CSC, DSC, Turbo*) has no stock row on an engine without it (FM4 ALF_Mito_09
                # swap 575: CSC levels 1-3 only); the camshaft carries the stock torque curve.
                stock_rows = sum(c["record"]["IsStock"] == 1 for c in children)
                if stock_rows > 1 or (stock_rows != 1 and table == "List_UpgradeEngineCamshaft"):
                    raise ValueError(f"Swap engine {row['EngineID']} has {stock_rows} stock {table} rows")
                parts[table.removeprefix("List_UpgradeEngine")] = len(children)
                for child in children:
                    yield table, child, {"owners": {"engineid": swap_engine},
                                         "key": swap_engine.value * 1000 + child["record"]["Id"] % 1000}
            if "Camshaft" not in parts:
                raise ValueError(f"Swap engine {row['EngineID']} has no camshaft (torque curve) rows")
            yield "List_UpgradeEngine", entry, {"owners": {"ordinal": car, "engineid": swap_engine},
                                                "key": body_id + row["Id"] % 1000}
            engine_report.append({"source_row": row["Id"], "source_engine": row["EngineID"],
                                  "engine": swap_engine.value, "media_name": media, "level": row["Level"],
                                  "parts": parts})

    def drivetrain_swaps():
        """Drivetrain swaps (FM4 AUD_TT_07 AWD -> RWD 223, VW_GolfGTi_06 FWD -> AWD 107): the car's own
        List_UpgradeDrivetrain rows past stock, each with its own Data_Drivetrain and the four part families under
        it, as native FH4 cars carry them (FOR_FiestaST_14: FWD 2086, RWD 2170, AWD 2102). Rows selected by the
        stock DrivetrainID that belong to other cars (FM4 AUD_8_TTR_04 lists seven) are not this car's.
        EXPANDED_GARAGE_SWAPS=off: stock drivetrain only."""
        if os.environ.get("EXPANDED_GARAGE_SWAPS") == "off" or os.environ.get("EXPANDED_GARAGE_UPGRADES") == "stock":
            return
        rows = sorted((e for e in src.entries("List_UpgradeDrivetrain")
                       if e["record"].get("Ordinal") == src.id and not e["record"]["IsStock"]
                       and e["record"]["DrivetrainID"] != drive["DrivetrainID"]),
                      key=lambda e: e["record"]["Id"])
        for number, entry in enumerate(rows, start=1):
            row = entry["record"]
            if number > 9:
                raise ValueError("More than nine drivetrain swaps")
            source_drive, = src.raw_records("Data_Drivetrain", "DrivetrainID", row["DrivetrainID"])
            data = source_drive["record"]
            swap_type = borrow("List_DriveType", data["DrivetypeID"])
            # Own key past the car's stock drivetrain (car_id); parts at key * 1000 + n like native chains.
            swap_drive = insert("Data_Drivetrain", car_id * 10 + number, data, shift_fields,
                                f'FM4 swap drivetrain {source_drive["provenance"]["asset"]} '
                                f'{source_drive["provenance"]["locator"]}; shift mode of the stock gearbox',
                                (swap_type, *shift_links))
            powertrain = graph.db.execute("SELECT Id FROM Powertrains WHERE DrivetrainId=? AND EnginePlacementId=?",
                                          (data["DrivetypeID"], original["EnginePlacementID"])).fetchone()
            if powertrain is None:
                raise ValueError(f"No native powertrain for drive type {data['DrivetypeID']}")
            parts = {}
            for family in ("Clutch", "Differential", "Driveline", "Transmission"):
                table = "List_UpgradeDrivetrain" + family
                children = src.raw_records(table, "DrivetrainID", row["DrivetrainID"])
                if sum(c["record"]["IsStock"] == 1 for c in children) != 1:
                    raise ValueError(f"Swap drivetrain {row['DrivetrainID']} lacks one stock {table} row")
                parts[family] = len(children)
                for child in children:
                    yield table, child, {"owners": {"drivetrainid": swap_drive},
                                         "key": swap_drive.value * 1000 + child["record"]["Id"] % 1000,
                                         "forward": None}
            yield "List_UpgradeDrivetrain", entry, {
                "owners": {"ordinal": car, "drivetrainid": swap_drive}, "key": body_id + row["Id"] % 1000,
                "fields": {"PowertrainId": powertrain[0]}, "links": (borrow("Powertrains", powertrain[0]),)}
            swap_report.append({"source_row": row["Id"], "source_drivetrain": row["DrivetrainID"],
                                "drivetrain": swap_drive.value, "drive_type": data["DrivetypeID"],
                                "powertrain": powertrain[0], "source_powertrain": row.get("PowertrainId"),
                                "level": row["Level"], "parts": parts})

    for table, entry, swap in selected_upgrades():
        if table not in actual_schema:
            unresolved(table, "No corresponding FH4 table. Source row retained in the IR.")
            continue
        row = entry["record"]
        if table == "List_UpgradeDrivetrainTransmission":
            row = clear_stale_slots(row)
            ratios(row, (swap or {}).get("forward", original["NumGears"]) if row["IsStock"] else None)
        _, cols = graph.schema(table)
        lookup = {col.casefold(): col for col in cols}
        source_fields = {k.casefold() for k in row}
        links, overrides = list((swap or {}).get("links", ())), dict((swap or {}).get("fields", {}))
        row_trial, row_evidence = {}, {}
        for field, owner in (swap["owners"] if swap else owners).items():
            if field in source_fields and field in lookup:
                links.append(owner)
                overrides[lookup[field]] = owner.value
        if not links:
            unresolved(table, "No typed vehicle owner identified for stock upgrade.")
            continue
        for field, dependency in TUNED_SOURCE.items():
            column = lookup.get(field.casefold())
            if not column or column not in row:
                continue
            old = row[column]
            pk = graph.schema(dependency)[0]
            if (dependency, old) not in mapped:
                candidates = [e for e in src.entries(dependency) if e["record"].get(pk) == old]
                if not candidates:
                    candidates = src.raw_records(dependency, pk, old)
                if len(candidates) != 1:
                    raise ValueError(f"Missing or ambiguous FM4 row for {dependency} {old} from {table}")
                owned = candidates[0]
                data = owned["record"]
                out = {}
                extra = []
                trial_fields, evidence = {}, {}
                if "Ordinal" in graph.schema(dependency)[1] and "Ordinal" in data:
                    out["Ordinal"] = car_id
                    extra.append(car)
                if dependency == "List_SpringDamperPhysics":
                    # Zero-based FM4 and one-based FH4 IDs differ. Match the source enum by name.
                    raw_type, = src.raw_records("List_SuspensionPhysicsType", "SuspensionPhysicsTypeID",
                                                data["SuspensionPhysicsTypeID"])
                    typ, = graph.db.execute("SELECT SuspensionPhysicsTypeID FROM List_SuspensionPhysicsType WHERE Name=?",
                                            (raw_type["record"]["Name"],)).fetchall()
                    out["SuspensionPhysicsTypeID"] = typ[0]
                    if not data["MinRideHeight"] > 0 < data["DefRideHeight"]:
                        # FM4 race springs leave the lower limit at 0; native level-3 springs sit at 0.933 of the
                        # default height (median of 679 FH4 rows).
                        out["MinRideHeight"] = round(0.933 * data["DefRideHeight"], 4)
                        data = {**data, "MinRideHeight": out["MinRideHeight"]}
                    for label in ("SpringRate", "DampenBumpRate", "DampenReboundRate"):
                        low, nominal, high = (data[prefix + label] for prefix in ("Min", "Def", "Max"))
                        if 0 < low and 0 < nominal and not low <= nominal <= high:
                            # FM race and rally springs ship a default outside their own tuning range (FM4/FM3 908
                            # rear 153.75 over a 150 cap, FH1 HPD Fit rear 18.1 under a 20 floor); the source game
                            # clamps only the slider. The range widens to the stock value, which stays as authored.
                            out["Min" + label], out["Max" + label] = min(low, nominal), max(high, nominal)
                            data = {**data, "Min" + label: out["Min" + label], "Max" + label: out["Max" + label]}
                    out.update(dynamics.spring(data))
                    axle = field.removesuffix("SpringDamperPhysicsID")
                    if row["IsStock"] and old == spring_sources.get(axle):
                        trial_fields, evidence = spring_settings[axle]
                        out.update(trial_fields)
                    extra.append(borrow("List_SuspensionPhysicsType", out["SuspensionPhysicsTypeID"]))
                if dependency == "List_AntiSwayPhysics" and row["IsStock"]:
                    trial_fields,evidence = trial.anti_sway(table.removeprefix("List_UpgradeAntiSway"))
                    out.update(trial_fields)
                if dependency == "List_AeroPhysics":
                    trial_fields = aero_offsets(data, source=True)
                    evidence = {
                        "rule": "Preserve supplied conditional additions and use neutral offsets for FM4 curves without them",
                        "native_initializer_rva": "0x38A8F00",
                        "neutral_source_fields": [field for field in trial_fields if data.get(field) is None],
                    }
                    out.update(trial_fields)
                next_owned = sum(1 for parent, _ in mapped if parent == dependency)
                mapped[dependency, old] = insert(
                    dependency, body_id + next_owned, data, out,
                    f'FM4 source {owned["provenance"]["asset"]} {owned["provenance"]["locator"]}', extra,
                    trial_fields,evidence)
            new_key = mapped[dependency, old]
            links.append(new_key)
            overrides[column] = new_key.value

        if "manufacturerid" in lookup:
            column = lookup["manufacturerid"]
            old = next((v for k, v in row.items() if k.casefold() == column.casefold()), 0)
            if old == old_make:
                links.append(make)
                overrides[column] = make.value
            elif old:
                overrides[column] = 0
                unresolved(table, f"FM4 upgrade supplier {old} needs a target manufacturer mapping.")
        for field in ("DamageModDefID", "SuspensionDamageModDefID", "TiresDamageModDefID"):
            if field in row and field in cols and row[field] > 0:
                links.append(borrow("List_DamageModDef", row[field]))
        if table == "List_UpgradeBrakes":
            overrides.update({axle+"BrakeSizeMM":row[axle+"BrakeSize"]*25.4 for axle in ("Front","Rear")})
            brake_fields, row_proof, brake_types = dynamics.brakes(src,row)
            if row["IsStock"]:
                brake_proof = row_proof   # the readback checks the stock brakes
            physical_unmapped = [item for item in physical_unmapped if not (
                item["table"]==table and item["field"] in brake_fields)]
            links.extend(borrow("List_BrakeType",x) for x in brake_types)
            overrides.update(brake_fields)
            if row["IsStock"]:
                for axle in ("Front","Rear"):
                    if type_id := brake_fields.get(axle + "BrakeTypeID"):
                        fields, evidence = trial.brakes(axle,type_id)
                        row_trial.update(fields)
                        if evidence:
                            row_evidence[axle] = evidence
        if table == "List_UpgradeDrivetrainDriveline" and row["IsStock"] and not swap:
            row_trial,row_evidence = trial.driveline()
        if table == "List_UpgradeTireCompound":
            try:
                tire = tires.select(src, row)
            except UnknownTire as error:
                status = {"source_id": row["Id"], "source_level": row["Level"], "stock": bool(row["IsStock"]),
                          "source": entry["provenance"], "reason": str(error)}
                unsupported_tires.append(status)
                unresolved(table, status)
                continue
            overrides.update(tire.fields)
            links.extend((borrow("List_TireCompound", tire.fields["TireCompoundID"]),
                          *(borrow(parent, key) for parent, key in tire.shared_keys)))
            tire_rows.append({"id": body_id + row["Id"] % 1000, "stock": bool(row["IsStock"]),
                              "source": entry["provenance"], "source_family": tire.source_family,
                              "target_family": tire.target_family, "stock_examples": tire.stock_sample_count,
                              "fields": tire.fields})
        if table in WIDTH_TABLES:
            axle = WIDTH_TABLES[table]
            width = row[axle + "TireWidth"]
            stock_width = tire_dimensions[axle][0]
            if not stock_width <= width <= 650 or row["IsStock"] and stock_width != width:
                raise ValueError(f"Source tire width upgrade disagrees with {axle} axle dimensions")
        if table == "List_UpgradeSpringDamper":
            overrides.update({col: steering[col] for col in cols if col in steering})
        if "RequiresGraphics" in cols:
            overrides["RequiresGraphics"] = int(
                (table in GRAPHICS and table not in variant_tables) or table == "List_UpgradeBrakes"
                or (table, row["Id"]) in (modelled_keys if table == CAGE else variant_keys))
        if table == CAGE and "partsstringid" in lookup:
            # Native race cage label (136) and street levels (0), as the source authors them.
            overrides[lookup["partsstringid"]] = int(row[next(k for k in row if k.casefold() == "partsstringid")])
        elif "partsstringid" in lookup:
            column = lookup["partsstringid"]
            dtype = next(c[2] for c in graph.db.execute(f"PRAGMA table_info({ident(table)})") if c[1] == column)
            overrides[column] = "0" if dtype == "TEXT" else 0
        pk = graph.schema(table)[0]
        source_pk = row[pk]
        insert(table, swap["key"] if swap else body_id + source_pk % 1000, row, {**overrides,**row_trial},
               f'FM4 upgrade {entry["provenance"]["asset"]} {entry["provenance"]["locator"]}', links,
               row_trial,row_evidence)
    coverage = {(entry["table"],field) for entry in trial_proof for field in entry["fields"]}
    coverage.update(("Data_Car",field) for field in load_fields)
    physical_unmapped = [item for item in physical_unmapped if (item["table"],item["field"]) not in coverage]
    unresolved("Upgrades", {"detail": "Unresolved alternatives remain in the IR.", "source_variants": contract.unresolved})
    return {"car_id": car_id, "bucket": {"id": bucket, "name": bucket_name} if bucket is not None else None,
            "native_load_contract":load_contract, "drivetrain_swaps": swap_report, "engine_swaps": engine_report,
            "tires": {"dimensions": {axle: tires.stock_size(tire_dimensions, axle) for axle in tire_dimensions},
                      "rows": tire_rows, "unsupported": unsupported_tires},
            "dynamics": {"source_checks": mechanical, "shift": shift, "unresolved_target_fields": physical_unmapped,
                         "brake_conversion":brake_proof,"trial_settings":trial_proof}}


def compile_database(baseline, vehicles, output, *, strings=None, source_tools=None):
    if not vehicles:
        raise ValueError("At least one vehicle is required")
    with closing(snapshot(baseline)) as db:
        graph = DatabaseGraph(db)
        locale = NativeLocalization(db, strings)
        with (ZipFile(strings) if strings else nullcontext()) as native_strings:
            dynamics = NativeDynamicsCompiler(db, native_strings)
            buckets = (localized_rows(db, native_strings, "CarBuckets", "Id", "Name", leaves_only=True)
                       if native_strings else {})
            families = localized_rows(db,native_strings,"List_FamilyBody","Id","DisplayName") if native_strings else {}
        tires = NativeTireCompiler(db)
        car_contract = NativeDataCarContract(db)
        systems = [compile_vehicle(graph, vehicle, locale, tires, dynamics, buckets,families,car_contract)
                   for vehicle in sorted(vehicles, key=lambda v: v.identity["car_id"])]
        proof = graph.stage(baseline, output / "gamedb.sqlite")
        report = graph.receipt()
        manufacturers = {row.values["ManufacturerCode"] for row in graph.rows.values()
                         if row.key.table == "List_CarMake"}
    # The make each car was compiled under (FM2 prefix makes, aliases): its logo files are the ones the List_CarMake
    # row names, whatever make record the IR carries (FM2 staging gives PRO_Spirra_06 the donor's KOE record).
    with closing(sqlite3.connect((output / "gamedb.sqlite").as_uri() + "?mode=ro", uri=True)) as staged:
        makes = {car: code for car, code in staged.execute(
            "SELECT c.Id, m.ManufacturerCode FROM Data_Car c JOIN List_CarMake m ON m.ID = c.MakeID WHERE c.Id IN (%s)"
            % ",".join("?" * len(vehicles)), [v.identity["car_id"] for v in vehicles])}
    presentation = generate_art(output, vehicles, manufacturers, source_tools, makes)
    presentation["english"] = locale.write(output)
    write_json(output / "presentation.json", presentation)
    sources = output / "presentation-source"
    sources.mkdir()
    for vehicle in vehicles:
        target = sources / vehicle.identity["media_name"]
        target.mkdir()
        original_art = vehicle.ir["presentation"]
        write_json(target / "presentation.json", original_art)
        for texture in original_art["textures"]:
            digest = texture["provenance"]["asset"]
            (target / (digest + ".xds")).write_bytes(read_asset(vehicle.root, vehicle.ir, digest))
    write_json(output / "database-graph.json", {"state": "structural-preview", **report, "insert_only_proof": proof})
    write_json(output / "native-catalogue-systems.json", systems)
    return {"state": "structural-preview", "insertions": proof["insertions"],
            "presentation": presentation,
            "unresolved": len(report["unresolved"]), "sha256": proof["output_sha256"]}
