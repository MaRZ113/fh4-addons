"""Native FM7-to-FH4 fleet import, with a paired control and a reversible staged package."""

from collections import Counter
from contextlib import ExitStack, closing
from hashlib import sha256
import json
from pathlib import Path
import os
import re
import sqlite3
import struct
import tempfile
from xml.etree import ElementTree as ET
from zipfile import ZipFile
import zlib

import numpy as np

from . import fm7_optics

from . import fh4, fh4_archive, fh4_audio, fh4_dirt, fh4_thumbnail, fm7_assets as assets, fm7_audio, fm7_catalogue as catalogue
from .fh4_db import snapshot
from .fh4_installer import DB_PATH, MANIFEST_PATH
from .fh4_presentation import EN_PATH, NativeLocalization, StringTable, presentation_mount, strings_part
from .fh4_runtime_rig import HEADER_SIZE, MAGIC
from .vehicle_ir import media_name, sha256 as file_sha, write_json


CONTROL = "HON_CivicTypeR_97"
PILOTS = ("SUB_LegacyB4GT_05", "NIS_IDxNISMO_15", "HON_Odyssey_18", "POR_904_64", "POR_17_962C_87")
EVENTS = "media/audio/cars/CarEventMapping.xml"
ROOT = Path(__file__).resolve().parents[1]


def output_file(root, member, data):
    path = root / member
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def plaintext(crypto, source, output, signature):
    def recognized(path):
        with path.open("rb") as stream:
            return stream.read(len(signature) + 3).removeprefix(b"\xef\xbb\xbf").startswith(signature)

    if recognized(source):
        output.write_bytes(source.read_bytes())
    else:
        assets.run(crypto, "decrypt", source, "-o", output)
    if not recognized(output):
        raise ValueError(f"Unexpected plaintext header for {source}")
    return output


def wrap(crypto, original, plain, destination, work, signature):
    destination.parent.mkdir(parents=True, exist_ok=True)
    assets.run(crypto, "encrypt", plain, "--original", original, "-o", destination)
    check = plaintext(crypto, destination, work / (plain.name + ".readback"), signature)
    if file_sha(plain) != file_sha(check):
        raise ValueError(f"Wrapped {destination.name} failed round-trip")


class Source:
    """FM7 PC source profile. Keep source-specific formats at these entry points."""
    game = "fm7"
    granny_magics = (MAGIC,)
    prefer_recordings = False

    def configure(self, bridge, studio, scratch):
        pass

    def normalize_lights(self, data):
        return data, []

    def adapt_scene_assets(self, members, scene, wheel_media):
        return {}

    def adapt_turn_materials(self, members):
        return 0

    def __init__(self, stack, root, reader):
        self.root, self.stack, self.reader = root, stack, reader
        self.base, self.pc = (root / "media" / part for part in ("base", "pcfamily"))
        self.database = self.base / "db/gamedb.slt"
        self.locale = assets.Archive(stack, self.base / "stringtables/en.zip", reader)
        self.strings = {}
        self.thumbnails = [assets.Archive(stack, path, reader)
                           for path in (self.pc / "ui/textures/hires/thumbnails.zip",
                                        self.pc / "ui/textures/thumbnails.zip") if path.is_file()]
        lib = self.base / "cars/_library"
        self.presets = assets.light_presets((lib / "lightpresets.bin").read_bytes(),
                                            (lib / "lightpresets.bin_debug").read_bytes())
        self.libraries = assets.Libraries(stack, root, reader, fm7=True)
        self.engine_events = {n.attrib["mediaName"].casefold(): n.attrib["engineName"]
                              for n in ET.parse(self.base / "audio/cars/carengineeventmapping.xml").getroot()
                              if n.get("mediaName") and n.get("engineName")}

    def text(self, table, value, default=None):
        if not isinstance(value, str) or not value.startswith("_&"):
            return value
        if table not in self.strings:
            if table + ".str" not in self.locale.names and default is not None:
                return default
            raw = self.locale.read(table + ".str")
            if raw[:2] == b"\0\4":
                embedded_name = raw[2:132].split(b"\0", 1)[0].decode("ascii")
                if embedded_name.casefold() != table.casefold():
                    raise ValueError(f"Unexpected FM7 table name {embedded_name}")
                self.strings[table] = {number: text for number, (text, _) in StringTable(raw, embedded_name).rows.items()}
            else:
                index, secondary, _, pool, count = struct.unpack_from("<5I", raw, 4)
                upper = 24 + 8 * count
                if raw[:4] != b"\0\3\2\0" or index != 12 or secondary != upper + pool:
                    raise ValueError(f"Unsupported FM7 strings table {table}")
                self.strings[table] = dict(strings_part(raw[24:upper], raw[upper:secondary]))
        found = self.strings[table].get(int(value[2:]) & 0xffffffff, default)
        if found is None:
            raise ValueError(f"FM7 {table} lacks string {value}")
        return found

    def car(self, name):
        return assets.Archive(self.stack, self.pc / "cars" / (name.casefold() + ".zip"), self.reader)

    def prepare_dependencies(self, archive, members):
        return {}

    def adapt_material_shaders(self, members, media, target):
        return {}

    def car_members(self, archive):
        return {name: archive.read(name) for name in archive.names
                if not name.endswith((".carbin_debug", ".bin_debug", ".html"))}

    def engine_paths(self, event):
        stem = event.casefold()
        return self.base / f"audio/cars/{stem}.xml", self.pc / f"audio/fmod/{stem}.bank"

    def decode_art(self, raw):
        return fh4_thumbnail.decode_swatch(raw)

    collision = staticmethod(assets.collision)
    compile_audio = staticmethod(fm7_audio.compile_bank)
    import_catalogue = staticmethod(catalogue.import_rows)

    def thumbnail(self, ordinal):
        member = f"thumbnail_{ordinal}_big.swatchbin"
        for archive in self.thumbnails:
            if member in archive.names:
                return archive.read(member), str(archive.file)
        raise ValueError(f"FM7 thumbnail unavailable: {ordinal}")

    def manufacturer_logo(self, code, *, large, hires):
        folder = self.pc / "ui/textures"
        filename = "manufacturer_logos_large.zip" if large else "manufacturer_logos.zip"
        path = (folder / "hires/data_bound" / filename if hires and large
                else folder / "data_bound" / filename)
        if not path.is_file():
            path = folder / "data_bound" / filename
        archive = assets.Archive(self.stack, path, self.reader)
        member = f"manu_logo_{code.casefold()}.swatchbin"
        if member not in archive.names:
            raise ValueError(f"FM7 manufacturer logo unavailable: {code}/{filename}")
        raw = archive.read(member)
        image = fh4_thumbnail.decode_swatch(raw)
        size = tuple(axis * 2 for axis in image.size) if hires and folder / "data_bound" in path.parents else image.size
        return fh4_thumbnail.native_swatch(image, size, straight_alpha=not bool(raw[52 + 39] & 2))


def prepare_models(members, bridge, studio, work, log_path):
    input_dir, output_dir = work / "source", work / "converted"
    for name, data in members.items():
        if name.endswith((".carbin", ".modelbin")):
            output_file(input_dir, name, data)
    log = assets.run("dotnet", bridge, studio, input_dir, output_dir)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(log, encoding="utf-8")
    return input_dir, output_dir


def paired_control(source, host, bridge, studio, work, scratch):
    """Compare a byte-backed same-car reference before converting any of the requested cars."""
    name = CONTROL.casefold()
    fm7 = source.car(name)
    fh4_zip = assets.Archive(source.stack, host / f"media/cars/{CONTROL}.zip", source.reader)
    source_models = {member: fm7.read(member) for member in fm7.names if member.endswith((".carbin", ".modelbin"))}
    local, converted = prepare_models(source_models, bridge, studio, scratch, work / "conversion.log")
    reader, geometry = fh4.previous_readers()

    def inventory(archive):
        paths = archive.names
        body = next(path for path in paths if path.endswith("/platform/body_a.modelbin"))
        raw = archive.read(body)
        records = list(assets.chunks(raw))
        _, mats, streams, _, layouts = geometry.maps(raw)
        skeleton = archive.read(f"scene/{name}_skeleton.modelbin")
        return {"zip_sha256": file_sha(archive.file), "entries": len(paths),
                "carbin_version": struct.unpack_from("<H", archive.read(name + ".carbin"))[0],
                "body": body, "body_mesh_versions": sorted({rec.version for rec in records if rec.name == "Mesh"}),
                "body_mesh_count": sum(rec.name == "Mesh" for rec in records),
                "buffers": [geometry.buffer_info(raw, stream)[1:] for stream in streams.values()],
                "layouts": [list(geometry.layout_elements(raw, entry)) for entry in layouts],
                "materials": sorted(mats.values()),
                "skeleton_modelbin_sha256": sha256(skeleton).hexdigest(),
                "back_mask_sha256": sha256(archive.read("liverymasks/back.swatchbin")).hexdigest(),
                "collision_version": struct.unpack_from("<I", archive.read("physicsdefinition.bin"), 8)[0],
                "lights_version": struct.unpack_from("<I", archive.read("lights.bin"), 4)[0]}

    old, native = inventory(fm7), inventory(fh4_zip)
    common = set(fm7.names) & set(fh4_zip.names)
    identical = Counter()
    same_classes = (".swatchbin", ".gr2", ".xml", ".avpins", ".gsf", ".materialbin")
    for member in sorted(common):
        if member.endswith(same_classes) and fm7.read(member) == fh4_zip.read(member):
            identical[Path(member).suffix] += 1
    checked, vertex, additions = 0, Counter(), Counter()
    for p in sorted(local.rglob("*.modelbin")):
        before, after = p.read_bytes(), (converted / p.relative_to(local)).read_bytes()
        after, new_inputs = assets.fm7_vertex_inputs(before, after)
        additions.update(new_inputs)
        checked += assets.audit_model(before, after)
        vertex["stream_pairs"] += assets.audit_streams(before, after)["stream_pairs"]
    scene = reader((converted / (name + ".carbin")).read_bytes()).scene()
    target_scene = reader(fh4_zip.read(name + ".carbin")).scene()
    if scene["ordinal"] != target_scene["ordinal"] or scene["media_name"] != target_scene["media_name"]:
        raise ValueError("Paired Civic identity does not match")
    report = {"name": CONTROL, source.game: old, "fh4": native, "byte_identical_common_members": dict(identical),
              "converted_meshes_verified": checked, "converted_vertex_streams_verified": vertex["stream_pairs"],
              "fh4_vertex_inputs": dict(additions),
              "converted_scene_groups": len(scene["groups"]),
              "native_scene_groups": len(target_scene["groups"])}
    write_json(work / "comparison.json", report)
    return report


def scene_with_catalogue(raw, records, members):
    reader, _ = fh4.previous_readers()
    parsed = reader(raw)
    scene = parsed.scene()
    name = records.name.casefold()
    prefix = f"game:/media/cars/{name}/"
    if scene["media_name"].casefold() != name or scene["ordinal"] != records.source_id:
        raise ValueError(f"Carbin identity mismatch for {records.name}")
    output = bytearray(raw)
    struct.pack_into("<I", output, scene["ordinal_offset"], records.ordinal)

    body_ids = {row["Id"]: records.remap.get(("Data_CarBody", row["Id"]), row["Id"])
                for row in records.rows["Data_CarBody"]}
    for group in scene["groups"]:
        mapping = records.upgrades(group["type"])
        for upgrade in group["upgrades"]:
            parent = upgrade["parent"]
            if upgrade["id"] not in mapping or (parent >= 0 and parent not in body_ids):
                raise ValueError(f"Upgrade does not resolve in {records.name}/{group['type']}: {upgrade['id']}")
            struct.pack_into("<i", output, upgrade["id_offset"], mapping[upgrade["id"]])
            if parent >= 0:
                struct.pack_into("<i", output, upgrade["parent_offset"], body_ids[parent])
        for entry in group["shared"]:
            for binding in entry["ids"]:
                if binding["id"] not in mapping:
                    raise ValueError(f"Shared upgrade does not resolve in {records.name}/{group['type']}")
                struct.pack_into("<i", output, binding["offset"], mapping[binding["id"]])

    model_paths, missing_ao = set(), set()
    for offset, value in parsed.strings:
        path = assets.key(value)
        if not path.startswith(prefix):
            continue
        rel = path[len(prefix):]
        if rel.endswith(".modelbin"):
            if rel not in members:
                raise ValueError(f"Missing Carbin model {value}")
            model_paths.add(rel)
        elif rel.endswith(".swatchbin") and rel not in members:
            missing_ao.add(rel)
    readback = reader(output).scene()
    if readback["ordinal"] != records.ordinal:
        raise ValueError("Carbin ordinal failed readback")
    return bytes(output), model_paths, missing_ao


def convert_car(archive, source, target, work, records, bridge, studio, scratch, *, open_wheel=False):
    members = source.car_members(archive)
    dependency_adaptations = source.prepare_dependencies(archive, members)
    _, converted = prepare_models(members, bridge, studio, scratch, work / "conversion.log")
    name = records.name.casefold()
    shader_adaptations = source.adapt_material_shaders(members, name, target)
    local_shaders = {f"game:/media/cars/{name}/{path}": target.material_shader_inputs(members[path])
                     for path in shader_adaptations}
    scenes = [n for n in members if n.endswith(".carbin")]
    if scenes != [name + ".carbin"]:
        raise ValueError(f"Unexpected Carbin inventory {scenes}")
    converted_scene = (converted / scenes[0]).read_bytes()
    reader, _ = fh4.previous_readers()
    parsed = reader(converted_scene)
    binding = parsed.scene()
    stock_exterior = {assets.key(model["path"]) for part in binding["fixed"] for model in part["models"]}
    for group in binding["groups"]:
        stock_ids = {upgrade["id"] for upgrade in group["upgrades"] if upgrade["stock"]}
        stock_exterior.update(assets.key(model["path"]) for upgrade in group["upgrades"]
                              if upgrade["stock"] for model in upgrade["models"])
        stock_exterior.update(assets.key(shared["model"]["path"]) for shared in group["shared"]
                              if any(item["id"] in stock_ids for item in shared["ids"]))
    prefix = f"game:/media/cars/{name}/"
    attachments = {}
    for offset, path in parsed.strings:
        path_key = assets.key(path)
        if path_key.startswith(prefix) and "/exterior/" in path_key and path_key.endswith(".modelbin"):
            matrix = struct.unpack_from("<16f", converted_scene, offset + len(path.encode("utf-8")))
            attachments.setdefault(path_key[len(prefix):], set()).add(matrix)
    wheels, ground = assets.weather_basis(members[f"scene/{name}_skeleton.modelbin"], records.car)
    checked, models, streams = 0, 0, 0
    dropped, vertex_inputs = Counter(), Counter()
    weather = {"models": 0, "vertices": 0, "ground_m": float(ground)}
    atlas = []
    for member in list(members):
        if member.endswith(".modelbin"):
            before, after = members[member], (converted / member).read_bytes()
            after, additions = assets.fm7_vertex_inputs(before, after, assets.material_inputs(after, target, local_shaders))
            vertex_inputs.update(additions)
            matrices = attachments.get(member, set())
            if len(matrices) == 1:
                transform = np.asarray(next(iter(matrices))).reshape(4, 4)
                after, count = assets.weather_colors(before, after, transform, wheels, ground,
                                                      atlas if prefix + member in stock_exterior else None)
                weather["models"] += bool(count)
                weather["vertices"] += count
            checked += assets.audit_model(before, after)
            vertex = assets.audit_streams(before, after)
            streams += vertex["stream_pairs"]
            dropped.update(vertex["semantics_dropped"])
            members[member] = after
            models += 1
    scene, model_paths, missing_ao = scene_with_catalogue(converted_scene, records, members)
    stock_wheels = records.rows.get("List_Wheels", [])
    wheel_media = stock_wheels[0]["MediaName"] if len(stock_wheels) == 1 else records.name
    scene_adaptations = source.adapt_scene_assets(members, scene, wheel_media)
    plate_fallback = None
    if records.car["CarTypeID"] == 1:
        scene, plate_fallback = assets.restore_road_plate(scene, members, target.cars)
    members[scenes[0]] = scene
    splatter = fh4_dirt.SPLATTER.casefold()
    if atlas:
        rgba = fh4_dirt.splatter_rgba(atlas, wheels, clear_height=0.88)
        if rgba is not None:
            weather["atlas_triangles"] = sum(len(draw.indices) for draw in atlas)
            weather["source_mask"] = (sha256(members[splatter]).hexdigest() if splatter in members else None)
            members[splatter] = fh4_dirt.swatch(rgba, "BC1_UNORM", fh4_dirt.BC1_FORMAT, 8)
            weather["fh4_mask"] = fh4_dirt.read(members[splatter])
    sprites = assets.ui_sprites(members)
    materials = assets.Materials(name, members, source.libraries, target)
    plates, vista = [], {"icons_added": 0, "unresolved": []}
    for member in list(members):
        plate = re.fullmatch(r".*/plates?/plate(us|eu)_a\.modelbin", member)
        if plate and member in model_paths:
            members[member] = assets.native_plate(members[member], target.plate(plate[1]))
            plates.append(member)
        elif member.endswith((".modelbin", ".materialbin", "manufacturercolors.bin")):
            members[member] = materials.patch_bundle(members[member])
        elif member == name + ".avpins":
            members[member], vista = assets.vista_pins(members[member], target)
    members["physicsdefinition.bin"], collision = source.collision(members["physicsdefinition.bin"], open_wheel)
    members["lights.bin"], disabled_lights = source.normalize_lights(members["lights.bin"])
    split_head, turn_flares = set(), set()
    lamp_functions = fm7_optics.convert_materials(
        members, assets.source_lights(members["lights.bin"]), split_head, turn_flares)
    if count := source.adapt_turn_materials(members):
        lamp_functions["named_amber_front_turn_sections"] = count
    members["lights.bin"], members["lightpresets.bin"], lights = assets.convert_lights(
        members["lights.bin"], source.presets, members, materials.prefix, target,
        split_head=split_head, turn_flares=turn_flares)
    lights["material_functions"] = lamp_functions
    if plate_fallback and plate_fallback["generated"]:
        lights["added_plate_emitters"] = assets.restore_plate_lights(members, plate_fallback, records.name, target.cars)
        lights["emitters"] += lights["added_plate_emitters"]
    if disabled_lights:
        lights["disabled_source_emitters"] = disabled_lights
    if missing_ao:
        for member in missing_ao:
            if not member.startswith("textures/ao/"):
                raise ValueError(f"Carbin references missing non-AO texture {member}")
            samples = [v for n, v in members.items() if n == "liverymasks/back.swatchbin"]
            if not samples:
                raise ValueError("No native swatch family for AO fallback")
            from .fh4_presentation import swatch
            members[member] = swatch(member, 16, 16, bytes([255]) * (16 * 16 * 4))

    refs = {ref for n, data in members.items() if n.endswith((".carbin", ".modelbin", ".materialbin", ".bin"))
            for ref in assets.path_refs(data, ("materialbin", "swatchbin", "modelbin"))}
    unavailable = {ref for ref in refs if ref not in target and
                   not (ref.startswith(materials.prefix) and ref[len(materials.prefix):] in members)}
    unresolved = sorted(materials.unresolved | unavailable)
    animations = [n for n in members if n.endswith((".gr2", ".gsf"))]
    adapted_rigs = sorted({scene_adaptations.get(k, {}).get("member") for k in ("steering_basis", "driver_anchors")} - {None})
    if f"scene/{name}_skeleton.gr2" not in members or not any(n.endswith(".gsf") for n in animations):
        raise ValueError(f"FM7 animation graph or rig missing: {records.name}")
    for filename in animations:
        data = members[filename]
        if (data[:16] not in source.granny_magics or len(data) < HEADER_SIZE
                or struct.unpack_from("<3I", data, 32) != (7, len(data), zlib.crc32(data[HEADER_SIZE:]))):
            raise ValueError(f"Invalid Granny v7 container {records.name}/{filename}")
    payload, directory = fh4_archive.pack(members)
    if fh4_archive.verify(payload) != directory:
        raise ValueError("Car archive mount readback disagrees")
    return payload, directory, {"source_archive_sha256": file_sha(archive.file), "mesh_records": checked,
                                "modelbins": models, "models_bound": len(model_paths), "members": len(members),
                                "verified_vertex_streams": streams, "unsupported_vertex_semantics": dict(dropped),
                                "fh4_vertex_inputs": dict(vertex_inputs), "vista": vista,
                                "weather_colors": weather,
                                "fh4_ui_sprites": sprites,
                                "fh4_plate_materials": plates, "plate_fallback": plate_fallback,
                                "animations_preserved": [n for n in animations if n not in adapted_rigs],
                                "animations_adapted": adapted_rigs,
                                "lights": lights, "collision": collision,
                                "neutral_missing_ao": sorted(missing_ao), "copied_shared_textures": materials.copied,
                                "missing_texture_fallbacks": materials.fallbacks,
                                "unresolved_dependencies": unresolved, **dependency_adaptations,
                                **({"native_local_shader_bindings": shader_adaptations} if shader_adaptations else {}),
                                **scene_adaptations}

def add_event(existing, records, ordinal, name):
    original = next((n for n in existing if n.get("ordinal") == str(records.donor["Id"])), None)
    if original is None:
        return None
    clone = ET.fromstring(ET.tostring(original))
    clone.attrib.update(ordinal=str(ordinal), friendlyName=name)
    return clone


def source_sound(source, record, stock, mapping):
    event = source.engine_events.get(record.name.casefold(), record.name)
    name = event.casefold()
    config, bank = source.engine_paths(event)
    native = stock / f"media/audio/fmodopus/x64/PG_{event}.bank"
    mapped = next((n for n in ET.fromstring(mapping)
                   if n.get("engineName", "").casefold() == name and n.find("GranularEngine") is None), None)
    return {"fm7_engine_event": event,
            "source_config": file_sha(config) if config.is_file() else None,
            "source_bank": file_sha(bank) if bank.is_file() else None,
            "native_fh4_event_bank": file_sha(native) if native.is_file() and mapped is not None else None}


def engine_event(mapping, db, record, stock, *, granular_only=False, preferred_event=None):
    """Rank native events by original engine architecture and actual peak power."""
    events = {n.get("mediaName", "").casefold(): n for n in ET.fromstring(mapping)}
    rows = db.execute("SELECT c.MediaName, c.MakeID, c.SimPeakPower, c.CarTypeID, c.EnginePlacementID, "
                      "e.ConfigID, e.CylinderID, e.AspirationID_Stock, e.Rotary, e.Diesel "
                      "FROM Data_Car c JOIN List_UpgradeEngine u "
                      "ON c.Id=u.Ordinal AND u.IsStock=1 JOIN Data_Engine e ON u.EngineID=e.EngineID "
                      "WHERE c.Id<12000 AND c.IsDrivable=1 AND c.SimPeakPower>0")
    candidates = []
    for row in rows:
        name = row["MediaName"].casefold()
        entry = events.get(name)
        if entry is None:
            continue
        event, granular = entry.get("engineName", ""), entry.find("GranularEngine")
        if (event and event.casefold() != "nul_car_00"
                and (granular is None or not any((n.text or "").startswith("EG_") for n in granular))
                and (not granular_only or granular is not None)):
            bank_root = stock / "media/audio/fmodopus/x64"
            if not (bank_root / f"PG_{event}.bank").is_file():
                continue
            same_architecture = all(row[k] == record.engine[k] for k in ("Rotary", "Diesel", "CylinderID", "ConfigID"))
            score = (preferred_event is not None and not (event == preferred_event and same_architecture),
                     any(row[k] != record.engine[k] for k in ("Rotary", "Diesel")),
                     row["CylinderID"] != record.engine["CylinderID"],
                     row["AspirationID_Stock"] != record.engine["AspirationID_Stock"],
                     row["ConfigID"] != record.engine["ConfigID"],
                     row["CarTypeID"] != record.car["CarTypeID"],
                     row["EnginePlacementID"] != record.car["EnginePlacementID"],
                     abs(row["SimPeakPower"] - record.car["SimPeakPower"]),
                     row["MakeID"] != record.car["MakeID"], name)
            mix = None if granular is None else (granular.get("granularBank"), granular.get("granularAssets"))
            if mix and (not all(mix) or not (bank_root / f"{mix[0]}.bank").is_file()):
                mix = None
            if not granular_only or mix:
                candidates.append((score, event, row["MediaName"], mix))
    if not candidates:
        raise ValueError("No eligible native FH4 engine events")
    _, event, name, mix = min(candidates)
    return event, name, mix


def write_thumbnails(files, source, stock, record):
    big, origin = source.thumbnail(record.source_id)
    logos = {}
    with ZipFile(stock / "media/stripped/RC0.zip") as native:
        wanted = {f"manu_logo_{record.make}.swatchbin".casefold(),
                  f"l_manu_logo_{record.make}.swatchbin".casefold()}
        logos = {n: native.read(n) for n in native.namelist() if n.casefold() in wanted}
    result = []
    for (relative, hires), contents in fh4_thumbnail.horizon_archives(record.ordinal, big, decode=source.decode_art).items():
        if "added_manufacturer" in record.adaptations:
            # EXPANDED_GARAGE_LOGO_SOURCE: a folder of Horizon-format logos (FH3 rc0.zip members). FM6's small
            # Tesla logo is a red tile and FH3 ships the transparent wordmark FH4 menus expect (owner).
            override = Path(os.environ.get("EXPANDED_GARAGE_LOGO_SOURCE", "")) if os.environ.get(
                "EXPANDED_GARAGE_LOGO_SOURCE") else None
            for large, prefix in ((False, ""), (True, "L_")):
                name = f"{prefix}Manu_Logo_{record.make}.swatchbin"
                if override is not None and (override / name).is_file():
                    logos[name] = (override / name).read_bytes()
                else:
                    logos[name] = source.manufacturer_logo(record.make, large=large, hires=hires)
        data, directory = fh4_archive.pack({**logos, **contents})
        output_file(files, relative, data)
        result.append({"path": relative, "kind": "thumbnail_archive", "hires": hires,
                       "directory": vars(directory), "source": origin})
    return result


def xml_entries(original, stop, entries):
    ending = stop.encode("ascii")
    if original.count(ending) != 1:
        raise ValueError(f"Missing or ambiguous XML close tag {stop}")
    old = ET.fromstring(original)
    updated = original.replace(ending, b"".join(entries) + ending)
    new = ET.fromstring(updated)
    if len(old) > 0:
        # The indent before the first insertion becomes the last original child's XML tail.
        old[-1].tail = new[len(old) - 1].tail
    if len(new) != len(old) + len(entries) or any(
            ET.tostring(a) != ET.tostring(b) for a, b in zip(old, new)):
        raise ValueError(f"Updates to {stop} changed existing XML entries")
    return updated


def check_package(files, stock, archives, manifest):
    mounts = {assets.key(e.get("path", "")): e.attrib for e in ET.fromstring(manifest)}
    for media, report in archives.items():
        relative = f"media/cars/{media}.zip"
        archive = files / relative
        directory = fh4_archive.verify(archive.read_bytes())
        mount = mounts[f"game:/{relative.casefold()}"]
        if (directory.start, directory.size, directory.entries) != tuple(int(mount[f]) for f in
                                                                       ("dirstart", "dirsize", "direntries")):
            raise ValueError(f"Archive and mount disagree for {media}")
        with ZipFile(archive) as z:
            if z.testzip() is not None:
                raise ValueError(f"ZIP readback failed for {media}")
            current = set(z.namelist())
            animations = set(report["animations_preserved"]) | set(report.get("animations_adapted", ()))
            if not animations <= current or "physicsdefinition.bin" not in current:
                raise ValueError(f"Broken native resource readback for {media}")
        if (stock / relative).exists():
            raise ValueError(f"Target car archive already exists: {relative}")


def verify_package(package, stock=None):
    """Check every packaged payload, along with the optional FH4 installation preimages."""
    report = json.loads((package / "receipt.json").read_text(encoding="utf-8"))
    files = package / "files"
    expected = {item["path"] for item in report["files"]}
    if expected != {p.relative_to(files).as_posix() for p in files.rglob("*") if p.is_file()}:
        raise ValueError("Packaged files differ from the FM7 receipt")
    for item in report["files"]:
        relative = item["path"]
        assets.member_name(relative)
        path = files / relative
        if file_sha(path) != item["sha256"]:
            raise ValueError(f"FM7 package payload changed: {relative}")
        if stock is not None:
            target = stock / relative
            before = file_sha(target) if target.is_file() else None
            if before != item["preimage"]:
                raise ValueError(f"FH4 preimage no longer matches the package: {relative}")
    cars = report.get("cars", {})
    packed_cars = {name: row["audio"] for name, row in cars.items() if row.get("audio", {}).get("packs")}
    if packed_cars:
        audio_map = files / fh4_audio.MAPPING
        events = {node.get("mediaName"): node for node in ET.parse(audio_map).getroot()}
        pack_entries = []
        for name, audio in packed_cars.items():
            event = events[name]
            granular = event.find("GranularEngine")
            if (event.get("engineName") != audio["fh4_engine_event"] or granular is None
                    or granular.get("granularBank") != audio["granular_bank"]
                    or granular.get("granularAssets") != audio["granular_assets"]):
                raise ValueError(f"Broken FM7 granular engine binding: {name}")
            for tag, emitter in fh4_audio.MAPPING_TAGS:
                pack = audio["packs"][emitter]
                relative = fh4_audio.PACK_FOLDER + pack + ".zip"
                if granular.findtext(tag) != pack or relative not in expected:
                    raise ValueError(f"Missing FM7 granular sound pack: {name}/{tag}")
                pack_entries.append({"path": relative, "sha256": file_sha(files / relative)})
        fh4_audio.verify(files, {"mapping": {"path": fh4_audio.MAPPING, "sha256": file_sha(audio_map)},
                                "packs": pack_entries})
    return report


def build(source_root, stock, names, out, crypto, studio, checkout, *, open_wheel=False, source_profile=Source):
    """Collect all inputs read-only and emit a single relocatable five-car overlay."""
    if out.exists():
        raise ValueError(f"Output directory already exists: {out}")
    names = [media_name(n) for n in names]
    if len({n.casefold() for n in names}) != len(names):
        raise ValueError("Duplicate FM7 import names")
    out.parent.mkdir(parents=True, exist_ok=True)
    reader = assets.archive_reader(checkout)
    replaced = (DB_PATH, MANIFEST_PATH, EN_PATH, fh4_audio.MAPPING, EVENTS)
    preimages = {member: file_sha(stock / member) for member in replaced}
    with tempfile.TemporaryDirectory(prefix="fm7-native-", dir=out.parent) as temp, ExitStack() as stack:
        result = Path(temp) / "result"
        scratch = Path(temp) / "asset-work"
        work, files = result / "work", result / "files"
        work.mkdir(parents=True)
        source = source_profile(stack, source_root, reader)
        libraries = assets.Libraries(stack, stock, reader, fm7=False)
        bridge = assets.compile_bridge(work)
        source.configure(bridge, studio, scratch)
        comparison = paired_control(source, stock, bridge, studio, work / "paired-control", scratch / "control")
        print(f"Paired control {CONTROL}: {comparison['converted_meshes_verified']} meshes verified", flush=True)
        baseline = plaintext(crypto, stock / DB_PATH, work / "fh4-base.sqlite", b"SQLite format 3\0")
        mount = plaintext(crypto, stock / MANIFEST_PATH, work / "fh4-base.xml", b"<?xml").read_bytes().rstrip(b"\0")
        source_db = plaintext(crypto, source.database, work / f"{source.game}.sqlite", b"SQLite format 3\0")
        compiled = work / "fh4.sqlite"
        audio_input = (stock / fh4_audio.MAPPING).read_bytes()
        events_input = (stock / EVENTS).read_bytes()
        events_xml = ET.fromstring(events_input)
        reports, art, audio_items, event_items, imported = {}, [], [], [], []
        with closing(snapshot(source_db)) as s, closing(snapshot(baseline)) as baseline_db, \
                closing(sqlite3.connect(compiled.resolve().as_uri(), uri=True)) as t:
            baseline_db.backup(t)
            t.row_factory = sqlite3.Row
            locale = NativeLocalization(t, stock / EN_PATH)
            for name in names:
                archive = source.car(name)
                with t:
                    record = source.import_catalogue(s, t, name, locale, source.text,
                                                     enclosed_cabin=assets.enclosed_cabin(archive.names))
                imported.append(record)
                data, directory, report = convert_car(archive, source, libraries, work / record.name,
                                                      record, bridge, studio, scratch / record.name,
                                                      open_wheel=open_wheel)
                output_file(files, f"media/cars/{record.name}.zip", data)
                mount = fh4_archive.add_mount(mount, record.name, directory)
                art.extend(write_thumbnails(files, source, stock, record))
                sound = source_sound(source, record, stock, audio_input)
                electric = record.engine is None
                exact = sound["native_fh4_event_bank"] and not source.prefer_recordings
                if electric:
                    donor = sound_car = fh4_audio.EV_SOUND
                elif exact:
                    donor, sound_car = sound["fm7_engine_event"], sound["fm7_engine_event"]
                else:
                    donor, sound_car, mix = engine_event(audio_input, baseline_db, record, stock)
                    mix_car = sound_car
                    if mix is None:
                        _, mix_car, mix = engine_event(audio_input, baseline_db, record, stock,
                                                       granular_only=True, preferred_event=donor)
                adapted = (None if electric or exact else source.compile_audio(
                    source.engine_paths(sound["fm7_engine_event"])[1],
                    record, donor, mix))
                if adapted is None:
                    if source.game != "fm7":
                        sound["adaptation"] = ("native EV event; original XMA2 EV loops lack a validated event mapping"
                                               if electric else "native FH4 event; no complete source RPM set")
                    audio_items.append(f'    <Engine mediaName="{record.name}" engineName="{donor}" />\r\n')
                else:
                    entry, packs, audio_report = adapted
                    audio_items.append(entry)
                    for path, data in packs.items():
                        output_file(files, path, data)
                    sound.update(audio_report)
                    sound["fh4_granular_reference"] = mix_car
                event = add_event(events_xml, record, record.ordinal, record.name)
                if event is not None:
                    event_items.append(b"    " + ET.tostring(event, encoding="ascii", xml_declaration=False) + b"\r\n")
                report.update({"source_id": record.source_id, "fh4_id": record.ordinal,
                               "fh4_reference_car": record.donor["MediaName"],
                               "source_rows": {t: len(r) for t, r in record.rows.items() if r},
                               "catalogue_adaptations": record.adaptations,
                               "catalogue_id_remap": [{"table": key[0], "from": key[1], "to": value}
                                                      for key, value in record.remap.items() if key[1] != value],
                               "audio": {**sound, "fh4_engine_event": donor,
                                         "fh4_engine_reference": sound_car,
                                         "vista_event_added": event is not None}})
                reports[record.name] = report
                print(f"{record.name}: {report['mesh_records']} meshes, "
                      f"{len(report['unresolved_dependencies'])} unresolved dependencies", flush=True)
            catalogue.verify_insertions(t, baseline, imported)
            english = locale.write(files)
        mount = presentation_mount(mount, {"english": english, "art": art})
        check_package(files, stock, reports, mount)
        staged_mount = output_file(work, "zipmanifest.xml", mount)
        for relative, plain, signature in ((DB_PATH, compiled, b"SQLite format 3\0"),
                                           (MANIFEST_PATH, staged_mount, b"<?xml")):
            wrap(crypto, stock / relative, plain, files / relative, work, signature)
        output_file(files, fh4_audio.MAPPING, fh4_audio.patched_mapping(audio_input, audio_items))
        output_file(files, EVENTS, xml_entries(events_input, "</CarEvents>", event_items))
        receipt_files = []
        for path in sorted(p for p in files.rglob("*") if p.is_file()):
            relative = path.relative_to(files).as_posix()
            observed = file_sha(stock / relative) if (stock / relative).is_file() else None
            if observed != preimages.get(relative):
                raise ValueError(f"FH4 input changed or new file is already occupied: {relative}")
            receipt_files.append({"path": relative, "sha256": file_sha(path), "preimage": observed})
        report = {"state": "offline-staged", "gameplay_tested": False,
                  "unresolved_dependencies": sum(len(r["unresolved_dependencies"]) for r in reports.values()),
                  f"{source.game}_database_sha256": file_sha(source_db),
                  "forzatech_studio_sha256": file_sha(studio / "ForzaTech Studio.dll"),
                  "paired_control": comparison, "cars": reports, "files": receipt_files}
        write_json(result / "receipt.json", report)
        stack.close()
        # The paired evidence and conversion logs remain reproducible without duplicating all game assets.
        result.rename(out)
    return report


def command(args):
    report = build(args.fm7_root.resolve(), args.fh4_root.resolve(),
                   args.car or PILOTS, args.out.resolve(), args.crypto.resolve(),
                   args.studio.resolve(), args.source_tools.resolve(), open_wheel=args.open_wheel_v29)
    print(f"{len(report['cars'])} FM7 cars staged at {args.out.resolve()}", flush=True)


def verify_command(args):
    report = verify_package(args.package, args.fh4_root)
    print(f"Verified {len(report['files'])} hashes for {len(report['cars'])} FM7 cars. "
          f"Unresolved dependencies: {report['unresolved_dependencies']}.")
