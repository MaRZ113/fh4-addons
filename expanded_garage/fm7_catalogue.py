"""Transplant stock and supported upgrade records from the FM7 catalogue into FH4."""

from collections import Counter
from dataclasses import dataclass
import sqlite3

from .database_graph import ident
from .fm4 import collect_rows, rows_for
from .fh4_db_compiler import native_pattern
from .fh4_tires import family_name


GRAPHICS = {
    2: "List_UpgradeCarBody", 9: "List_UpgradeRearWing",
    34: "List_UpgradeCarBodyFrontBumper", 35: "List_UpgradeCarBodyRearBumper",
    36: "List_UpgradeCarBodyHood", 37: "List_UpgradeCarBodySideSkirt",
    41: "List_UpgradeCarBodyChassisStiffness",
}
REFERENCES = {
    "CarBodyID": "Data_CarBody", "EngineID": "Data_Engine", "DrivetrainID": "Data_Drivetrain",
    "MotorID": "Data_Motor", "StockWheelID": "List_Wheels", "AntiSwayPhysicsID": "List_AntiSwayPhysics",
    "AeroPhysicsID": "List_AeroPhysics", "FrontSpringDamperPhysicsID": "List_SpringDamperPhysics",
    "RearSpringDamperPhysicsID": "List_SpringDamperPhysics",
    "TorqueCurveFullThrottleID": "List_TorqueCurve", "TorqueCurveDragID": "List_TorqueCurve",
}
ENGINE_IDENTITY = ("MediaName", "ConfigID", "CylinderID", "AspirationID_Stock", "EngineRotation",
                   "Carbureted", "Diesel", "Rotary")


def native_swap_engine(source, candidate, target):
    """Verify a same-ID native engine and its stock torque-curve graph."""
    if source is None or candidate is None or not source["MediaName"]:
        return False
    if any(str(source[field]).casefold() != str(candidate[field]).casefold() for field in ENGINE_IDENTITY):
        return False
    return target.execute(
        "SELECT COUNT(*) FROM List_UpgradeEngineCamshaft c JOIN List_TorqueCurve t "
        "ON t.TorqueCurveID=c.TorqueCurveFullThrottleID WHERE c.EngineID=? AND c.IsStock=1 "
        "AND t.NumTorqueValues>0", (candidate["EngineID"],)).fetchone()[0] == 1

TARGET_OWNERS = {
    "CameraOverrides": "CarID", "CarTrackOffsets": "Id", "CarExceptions": "CarID",
    "CarsDropParts": "Ordinal", "CarPartPositions": "Ordinal", "Combo_Colors": "Ordinal",
}
HORIZON_ONLY_NEUTRAL = {
    "NotAvailableInAutoshow": 0, "DoNotAllowRemovalFromGarage": 0,
    "NotAvailableInAuctionHouse": 0, "VisibleOnlyIfOwned": 0,
}
TIRE_FAMILIES = {
    "biasply": "vintagebiasply", "touring": "modernmediumperformance", "grandtouring": "modernperformance",
    "performance": "modernperformance", "highperformance": "modernhighperformance",
    "ultrahighperformance": "modernultrahighperformance", "racingslickmoderate": "racingslick",
    "racingslickendurance": "slickshard", "racingslicksupersoft": "racingslick",
    "racingslickclassicgt": "vintagerace", "racingslickclassicf": "classicsracebias",
    "racingslicks": "classicsracebias", "dragtire": "drag", "offroadsuv": "offroadperformance",
    "drift": "driftl",
}


def lookup(db, table, field, key):
    return db.execute(f"SELECT * FROM {ident(table)} WHERE {ident(field)}=?", (key,)).fetchone()


def columns(db, table):
    return [r[1] for r in db.execute(f"PRAGMA table_info({ident(table)})")]


def select_donor(db, car):
    return db.execute(
        "SELECT c.* FROM Data_Car c JOIN Data_Car_Buckets b ON c.Id=b.CarId "
        "WHERE c.IsDrivable=1 AND c.Id<12000 ORDER BY "
        "(c.CarTypeID<>?)*8+(c.EnginePlacementID<>?)*4+(c.DriveTypeID<>?)*3"
        "+(c.MakeID<>?)+ABS(c.PerformanceIndex-?)*10+ABS(c.CurbWeight-?)/300.0,c.Id LIMIT 1",
        tuple(car[k] for k in ("CarTypeID", "EnginePlacementID", "DriveTypeID", "MakeID",
                               "PerformanceIndex", "CurbWeight"))).fetchone()


def target_fields(db, table, missing, src, donor):
    if table == "Data_Car":
        return {field: HORIZON_ONLY_NEUTRAL.get(field, donor[field]) for field in missing}
    if table == "List_UpgradeTireCompound":
        mate = db.execute("SELECT * FROM List_UpgradeTireCompound WHERE TireModelName=? COLLATE NOCASE "
                          "ORDER BY ABS(IsStock-?),ABS(Level-?), Id LIMIT 1",
                          (src["TireModelName"], src["IsStock"], src["Level"])).fetchone()
        if mate is None:
            mate = db.execute("SELECT * FROM List_UpgradeTireCompound WHERE Ordinal=? AND IsStock=1",
                              (donor["Id"],)).fetchone()
    elif table == "List_SpringDamperPhysics":
        mate = db.execute("SELECT * FROM List_SpringDamperPhysics WHERE SuspensionPhysicsTypeID=? "
                          "ORDER BY ABS(DefRideHeight-?), SpringDamperPhysicsID LIMIT 1",
                          (src["SuspensionPhysicsTypeID"], src["DefRideHeight"])).fetchone()
    elif table in ("List_AeroPhysics", "List_AntiSwayPhysics"):
        return dict.fromkeys(missing, 0.0)
    elif table == "List_UpgradeBrakes":
        mate = db.execute("SELECT * FROM List_UpgradeBrakes WHERE Ordinal=? "
                          "ORDER BY ABS(IsStock-?),ABS(Level-?), Id LIMIT 1",
                          (donor["Id"], src["IsStock"], src["Level"])).fetchone()
    elif table == "List_UpgradeDrivetrainDriveline":
        mate = db.execute("SELECT l.* FROM List_UpgradeDrivetrainDriveline l JOIN List_UpgradeDrivetrain u "
                          "ON u.DrivetrainID=l.DrivetrainID WHERE u.Ordinal=? AND u.IsStock=1 "
                          "ORDER BY ABS(l.IsStock-?),ABS(l.Level-?),l.Id LIMIT 1",
                          (donor["Id"], src["IsStock"], src["Level"])).fetchone()
    else:
        raise ValueError(f"Unmapped FH4 columns in {table}: {missing}")
    if mate is None:
        raise ValueError(f"No eligible FH4 defaults for {table}")
    return {f: mate[f] for f in missing}


@dataclass
class Catalogue:
    ordinal: int
    source_id: int
    name: str
    make: str
    engine: dict
    car: dict
    donor: dict
    rows: dict
    remap: dict
    adaptations: dict

    def upgrades(self, part_type):
        table = GRAPHICS.get(part_type)
        if table is None:
            raise ValueError(f"Unknown FM7 graphics part group {part_type}")
        return {r["Id"]: self.remap.get((table, r["Id"]), r["Id"]) for r in self.rows[table]}


def import_rows(source, target, name, locale, source_text, *, normalize_defaults=target_fields, enclosed_cabin=False,
                tire_families=TIRE_FAMILIES):
    original = source.execute("SELECT * FROM Data_Car WHERE MediaName=? COLLATE NOCASE", (name,)).fetchone()
    if original is None:
        raise ValueError(f"No FM7 catalogue row for {name}")
    source_id, name = original["Id"], original["MediaName"]
    if target.execute("SELECT 1 FROM Data_Car WHERE MediaName=? COLLATE NOCASE", (name,)).fetchone():
        raise ValueError(f"FH4 already has a car using {name}")
    donor = select_donor(target, original)
    if donor is None:
        raise ValueError("No eligible FH4 donor in GameDB")
    occupied = lookup(target, "Data_Car", "Id", source_id)
    ordinal = source_id if occupied is None else next(
        i for i in range(15000, 20000) if lookup(target, "Data_Car", "Id", i) is None)
    collected = collect_rows([(source, "FM7")], source_id)
    records = {t: rows_for(collected, t) for t in collected if collected[t] and columns(target, t)}
    for table, owner in TARGET_OWNERS.items():
        records[table] = [dict(r) for r in source.execute(
            f"SELECT * FROM {ident(table)} WHERE {ident(owner)}=?", (source_id,))]
    records["List_AntiSwayPhysics"] = [dict(lookup(source, "List_AntiSwayPhysics", "AntiSwayPhysicsID", i))
        for i in sorted({r["AntiSwayPhysicsID"] for t in ("List_UpgradeAntiSwayFront", "List_UpgradeAntiSwayRear")
                         for r in records.get(t, ())})]
    make, = records.pop("List_CarMake")
    native_make = target.execute("SELECT * FROM List_CarMake WHERE ManufacturerCode=? COLLATE NOCASE",
                                 (make["ManufacturerCode"],)).fetchone()
    new_make = None
    if native_make is None:
        code = make["ManufacturerCode"]
        source_country = lookup(source, "List_Country", "CountryID", make["CountryID"])
        countries = target.execute("SELECT CountryID FROM List_Country WHERE Country=?",
                                   (source_country["Country"],)).fetchall()
        if not countries and source_country["IconPath"]:
            countries = target.execute("SELECT CountryID FROM List_Country WHERE IconPath=? COLLATE NOCASE",
                                       (source_country["IconPath"],)).fetchall()
        if len(countries) != 1 or not code.isascii() or not code.isalnum():
            raise ValueError(f"Unresolved FM7 manufacturer identity or country: {code}")
        make_id = make["ID"]
        if lookup(target, "List_CarMake", "ID", make_id) is not None:
            make_id, = target.execute("SELECT MAX(ID)+1 FROM List_CarMake").fetchone()
        mount = f"game:\\Media\\Stripped\\RC{ordinal}\\"
        new_make = {**make, "ID": make_id, "CountryID": countries[0][0],
                    "DisplayName": locale.encode("List_CarMake", "DisplayName", code,
                                                 source_text("list_carmake", make["DisplayName"])),
                    "Profile": locale.encode("List_CarMake", "Profile", code,
                                             source_text("list_carmake", make["Profile"], default="")),
                    "IconPath": mount + f"Manu_Logo_{code}.swatchbin",
                    "IconPathLarge": mount + f"L_Manu_Logo_{code}.swatchbin"}
        records["List_CarMake"] = [new_make]
        native_make = new_make
    engines = records.get("Data_Engine", ())
    if engines:
        engine, = engines
    elif len(records.get("Data_Motor", ())) == 1:
        engine = None
    else:
        raise ValueError(f"Missing stock engine or motor for {name}")
    omitted, native_swaps = Counter(), []
    for table, pk in (("List_UpgradeEngine", "EngineID"), ("List_UpgradeDrivetrain", "DrivetrainID")):
        parent = REFERENCES[pk]
        kept = []
        for record in records.get(table, ()):
            i = record[pk]
            first, other = lookup(source, parent, pk, i), lookup(target, parent, pk, i)
            if record["IsStock"]:
                kept.append(record)
            elif pk == "EngineID" and engine and i != engine["EngineID"] and native_swap_engine(first, other, target):
                kept.append(record)
                native_swaps.append({"upgrade":record["Id"], "engine":i, "media":other["MediaName"]})
            elif pk == "DrivetrainID" and first is not None and other is not None and dict(first) == dict(other):
                kept.append(record)
            else:
                omitted[table] += 1
        if table in records:
            records[table] = kept
    car, = records["Data_Car"]
    car.update(MakeID=native_make["ID"], MakeName=native_make["DisplayName"], MakeIcon=native_make["IconPath"],
               ContentId=0, IsPurchased=1, IsInstalled=1, IsDrivable=1,
               Thumbnail=f"game:\\Media\\Stripped\\RC{ordinal}\\Thumbnail_{ordinal}.png")
    car["ClassID"], = target.execute("SELECT Id FROM CarClasses WHERE MaxPerformanceIndex>=? "
                                     "ORDER BY MaxPerformanceIndex,Id LIMIT 1", (car["PerformanceIndex"],)).fetchone()
    for field in ("DisplayName", "ModelShort"):
        car[field] = locale.encode("Data_Car", field, name, source_text("data_car", car[field]))
    bucket = lookup(target, "Data_Car_Buckets", "CarId", donor["Id"])
    records["Data_Car_Buckets"] = [{"CarId": source_id, "CarBucket": bucket["CarBucket"], "BucketHero": 0}]
    records["CarRarities"] = [{"CarID": ordinal, "Rarity": 0}]
    if target.execute("SELECT 1 FROM OnDiscContent WHERE ContentId=? AND ContentType=1", (ordinal,)).fetchone() is None:
        records["OnDiscContent"] = [{"Id": ordinal, "ContentId": ordinal, "ContentType": 1, "ReleaseOrder": 0}]
    body, = records["Data_CarBody"]
    for table in ("List_UpgradeCarBodyTrackSpacingFront", "List_UpgradeCarBodyTrackSpacingRear"):
        fields, pattern = native_pattern(target, table, "CarBodyId", "Id")
        records[table] = [{"Id": body["Id"] + i, "CarBodyId": body["Id"], **dict(zip(fields, values, strict=True))}
                          for i, values in enumerate(pattern)]
    if not records["CarExceptions"]:
        fields, pattern = native_pattern(target, "CarExceptions", "CarID", "CarID")
        records["CarExceptions"] = [{"CarID": source_id, **dict(zip(fields, values, strict=True))} for values in pattern]
    for wheel in records.get("List_Wheels", ()):
        if isinstance(wheel["DisplayName"], str) and wheel["DisplayName"].startswith("_&"):
            wheel["DisplayName"] = source_text("list_wheels", wheel["DisplayName"], default=name)
    adaptations = {"fh4_added_fields": {}, "unresolved_swaps_omitted": dict(omitted),
                   "tire_compounds": {}, "suspension_types": {}}
    if native_swaps:
        adaptations["native_engine_swaps"] = native_swaps
    if new_make is not None:
        adaptations["added_manufacturer"] = new_make
    target_types = {(r["Name"].casefold(), (r["Path"] or "").casefold()): r["SuspensionPhysicsTypeID"]
                    for r in target.execute("SELECT * FROM List_SuspensionPhysicsType")}
    for spring in records["List_SpringDamperPhysics"]:
        ident_value = spring["SuspensionPhysicsTypeID"]
        source_type = lookup(source, "List_SuspensionPhysicsType", "SuspensionPhysicsTypeID", ident_value)
        native_type = target_types[(source_type["Name"].casefold(), (source_type["Path"] or "").casefold())]
        adaptations["suspension_types"][ident_value] = native_type

    target_compounds = {family_name(r["DisplayName"]): r for r in target.execute("SELECT * FROM List_TireCompound")}
    for tire in records["List_UpgradeTireCompound"]:
        source_tire = lookup(source, "List_TireCompound", "TireCompoundID", tire["TireCompoundID"])
        source_family = family_name(source_tire["DisplayName"])
        target_family = tire_families.get(source_family, source_family)
        native = target_compounds.get(target_family)
        if native is None:
            raise ValueError(f"No FH4 equivalent for {source_tire['DisplayName']}")
        adaptations["tire_compounds"][tire["TireCompoundID"]] = {
            "source": source_tire["DisplayName"], "destination": native["DisplayName"], "id": native["TireCompoundID"]}
    remap = {("Data_Car", source_id): ordinal}
    identities = {}
    native_columns = {table: columns(target, table) for table in records}
    for table, entries in records.items():
        layout = target.execute(f"PRAGMA table_info({ident(table)})").fetchall()
        pk = next((r[1] for r in layout if r[5] == 1), None)
        identities[table] = pk
        if pk is None or table in ("Data_Car", "Data_Car_Buckets", "CarTrackOffsets", "CarExceptions", "CameraOverrides"):
            continue
        used = {r[0] for r in target.execute(f"SELECT {ident(pk)} FROM {ident(table)}")}
        reserved = {row[pk] for row in entries}
        offset = max(used | reserved | {0}) + 1
        for entry in entries:
            old = entry[pk]
            if old in used:
                remap[table, old] = offset
                offset += 1

    for table, entries in records.items():
        cols = native_columns[table]
        for entry in entries:
            original_keys = {k.casefold(): v for k, v in entry.items()}
            missing = [c for c in cols if c.casefold() not in original_keys]
            if missing:
                defaults_context = entry
                if table == "List_SpringDamperPhysics":
                    defaults_context = {**entry, "SuspensionPhysicsTypeID":
                                        adaptations["suspension_types"][entry["SuspensionPhysicsTypeID"]]}
                values = normalize_defaults(target, table, missing, defaults_context, donor)
                if table == "Data_Car" and "IsOpenCockpit" in values and enclosed_cabin:
                    values["IsOpenCockpit"] = 0
                original_keys.update({k.casefold(): v for k, v in values.items()})
                adaptations["fh4_added_fields"].setdefault(table, []).append(values)
            row = {c: original_keys[c.casefold()] for c in cols}
            if table == "List_SpringDamperPhysics":
                row["SuspensionPhysicsTypeID"] = adaptations["suspension_types"][row["SuspensionPhysicsTypeID"]]
            if table == "List_UpgradeTireCompound":
                row["TireCompoundID"] = adaptations["tire_compounds"][row["TireCompoundID"]]["id"]
            pk = identities[table]
            if pk:
                row[pk] = remap.get((table, row[pk]), row[pk])
            if table == "Data_Car":
                if row["ModelId"] == source_id:
                    row["ModelId"] = ordinal
            if table in TARGET_OWNERS or table == "Data_Car_Buckets" or "Ordinal" in row:
                owner = TARGET_OWNERS.get(table, "CarId" if table == "Data_Car_Buckets" else "Ordinal")
                if row.get(owner) == source_id:
                    row[owner] = ordinal
            for field, parent_table in REFERENCES.items():
                actual = next((c for c in cols if c.casefold() == field.casefold()), None)
                if actual and actual != pk:
                    row[actual] = remap.get((parent_table, row[actual]), row[actual])
            keys = ",".join(map(ident, row))
            target.execute(f"INSERT INTO {ident(table)} ({keys}) VALUES ({','.join('?' for _ in row)})",
                           tuple(row.values()))
    return Catalogue(ordinal, source_id, name, make["ManufacturerCode"], engine, car, dict(donor),
                     records, remap, adaptations)


def verify_insertions(db, baseline, imported):
    """Verify insert-only behavior for every touched table and native-DB integrity."""
    db.execute("ATTACH DATABASE ? AS prior", (baseline.resolve().as_uri() + "?mode=ro",))
    for table, count in Counter({t: sum(len(c.rows.get(t, ())) for c in imported)
                                 for t in {t for c in imported for t in c.rows}}).items():
        quote = ident(table)
        before = db.execute(f"SELECT count(*) FROM prior.{quote}").fetchone()[0]
        after = db.execute(f"SELECT count(*) FROM main.{quote}").fetchone()[0]
        changed = db.execute(f"SELECT 1 FROM (SELECT * FROM prior.{quote} EXCEPT "
                             f"SELECT * FROM main.{quote}) LIMIT 1").fetchone()
        if changed or after - before != count:
            raise ValueError(f"Unexpected FH4 GameDB delta in {table}")
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise ValueError("FH4 GameDB failed integrity check")
