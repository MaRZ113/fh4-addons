"""Read and convert the FM7 PC vehicle formats used by the native FH4 importer."""

from collections import Counter, defaultdict
from contextlib import ExitStack
from hashlib import sha256
from functools import cached_property
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
import json
import os
import re
import struct
import subprocess
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import numpy as np

from . import fh4, fh4_dirt, fh4_model, fh4_mtpr, fh4_plate
from .fh4_vehicle_systems import build_collision, read_collision
from .fm4 import source_tools


def run(*args):
    result = subprocess.run(args, capture_output=True, timeout=300)
    output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
    if result.returncode:
        raise ValueError(f"{Path(args[0]).name} exited with {result.returncode}\n{output[-4000:]}")
    return output


def compile_bridge(work):
    """Compile the headless bridge with the local SDK, without NuGet or an application launch."""
    sdks = re.findall(r"^(8\.\S+) \[(.+)\]\r?$", run("dotnet", "--list-sdks"), re.M)
    if not sdks:
        raise ValueError("The .NET 8 SDK is required to build the FM7 bridge")
    version, sdk = max(sdks, key=lambda item: tuple(map(int, item[0].split("."))))
    compiler = Path(sdk) / version / "Roslyn/bincore/csc.dll"
    packs = Path(sdk).parent / "packs/Microsoft.NETCore.App.Ref"
    reference = max(packs.glob("8.*/ref/net8.0"), key=lambda p: tuple(map(int, p.parents[1].name.split("."))))
    bridge = work / "FM7Bridge.dll"
    code = Path(__file__).with_name("fm7_bridge") / "Program.cs"
    run("dotnet", compiler, "/nologo", "/deterministic", "/target:exe", f"/out:{bridge}",
        *(f"/r:{dll}" for dll in sorted(reference.glob("*.dll"))), code)
    bridge.with_suffix(".runtimeconfig.json").write_text(json.dumps({"runtimeOptions": {
        "tfm": "net9.0", "framework": {"name": "Microsoft.NETCore.App", "version": "9.0.0"},
        "rollForward": "LatestMajor"}}), encoding="utf-8")
    return bridge


def key(path):
    return path.replace("\\", "/").casefold()


def member_name(path):
    name = key(path)
    if not name or ":" in name or name.startswith("/") or any(s in ("", ".", "..") for s in name.split("/")):
        raise ValueError(f"Unsafe archive member {path!r}")
    return name


class Archive:
    def __init__(self, stack, path, reader):
        self.file = path
        self.zip = reader(path)
        stack.callback(self.zip.zip.close)
        entries = [item for item in self.zip.entries() if not item.is_dir()]
        self.names = {member_name(item.filename): item for item in entries}
        if len(self.names) != len(entries):
            raise ValueError(f"Duplicate case-insensitive member name in {path}")

    def read(self, name):
        return self.zip.read(self.names[name])


def archive_reader(checkout):
    return source_tools(checkout)[0]


def enclosed_cabin(members):
    panes = {PurePosixPath(name).stem for name in members if "/interiorwindows/" in name and name.endswith(".modelbin")}
    return {"glassfint_a", "glasslfint_a", "glassrfint_a", "glassrint_a"} <= panes


def chunks(raw):
    """Read Grub 1.1 while preserving every metadata entry, including flags and order."""
    magic, major, minor, _, header, total, count = fh4_model.HEADER.unpack_from(raw)
    if (magic, major, minor, total) != (0x47727562, 1, 1, len(raw)):
        raise ValueError("Expected a Grub 1.1 bundle")
    floor = fh4_model.HEADER.size + count * fh4_model.BLOB.size
    if not floor <= header <= total:
        raise ValueError("Invalid Grub header size")
    for i in range(count):
        tag, major, minor, fields, table, start, size, mirror = fh4_model.BLOB.unpack_from(
            raw, fh4_model.HEADER.size + i * fh4_model.BLOB.size)
        if not header <= start <= start + size <= total or mirror != size:
            raise ValueError("Invalid Grub payload extent")
        metadata = []
        for at in range(table, table + fields * 8, 8):
            item, flags, offset = fh4_model.METADATA.unpack_from(raw, at)
            stop = at + offset + (flags >> 4)
            if not floor <= at <= at + offset <= stop <= header:
                raise ValueError("Invalid Grub metadata extent")
            metadata.append((item.to_bytes(4, "big").decode("ascii"), flags & 15, raw[at + offset:stop]))
        yield fh4_model.Chunk(tag.to_bytes(4, "big").decode("ascii"), (major, minor),
                              raw[start:start + size], tuple(metadata))


def path_refs(raw, suffixes):
    pattern = rb"game:[\\/][a-z0-9_./\\ '!&+()-]+?\.(?:" + b"|".join(s.encode("ascii") for s in suffixes) + rb")"
    return {key(m.decode("ascii")) for m in re.findall(pattern, raw, re.I)}


def variable_string(value):
    data = value.encode("ascii")
    length, prefix = len(data), bytearray()
    while length >= 128:
        prefix.append((length & 127) | 128)
        length >>= 7
    prefix.append(length)
    return bytes(prefix) + data


class Libraries:
    """Index the mounted shared material and texture namespaces by their actual game paths."""
    def __init__(self, stack, root, reader, fm7):
        self.cars = root / "media/cars"
        self.entries = {}
        self._pins = None
        self._plates = {}
        self._shader_inputs = {}
        layers = [(root / "media", root / "media")]
        if fm7:
            layers = [(root / "media/base", root / "media/pcfamily")]
        for material_root, texture_root in layers:
            families = [("materials", material_root), ("textures", texture_root)]
            if not fm7:
                families.append(("shaders", material_root))
            for family, physical in families:
                for rel in ("cars/_library", "_library"):
                    folder = physical / rel
                    entries = sorted((p for p in folder.glob("*.zip")
                                      if p.stem.casefold() == family or p.stem.casefold().startswith(family + "_pri_")),
                                     key=lambda p: int(p.stem.rpartition("_")[2]) if "_pri_" in p.stem.casefold() else -1)
                    for path in entries:
                        source = Archive(stack, path, reader)
                        for name in source.names:
                            self.entries[f"game:/media/{rel}/{family}/{name}"] = (source, name)

    def __contains__(self, path):
        return path in self.entries

    def read(self, path):
        archive, name = self.entries[path]
        return archive.read(name)

    def shader_inputs(self, material):
        if material not in self._shader_inputs:
            self._shader_inputs[material] = self.material_shader_inputs(self.read(material)) if material in self else 0
        return self._shader_inputs[material]

    def material_shader_inputs(self, data):
        flags = 0
        for shader in path_refs(data, ("shaderbin",)):
            if shader in self:
                flags |= draw_input_flags(self.read(shader))
        return flags

    @cached_property
    def headlight_projectors(self):
        """FH4 projection pairs from a native enclosed-lamp race car."""
        from .research.extract_light_rig import read_lights

        with ZipFile(self.cars / "POR_906_66.zip") as archive:
            paths = {name.casefold(): name for name in archive.namelist()}
            attachments, lights = read_lights(archive.read(paths["lights.bin"]))
            presets = read_light_preset_blocks(archive.read(paths["lightpresets.bin"]))
        pairs = {}
        for light in lights:
            leaf = PurePosixPath(key(attachments[light["attachment"]][0])).stem
            mode = light["flags"] >> 16
            if leaf in ("headlightl_a", "headlightr_a") and mode in (1, 2):
                fields = presets[light["id"]]
                params = dict(fields)
                if params.get(0) != b"\x01" or not params.get(11, b"").rstrip(b"\0"):
                    continue
                pair = pairs.setdefault((leaf[9], mode), (light["flags"], fields))
                if pair != (light["flags"], fields):
                    raise ValueError("Ambiguous FH4 reference headlight projection")
        if len(pairs) != 4:
            raise ValueError("Missing native FH4 headlight projection pair")
        return pairs

    def vista_icons(self):
        if self._pins is None:
            self._pins = defaultdict(dict)
            for path in sorted((self.cars / "_library").glob("*.avpins"),
                               key=lambda p: (p.stem != "Default", p.name.casefold())):
                for node in ET.parse(path).getroot().findall("PointOfInterest"):
                    icon = (node.get("Icon") or "").strip()
                    icon_path = (node.get("IconPath") or "").strip()
                    if icon and icon_path:
                        self._pins[node.get("Name")].setdefault(icon_path, icon)
        return self._pins

    def plate(self, style):
        if style not in self._plates:
            native_car = {"us": "HON_CivicTypeR_97", "eu": "POR_959_87"}[style]
            with ZipFile(self.cars / (native_car + ".zip")) as archive:
                member, = [n for n in archive.namelist() if n.casefold().endswith(f"/plate{style}_a.modelbin")]
                self._plates[style] = archive.read(member)
        return self._plates[style]


def vista_pins(raw, target):
    """Give authored FM7 interactions the observed FH4 UI icon metadata."""
    root = ET.fromstring(raw)
    icons = target.vista_icons()
    changed, unresolved = 0, set()
    for node in root.findall("PointOfInterest"):
        icon_path = (node.get("IconPath") or "").strip()
        if node.get("IconType") != "CarInteraction" or not icon_path or (node.get("Icon") or "").strip():
            continue
        name = node.attrib["Name"]
        role = re.sub(r"(?:LeftDoorOpen|RightDoorOpen|RearOpen)$", "", name)
        choices = icons.get(name) or icons.get(role)
        if not choices:
            unresolved.add(name)
            continue
        if icon_path not in choices:
            icon_path = next(iter(choices))
        node.set("IconPath", icon_path)
        node.set("Icon", choices[icon_path])
        changed += 1
    return (ET.tostring(root, encoding="utf-8", xml_declaration=True) if changed else raw,
            {"icons_added": changed, "unresolved": sorted(unresolved)})


def native_plate(raw, template):
    """Preserve the mounted plate shape while replacing its Motorsport material instances."""
    def material_name(chunk):
        value, = [data for tag, _, data in chunk.meta if tag == "Name"]
        return value.rstrip(b"\0").lower()

    native = {material_name(c): c for c in chunks(template) if c.name == "MatI"}
    source = list(chunks(raw))
    roles = {material_name(c) for c in source if c.name == "MatI"}
    if roles != native.keys() or not any(name.endswith(b"_atlas") for name in roles):
        raise ValueError(f"Unsupported plate material contract: {sorted(roles)}")
    return fh4_model.bundle([
        fh4_model.Chunk(c.name, native[material_name(c)].version, native[material_name(c)].data, c.meta)
        if c.name == "MatI" else c for c in source
    ])


def draw_input_flags(raw):
    """FH4 shader VDCL entries, including depth and cutout permutations."""
    mask = 0
    for chunk in chunks(raw):
        for tag, version, data in chunk.meta:
            if tag != "VDCL" or version < 2:
                continue
            offset = 4 if version >= 3 else 0
            groups = struct.unpack_from("<I", data)[0] if offset else 1
            for _ in range(groups):
                offset += 2 if version >= 4 else 0
                count, = struct.unpack_from("<I", data, offset)
                offset += 4
                for _ in range(count):
                    _, flags = struct.unpack_from("<II", data, offset)
                    mask |= flags
                    offset += 8
            if offset != len(data):
                raise ValueError("Unparsed FH4 shader input declaration")
    return mask


def material_parents(bundle):
    parents = {}
    for chunk in bundle:
        if chunk.name != "MatI":
            continue
        ident = next((struct.unpack("<I", v)[0] for tag, _, v in chunk.meta if tag == "Id  "), None)
        paths = path_refs(chunk.data, ("materialbin",))
        if len(paths) == 1:
            parents[ident] = paths.pop()
    return parents


def material_inputs(raw, target, local_shaders=None):
    """Return the declared shader input flags for every material-bound FH4 layout."""
    bundle = list(chunks(raw))
    parents = material_parents(bundle)
    required = defaultdict(int)
    for chunk in bundle:
        if chunk.name == "Mesh":
            ident, = struct.unpack_from("<h", chunk.data, 2)
            layout, = struct.unpack_from("<i", chunk.data, 55)
            material = parents.get(ident)
            if material is not None:
                required[layout] |= (local_shaders[material] if local_shaders and material in local_shaders
                                     else target.shader_inputs(material))
    return required


def skeleton_world(raw):
    skeleton = next((c.data for c in chunks(raw) if c.name == "Skel"), None)
    if not skeleton:
        return []
    basis, pos = [], 2
    for _ in range(struct.unpack_from("<H", skeleton)[0]):
        length, = struct.unpack_from("<I", skeleton, pos)
        name = skeleton[pos + 4:pos + 4 + length].decode("ascii")
        pos += 4 + length
        parent, _, _, *values = struct.unpack_from("<3h16f", skeleton, pos)
        pos += 70
        matrix = np.asarray(values).reshape((4, 4))
        if parent >= 0:
            matrix = matrix @ basis[parent][1]
        basis.append((name.casefold(), matrix))
    return basis


def weather_basis(skeleton, car):
    wheels = []
    for bone, matrix in skeleton_world(skeleton):
        if bone not in ("hublf", "hubrf", "hublr", "hubrr"):
            continue
        axle = "Front" if bone.endswith("f") else "Rear"
        width = car[f"{axle}TireWidthMM"] * 0.001
        radius = car[f"{axle}WheelDiameterIN"] * 0.0127 + width * car[f"{axle}TireAspect"] * 0.01
        if width > 0 and 0.15 < radius < 0.6:
            wheels.append((matrix[3, :3], radius, width))
    ground = min((centre[1] - radius for centre, radius, _ in wheels), default=-0.25)
    return wheels, ground


def weather_colors(source, target, body_to_car, wheels, ground, atlas=None):
    """Replace synthetic white exterior COLOR0 with FH4 exposure and dirt by height."""
    _, geometry = fh4.previous_readers()
    authored = [{(name, index) for name, index, *_ in geometry.layout_elements(source, layout)}
                for layout in geometry.blobs(source) if layout["tag"] == "VLay"]
    output = list(chunks(target))
    bones = skeleton_world(target)
    parents = material_parents(output)
    arrays = {}
    buffers = {}
    for i, c in enumerate(output):
        if c.name == "VerB":
            ident = next((struct.unpack("<I", v)[0] for tag, _, v in c.meta if tag == "Id  "), 0xffffffff)
            buffers[ident] = i
    count = 0
    blobs = list(geometry.blobs(target))
    indices = next((b for b in blobs if b["tag"] == "IndB"), None)
    draws = zip((c for c in output if c.name == "Mesh"), (b for b in blobs if b["tag"] == "Mesh"),
                buffer_views(target, geometry, 8), strict=True)
    for mesh, blob, (details, streams) in draws:
        ident, = struct.unpack_from("<h", mesh.data, 2)
        parent = parents.get(ident)
        if parent is None or not streams:
            continue
        source_attributes = authored[streams[0][0]]
        material = parent.split("/materials/", 1)[-1]
        position = next((details[k] for k in streams if ("POSITION", 0) in details[k][0]), None)
        color = next((k for k in streams if ("COLOR", 0) in details[k][0]), None)
        if position is None or color is None:
            continue
        pos_fmt, pos_at = position[0]["POSITION", 0]
        if pos_fmt != 13:
            continue
        _, vertex_buffer, _, stride, start, length = color
        color_fmt, color_at = details[color][0]["COLOR", 0]
        if color_fmt != 28 or not length:
            continue
        index = buffers[vertex_buffer]
        if index not in arrays:
            arrays[index] = np.frombuffer(output[index].data[16:], "u1").copy().reshape((-1, stride))
        body = arrays[index][start // stride:start // stride + length, color_at:color_at + 4]
        bone, = struct.unpack_from("<h", mesh.data, 8)
        if bone < 0 or bone >= len(bones):
            continue
        p = position[1][:, pos_at:pos_at + 6].copy().view("<i2") / 32767.0
        scale = np.array(struct.unpack_from("<3f", mesh.data, len(mesh.data) - 32))
        translate = np.array(struct.unpack_from("<3f", mesh.data, len(mesh.data) - 16))
        matrix = bones[bone][1] @ body_to_car
        p = (p * scale + translate) @ matrix[:3, :3] + matrix[3, :3]
        vertex_ids = draw_indices(target, geometry, blob["offset"] + 8, indices)
        triangles = (vertex_ids - vertex_ids.min()).reshape(-1, 3)
        if (atlas is not None and ("TEXCOORD", 3) in source_attributes
                and struct.unpack_from("<H", mesh.data, 10)[0] & 2
                and material.startswith("exterior_misc/carpaint")):
            slot = next((details[k] for k in streams if ("TEXCOORD", 3) in details[k][0]), None)
            normal = next((details[k] for k in streams if ("NORMAL", 0) in details[k][0]), None)
            if slot and normal and slot[0]["TEXCOORD", 3][0] == 35 and normal[0]["NORMAL", 0][0] == 37:
                uv_at = slot[0]["TEXCOORD", 3][1]
                uv = slot[1][:, uv_at:uv_at + 4].copy().view("<u2") / 65535.
                u, du, v, dv = struct.unpack_from("<4f", mesh.data, len(mesh.data) - 64)
                uv = uv * [du, dv] + [u, v]
                norm_at = normal[0]["NORMAL", 0][1]
                nx = position[1][:, pos_at + 6:pos_at + 8].copy().view("<i2")
                nyz = normal[1][:, norm_at:norm_at + 4].copy().view("<i2")
                normals = (np.concatenate((nx, nyz), axis=1) / 32767.) @ matrix[:3, :3]
                atlas.append(SimpleNamespace(positions=p, normals=normals, uv0=uv, indices=triangles))
        if ("COLOR", 0) in source_attributes:
            continue
        if fh4_model.glass_family(material) or material.startswith(("exterior_litglass/", "exterior_lights/")):
            # Native glass controls deposition with pane masks and uses clean G/B.
            rgba = np.broadcast_to(fh4_model.vertex_color(material), body.shape).copy()
            rgba[:, 1:3] = 0
            if rgba[0, 0] == 255:
                rgba[:, 0] = 100
        else:
            rgba = fh4_dirt.vertex_colors(p, None, wheels, ground)
            # Allow a light film above the direct wheel spray on the sides.
            # Full coverage still depends on the seasonal shader and the splatter mask.
            if not material.startswith("plates/"):
                height = p[:, 1] - ground
                haze = np.interp(height, (0.45, 0.70, 0.95, 1.18), (13, 10, 5, 0))
                rgba[:, 1] = np.maximum(rgba[:, 1], np.rint(haze).astype("u1"))
        used = np.unique(triangles)
        body[used] = rgba[used]
        count += len(used)
    if not count:
        return target, 0
    for index, data in arrays.items():
        c = output[index]
        output[index] = fh4_model.Chunk(c.name, c.version, c.data[:16] + data.tobytes(), c.meta)
    return fh4_model.bundle(output), count


def ui_sprites(members):
    """Prepare FM7 digital-dash PNG swatches for FH4's premultiplied compositor."""
    refs = set()
    for name, data in members.items():
        if not (name.startswith("ui/") and name.endswith(".xaml")):
            continue
        root = ET.fromstring(data)
        for element in root.iter():
            source = key(element.get("Source", ""))
            if "/ui/textures/" in source and source.endswith(".png"):
                refs.add("ui/textures/" + source.split("/ui/textures/", 1)[1][:-4] + ".swatchbin")
    changed = []
    for name in sorted(refs & members.keys()):
        records = list(chunks(members[name]))
        if len(records) != 1 or records[0].name != "TXCB":
            continue
        record = records[0]
        header = next((data for tag, _, data in record.meta if tag == "TXCH"), b"")
        if len(header) != 88:
            continue
        width, height, depth = struct.unpack_from("<III", header, 24)
        shape, domain, profile = struct.unpack_from("<HBB", header, 36)
        encoding, = struct.unpack_from("<I", header, 64)
        if (depth, shape, domain, profile, encoding) != (1, 1, 1, 0, 13):
            continue
        if len(record.data) != width * height * 4:
            raise ValueError(f"Invalid FM7 RGBA UI sprite {name}")
        pixels = np.frombuffer(record.data, "u1").reshape(-1, 4).copy()
        pixels[:, :3] = (pixels[:, :3].astype("u2") * pixels[:, 3:].astype("u2") + 127) // 255
        meta = tuple((tag, version, data[:39] + b"\x02" + data[40:]) if tag == "TXCH"
                     else (tag, version, data) for tag, version, data in record.meta)
        members[name] = fh4_model.bundle([fh4_model.Chunk(record.name, record.version, pixels.tobytes(), meta)])
        changed.append(name)
    return changed


class Materials:
    def __init__(self, car, members, source, target):
        self.prefix = f"game:/media/cars/{car.casefold()}/"
        self.members, self.source, self.target = members, source, target
        self.copied, self.fallbacks, self.unresolved = {}, {}, set()

    def texture(self, path, prefer_source=False):
        normalized = key(path)
        if normalized.startswith(self.prefix) and normalized[len(self.prefix):] in self.members:
            return path
        if normalized in self.target and not prefer_source:
            return path
        if normalized in self.copied:
            return self.copied[normalized].replace("/", "\\")
        if normalized in self.fallbacks:
            return self.fallbacks[normalized]["path"].replace("/", "\\")
        if normalized in self.source:
            data = self.source.read(normalized)
            if prefer_source and normalized in self.target and data == self.target.read(normalized):
                return path
            if not data.startswith(b"burG\x01\x01"):
                raise ValueError(f"Unexpected shared PC swatch envelope {path}")
            stem = sha256(data).hexdigest()[:16] + "_" + PurePosixPath(normalized).name
            name = f"textures/fm7/{stem}"
            self.members[name] = data
            self.copied[normalized] = self.prefix + name
            return self.copied[normalized].replace("/", "\\")

        # FM7 omits a few optional layers from shipped archives. A flat normal and a zero-opacity
        # decal mask leave the substrate visible, without introducing an opaque substitute layer.
        slot = re.search(r"_(nrml|nrm|opac)_", PurePosixPath(normalized).name)
        if not normalized.startswith(self.prefix) or slot is None:
            self.unresolved.add(normalized)
            return path
        from .fh4_presentation import swatch
        kind = "transparent_decal_mask" if slot[1] == "opac" else "flat_normal"
        pixel = bytes((0, 0, 0, 255) if slot[1] == "opac" else (128, 128, 255, 255))
        name = f"textures/fm7/{kind}.swatchbin"
        if name not in self.members:
            self.members[name] = swatch(name, 16, 16, pixel * (16 * 16))
        self.fallbacks[normalized] = {"type": kind, "path": self.prefix + name}
        return self.fallbacks[normalized]["path"].replace("/", "\\")

    def badge_textures(self, bundle):
        parents = path_refs(fh4_model.bundle(bundle), ("materialbin",))
        parent = next((name for name in parents if "/mfr_badges/" in name), None)
        if parent is None or parent not in self.source or parent not in self.target:
            return bundle
        source, native = [
            next((c for c in chunks(lib.read(parent)) if c.name == "MTPR"), None)
            for lib in (self.source, self.target)
        ]
        if source is None or native is None:
            return bundle
        authored = {i: r[s:] for i, k, s, r in fh4_mtpr.parse(source.data, source.version)[0]
                    if k == fh4_mtpr.TEXTURE}
        patched = []
        for chunk in bundle:
            if chunk.name != "MTPR":
                patched.append(chunk)
                continue
            local, trailer = fh4_mtpr.parse(chunk.data, chunk.version)
            used = {r[0] for r in local}
            paths = {}
            for ident, kind, offset, raw in fh4_mtpr.parse(native.data, native.version)[0]:
                if ident in used or kind != fh4_mtpr.TEXTURE or ident not in authored:
                    continue
                payload = authored[ident]
                count, start = fh4_mtpr._varint(payload, 0)
                path = payload[start:start + count].decode("ascii")
                if key(path) not in self.source or not path.casefold().endswith(".swatchbin"):
                    continue
                replacement = self.texture(path, prefer_source=True)
                if replacement != path:
                    local.append((ident, kind, offset, raw))
                    paths[ident] = replacement
            data = (fh4_mtpr.set_textures(fh4_mtpr.build(local, trailer, chunk.version), paths, chunk.version)
                    if paths else chunk.data)
            patched.append(fh4_model.Chunk(chunk.name, chunk.version, data, chunk.meta))
        return patched

    def parent(self, path):
        normalized = key(path)
        if normalized in self.target or (normalized.startswith(self.prefix)
                                         and normalized[len(self.prefix):] in self.members):
            return path
        self.unresolved.add(normalized)
        return path

    def parameters(self, data, version):
        updates = {}
        for ident, kind, offset, record in fh4_mtpr.parse(data, version)[0]:
            if kind == fh4_mtpr.TEXTURE:
                length, start = fh4_mtpr._varint(record, offset)
                path = record[start:start + length].decode("ascii")
                if path.lower().endswith(".swatchbin") and path.lower().startswith("game:"):
                    output = self.texture(path)
                    if output != path:
                        updates[ident] = output
        return fh4_mtpr.set_textures(data, updates, version) if updates else data

    def patch_bundle(self, raw, translucent=None):
        patched, changed = [], False
        bundle = list(chunks(raw))
        buckets = defaultdict(set)
        for chunk in bundle:
            if chunk.name == "Mesh" and chunk.version == (1, 9):
                material, = struct.unpack_from("<h", chunk.data, 2)
                bucket, = struct.unpack_from("<H", chunk.data, 14)
                if material >= 0 and bucket & 0x7:
                    buckets[material].add(bool(bucket & 4))
        for chunk in bundle:
            content, meta = chunk.data, chunk.meta
            if chunk.name == "MatI" and content.startswith(b"burG"):
                ident = next((struct.unpack("<I", v)[0] for tag, _, v in meta if tag == "Id  "), None)
                modes = buckets.get(ident, set())
                content = self.patch_bundle(content, next(iter(modes)) if len(modes) == 1 else None)
                if b"mfr_badges" in content.lower():
                    content = fh4_model.bundle(self.badge_textures(list(chunks(content))))
            elif chunk.name == "MATI":
                length, start = fh4_mtpr._varint(content, 0)
                path = content[start:start + length].decode("ascii")
                if path.lower().startswith("game:") and path.lower().endswith(".materialbin"):
                    output = self.parent(path)
                    if output != path:
                        content = variable_string(output) + content[start + length:]
                meta = tuple((tag, 2, value + bytes([bool(translucent)]))
                             if tag == "ATST" and version == 1 and len(value) == 1 else (tag, version, value)
                             for tag, version, value in meta)
            elif chunk.name == "MTPR":
                content = self.parameters(content, chunk.version)
            changed |= content != chunk.data or meta != chunk.meta
            patched.append(fh4_model.Chunk(chunk.name, chunk.version, content, meta))
        return fh4_model.bundle(patched) if changed else raw


def collision(data, open_wheel=False, *, source_version=14):
    """Translate an FM6/FM7 chassis hull to the FH4 v27 or experimental v29 convention."""
    trailer_size = {13: 8, 14: 12}[source_version]
    if (len(data) < 140 + trailer_size or struct.unpack_from("<QII", data) != (1, source_version, 1)
            or struct.unpack_from("<I", data, 120) != (0,)):
        raise ValueError(f"Expected the sampled v{source_version} vehicle collision profile")
    shapes, = struct.unpack_from("<I", data, 136)
    cursor, clouds = 140, []
    for _ in range(shapes):
        if cursor + 56 > len(data):
            raise ValueError(f"Truncated v{source_version} point cloud")
        shape, size, flags, offset, count, total, pad0, pad1 = struct.unpack_from("<II6Q", data, cursor)
        end = cursor + 8 + size
        if ((shape, flags, offset) != (5, 0xF05, 48) or pad0 or pad1 or not count
                or size != total or size != 48 + 16 * count or end > len(data)):
            raise ValueError(f"Unexpected v{source_version} point cloud")
        clouds.append(np.frombuffer(data[cursor + 56:end], dtype="<f4").reshape(-1, 4)[:, :3])
        cursor = end
    if not clouds or data[cursor:] != bytes(trailer_size) or not all(np.isfinite(c).all() for c in clouds):
        raise ValueError(f"Invalid v{source_version} collision body or trailer")
    points = clouds[0]
    # Separate FM6 wheel hulls can sit a few millimetres beyond the chassis.
    tolerance = .01 if source_version == 13 else 0
    if any(c[:, 2].min() < points[:, 2].min() - tolerance or c[:, 2].max() > points[:, 2].max() + tolerance
           or np.ptp(c[:, 2]) >= np.ptp(points[:, 2]) / 2 for c in clouds[1:]):
        raise ValueError(f"v{source_version} collision has an additional full-size or outlying hull")
    payload, result = build_collision(points)
    envelope, cloud, _ = read_collision(payload)
    result.update(source_version=source_version, source_point_count=len(points),
                  source_points_below_floor=int((points[:, 1] < 0).sum()),
                  output_shapes=envelope["shape_count"],
                  source_xyz_sha256=sha256(points.tobytes()).hexdigest())
    if shapes > 1:
        result["unmapped_auxiliary_point_counts"] = [len(cloud) for cloud in clouds[1:]]
        if open_wheel:
            spans = [(float(c[:, 2].min()), float(c[:, 2].max())) for c in clouds[1:]]
            if shapes != 3 or not any(end < 0 for _, end in spans) or not any(start > 0 for start, _ in spans):
                raise ValueError("Expected separate rear and front axle volumes for open-wheel v29")
            payload, extents = open_wheel_collision(payload, clouds)
            result.pop("unmapped_auxiliary_point_counts")
            result.update(version=29, output_shapes=5, shape_count=5, shape_flags=[0xf05]*5,
                          half_extents_m=extents, preserved_axle_point_counts=[len(c) for c in clouds[1:]],
                          coverage="Experimental Railton-style open-wheel envelope; runtime contacts unverified.")
    return payload, result


def open_wheel_collision(chassis, clouds):
    """Preserve the three authored clouds and add the Railton's envelope pair."""
    envelope = np.unique(np.concatenate(clouds), axis=0)
    envelope[:, 1] = np.maximum(envelope[:, 1], 0)
    elevated = envelope.copy()
    elevated[:, 1] = np.maximum(envelope[:, 1], .2)
    all_points = np.concatenate(clouds)
    lower, upper = all_points.min(axis=0), all_points.max(axis=0)
    extents = (upper - lower) / 2 + np.float32(1e-4)
    radius = np.linalg.norm(all_points, axis=1).max()
    out = bytearray(chassis[:140])
    struct.pack_into("<I", out, 8, 29)
    struct.pack_into("<4f", out, 92, *extents, radius)
    struct.pack_into("<3fI", out, 124, *((lower + upper) / 2), 5)
    for points in (*clouds, envelope, elevated):
        packed = np.column_stack((points, np.full(len(points), 1e-4, dtype="<f4"))).astype("<f4").tobytes()
        size = 48 + len(packed)
        out += struct.pack("<II6Q", 5, size, 0xf05, 48, len(points), size, 0, 0) + packed
    out += struct.pack("<5I", 0, 0, 0, 1, 0xffffffff)
    return bytes(out), extents.tolist()


def audit_model(src, dst):
    """Verify preserved opaque payloads plus the source draw, material ID and LOD fields."""
    source, target = [list(chunks(data)) for data in (src, dst)]
    if Counter(c.name for c in source) != Counter(c.name for c in target):
        raise ValueError("Conversion changed the model's blob inventory")
    grouped = lambda items, tag: [c for c in items if c.name == tag]
    for kind in ("Skel", "IndB", "Mrph", "MBuf", "Skin"):
        if [c.data for c in grouped(source, kind)] != [c.data for c in grouped(target, kind)]:
            raise ValueError(f"Conversion changed preserved {kind} data")
    meshes = grouped(source, "Mesh")
    targets = grouped(target, "Mesh")
    for first, after in zip(meshes, targets, strict=True):
        if (first.version, after.version) != ((1, 8), (1, 9)):
            raise ValueError("Expected Mesh 1.8 -> 1.9")
        if first.data[2:2 + 51] != after.data[8:8 + 51]:
            raise ValueError("Conversion changed an original draw, LOD or index range")
        if struct.unpack_from("<h", first.data)[0] != struct.unpack_from("<h", after.data, 2)[0]:
            raise ValueError("Conversion moved a visual material to the wrong FH4 channel")
        if first.data[-112:] != after.data[-112:]:
            raise ValueError("Conversion changed source UV or position transforms")
    return len(meshes)
def light_presets(raw, debug):
    magic, size, version, count = struct.unpack_from("<4sIII", raw)
    if (magic, size, version) != (b"LDFB", len(raw), 1) or debug[:4] != b"LDIB":
        raise ValueError("Unsupported FM7 light library")
    name_offset = debug.rfind(b"NAME")
    section, name_count = struct.unpack_from("<II", debug, name_offset + 4)
    if name_offset < 0 or name_count != count or name_offset + section != len(debug):
        raise ValueError("FM7 light library names do not match the presets")
    name_start = name_offset + 12 + 4 * count
    offsets = struct.unpack_from(f"<{count}I", debug, name_offset + 12)
    out, at = {}, 16
    for offset in offsets:
        start = name_start + offset
        stop = debug.index(b"\0", start)
        name = debug[start:stop].decode("ascii").casefold()
        block_size, params = struct.unpack_from("<II", raw, at)
        end, cursor, fields = at + block_size, at + 8, []
        for _ in range(params):
            tag, length = struct.unpack_from("<BB", raw, cursor)
            fields.append((tag, raw[cursor + 2:cursor + 2 + length]))
            cursor += 2 + length
        if not cursor <= end <= len(raw) or any(raw[cursor:end]) or name in out:
            raise ValueError("Invalid FM7 light preset bounds or duplicate name")
        out[name], at = fields, end
    if at != len(raw):
        raise ValueError("Unexpected tail on FM7 light presets")
    return out


def read_light_preset_blocks(raw):
    magic, length, version, count = struct.unpack_from("<4sIII", raw)
    if (magic, length, version) != (b"LDFB", len(raw), 1):
        raise ValueError("Expected an FH4 light preset table")
    results = []
    offset = 16
    for _ in range(count):
        length, count_fields = struct.unpack_from("<II", raw, offset)
        start, end = offset + 8, offset + length
        fields = []
        for _ in range(count_fields):
            tag, size = struct.unpack_from("<BB", raw, start)
            start += 2
            fields.append((tag, raw[start:start + size]))
            start += size
        if not start <= end <= len(raw) or any(raw[start:end]):
            raise ValueError("Wrong FH4 light preset extent")
        results.append(fields)
        offset = end
    if offset != len(raw):
        raise ValueError("Unexpected FH4 light preset tail")
    return results


def source_lights(data):
    """Read FM7's named emitters and their attachment and LOD tables."""
    reader, _ = fh4.previous_readers()
    b = reader(data)
    if (b.number("I"), b.number("I")) != (0xDEADBEEF, 2):
        raise ValueError("Expected FM7 Lights.bin v2")
    count = b.count()
    attachments = [(b.string(), b.number("H")) for _ in range(count)]
    emitters = []
    for _ in range(b.count()):
        _, flags, attachment = (b.number("I") for _ in range(3))
        position = b.take(64)
        name = b.string().casefold()
        if attachment >= len(attachments):
            raise ValueError(f"Unresolved light attachment: {name}")
        emitters.append((flags, attachment, position, name))
    overrides = [b.take(72) for _ in range(b.count())]
    if b.pos != len(data):
        raise ValueError("Unexpected FM7 lights tail")
    return attachments, emitters, overrides


def convert_lights(data, presets, members, prefix, target, *, split_head=(), turn_flares=()):
    """Resolve FM7's names to compact FH4 numeric preset indices and keep placement/flags."""
    attachments, emitters, overrides = source_lights(data)
    out = bytearray(struct.pack("<III", 0xDEADBEEF, 1, len(attachments)))
    for path, bone in attachments:
        normalized = key(path)
        if not normalized.startswith(prefix) or normalized[len(prefix):] not in members:
            raise ValueError(f"Missing attachment model {path}")
        out += fh4_model.string(path) + struct.pack("<H", bone)
    count = len(emitters)
    count_offset = len(out)
    out += struct.pack("<I", count)
    used, blocks, projections = {}, [], {}
    added, heads, projector_count = [], {}, 0
    removed_flares = 0

    def register(name, fields):
        if name not in used:
            body = b"".join(struct.pack("<BB", tag, len(value)) + value for tag, value in fields)
            body += bytes(-len(body) % 4)
            used[name] = len(blocks)
            blocks.append(struct.pack("<II", 8 + len(body), len(fields)) + body)
        return used[name]

    for index, (flags, attachment, position, name) in enumerate(emitters):
        if name not in presets:
            raise ValueError(f"Unresolved light preset: {name}")
        leaf = PurePosixPath(key(attachments[attachment][0])).stem
        if not overrides and (index in turn_flares or (
                name in ("amber_halogen", "led_amber") and flags in (0x47, 0x48)
                and (leaf in split_head or flags == 0x48 and leaf.startswith("fenderssidemarker")))):
            # The turn channel controls the lens and its bulb. These FM7
            # auxiliary glow presets fire with the FH4 running-light state.
            removed_flares += 1
            continue
        head = re.fullmatch(r"(?:headlight|glass)([lr])(?:hl)?_(.+)", leaf)
        mode = flags >> 16
        source_fields = presets[name]
        # An FM7 flag-13 projector is always on and carries its Motorsport throw settings.
        # Translate it to the same FH4 pair as the explicitly switched source projectors.
        legacy_projector = flags == 13
        is_front_projection = (head and (mode in (1, 2) or legacy_projector) and dict(source_fields).get(0) == b"\x01"
                               and dict(source_fields).get(11, b"").rstrip(b"\0"))
        if is_front_projection:
            if legacy_projector:
                mode = 2
            side = head[1]
            flag, fields = target.headlight_projectors[side, mode]
            color = dict(source_fields).get(2)
            fields = [(tag, color if tag == 2 and color else value) for tag, value in fields]
            original = dict(source_fields)[11].rstrip(b"\0").decode("ascii")
            projections[original] = dict(fields)[11].rstrip(b"\0").decode("ascii")
            preset = register((name, side, mode), fields)
            out += struct.pack("<III", preset, flag, attachment) + position
            heads.setdefault(attachment, {})[mode] = (name, side, color, position)
            projector_count += 1
            continue
        if name not in used:
            fields = []
            for tag, value in source_fields:
                if tag == 11 and len(value) > 1:
                    original = value.rstrip(b"\0").decode("ascii")
                    stem = key(original).rsplit(".", 1)[0]
                    candidates = [p for p in target.entries if p.startswith("game:/media/" + stem + ".")]
                    if not candidates:
                        # The exact FM7 throw texture is typically bundled under the alternate FH4
                        # swatchpre suffix. Empty projection leaves this light's cone and colour active.
                        projections[original] = None
                        value = b"\0"
                    else:
                        chosen, = candidates
                        value = ("/" + chosen.removeprefix("game:/media/").removesuffix(".swatchbin")
                                 + ".swatchpre").encode("ascii") + b"\0"
                        projections[original] = chosen
                fields.append((tag, value))
            register(name, fields)
        out += struct.pack("<III", used[name], flags, attachment) + position
    for attachment, modes in heads.items():
        if len(modes) == 2:
            continue
        existing, = modes
        name, side, color, position = modes[existing]
        mode = 3 - existing
        flag, fields = target.headlight_projectors[side, mode]
        fields = [(tag, color if tag == 2 and color else value) for tag, value in fields]
        added.append(struct.pack("<III", register((name, side, mode), fields), flag, attachment) + position)
    out += b"".join(added)
    struct.pack_into("<I", out, count_offset, count + len(added) - removed_flares)
    out += struct.pack("<I", len(overrides)) + b"".join(overrides)
    library = struct.pack("<4sIII", b"LDFB", 16 + sum(map(len, blocks)), 1, len(blocks)) + b"".join(blocks)
    return bytes(out), library, {"emitters": count + len(added) - removed_flares,
                                  "presets": list(dict.fromkeys(n[0] if isinstance(n, tuple) else n for n in used)),
                                  "native_front_projectors": projector_count, "added_projection_modes": len(added),
                                  "running_light_flares_removed": removed_flares,
                                  "projection_textures": projections,
                                  "lod_overrides": len(overrides)}
def draw_indices(data, geometry, offset, index_buffer):
    """Absolute vertex indices for a Mesh record after its material prefix."""
    wide, topology = struct.unpack_from("<BH", data, offset + 12)
    buffer, base, first, vertex, count, prim = struct.unpack_from("<6i", data, offset + 15)
    if topology != 4 or buffer != 0 or count != 3 * prim:
        raise ValueError("Unsupported FM7/FH4 indexed draw")
    if not count:
        return np.empty(0, dtype=np.int64)
    begin, length, stride = geometry.buffer_info(data, index_buffer)
    width = 4 if wide else 2
    start = base + first * width
    if not 0 <= start <= start + count * width <= length * stride:
        raise ValueError("FM7/FH4 draw outside index buffer")
    return np.frombuffer(data, f"<u{width}", count, begin + start).astype(np.int64) + vertex


def plate_surface(raw, transform, min_lod=1):
    """Read native rear-panel position and triangle ranges for the shared recess fitter."""
    _, geom = fh4.previous_readers()
    blobs = list(geom.blobs(raw))
    ib = next((b for b in blobs if b["tag"] == "IndB"), None)
    bones = skeleton_world(raw)
    draws = []
    for mesh, (views, bindings) in zip((b for b in blobs if b["tag"] == "Mesh"),
                                       buffer_views(raw, geom, 8), strict=True):
        at, size = mesh["offset"], mesh["size"]
        ident, bone, lod = struct.unpack_from("<h4xhH", raw, at + 2)
        bucket, = struct.unpack_from("<H", raw, at + 14)
        if ident < 0 or not lod & min_lod or not bucket & 3 or bucket & 4 or not 0 <= bone < len(bones):
            continue
        stream = next((views[b] for b in bindings if ("POSITION", 0) in views[b][0]), None)
        indices = draw_indices(raw, geom, at + 8, ib)
        if stream is None or not indices.size or stream[0]["POSITION", 0][0] != 13:
            continue
        offset = stream[0]["POSITION", 0][1]
        points = stream[1][:, offset:offset+6].copy().view("<i2") / 32767.
        scale = struct.unpack_from("<3f", raw, at + size - 32)
        center = struct.unpack_from("<3f", raw, at + size - 16)
        matrix = bones[bone][1] @ transform
        positions = (points * scale + center) @ matrix[:3, :3] + matrix[3, :3]
        draws.append(SimpleNamespace(positions=positions, indices=(indices-indices.min()).reshape(-1, 3),
                                     transparent=False, source_material="body", bone=bones[bone][0],
                                     bone_world=bones[bone][1] @ transform))
    return draws


def restore_road_plate(scene, members, cars):
    """Fill a missing factory plate binding using the fitted stock rear panel."""
    reader, _ = fh4.previous_readers()
    parsed = reader(scene)
    binding = parsed.scene()
    if any(re.search(r"[/\\]plate(?:us|eu)_.*\.modelbin$", value, re.I) for _, value in parsed.strings):
        return scene, {"generated": False, "reason": "source plate already present"}
    fixed = [model for part in binding["fixed"] for model in part["models"]]
    panels = [m for m in fixed if re.search(r"[/\\](trunk|body|bumperr)_a\.modelbin$", m["path"], re.I)]
    draws = []
    panel_hits = []
    for model in panels:
        path = key(model["path"]).split("/", 4)[-1]
        transform_at = model["path_offset"] + len(model["path"].encode("utf-8"))
        transform = np.asarray(struct.unpack_from("<16f", scene, transform_at)).reshape(4, 4)
        surface = plate_surface(members[path], transform, min_lod=2)
        draws.extend(surface)
        if surface:
            panel_hits.append((model, surface))
    payloads, receipt = fh4_plate.plate_models(cars, draws, require_recess=True)
    if not payloads:
        return scene, receipt
    point = np.asarray(receipt["recess_centre_m"])
    panel, _ = min(panel_hits, key=lambda entry: min(np.linalg.norm(d.positions-point, axis=1).min()
                                                     for d in entry[1]))
    part, = [entry for entry in binding["fixed"] if panel in entry["models"]]
    nearest = min(panel_hits[[m for m, _ in panel_hits].index(panel)][1],
                  key=lambda d: np.linalg.norm(d.positions - point, axis=1).min())
    carrier = None
    if nearest.bone not in ("root", "<root>") and os.environ.get("EXPANDED_GARAGE_PLATE_CARRIER") != "root":
        # The plate rides on the panel's own bone (owner: the Aztek plate stayed in place while its tailgate
        # opened in ForzaVista). Native plates are root-bound only on fixed bumpers.
        if np.allclose(nearest.bone_world[:3, :3], np.eye(3), atol=1e-3):
            panel_path = key(panel["path"]).split("/", 4)[-1]
            carrier = {"bone": nearest.bone, "translation_m": nearest.bone_world[3, :3].tolist(),
                       "panel_model": panel_path}
        else:
            receipt["carrier_skipped"] = f"{nearest.bone} is rotated at rest"
    donor_path = cars / f"{receipt['donor']}.zip"
    with ZipFile(donor_path) as archive:
        entries = {key(n): n for n in archive.namelist()}
        donor = archive.read(entries[receipt["donor"].casefold()+".carbin"])
        donor_reader = reader(donor)
        donor_scene = donor_reader.scene()
        donor_prefix = f"game:/media/cars/{receipt['donor'].casefold()}/"
        target_prefix = f"game:/media/cars/{binding['media_name'].casefold()}/"
        new = []
        for entry in donor_scene["fixed"]:
            for model in entry["models"]:
                rel = key(model["path"]).removeprefix(donor_prefix)
                if rel not in {key(name) for name in payloads}:
                    continue
                start, end = model["offset"], model["end"]
                node = donor[start:end]
                for offset, old in reversed(donor_reader.strings):
                    normalized = key(old)
                    if not start <= offset < end or not normalized.startswith(donor_prefix):
                        continue
                    rel = normalized.removeprefix(donor_prefix)
                    if rel.endswith(".swatchbin"):
                        members[rel] = archive.read(entries[rel])
                    updated = (target_prefix+rel).replace("/", "\\")
                    node = node[:offset-start-4] + fh4_model.string(updated) + node[offset-start+len(old):]
                new.append(node)
    if len(new) != len(payloads):
        raise ValueError("Native plate donor has an incomplete Carbin binding")
    count_at = part["count_offset"]
    stop = part["models"][-1]["end"]
    result = (scene[:count_at] + struct.pack("<I", len(part["models"])+len(new)) + scene[count_at+4:stop]
              + b"".join(new) + scene[stop:])
    reader(result).scene()
    payloads = {key(n): data for n, data in payloads.items()}
    if carrier:
        payloads = {n: carried_plate(data, members[carrier["panel_model"]], carrier) for n, data in payloads.items()}
        receipt["carrier"] = carrier
    members.update(payloads)
    return result, {**receipt, "parent_panel": panel["path"]}


def carried_plate(data, panel, carrier):
    """Rebind every plate mesh to the panel bone: the panel's Skel replaces the donor's, mesh centres and
    boxes move into that bone's frame (identity rotation at rest)."""
    from .fh4_plate import translate
    skel = next(c for c in chunks(panel) if c.name == "Skel")
    names = [name for name, _ in skeleton_world(panel)]
    bone = names.index(carrier["bone"])
    moved = translate(data, -np.asarray(carrier["translation_m"]), model_box=False)
    out = []
    for chunk in chunks(moved):
        if chunk.name == "Skel":
            chunk = skel
        elif chunk.name == "Mesh":
            body = bytearray(chunk.data)
            struct.pack_into("<h", body, 8, bone)
            chunk = fh4_model.Chunk(chunk.name, chunk.version, bytes(body), chunk.meta)
        out.append(chunk)
    return fh4_model.bundle(out)


def restore_plate_lights(members, plate, media, cars):
    """Copy the donor plate's own FH4 emitters to its translated lamp model."""
    from .research.extract_light_rig import read_lights

    leaf, = [key(n) for n in plate["models"] if "platelight" in key(n)]
    with ZipFile(cars / (plate["donor"] + ".zip")) as donor:
        names = {key(n): n for n in donor.namelist()}
        models, lights = read_lights(donor.read(names["lights.bin"]), allow_overrides=True)
        presets = read_light_preset_blocks(donor.read(names["lightpresets.bin"]))
    lamps = [light for light in lights if key(models[light["attachment"]][0]).endswith("/" + leaf)]
    bones = {models[light["attachment"]][1] for light in lamps}
    if len(bones) != 1:
        raise ValueError("No native root-bound plate emitters")
    bone, = bones
    carrier = plate.get("carrier")
    skeleton = skeleton_world(members[leaf])
    if carrier:
        bone = [name for name, _ in skeleton].index(carrier["bone"])
    elif not 0 <= bone < len(skeleton) or skeleton[bone][0] not in ("root", "<root>"):
        raise ValueError("No native root-bound plate emitters")
    path = f"game:/media/cars/{media.casefold()}/{leaf}".replace("/", "\\")
    data, library = members["lights.bin"], members["lightpresets.bin"]
    magic, version, count = struct.unpack_from("<3I", data)
    if (magic, version) != (0xdeadbeef, 1):
        raise ValueError("Expected FH4 lights v1")
    at = 12
    for _ in range(count):
        length, = struct.unpack_from("<I", data, at)
        at += 6 + length
    emitters, = struct.unpack_from("<I", data, at)
    end = at + 4 + emitters * 76
    source_count = len(read_light_preset_blocks(library))
    copied = {}
    extra_presets, extra_lights = bytearray(), bytearray()
    shift = np.asarray(plate["shift_m"]) - (np.asarray(carrier["translation_m"]) if carrier else 0.0)
    for lamp in lamps:
        ident = lamp["id"]
        if ident not in copied:
            copied[ident] = source_count + len(copied)
            fields = presets[ident]
            block = b"".join(struct.pack("<BB", tag, len(value)) + value for tag, value in fields)
            block += bytes(-len(block) % 4)
            extra_presets += struct.pack("<II", 8 + len(block), len(fields)) + block
        pos = (*(np.asarray(lamp["pos"][:3]) + shift), lamp["pos"][3])
        dpos = (*(np.asarray(lamp["dpos"][:3]) + shift), lamp["dpos"][3])
        extra_lights += struct.pack("<3I16f", copied[ident], lamp["flags"], count,
                                    *pos, *lamp["rot"], *dpos, *lamp["drot"])
    members["lights.bin"] = (data[:8] + struct.pack("<I", count+1) + data[12:at] + fh4_model.string(path)
                             + struct.pack("<HI", bone, emitters+len(lamps)) + data[at+4:end]
                             + extra_lights + data[end:])
    members["lightpresets.bin"] = (struct.pack("<4s3I", b"LDFB", len(library)+len(extra_presets), 1,
                                               source_count+len(copied)) + library[16:] + extra_presets)
    return len(lamps)


def buffer_views(data, geometry, prefix):
    """Return each unique mesh-bound stream slice with the exact VLay semantic extents."""
    entries = list(geometry.blobs(data))
    layouts = [x for x in entries if x["tag"] == "VLay"]
    buffers = {x["id"]: x for x in entries if x["tag"] == "VerB"}
    index_buffer = next((x for x in entries if x["tag"] == "IndB"), None)
    details = {}
    for mesh in (x for x in entries if x["tag"] == "Mesh"):
        offset = mesh["offset"] + prefix
        _, layout, count = struct.unpack_from("<Iii", data, offset + 43)
        indices = draw_indices(data, geometry, offset, index_buffer)
        first = int(indices.min()) if indices.size else 0
        vertices = int(indices.max()) - first + 1 if indices.size else 0
        streams = []
        for i in range(count):
            ident, slot, stride, start = struct.unpack_from("<4I", data, offset + 55 + 16 * i)
            start += first * stride
            token = layout, ident, slot, stride, start, vertices
            if token not in details:
                buffer = buffers.get(ident, buffers.get(None) if ident == 0xffffffff else None)
                if buffer is None:
                    raise ValueError(f"Missing VerB slot {slot} with ID {ident}")
                begin, size, actual_stride = geometry.buffer_info(data, buffer)
                if (actual_stride != stride or not stride or start % stride
                        or start + vertices * stride > size * stride):
                    raise ValueError(f"Vertex stream outside buffer: slot {slot}, {vertices} vertices")
                semantics = {(name, n): (fmt, at) for name, n, lane, fmt, at
                             in geometry.layout_elements(data, layouts[layout]) if lane == slot}
                block = np.frombuffer(data, "u1", vertices * stride, begin + start).reshape(vertices, stride)
                details[token] = semantics, block
            streams.append(token)
        yield details, tuple(streams)


def audit_streams(source, target):
    """Compare each original vertex position, normal, UV and relevant tangent against the FH4 layout."""
    _, geometry = fh4.previous_readers()
    widths = {10: 8, 13: 8, 24: 4, 28: 4, 31: 4, 34: 4, 35: 4, 36: 4, 37: 4, 41: 4}
    compared = set()
    lost = Counter()
    for (s, first), (t, after) in zip(buffer_views(source, geometry, 2), buffer_views(target, geometry, 8),
                                     strict=True):
        for a, b in zip(first, after, strict=True):
            if (a, b) in compared:
                continue
            compared.add((a, b))
            initial, vertices = s[a]
            final, converted = t[b]
            if len(vertices) != len(converted) or a[2] != b[2]:
                raise ValueError("Conversion changed vertex count or slot")
            for attr, (fmt, at) in initial.items():
                if attr not in final:
                    if attr == ("TANGENT", 2):
                        # FM7 maximal layout can carry this extra set, outside the FH4 profile.
                        lost["TANGENT2"] += 1
                        continue
                    raise ValueError(f"Lost source vertex semantic {attr}")
                new_fmt, out = final[attr]
                width = widths[fmt]
                if fmt != new_fmt or not np.array_equal(vertices[:, at:at + width], converted[:, out:out + width]):
                    raise ValueError(f"Converted vertex semantic changed: {attr}")
    return {"stream_pairs": len(compared), "semantics_dropped": dict(lost)}


def fm7_vertex_inputs(source, target, required_flags=None):
    """Complete the FH4 material input layouts, including non-primary draws.

    FM7 and FH4 use the same packed formats for surviving attributes. The FH4
    profiles observed on native painted and wheel meshes add UV4 and COLOR0;
    tangent-only glass profiles use UV3 and COLOR0. Position-only and the
    reduced untangent layouts retain their authored vertex declarations.
    """
    _, geometry = fh4.previous_readers()
    output = list(chunks(target))
    source_layouts = [i for i in geometry.blobs(source) if i["tag"] == "VLay"]
    target_layouts = [i for i in geometry.blobs(target) if i["tag"] == "VLay"]
    layouts, additions = {}, Counter()
    widths = {10: 8, 13: 8, 24: 4, 28: 4, 31: 4, 34: 4, 35: 4, 36: 4, 37: 4, 41: 4}
    color = ("COLOR", 0)
    known = {("TEXCOORD", i): (35, 46, 1 << i) for i in range(5)}
    known.update({("TANGENT", i): (24, 48, 1 << (5 + i)) for i in range(2)})
    known[color] = (28, 22, 0x400)
    for layout, (src, dst, chunk_index) in enumerate(zip(
            source_layouts, target_layouts, (i for i, c in enumerate(output) if c.name == "VLay"),
            strict=True)):
        old = {row[:2] for row in geometry.layout_elements(source, src) if row[2] == 1}
        fields = list(geometry.layout_elements(target, dst))
        current = {row[:2]: row[3:] for row in fields if row[2] == 1}
        if not current:
            continue
        mask = (required_flags or {}).get(layout, 0)
        required = {field: spec for field, spec in known.items() if mask & spec[2]}
        has_tangent = {("TANGENT", 0), ("TANGENT", 1)} & current.keys()
        if has_tangent and required_flags is None:
            required[color] = known[color]
        if {("TANGENT", 0), ("TANGENT", 1), ("TEXCOORD", 3)} <= current.keys():
            required["TEXCOORD", 4] = known["TEXCOORD", 4]
        if {("TANGENT", 1), ("TEXCOORD", 1), ("TEXCOORD", 2)} <= current.keys() and (
                "TANGENT", 0) not in current:
            required["TEXCOORD", 3] = known["TEXCOORD", 3]
        missing = required.keys() - current.keys()
        generated_color = color not in old and color in current.keys() | required.keys()
        if not missing and not generated_color:
            continue
        chunk = output[chunk_index]
        raw = chunk.data
        count, = struct.unpack_from("<H", raw)
        pos, names = 2, []
        for _ in range(count):
            length, = struct.unpack_from("<I", raw, pos)
            names.append(raw[pos + 4:pos + 4 + length])
            pos += 4 + length
        count, = struct.unpack_from("<H", raw, pos)
        start = pos + 2
        packed = start + count * 20
        flags, = struct.unpack_from("<I", raw, packed + 4 * count)
        if len(raw) != packed + 4 * count + 4:
            raise ValueError("Unexpected FH4 VLay trailer")
        rows = []
        for i, (name, index, slot, fmt, offset) in enumerate(fields):
            at = start + i * 20
            rows.append(((name, index), slot, fmt, offset, raw[at:at + 20],
                         raw[packed + i * 4:packed + (i + 1) * 4]))
        for name, index in sorted(missing):
            fmt, storage, bit = required[name, index]
            encoded = name.encode("ascii")
            if encoded not in names:
                names.append(encoded)
            descriptor = struct.pack("<4h3i", names.index(encoded), index, 1, 0, fmt, -1, 0)
            rows.append(((name, index), 1, fmt, None, descriptor, struct.pack("<I", storage)))
            flags |= bit
            additions[f"{name}{index}"] += 1
        if generated_color:
            additions["neutral_COLOR0"] += 1
        order = {"NORMAL": 0, "TEXCOORD": 1, "TANGENT": 2, "COLOR": 3}
        if missing:
            rows.sort(key=lambda item: (item[1], order.get(item[0][0], 4), item[0][1]))
            # A reordered slot must have append-aligned descriptors in the new order.
            rows = [(attr, slot, fmt, offset,
                     desc[:12] + struct.pack("<i", -1) + desc[16:] if slot == 1 else desc, storage)
                    for attr, slot, fmt, offset, desc, storage in rows]
        old_stride = sum(widths[fmt] for fmt, _ in current.values())
        new_stride = sum(widths[fmt] for _, slot, fmt, *_ in rows if slot == 1)
        mapping, offset = [], 0
        for attr, slot, fmt, at, *_ in rows:
            if slot == 1:
                size = widths[fmt]
                if attr == color and generated_color:
                    at = None
                elif at is None and attr[0] == "TANGENT":
                    at = next((old_at for (name, _), (_, old_at) in current.items() if name == "TANGENT"), None)
                mapping.append((offset, at, size, attr))
                offset += size
        converted = (struct.pack("<H", len(names)) +
                     b"".join(struct.pack("<I", len(n)) + n for n in names) +
                     struct.pack("<H", len(rows)) + b"".join(row[4] for row in rows) +
                     b"".join(row[5] for row in rows) + struct.pack("<I", flags))
        output[chunk_index] = fh4_model.Chunk(chunk.name, chunk.version, converted, chunk.meta)
        layouts[layout] = old_stride, new_stride, tuple(mapping)
    if not layouts:
        return target, {}

    bindings = defaultdict(set)
    for i, chunk in enumerate(output):
        if chunk.name != "Mesh":
            continue
        mesh = bytearray(chunk.data)
        layout, count = struct.unpack_from("<ii", mesh, 55)
        for j in range(count):
            at = 63 + 16 * j
            ident, slot, stride, offset = struct.unpack_from("<4I", mesh, at)
            conversion = layouts.get(layout) if slot == 1 else None
            bindings[ident].add(conversion)
            if conversion is not None:
                old_stride, new_stride, _ = conversion
                if stride != old_stride or offset % old_stride:
                    raise ValueError("Unexpected FM7 vertex stream alignment")
                struct.pack_into("<II", mesh, at + 8, new_stride, (offset // old_stride) * new_stride)
        if mesh != chunk.data:
            output[i] = fh4_model.Chunk(chunk.name, chunk.version, bytes(mesh), chunk.meta)
    for i, chunk in enumerate(output):
        if chunk.name != "VerB":
            continue
        ident = next((struct.unpack("<I", value)[0] for tag, _, value in chunk.meta if tag == "Id  "), 0xffffffff)
        conversions = bindings[ident]
        if not (conversions - {None}):
            continue
        if len(conversions) != 1:
            raise ValueError(f"Conflicting FH4 vertex layout requirements for buffer {ident}")
        old_stride, new_stride, mapping = next(iter(conversions))
        count, size, stride = struct.unpack_from("<IIH", chunk.data)
        if stride != old_stride or size != count * old_stride:
            raise ValueError("Unexpected FM7 vertex buffer stride")
        before = np.frombuffer(chunk.data, "u1", offset=16).reshape(count, old_stride)
        after = np.zeros((count, new_stride), dtype="u1")
        for offset, src, width, attr in mapping:
            if src is not None:
                after[:, offset:offset + width] = before[:, src:src + width]
            elif attr == color:
                after[:, offset:offset + width] = 255
        header = struct.pack("<IIH", count, after.nbytes, new_stride) + chunk.data[10:16]
        output[i] = fh4_model.Chunk(chunk.name, chunk.version, header + after.tobytes(), chunk.meta)
    return fh4_model.bundle(output), dict(additions)
