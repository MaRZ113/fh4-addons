"""Data readers shared by the FM5 and FH2 (Xbox One, 2013-2014) source profiles.

Models, textures and materials go through ``grub10.lift`` to FM6's formats; what remains are the data files whose
version differs from FM6's:

- ``LSB2`` string tables, little-endian (FM4's are big-endian): the same header, a text section of
  ``(u16 number, u32 offset)`` rows and UTF-16 text. Database references ``_&N`` keep the key in the low 16 bits.
- FH2 ``physicsdefinition.bin`` v20: FH4's v27 two-cloud form (chassis cloud floored at y = 0, flags 0x605, and
  the same cloud floored at 0.1-0.2 m, flags 0x305) under the FM6 v13 header.
- FH2 ``lights.bin`` v1: FH4's v1 layout (numeric preset index per emitter) with a per-car ``lightpresets.bin``
  (``LDFB`` v1) and its ``_debug`` name table, whose first ``compiled`` names are the compiled presets in order.
  ``lights_v2`` rewrites it as the named FM6/FM7 v2 form, so ``fm7_assets.convert_lights`` reads it unchanged.
"""

from pathlib import PurePosixPath
import re
import struct
from hashlib import sha256

import numpy as np

from . import fh4_model, fh4_mtpr, fm6, fm7_assets as assets, grub10
from .fh4_vehicle_systems import build_collision, read_collision


LIGHTS_MAGIC = 0xDEADBEEF


def lsb2_strings(raw):
    """Map every LSB2 (little-endian) text number to its string."""
    if raw[:4] != b"LSB2" or len(raw) < 24:
        raise ValueError("Expected a little-endian LSB2 string table")
    header, sections = struct.unpack_from("<II", raw, 12)
    if not sections or header != 20 + 4 * sections:
        raise ValueError("Invalid LSB2 header")
    section, = struct.unpack_from("<I", raw, 20)
    if not 24 <= section <= len(raw) - 8:
        raise ValueError("Invalid LSB2 text section")
    size, count = struct.unpack_from("<II", raw, section)
    table = section + 8
    strings = table + (count + 1) * 6
    end = section + size
    if not table < strings <= end <= len(raw):
        raise ValueError("Invalid LSB2 text section")
    out = {}
    for index in range(count):
        number, offset = struct.unpack_from("<HI", raw, table + index * 6)
        start = stop = strings + 2 * offset
        while stop + 2 <= end and raw[stop:stop + 2] != b"\0\0":
            stop += 2
        if not strings <= start <= stop < end or number in out:
            raise ValueError("Invalid LSB2 string range or duplicate number")
        out[number] = raw[start:stop].decode("utf-16-le")
    return out


def lsb2_key(value):
    """The text number an ``_&N`` database reference selects (low 16 bits, as FM4 and Durango tables store)."""
    return int(value[2:]) & 0xffff


def collision_v20(data):
    """Translate an FH2 v20 chassis hull (Horizon two-cloud form) to FH4 v27."""
    if len(data) < 148 or struct.unpack_from("<QII", data) != (1, 20, 1) or struct.unpack_from("<I", data, 120) != (0,):
        raise ValueError("Expected the sampled v20 vehicle collision profile")
    shapes, = struct.unpack_from("<I", data, 136)
    cursor, clouds = 140, []
    for _ in range(shapes):
        if cursor + 56 > len(data):
            raise ValueError("Truncated v20 point cloud")
        shape, size, flags, offset, count, total, pad0, pad1 = struct.unpack_from("<II6Q", data, cursor)
        end = cursor + 8 + size
        if (shape, offset) != (5, 48) or pad0 or pad1 or not count or size != total or size != 48 + 16 * count \
                or end > len(data):
            raise ValueError("Unexpected v20 point cloud")
        clouds.append((flags, np.frombuffer(data[cursor + 56:end], dtype="<f4").reshape(-1, 4)[:, :3]))
        cursor = end
    if data[cursor:] != bytes(8) or [f for f, _ in clouds] != [0x605, 0x305]:
        raise ValueError("Expected the v20 chassis and elevated clouds with an 8-byte trailer")
    (_, points), (_, elevated) = clouds
    if not np.isfinite(points).all() or not np.isfinite(elevated).all():
        raise ValueError("Invalid v20 collision clouds")
    floor = float(elevated[:, 1].min())
    if points.shape == elevated.shape:
        derived = (np.array_equal(points[:, [0, 2]], elevated[:, [0, 2]])
                   and np.array_equal(np.maximum(points[:, 1], np.float32(floor)), elevated[:, 1]))
    else:
        # A few FH2 cars (Fast & Furious DOD_ChargerFast7_15: 83 and 119 points) author the elevated hull on its
        # own. FH4 v27 derives it from the chassis cloud, so only its extent is checked against the chassis.
        derived = (np.allclose(points.min(0)[[0, 2]], elevated.min(0)[[0, 2]], atol=1e-3)
                   and np.allclose(points.max(0), np.maximum(elevated.max(0), points.max(0)), atol=1e-3)
                   and np.allclose(elevated.max(0), points.max(0), atol=1e-3))
    if not derived:
        raise ValueError("v20 elevated cloud is not the floored chassis cloud")
    payload, result = build_collision(points)
    envelope, _, _ = read_collision(payload)
    result.update(source_version=20, source_point_count=len(points),
                  source_points_below_floor=int((points[:, 1] < 0).sum()),
                  source_elevated_plane_m=round(floor, 4), source_elevated_point_count=len(elevated),
                  output_shapes=envelope["shape_count"],
                  source_xyz_sha256=sha256(points.tobytes()).hexdigest())
    return payload, result


def preset_names(lightpresets, debug):
    """Names of a Horizon per-car ``lightpresets.bin`` in compiled order (from its ``_debug`` sidecar)."""
    magic, size, version, count = struct.unpack_from("<4sIII", lightpresets)
    if (magic, size, version) != (b"LDFB", len(lightpresets), 1) or debug[:4] != b"LDIB":
        raise ValueError("Unsupported Horizon light preset library")
    prst = debug.find(b"PRST", 12)
    names_at = debug.rfind(b"NAME")
    if prst < 0 or names_at < 0:
        raise ValueError("Horizon light preset debug sections missing")
    _, defined, compiled = struct.unpack_from("<III", debug, prst + 4)
    section, total = struct.unpack_from("<II", debug, names_at + 4)
    if compiled != count or total != defined or names_at + section != len(debug):
        raise ValueError("Horizon light preset names do not match the compiled presets")
    offsets = struct.unpack_from(f"<{total}I", debug, names_at + 12)
    start = names_at + 12 + 4 * total
    names = [debug[start + o:debug.index(b"\0", start + o)].decode("ascii").casefold() for o in offsets]
    if len(set(names[:count])) != count:
        raise ValueError("Duplicate Horizon light preset name")
    return names[:count]


def preset_fields(lightpresets):
    """Each compiled preset's ``(tag, value)`` fields in order."""
    count, = struct.unpack_from("<I", lightpresets, 12)
    out, at = [], 16
    for _ in range(count):
        block, params = struct.unpack_from("<II", lightpresets, at)
        end, cursor, fields = at + block, at + 8, []
        for _ in range(params):
            tag, length = struct.unpack_from("<BB", lightpresets, cursor)
            fields.append((tag, lightpresets[cursor + 2:cursor + 2 + length]))
            cursor += 2 + length
        if not cursor <= end <= len(lightpresets) or any(lightpresets[cursor:end]):
            raise ValueError("Invalid Horizon light preset bounds")
        out.append(fields)
        at = end
    if at != len(lightpresets):
        raise ValueError("Unexpected tail on Horizon light presets")
    return out


def lights_v2(lights, lightpresets, debug):
    """Rewrite FH2 ``lights.bin`` v1 as the named v2 form; return it with the car's presets by name."""
    names = preset_names(lightpresets, debug)
    fields = preset_fields(lightpresets)
    magic, version, count = struct.unpack_from("<III", lights)
    if (magic, version) != (LIGHTS_MAGIC, 1):
        raise ValueError("Expected Horizon Lights.bin v1")
    at = 12
    out = bytearray(struct.pack("<III", LIGHTS_MAGIC, 2, count))
    for _ in range(count):
        length, = struct.unpack_from("<I", lights, at)
        path = lights[at + 4:at + 4 + length]
        bone, = struct.unpack_from("<H", lights, at + 4 + length)
        out += struct.pack("<I", length) + path + struct.pack("<H", bone)
        at += 6 + length
    emitters, = struct.unpack_from("<I", lights, at)
    at += 4
    out += struct.pack("<I", emitters)
    used = {}
    for _ in range(emitters):
        preset, flags, attachment = struct.unpack_from("<III", lights, at)
        if preset >= len(names) or attachment >= count:
            raise ValueError(f"Unresolved Horizon light preset {preset} or attachment {attachment}")
        out += struct.pack("<III", 0xffffffff, flags, attachment) + lights[at + 12:at + 76]
        out += fh4_model.string(names[preset])
        used[names[preset]] = fields[preset]
        at += 76
    overrides, = struct.unpack_from("<I", lights, at)
    if at + 4 + 72 * overrides != len(lights):
        raise ValueError("Unexpected Horizon Lights.bin tail")
    out += lights[at:]
    return bytes(out), dict(zip(names, fields))


HIGH_VELOCITY_DAMPING = {"MinDampenBumpRateHighVelocity": "MinDampenBumpRate",
                         "MaxDampenBumpRateHighVelocity": "MaxDampenBumpRate",
                         "MinDampenReboundRateHighVelocity": "MinDampenReboundRate",
                         "MaxDampenReboundRateHighVelocity": "MaxDampenReboundRate"}
CAR_EXCEPTION_FLAGS = {"NoHoodStock", "NoHoodAftermarket", "NoPaintableWingStock", "NoPaintableWingAftermarket",
                       "NoDecalsWingStock", "NoDecalsWingAftermarket"}


def target_defaults(db, table, missing, src, donor):
    """FH4 columns that FM5/FH2 rows lack (beyond FM6's), each from its nearest native meaning.

    - List_SpringDamperPhysics: FM5/FH2 damping has one rate per direction; FH4's high-velocity rates repeat it
      (no knee), thresholds and bump-stop height come from the native mate (``fm7_catalogue.target_fields``).
    - List_Wheels.MassLevel: the level of the native wheel closest in mass.
    - List_UpgradeDrivetrainTransmission.GearRatio9/10: 0.0, FH4's value for every gearbox below nine gears.
    - Data_Engine.FuelBurnPerHorsepowerHour: the reference car's stock engine.
    - CarExceptions hood/wing flags: 0, the native majority (hood and wing paint and decals allowed).
    - List_BrakeType.Density, List_MaterialType.OKFor*: the native row with the same id.
    """
    missing = list(missing)
    values = {}
    if table == "List_SpringDamperPhysics":
        values = {name: src[HIGH_VELOCITY_DAMPING[name]] for name in missing if name in HIGH_VELOCITY_DAMPING}
    elif table == "List_Wheels" and "MassLevel" in missing:
        values["MassLevel"], = db.execute("SELECT MassLevel FROM List_Wheels ORDER BY ABS(Mass-?),ID LIMIT 1",
                                          (src["Mass"],)).fetchone()
    elif table == "List_UpgradeDrivetrainTransmission":
        values = {name: 0.0 for name in missing if name in ("GearRatio9", "GearRatio10")}
    elif table == "Data_Engine" and "FuelBurnPerHorsepowerHour" in missing:
        row = db.execute("SELECT e.FuelBurnPerHorsepowerHour FROM Data_Engine e JOIN List_UpgradeEngine u "
                         "ON u.EngineID=e.EngineID WHERE u.Ordinal=? AND u.IsStock=1", (donor["Id"],)).fetchone()
        if row is None:
            raise ValueError("Reference car has no stock FH4 engine")
        values["FuelBurnPerHorsepowerHour"] = row[0]
    elif table == "CarExceptions":
        values = {name: 0 for name in missing if name in CAR_EXCEPTION_FLAGS}
    elif table in ("List_BrakeType", "List_MaterialType"):
        key = "BrakeTypeID" if table == "List_BrakeType" else "MaterialTypeID"
        row = db.execute(f"SELECT * FROM {table} WHERE {key}=?", (src[key],)).fetchone()
        if row is not None:
            values = {name: row[name] for name in missing}
    rest = [name for name in missing if name not in values]
    if rest:
        values.update(fm6.target_defaults(db, table, rest, src, donor))
    return values


LIBRARY_MATERIALS = "game:/media/cars/_library/materials/"
MATERIAL_USERS = (".modelbin", ".materialbin", "manufacturercolors.bin")
LOCAL_LIBRARY = "materials/_library/"


def material_parents(members):
    """Every shared-library material path the car's bundles name (MATI parents and MTPR material refs)."""
    return {ref for name, raw in members.items() if name.endswith(MATERIAL_USERS)
            for ref in assets.path_refs(raw, ("materialbin",)) if ref.startswith(LIBRARY_MATERIALS)}


def library_material_map(parents, target, media):
    """Where each FM5/FH2 library material lives for FH4.

    The same path in FH4 stays. A badge whose name FH4 ships under ``mfr_badges`` binds there (the badge texture
    path adapts it). Anything else (FM5/FH2 ``basematerials``, ``interiorengine``, ``carcolors``, ... folders that
    FH4 and FM6 reorganised) is carried into the car archive as a local material under ``materials/_library/``.
    Returns {source path: (target path, local member or None)}."""
    out = {}
    for path in sorted(parents):
        if path in target:
            continue
        folder, leaf = path[len(LIBRARY_MATERIALS):].rsplit("/", 1) if "/" in path[len(LIBRARY_MATERIALS):]             else ("", path[len(LIBRARY_MATERIALS):])
        badge = LIBRARY_MATERIALS + "mfr_badges/" + leaf
        if folder == "badges" and badge in target:
            out[path] = (badge, None)
            continue
        local = LOCAL_LIBRARY + path[len(LIBRARY_MATERIALS):]
        out[path] = (f"game:/media/cars/{media}/{local}", local)
    return out


def remap_material_parents(raw, mapping):
    """Rewrite MATI parent paths (recursively through nested MatI bundles) by ``assets.key`` lookup."""
    chunks, changed = list(assets.chunks(raw)), False
    for index, chunk in enumerate(chunks):
        data = chunk.data
        if chunk.name == "MatI" and data.startswith(b"burG"):
            data = remap_material_parents(data, mapping)
        elif (chunk.name, chunk.version) == ("MNCL", (1, 1)):
            data = manufacturer_colors(data, mapping)
        elif chunk.name == "MATI":
            length, start = fh4_mtpr._varint(data, 0)
            path = data[start:start + length].decode("ascii")
            target = mapping.get(assets.key(path))
            if target is not None:
                data = assets.variable_string(target.replace("/", "\\")) + data[start + length:]
        if data != chunk.data:
            chunks[index] = fh4_model.Chunk(chunk.name, chunk.version, data, chunk.meta)
            changed = True
    return fh4_model.bundle(chunks) if changed else raw


def manufacturer_colors(data, mapping):
    """Rewrite MNCL 1.1 colour layer material paths by ``assets.key`` lookup."""
    out = bytearray(data[:1])
    for start, stop, layer in grub10.mncl_layers(data, 4):
        length, at = fh4_mtpr._varint(data, layer + 16)
        target = mapping.get(assets.key(data[at:at + length].decode("ascii")))
        path = assets.variable_string(target.replace("/", "\\")) if target else data[layer + 16:stop]
        out += data[start:layer + 16] + path
    return bytes(out)


def carry_library_materials(members, libraries, target, media):
    """Bind FM5/FH2 shared-library materials for FH4 (see ``library_material_map``); report what moved."""
    mapping = library_material_map(material_parents(members), target, media)
    missing = sorted(path for path, (_, local) in mapping.items() if local and path not in libraries)
    if missing:
        raise ValueError(f"Shared library material unavailable in the source: {missing[0]}")
    for path, (_, local) in mapping.items():
        if local:
            members[local] = libraries.read(path)
    paths = {path: destination for path, (destination, _) in mapping.items()}
    for name in list(members):
        if name.endswith(MATERIAL_USERS) and not name.startswith(LOCAL_LIBRARY):
            members[name] = remap_material_parents(members[name], paths)
    left = sorted(ref for ref in material_parents(members) if ref in paths)
    if left:
        raise ValueError(f"Library material reference outside a MATI parent: {left[0]}")
    return {"carried": sorted(local for _, local in mapping.values() if local),
            "rebound": {path: destination for path, (destination, local) in mapping.items() if not local}}


def model_box(raw):
    """Model-space bounds of a Grub 1.1 Modelbin from each Mesh 1.8 position scale and translate."""
    lo, hi = np.full(3, np.inf), np.full(3, -np.inf)
    for chunk in assets.chunks(raw):
        if chunk.name == "Mesh" and chunk.version == (1, 8):
            scale = np.abs(np.frombuffer(chunk.data[-32:-20], "<f4"))
            middle = np.frombuffer(chunk.data[-16:-4], "<f4")
            lo, hi = np.minimum(lo, middle - scale), np.maximum(hi, middle + scale)
    return (lo, hi) if np.isfinite(lo).all() else None


def remap_point(point, source, target):
    """Carry a point from one lamp model's bounds to another's, proportionally per axis."""
    (slo, shi), (tlo, thi) = source, target
    span = shi - slo
    ratio = np.divide(point - slo, span, out=np.full(3, .5), where=span > 1e-6)
    return tlo + ratio * (thi - tlo)


def transplant_lights(donor, donor_prefix, donor_members, donor_bones, prefix, members, bones):
    """Fit a donor car's named (v2) emitters onto the same lamp models of a car without lights.

    An emitter follows its attachment model by relative path (``scene/exterior/primarylights/headlightl_a``...):
    its position (and damaged position) moves proportionally within the model's bounds, its orientation, flags
    and preset stay. Attachments whose model the car lacks are dropped; bones are matched by name."""
    attachments, emitters, overrides = assets.source_lights(donor)
    keep, out_attachments = {}, []
    for index, (path, bone) in enumerate(attachments):
        relative = assets.key(path)
        if not relative.startswith(donor_prefix):
            continue
        relative = relative[len(donor_prefix):]
        if relative not in members or relative not in donor_members:
            continue
        boxes = model_box(donor_members[relative]), model_box(members[relative])
        if None in boxes or bone >= len(donor_bones) or donor_bones[bone] not in bones:
            continue
        keep[index] = (len(out_attachments), boxes)
        out_attachments.append((prefix + relative, bones.index(donor_bones[bone])))
    out = bytearray(struct.pack("<III", LIGHTS_MAGIC, 2, len(out_attachments)))
    for path, bone in out_attachments:
        out += fh4_model.string(path.replace("/", "\\")) + struct.pack("<H", bone)
    placed = [(flags, keep[att], pose, name) for flags, att, pose, name in emitters if att in keep]
    out += struct.pack("<I", len(placed))
    for flags, (att, boxes), pose, name in placed:
        values = list(struct.unpack("<16f", pose))
        for at in (0, 8):
            values[at:at + 3] = remap_point(np.asarray(values[at:at + 3]), *boxes)
        out += struct.pack("<III", 0xffffffff, flags, att) + struct.pack("<16f", *values) + fh4_model.string(name)
    out += struct.pack("<I", 0)
    lit = {assets.key(path)[len(prefix):] for path, _ in out_attachments}
    return bytes(out), {"attachments": len(out_attachments), "emitters": len(placed),
                        "dropped_emitters": len(emitters) - len(placed), "dropped_lod_overrides": len(overrides),
                        "lit_models": sorted(lit)}


def neutral_missing_ao(members, media):
    """White AO for Carbin-referenced ambient-occlusion swatches the archive lacks outside ``textures/ao/``.

    FH2 traffic vehicles (PG_BoxTruck_14) name their baked AO ``textures/swatches/<car>_ao_ao_*.swatchbin`` and
    do not ship it; ``fm7.convert_car`` only neutralises missing AO under ``textures/ao/``. Same 16x16 white
    swatch, so the part renders unoccluded."""
    from .fh4_presentation import swatch
    prefix = f"game:/media/cars/{media}/"
    added = []
    for name, raw in list(members.items()):
        if not name.endswith(".carbin"):
            continue
        for ref in sorted(assets.path_refs(raw, ("swatchbin",))):
            relative = ref[len(prefix):] if ref.startswith(prefix) else None
            if relative and relative not in members and re.search(r"_ao(_|\.)", PurePosixPath(relative).name):
                members[relative] = swatch(relative, 16, 16, bytes([255]) * (16 * 16 * 4))
                added.append(relative)
    return added


def local_shader_families(members, media, target):
    """FH4 shader family for each FM5/FH2 car-local shader the car's materials bind.

    FM5/FH2 ship each car's shaders inside its archive; FH4 has most families in ``_library/shaders`` under the
    same name (badge_ch1difnormglossao, gls_litch2bump_ch1masktint, int_gauges, ...). The car-paint variants
    (carpaint_noscrape, carpaint_bumpy, carpaint_nocrumple, ...) take FH4's carpaint_standard, as FM6's
    carpaint_noscrape does. A family with neither stays unclassified (fm6.adapt_material_shaders reports it)."""
    prefix = f"game:/media/cars/{media}/shaders/"
    families = {}
    for name, raw in members.items():
        if not name.endswith(".materialbin"):
            continue
        for path in assets.path_refs(raw, ("shaderbin",)):
            if not path.startswith(prefix):
                continue
            family = PurePosixPath(path).stem
            if f"game:/media/_library/shaders/{family}/{family}.shaderbin" in target:
                families[family] = family
            elif family.startswith("carpaint"):
                families[family] = "carpaint_standard"
    return families
