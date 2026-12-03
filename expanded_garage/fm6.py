"""FM6 Xbox source profile for the shared native FH4 importer."""

from contextlib import closing
from functools import partial
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import os
import re
import sqlite3
import struct
from xml.etree import ElementTree as ET
from zipfile import ZipFile
import zlib

import numpy as np
from PIL import Image

from . import fh4, fh4_archive, fh4_model, fh4_mtpr, fh4_presentation, fh4_thumbnail, fm6_motion
from . import fm7, fm7_assets as assets, fm7_audio, fm7_catalogue, fm7_optics


GRANNY_LE32 = bytes.fromhex("29de6cc0baa4532b25f5b7a5f666e2ee")
PILOTS = ("PON_Aztek_05", "TOY_CelicaSSI_03", "TES_ModelS_14", "CAP_T1_13", "LOT_8_E23_15")
FRONT_TURN = re.compile(rb"(?:^|_)(?:turn|turnsignal)(?:_|$)", re.I)
NATIVE_SHADER_FAMILIES = {"int_gauges": "int_gauges", "int_symbols": "int_symbols",
                          "carpaint_noscrape": "carpaint_standard"}


def target_defaults(db, table, missing, src, donor):
    if table == "CameraOverrides" and set(missing) <= {f"CamNoWheelCockpitOffset{axis}" for axis in "XYZ"}:
        return {name: src[f"CamCockpitOffset{name[-1]}"] for name in missing}
    if table == "List_UpgradeSpringDamper" and all(name.startswith("Steer") for name in missing):
        row = db.execute("SELECT * FROM List_UpgradeSpringDamper WHERE Ordinal=? "
                         "ORDER BY ABS(IsStock-?),ABS(Level-?),Id LIMIT 1",
                         (donor["Id"], src["IsStock"], src["Level"])).fetchone()
        if row is not None:
            return {name: row[name] for name in missing}
    return fm7_catalogue.target_fields(db, table, missing, src, donor)


def disable_deprecated_lights(raw):
    attachments, emitters, overrides = assets.source_lights(raw)
    obsolete = [(flags, att, pose, name) for flags, att, pose, name in emitters if name == "depricated"]
    if not obsolete:
        return raw, []
    if overrides or any(flags != 0x10046 or not re.search(r"headlight[lr]_", attachments[att][0], re.I)
                        for flags, att, _, _ in obsolete):
        raise ValueError("Unclassified FM6 deprecated light emitter")
    out = bytearray(struct.pack("<III", 0xdeadbeef, 2, len(attachments)))
    for path, bone in attachments:
        out += fh4_model.string(path) + struct.pack("<H", bone)
    out += struct.pack("<I", len(emitters) - len(obsolete))
    for flags, att, pose, name in emitters:
        if name != "depricated":
            out += struct.pack("<III", 0xffffffff, flags, att) + pose + fh4_model.string(name)
    return bytes(out) + bytes(4), [{"path": attachments[att][0], "flags": flags, "preset": name}
                                   for flags, att, _, name in obsolete]


def adapt_front_turns(members):
    """Map explicitly named amber sections even when the source has no turn flare."""
    count = 0
    for path, raw in members.items():
        if "/exterior/primarylights/" not in path or not path.endswith(".modelbin"):
            continue
        changes = {}
        extents = fm7_optics.material_sections(raw)
        for chunk in assets.chunks(raw):
            if chunk.name != "MatI" or not any(tag == "Name" and FRONT_TURN.search(name)
                                               for tag, _, name in chunk.meta):
                continue
            params = next((c for c in assets.chunks(chunk.data) if c.name == "MTPR"), None)
            if params is None:
                continue
            values = fh4_mtpr.values(params.data, params.version)
            color = values.get(0x9bced46e)
            if not isinstance(color, tuple) or len(color) != 4:
                continue
            red, green, blue, _ = color
            if not red > .2 or not red * .1 < green < red * .65 or not 0 <= blue < green * .25:
                continue
            ident, = [struct.unpack("<I", value)[0] for tag, _, value in chunk.meta if tag == "Id  "]
            if ident not in extents:
                continue
            _, lo, hi = extents[ident]
            functions = {key: fm7_optics.turn_function(lo, hi) for key in fm7_optics.FUNCTIONS
                         if values.get(key) in (13, 17, 71, 72)}
            if functions:
                changes[ident] = functions, None
        if changes:
            members[path] = fm7_optics.patch_sections(raw, changes)
            count += len(changes)
    return count


def stock_wheel_aliases(members, scene, wheel_media):
    """Supply FH4's stock rim lookup from the exact Carbin-bound wheel models."""
    reader, _ = fh4.previous_readers()
    binding = reader(scene).scene()
    prefix = f"game:/media/cars/{binding['media_name'].casefold()}/"
    wheel_paths = [assets.key(model["path"]).removeprefix(prefix) for part in binding["fixed"]
                   for model in part["models"] if "/wheels/" in assets.key(model["path"])
                   and model["draw"] in (5, 15)]
    if len(wheel_paths) != 4 or any(path not in members for path in wheel_paths):
        return {}
    unique = set(wheel_paths)
    aliases = {}
    for axle in ("lf", "lr"):
        expected = f"scene/_library/scene/wheels/{wheel_media.casefold()}_wheel{axle}.modelbin"
        if expected in members or axle == "lr" and len(unique) == 1:
            continue
        matches = sorted(path for path in unique if path.endswith(f"_wheel{axle}.modelbin"))
        if len(unique) == 1:
            matches = list(unique)
        if len(matches) == 1:
            members[expected] = members[matches[0]]
            aliases[expected] = matches[0]
    return aliases


def adapt_material_shaders(members, media, target, families=NATIVE_SHADER_FAMILIES):
    """Bind recognized FM6 material families to FH4 shader scenarios and vertex declarations."""
    prefix = f"game:/media/cars/{media}/"
    adapted = {}
    for member, raw in members.items():
        if not member.endswith(".materialbin"):
            continue
        paths = {path for path in assets.path_refs(raw, ("shaderbin",)) if path.startswith(prefix + "shaders/")}
        if not paths:
            continue
        original, = paths
        family = Path(original).stem
        if family not in families:
            raise ValueError(f"Unclassified FM6 local shader: {original}")
        native = families[family]
        path = f"game:/media/_library/shaders/{native}/{native}.shaderbin"
        if path not in target:
            raise ValueError(f"Missing FH4 shader for {original}")
        chunks = list(assets.chunks(raw))
        index, = [i for i, chunk in enumerate(chunks) if chunk.name == "MATL"]
        mat = chunks[index]
        length, at = fh4_mtpr._varint(mat.data, 0)
        if assets.key(mat.data[at:at + length].decode("ascii")) != original:
            raise ValueError(f"Unexpected FM6 material shader binding: {member}")
        metadata = tuple((tag, 2, value + b"\0") if (tag, flags, len(value)) == ("ATST", 1, 1)
                         else (tag, flags, native.encode("ascii") if tag == "Name" else value)
                         for tag, flags, value in mat.meta)
        canonical = path.replace("/", "\\")
        suffix = mat.data[at + length:]
        chunks[index] = fh4_model.Chunk(mat.name, mat.version,
                                        assets.variable_string(canonical) + (suffix or b"\0"), metadata)
        members[member] = fh4_model.bundle(chunks)
        adapted[member] = {"from": original, "to": path, "same_family": family == native}
    return adapted


FM6_PAINT_TILING = 0x3f770dfc
# FM6 detail tiling float, normal and opacity texture hashes (same GUIDs as FH4's mask textures, other names).
FM6_PAINT_DETAIL = {FM6_PAINT_TILING, 0x5bb7da76, 0x66e53f62}


def native_paint_parameters(members):
    """Turn FM6 detail car paint MatIs into the plain native FH4 car paint.

    FM6 gives some painted panels a screw/keyhole detail: float 0x3f770dfc (tiling 8.0), normal and opacity
    textures under FM6 parameter hashes, two enabling bools and ATST 1 (masked). Native masked car paint
    (ATST 1: 150 of 3614 carpaint MatIs on 200 cars) always carries its opacity texture under FH4 hashes, so
    the FM6 textures were not read and the Aztek front bumper went black with a custom colour (owner); once
    only the textures were dropped, the mask read empty and the bumper vanished (owner). Such MatIs (and an
    ATST 1 one left without any texture) become unmasked car paint: ATST 0, the FM6 records, textures and
    mask bools dropped, other floats kept (zero trailer when nothing is left, as on the native body)."""
    if os.environ.get("EXPANDED_GARAGE_FM6_PAINT_DETAIL") == "keep":
        return {}
    changed = {}
    for path, raw in list(members.items()):
        if not path.endswith(".modelbin"):
            continue
        chunks = list(assets.chunks(raw))
        dirty = False
        for i, chunk in enumerate(chunks):
            if chunk.name != "MatI" or not chunk.data.startswith(b"burG"):
                continue
            if not any(ref.endswith("/carpaint.materialbin") for ref in assets.path_refs(chunk.data, ("materialbin",))):
                continue
            inner = list(assets.chunks(chunk.data))
            at = next((j for j, c in enumerate(inner) if c.name == "MTPR"), None)
            head = next((j for j, c in enumerate(inner) if c.name == "MATI"), None)
            if at is None or head is None:
                continue
            records, trailer = fh4_mtpr.parse(inner[at].data, inner[at].version)
            masked = any(tag == "ATST" and value[:1] != b"\0" for tag, _, value in inner[head].meta)
            detail = any(r[0] in FM6_PAINT_DETAIL for r in records)
            if not (detail or masked and not any(r[1] == fh4_mtpr.TEXTURE for r in records)):
                continue
            kept = [r for r in records if r[0] not in FM6_PAINT_DETAIL and r[1] not in (fh4_mtpr.TEXTURE, fh4_mtpr.BOOL)]
            inner[at] = fh4_model.Chunk("MTPR", inner[at].version,
                                        fh4_mtpr.build(kept, trailer if kept else bytes(len(trailer)),
                                                       inner[at].version), inner[at].meta)
            inner[head] = fh4_model.Chunk("MATI", inner[head].version, inner[head].data,
                                          tuple((tag, flags, bytes(len(value))) if tag == "ATST"
                                                else (tag, flags, value) for tag, flags, value in inner[head].meta))
            chunks[i] = fh4_model.Chunk(chunk.name, chunk.version, fh4_model.bundle(inner), chunk.meta)
            changed[path] = changed.get(path, 0) + len(records) - len(kept)
            dirty = True
        if dirty:
            members[path] = fh4_model.bundle(chunks)
    return changed


def xbox_header(raw):
    chunk, = assets.chunks(raw)
    header, = [value for tag, _, value in chunk.meta if tag == "TXCH"]
    if chunk.name != "TXCB" or chunk.version != (2, 0) or len(header) != 35:
        raise ValueError("Expected a Durango TXCB 2.0 texture with 35-byte TXCH")
    return header


def linear_swatch(raw, dds):
    src = xbox_header(raw)
    w, h, depth = struct.unpack_from("<3H", src, 16)
    if (dds[:4] != b"DDS " or dds[84:88] != b"DX10" or src[30] != 0
            or struct.unpack_from("<2I", dds, 12) != (h, w)
            or struct.unpack_from("<2I", dds, 24) != (depth, src[28])):
        raise ValueError("Durango texture conversion changed its identity, dimensions or mip count")
    flags, = struct.unpack_from("<I", src, 31)
    encoding = (flags >> 5) & 63
    transcoding = (flags >> 11) & 63
    if transcoding:
        raise ValueError(f"Unsupported Durango texture transcoding {transcoding}")
    block_size = {0: 8, 1: 16, 2: 16, 3: 8, 4: 8, 5: 16, 6: 16, 7: 16, 8: 16, 9: 16, 22: 16}
    pixel_size = {10: 16, 11: 8, 12: 8, 13: 4, 14: 2, 15: 2, 19: 1, 20: 1, 21: 2}
    mips = []
    for level in range(src[28]):
        mw, mh = max(1, w >> level), max(1, h >> level)
        mips.append(((mw + 3) // 4) * ((mh + 3) // 4) * block_size[encoding] if encoding in block_size
                    else mw * mh * pixel_size[encoding])
    payload = dds[148:]
    if not mips or sum(mips) != len(payload):
        raise ValueError("Invalid linear texture mip bounds")
    dst = bytearray(fh4_presentation.mip_header(src[:16], w, h, encoding, mips))
    dst[39] = 2 if flags & (1 << 27) else 0
    struct.pack_into("<3I", dst, 44, (flags >> 17) & 7, (flags >> 20) & 7, (flags >> 23) & 3)
    return fh4_model.bundle([fh4_model.Chunk("TXCB", (0, 0), payload, (("TXCH", 0, bytes(dst)),))])


def unused_incomplete_materials(members, prefix):
    """Drop orphaned base materials with broken local sources, keeping material users intact."""
    materials = {name: data for name, data in members.items() if name.endswith(".materialbin")
                 and name.startswith("materials/basematerials/")}
    bundles = {name: data.lower() for name, data in members.items()
               if name.endswith((".materialbin", ".modelbin", ".carbin", ".bin"))}
    skipped = {}
    for name, data in materials.items():
        missing = sorted(ref for ref in assets.path_refs(data, ("swatchbin",))
                         if ref.startswith(prefix) and ref[len(prefix):] not in members)
        stem = Path(name).stem.encode("ascii")
        if missing and not any(stem in raw for path, raw in bundles.items() if path != name):
            skipped[name] = {"sha256": sha256(data).hexdigest(), "missing_local_textures": missing}
    for name in skipped:
        del members[name]
    return skipped


class Source(fm7.Source):
    game = "fm6"
    granny_magics = (*fm7.Source.granny_magics, GRANNY_LE32)
    prefer_recordings = True
    normalize_lights = staticmethod(disable_deprecated_lights)
    adapt_turn_materials = staticmethod(adapt_front_turns)
    adapt_material_shaders = staticmethod(adapt_material_shaders)
    collision = staticmethod(partial(assets.collision, source_version=13))
    compile_audio = staticmethod(partial(fm7_audio.compile_bank, codec_id=10, max_rpm=16000))
    import_catalogue = staticmethod(partial(fm7_catalogue.import_rows, normalize_defaults=target_defaults))

    def __init__(self, stack, root, reader):
        self.root = root if (root / "media").is_dir() else root / "Mount"
        self.stack, self.reader = stack, reader
        self.base = self.pc = self.root / "media"
        self.database = self.base / "db/GameDB.slt"
        if not self.database.is_file():
            raise ValueError(f"FM6 mounted GameDB not found: {self.database}")
        self.locale = assets.Archive(stack, self.base / "stringtables/EN.zip", reader)
        self.strings = {}
        self.cars = {p.stem.casefold(): p for p in (self.base / "cars").glob("*.zip")}
        self.banks = {p.stem.casefold(): p for p in (self.base / "audio/fmod/durango").glob("*.bank")}
        self.thumbnails = [assets.Archive(stack, self.base / "ui/textures/Thumbnails.zip", reader)]
        lib = self.base / "cars/_library"
        self.presets = assets.light_presets((lib / "lightpresets.bin").read_bytes(),
                                            (lib / "lightpresets.bin_debug").read_bytes())
        self.libraries = SourceLibraries(self, assets.Libraries(stack, self.root, reader, fm7=False))
        self.engine_events = {n.attrib["mediaName"].casefold(): n.attrib["engineName"]
                              for n in ET.parse(self.base / "audio/cars/CarEngineEventMapping.xml").getroot()
                              if n.get("mediaName") and n.get("engineName")}

    def configure(self, bridge, studio, scratch):
        self.bridge, self.studio = bridge, studio
        self.tex_work = scratch / "durango"

    def car(self, name):
        if name.casefold() not in self.cars:
            raise ValueError(f"FM6 vehicle archive unavailable: {name}")
        return assets.Archive(self.stack, self.cars[name.casefold()], self.reader)

    def engine_paths(self, event):
        config = self.base / "audio/cars" / f"{event}.xml"
        return config, self.banks.get(event.casefold(), self.base / "audio/fmod/durango" / f"{event}.bank")

    def textures(self, members):
        pending = {}
        before, after = self.tex_work / "input", self.tex_work / "output"
        for key, raw in members.items():
            name = sha256(raw).hexdigest() + ".dds"
            if not (after / name).is_file():
                header = xbox_header(raw)
                if header[30] != 0 or not header[28] or header[28] != header[29]:
                    raise ValueError(f"Unsupported partial Durango mip chain: {key}")
                fm7.output_file(before, name, raw)
            pending[key] = name
        if before.is_dir() and any(before.iterdir()):
            assets.run("dotnet", self.bridge, self.studio, before, after)
            for path in before.iterdir():
                path.unlink()
        return {key: (after / name).read_bytes() for key, name in pending.items()}

    def car_members(self, archive):
        members = super().car_members(archive)
        textures = {name: raw for name, raw in members.items() if name.endswith(".swatchbin")}
        for name, dds in self.textures(textures).items():
            members[name] = linear_swatch(textures[name], dds)
        return members

    def prepare_dependencies(self, archive, members):
        prefix = f"game:/media/cars/{archive.file.stem.casefold()}/"
        return {"unused_incomplete_materials": unused_incomplete_materials(members, prefix)}

    def adapt_scene_assets(self, members, scene, wheel_media):
        reader, _ = fh4.previous_readers()
        media = reader(scene).scene()["media_name"].casefold()
        return {"native_paint_parameters": native_paint_parameters(members),
                "stock_wheel_aliases": stock_wheel_aliases(members, scene, wheel_media),
                "steering_basis": fm6_motion.adapt_steering(members, media),
                "driver_anchors": fm6_motion.add_driver_anchors(members, media)}

    def decode_art(self, raw):
        with Image.open(BytesIO(self.textures({"art": raw})["art"])) as decoded:
            return decoded.convert("RGBA").copy()

    def manufacturer_logo(self, code, *, large, hires):
        filename = "Manufacturer_Logos_Large.zip" if large else "Manufacturer_Logos.zip"
        path = self.base / "ui/textures/data_bound" / filename
        archive = assets.Archive(self.stack, path, self.reader)
        raw = archive.read(f"manu_logo_{code.casefold()}.swatchbin")
        image = self.decode_art(raw)
        flags, = struct.unpack_from("<I", xbox_header(raw), 31)
        size = tuple(axis * 2 for axis in image.size) if hires else image.size
        return fh4_thumbnail.native_swatch(image, size, straight_alpha=not bool(flags & (1 << 27)))


class SourceLibraries:
    def __init__(self, source, index):
        self.source, self.index = source, index

    def __contains__(self, path):
        return path in self.index

    def read(self, path):
        raw = self.index.read(path)
        if path.endswith(".swatchbin"):
            return linear_swatch(raw, self.source.textures({path: raw})[path])
        return raw


def command(args):
    report = fm7.build(args.fm6_root.resolve(), args.fh4_root.resolve(), args.car or PILOTS,
                       args.out.resolve(), args.crypto.resolve(), args.studio.resolve(),
                       args.source_tools.resolve(), open_wheel=args.open_wheel_v29, source_profile=Source)
    print(f"{len(report['cars'])} FM6 cars staged at {args.out.resolve()}")


def verify_command(args, *, game="fm6", collision_version=13):
    report = fm7.verify_package(args.package, args.fh4_root)
    label = game.upper()
    if f"{game}_database_sha256" not in report or report["unresolved_dependencies"]:
        raise ValueError(f"Expected a complete {label} package")
    manifest = ET.parse(args.package / "work/zipmanifest.xml").getroot()
    mounts = {assets.key(entry.get("path", "")): entry.attrib for entry in manifest}
    uri = (args.package / "work/fh4.sqlite").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
            raise ValueError("Invalid staged GameDB")
        for name, car in report["cars"].items():
            rows = db.execute("SELECT Id FROM Data_Car WHERE MediaName=? COLLATE NOCASE", (name,)).fetchall()
            if rows != [(car["fh4_id"],)]:
                raise ValueError(f"Wrong GameDB identity: {name}")
    for name, car in report["cars"].items():
        if car["collision"]["source_version"] != collision_version:
            raise ValueError(f"Wrong source collision version: {name}")
        relative = f"media/cars/{name}.zip"
        path = args.package / "files" / relative
        directory = fh4_archive.verify(path.read_bytes())
        mount = mounts[f"game:/{relative.casefold()}"]
        if (directory.start, directory.size, directory.entries) != tuple(int(mount[k]) for k in
                ("dirstart", "dirsize", "direntries")):
            raise ValueError(f"Wrong archive mount ranges: {name}")
        with ZipFile(path) as archive:
            bad = archive.testzip()
            if bad:
                raise ValueError(f"Bad {label} archive member: {name}/{bad}")
            physics = archive.read("physicsdefinition.bin")
            version, = struct.unpack_from("<I", physics, 8)
            shape_count, = struct.unpack_from("<I", physics, 136)
            if (version, shape_count) != (car["collision"]["version"], car["collision"]["output_shapes"]):
                raise ValueError(f"Wrong FH4 physics readback: {name}")
            for alias, original in car.get("stock_wheel_aliases", {}).items():
                if archive.read(alias) != archive.read(original):
                    raise ValueError(f"Stock wheel alias differs from its bound model: {name}/{alias}")
            steering = car.get("steering_basis", {}).get("member")
            if steering:
                rows = list(fm6_motion.skeleton_rows(fm6_motion.load_granny(archive.read(steering))))
                spindle = next(row[-1] for row in rows if row[0] == fm6_motion.SPINDLE)
                model = archive.read(f"scene/{name.casefold()}_skeleton.modelbin")
                original = dict(assets.skeleton_world(model))[fm6_motion.SPINDLE]
                # Since the vertices follow the bone, the Modelbin Skel carries the same rotated frame.
                expected = (np.allclose(spindle, original, atol=0.002) if "rotated_meshes" in car["steering_basis"]
                            else fm6_motion.steering_basis_matches(spindle, original))
                if not expected:
                    raise ValueError(f"Wrong {label} steering basis readback: {name}")
            anchors = car.get("driver_anchors", {}).get("bones")
            if anchors:
                rig = archive.read(f"scene/{name.casefold()}_skeleton.gr2")
                granny = {row[0] for row in fm6_motion.skeleton_rows(fm6_motion.load_granny(rig))}
                model = {bone for bone, _ in assets.skeleton_world(
                    archive.read(f"scene/{name.casefold()}_skeleton.modelbin"))}
                if not {a.casefold() for a in anchors} <= granny & model or "ikanchorbones.xml" not in archive.namelist():
                    raise ValueError(f"Missing FH4 driver anchors: {name}")
            for member in archive.namelist():
                if member.endswith(".swatchbin"):
                    validate_pc_swatch(archive.read(member))
                elif member.endswith((".gsf", ".gr2")):
                    raw = archive.read(member)
                    if (raw[:16] not in Source.granny_magics or struct.unpack_from("<3I", raw, 32) !=
                            (7, len(raw), zlib.crc32(raw[fm7.HEADER_SIZE:]))):
                        raise ValueError(f"Invalid animation container: {name}/{member}")
    print(f"Verified {len(report['files'])} {label} files for {len(report['cars'])} cars")


def validate_pc_swatch(raw):
    chunk, = assets.chunks(raw)
    header, = (data for tag, _, data in chunk.meta if tag == "TXCH")
    if (chunk.name, chunk.version) != ("TXCB", (0, 0)) or len(header) < 88:
        raise ValueError("Expected an FH4 PC swatch")
    slices, mips = struct.unpack_from("<HB", header, 36)
    directory, = struct.unpack_from("<I", header, 56)
    slices &= 0x3fff
    if not slices or not mips or not 64 <= directory <= len(header) - 12 * slices:
        raise ValueError("Invalid FH4 texture slice table")
    for index in range(slices):
        offset, = struct.unpack_from("<I", header, directory + 12 * index + 4)
        if not directory + 12 * slices <= offset <= len(header) - 12 * mips:
            raise ValueError("Invalid FH4 texture mip table")
        for mip in range(mips):
            length, start = struct.unpack_from("<II", header, offset + 12 * mip)
            if not length or start + length > len(chunk.data):
                raise ValueError("Invalid FH4 texture mip payload extent")
