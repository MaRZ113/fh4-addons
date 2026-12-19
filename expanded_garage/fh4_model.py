"""Serialize FH4 Grub 1.1 rigid Modelbin and skeleton bundles from typed data."""

from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
import json
import os
import struct

import numpy as np


HEADER = struct.Struct("<IBBHIII")
BLOB = struct.Struct("<IBBHIIII")
METADATA = struct.Struct("<IHH")
UV_IDENTITY = (0.0, 1.0, 0.0, 1.0)
IDENTITY = tuple(float(i % 5 == 0) for i in range(16))


def tag(value):
    return int.from_bytes(value.encode("ascii"), "big")


def string(value):
    data = value.encode("utf-8")
    return struct.pack("<I", len(data)) + data


def metadata(name, data, version=0):
    return name, version, data


def name_meta(name):
    return metadata("Name", name.encode("ascii"))


def id_meta(number):
    return metadata("Id  ", struct.pack("<i", number))


def box_meta(low, high):
    return metadata("BBox", struct.pack("<6f", *low, *high))


@dataclass(frozen=True)
class Chunk:
    name: str
    version: tuple
    data: bytes
    meta: tuple = ()


def bundle(chunks):
    data = bytearray(HEADER.size + len(chunks) * BLOB.size)
    tables = []
    for chunk in chunks:
        data.extend(bytes(-len(data) % 4))
        start = len(data)
        tables.append(start)
        data.extend(bytes(len(chunk.meta) * METADATA.size))
        for i, (name, version, payload) in enumerate(chunk.meta):
            pos = start + i * METADATA.size
            METADATA.pack_into(data, pos, tag(name), (len(payload) << 4) | version, len(data) - pos)
            data.extend(payload)
    data.extend(bytes(-len(data) % 4))
    header_size = len(data)
    for i, (chunk, table) in enumerate(zip(chunks, tables, strict=True)):
        data.extend(bytes(-len(data) % 4))
        length = len(chunk.data)
        BLOB.pack_into(data, HEADER.size + i * BLOB.size, tag(chunk.name), *chunk.version,
                       len(chunk.meta), table, len(data), length, length)
        data.extend(chunk.data)
    data.extend(bytes(-len(data) % 4))
    HEADER.pack_into(data, 0, tag("Grub"), 1, 1, 0, header_size, len(data), len(chunks))
    return bytes(data)


@dataclass(frozen=True)
class Bone:
    name: str
    parent: int
    translation: tuple = (0.0, 0.0, 0.0)
    rotation: tuple = (0.0, 0.0, 0.0, 1.0)


def transform(translation, rotation):
    """Row-vector affine matrix in the model and Granny bind convention."""
    x, y, z, w = rotation
    if not np.isfinite(rotation).all() or not np.isclose(x*x+y*y+z*z+w*w, 1.0, atol=1e-6):
        raise ValueError("Rigid rotation quaternion must be normalized")
    return np.array(((1-2*(y*y+z*z), 2*(x*y+z*w), 2*(x*z-y*w), 0),
                     (2*(x*y-z*w), 1-2*(x*x+z*z), 2*(y*z+x*w), 0),
                     (2*(x*z+y*w), 2*(y*z-x*w), 1-2*(x*x+y*y), 0),
                     (*translation, 1)), dtype=np.float64)


def skeleton(bones):
    names = [b.name for b in bones]
    if len(set(names)) != len(names) or not bones or bones[0].parent != -1:
        raise ValueError("Invalid skeleton root or duplicate names")
    children = [[] for _ in bones]
    siblings = {}
    for i, bone in enumerate(bones[1:], start=1):
        if not 0 <= bone.parent < i:
            raise ValueError(f"Invalid parent of bone {bone.name}")
        group = children[bone.parent]
        if group:
            siblings[group[-1]] = i
        group.append(i)
    payload = bytearray(struct.pack("<H", len(bones)))
    for i, bone in enumerate(bones):
        payload.extend(string(bone.name))
        payload.extend(struct.pack("<3h16f", bone.parent, next(iter(children[i]), -1),
                                   siblings.get(i, -1), *transform(bone.translation, bone.rotation).flat))
    payload.extend(struct.pack("<I", 0))
    return Chunk("Skel", (1, 0), bytes(payload))


def stats(meshes, buffers, layouts, materials, lod_mask, low, high):
    body = struct.pack("<4H?bbxHBB", meshes, buffers, layouts, materials, bool(lod_mask),
                       5 if lod_mask else 0, -1 if lod_mask else 0, lod_mask, 1, 0)
    return Chunk("Modl", (1, 2), body, (box_meta(low, high),))


FLT_MAX = float(np.finfo(np.float32).max)


def rig_model(bones):
    # Native skeleton Modelbins carry the empty box sentinel (min=+FLT_MAX, max=-FLT_MAX).
    # EXPANDED_GARAGE_SKELETON_BOX=zero restores the pre-v1.4.6 zero box (bisection switch).
    if os.environ.get("EXPANDED_GARAGE_SKELETON_BOX") == "zero":
        return bundle([skeleton(bones), stats(0, 0, 0, 0, 0, (0.0,) * 3, (0.0,) * 3)])
    return bundle([skeleton(bones), stats(0, 0, 0, 0, 0, (FLT_MAX,) * 3, (-FLT_MAX,) * 3)])


def vertex_layout(index, position_only):
    semantics = ["POSITION", "NORMAL", "TEXCOORD", "TANGENT", "COLOR"][:1 if position_only else 5]
    fields = [(0, 0, 0, 13, 49)]
    if not position_only:
        fields += [(1, 0, 1, 37, 52)]
        fields += [(2, i, 1, 35, 46) for i in range(5)]
        fields += [(3, i, 1, 24, 48) for i in range(2)]
        fields += [(4, 0, 1, 28, 22)]
    payload = struct.pack("<H", len(semantics)) + b"".join(map(string, semantics))
    payload += struct.pack("<H", len(fields))
    payload += b"".join(struct.pack("<4h3i", semantic, i, slot, 0, fmt, -1, 0)
                        for semantic, i, slot, fmt, _ in fields)
    payload += struct.pack(f"<{len(fields) + 1}I", *(f[-1] for f in fields), 0 if position_only else 0x4FF)
    return Chunk("VLay", (1, 1), payload, (id_meta(index),))


@lru_cache(maxsize=1)
def native_parameters():
    """Donor MTPR blocks per shared library member (fh4-material-parameters-v1.json)."""
    record = json.loads(files(__package__).joinpath("fh4-material-parameters-v1.json").read_text(encoding="utf-8"))
    return {member: bytes.fromhex(item["mtpr"]) for member, item in record["parameters"].items()}


@lru_cache(maxsize=1)
def material_atst():
    record = json.loads(files(__package__).joinpath("fh4-material-atst-v1.json").read_text(encoding="utf-8"))
    return {k: bytes.fromhex(v["atst"]) for k, v in record["materials"].items()}


def atst(library_path, transparent=False):
    """MATI `ATST` bytes: [alpha-tested, translucent]. Native glass is 00 01 (gls_window 841 of 841);
    00 00 made translucent glass draw opaque black. Unknown materials follow the draw's transparency."""
    return material_atst().get(library_path.lower(), b"\0\1" if transparent else b"\0\0")


LAMP_MATERIAL = "exterior_lights/lights_smooth_ch1.materialbin"
# FM4 lamp technique -> (native light function, light colour). Functions from the roster's
# LightFunction values: 1 reverse, 69 tail+brake, 70 turn, 71 headlamp.
WARM_WHITE, RED, WHITE, AMBER = (0.94, 0.83, 0.66, 1.0), (1.0, 0.0086, 0.0012, 1.0), (1.0, 1.0, 1.0, 1.0), (1.0, 0.45, 0.0, 1.0)
XENON_WHITE = (0.86, 0.86, 1.0, 1.0)   # FH1's 2010-on xenon head lamp sprite colour (220, 220, 255)
LAMP_FUNCTIONS = {"head_light": (71, WARM_WHITE), "head_light_lod0": (71, WARM_WHITE),
                  "tail_light": (69, RED), "tail_light_lod0": (69, RED), "brake_light": (69, RED),
                  "reverse_light": (1, WHITE), "reverse_light_lod0": (1, WHITE), "turn_light": (70, AMBER),
                  "hidhead": (71, (1.0, 0.8, 0.8, 1.0)), "fogwhite": (71, WHITE),
                  "slinlorange": (70, AMBER), "slinrorange": (70, AMBER),
                  "indicator_left": (70, AMBER), "indicator_right": (70, AMBER),
                  "fullbeam": (71, WHITE), "oldhead": (71, WARM_WHITE),
                  "fogred": (69, RED), "taillightst": (69, RED),
                  "taillight2s": (69, RED), "numplate": (71, WHITE),
                  # FH1 lights techniques (phase 18 census). Functions: 15 DRL, 32 taillight, 72 marker.
                  "xenonhead": (71, XENON_WHITE), "head_light2": (71, WARM_WHITE),
                  "drlwhite": (15, WHITE), "drlwhiteswitch": (15, WHITE), "drlinlwhite": (15, WHITE), "drlinrwhite": (15, WHITE),
                  "drlorange": (15, AMBER), "drlinlorange": (15, AMBER), "drlinrorange": (15, AMBER),
                  "drlred": (32, RED), "slorange": (72, AMBER), "sidelightorange": (72, AMBER),
                  "linred": (69, RED), "rinred": (69, RED), "brinl": (69, RED), "brinr": (69, RED),
                  "brkreverse": (69, RED), "white_brake": (69, RED),
                  "lindtailside": (70, AMBER), "rindtailside": (70, AMBER),
                  "lindtailsideunique": (70, AMBER), "rindtailsideunique": (70, AMBER),
                  # Turn lamps split by side (fh4.split_turn_lamps): FH4 left 21, right 20, as native and FM7 lamps.
                  "turn_light_left": (21, AMBER), "turn_light_right": (20, AMBER)}
TURN_SIDES = {"left": "turn_light_left", "right": "turn_light_right"}
FH1_LAMP_FUNCTIONS = {"indicator_left": (21, AMBER), "indicator_right": (20, AMBER),
                      "lindtailside": (21, AMBER), "rindtailside": (20, AMBER),
                      "lindtailsideunique": (21, AMBER), "rindtailsideunique": (20, AMBER),
                      "taillightst": (32, RED), "fogred": (48, RED)}
# lights_smooth_ch1 (PC shader lighting_ch1simple): IsMetal (CB0[0][8].x) != 0 takes the specular colour from
# 0x938926b0 (CB0[0][1]) with zero diffuse; IsMetal == 0 takes the diffuse from 0x57c321a6 (CB0[0][0]) with a 0.04
# specular. The two were named the other way round: the diffuse red went to the unread field and the lamps drew
# the donor's 0.0015 grey (fix03 black Golf bowl, FH1 indicators; fh4-tail-lamp-research).
LAMP_DIFFUSE_COLOR = 0x57c321a6
LAMP_METAL_COLOR = 0x938926b0
LAMP_USE_METAL = 0x989b026f
FH1_AMBER_DIFFUSE = (0.25, 0.11, 0.027, 1.0)


@lru_cache(maxsize=1)
def lamp_donor():
    return json.loads(files(__package__).joinpath("fh4-lamp-parameters-v1.json").read_text(encoding="utf-8"))


def lamp_parameters(name, library_path, *, source_game=None):
    """Donor lit-reflector MTPR with the light function and colour of the FM4 lamp technique, or None.
    The donor's light map is switched off: FM4 lamp UVs address its own atlas, not the donor pattern."""
    from .fh4_material_contract import canonical
    technique = canonical(name)
    if library_path.lower() != LAMP_MATERIAL or technique not in LAMP_FUNCTIONS:
        return None
    from . import fh4_mtpr
    donor = lamp_donor()
    hashes = donor["hashes"]
    function, color = LAMP_FUNCTIONS[technique]
    if source_game == "fh1":
        function, color = FH1_LAMP_FUNCTIONS.get(technique, (function, color))
        # Diagnostic (review A, TZ3 rear side marker): EXPANDED_GARAGE_FH1_SIDE_MARKER_FUNCTION=70 leaves the FH1
        # `taillightst` marker unlit (70: no light function) to tell its emission from the tail lamps'.
        if technique == "taillightst" and os.environ.get("EXPANDED_GARAGE_FH1_SIDE_MARKER_FUNCTION"):
            function = int(os.environ["EXPANDED_GARAGE_FH1_SIDE_MARKER_FUNCTION"])
    values = {hashes["function"]: function, hashes["color"]: color, hashes["light_map"]: 0}
    if source_game == "fh1" and technique in {"indicator_left", "indicator_right"}:
        # The metal path has zero diffuse. Colour the existing signal surface in its diffuse path.
        values.update({LAMP_USE_METAL: 0, LAMP_DIFFUSE_COLOR: FH1_AMBER_DIFFUSE})
    return fh4_mtpr.patch(bytes.fromhex(donor["mtpr"]), values, tuple(donor["version"]))


def material(index, name, library_path, transparent=False, override=None):
    path = ("Game:\\Media\\cars\\_library\\materials\\" + library_path.replace("/", "\\")).encode("ascii")
    if len(path) >= 128:
        raise ValueError(f"Material path exceeds the supported one-byte length {library_path}")
    resource = Chunk("MATI", (1, 0), bytes([len(path)]) + path,
                     (name_meta(name), metadata("ATST", atst(library_path, transparent), 2)))
    lamp = lamp_parameters(name, library_path)
    if override is not None:
        parameters = Chunk("MTPR", tuple(override[0]), override[1])
    elif lamp is not None:
        parameters = Chunk("MTPR", tuple(lamp_donor()["version"]), lamp)
    else:
        parameters = Chunk("MTPR", (2, 0), native_parameters().get(library_path.lower(), bytes(13)))
    return Chunk("MatI", (1, 0), bundle([resource, parameters]), (name_meta(name), id_meta(index)))


def buffer(kind, index, data, stride, fmt):
    if len(data) % stride:
        raise ValueError("Invalid stream length")
    payload = struct.pack("<iiHBBi", len(data) // stride, len(data), stride, 1, 0, fmt) + data
    return Chunk(kind, (1, 0), payload, (id_meta(index),))


def lod_mask(lod):
    if not 0 <= lod <= 5:
        raise ValueError(f"Unsupported FH4 LOD {lod}")
    return 3 if lod == 0 else 2 << lod


def steps(positions, normals, uv, indices):
    """Accumulate UV tangents and define a stable basis for zero-area UVs."""
    a, b, c = indices.T
    e1, e2 = positions[b] - positions[a], positions[c] - positions[a]
    u1, u2 = uv[b] - uv[a], uv[c] - uv[a]
    determinant = u1[:, 0] * u2[:, 1] - u2[:, 0] * u1[:, 1]
    inv = np.divide(1, determinant, out=np.zeros_like(determinant), where=np.abs(determinant) > 1e-12)
    tangent = (e1 * u2[:, 1:2] - e2 * u1[:, 1:2]) * inv[:, None]
    bitangent = (e2 * u1[:, 0:1] - e1 * u2[:, 0:1]) * inv[:, None]
    t, bt = np.zeros_like(positions), np.zeros_like(positions)
    for corner in (a, b, c):
        np.add.at(t, corner, tangent)
        np.add.at(bt, corner, bitangent)
    t -= np.sum(t * normals, axis=1, keepdims=True) * normals
    lengths = np.linalg.norm(t, axis=1)
    zero = lengths < 1e-10
    t[zero] = np.cross(normals[zero], np.eye(3)[np.argmin(np.abs(normals[zero]), axis=1)])
    t /= np.linalg.norm(t, axis=1, keepdims=True)
    w = np.where(np.sum(np.cross(normals, t) * bt, axis=1) >= 0, 3, 0).astype("<u4")
    fields = np.rint(np.clip((t + 1) * 511.5, 0, 1023)).astype("<u4")
    return fields[:, 0] | fields[:, 1] << 10 | fields[:, 2] << 20 | w << 30


@dataclass(frozen=True)
class Draw:
    name: str
    lod: int
    source_material: str
    target_material: str
    transparent: bool
    positions: np.ndarray
    normals: np.ndarray
    uv0: np.ndarray
    uv1: np.ndarray
    indices: np.ndarray
    origin: dict
    uv2: object = None    # TEXCOORD2: the model's AO unwrap (fh4_part_ao.unwrap), None without an AO map
    color: object = None  # COLOR0 per vertex (N, 4) uint8 (fh4_dirt.vertex_colors); None: the material's median
    signal: object = None  # Signal of a turn lamp (fh4.split_turn_lamps), None for everything else


@dataclass(frozen=True)
class Signal:
    """What a turn-lamp draw is, apart from how it looks at rest."""
    side: str             # left, right
    function: int         # FH4 light function: 21 left, 20 right
    origin: str           # explicit: the source technique is a lamp; inferred: a reflector behind an amber lens
    rest_label: str       # source technique, material and transparency of the surface with the lamp off
    rest_target: str
    rest_transparent: bool


def pack_streams(draw):
    p, n, tri = draw.positions, draw.normals, draw.indices
    if len(p) == 0 or any(not np.isfinite(v).all() for v in (p, n, draw.uv0, draw.uv1)):
        raise ValueError(f"Missing or nonfinite geometry {draw.name}")
    if len(tri) == 0 or tri.min() < 0 or tri.max() >= len(p):
        raise ValueError(f"Invalid triangle indices {draw.name}")
    lengths = np.linalg.norm(n, axis=1, keepdims=True)
    if np.any(lengths < 1e-12):
        raise ValueError(f"Zero normal in {draw.name}")
    n = n / lengths
    lo, hi = p.min(axis=0), p.max(axis=0)
    center, scale = (hi + lo) * 0.5, (hi - lo) * 0.5
    scale[scale < 1e-8] = 1
    packed_positions = np.empty((len(p), 4), dtype="<i2")
    packed_positions[:, :3] = np.rint(np.clip((p - center) / scale, -1, 1) * 32767)
    packed_positions[:, 3] = np.rint(np.clip(n[:, 0], -1, 1) * 32767)
    if not np.allclose(packed_positions[:, :3] / 32767 * scale + center, p,
                       rtol=0, atol=max(scale) / 32767 + 1e-6):
        raise ValueError(f"Position encoding exceeds quantization for {draw.name}")
    attrs = np.zeros((len(p), 36), dtype=np.uint8)
    attrs[:, 0:4] = np.rint(np.clip(n[:, 1:], -1, 1) * 32767).astype("<i2").view(np.uint8)
    transforms = []
    # Only glass and lamp shaders read pane masks through TEXCOORD2-3. Other see-through draws (stickers, stripes,
    # race liveries, mesh grilles) are paint-side surfaces whose TEXCOORD2 is the AO ramp; with the pane layout
    # the ramp read a planar 0..1 coordinate, so a logo or grille came out black on one side of the car and
    # white on the other (Gumpert, Prius, owner). EXPANDED_GARAGE_DECAL_AO=off: every transparent draw as a pane.
    # specificuse/ (wheel_blur, wheel_blurlip) reads the pane layout too: as a decal the blur disc drew opaque
    # white over every rim at rest (all cars, owner, fleet-ao-02).
    see_through = draw.target_material.casefold().startswith(
        ("exterior_glass/", "interior_glass/", "exterior_litglass/", "exterior_lights/", "specificuse/"))
    # Lamp lenses (the native lamp families or the FM4 lens techniques detail_glass_*, lights_glass*, which bind
    # to exterior_glass/gls_clear and gls_colored) read TEXCOORD2 as shading too: native lenses hold one AO texel
    # there (0.031, 0.028) or a small window, never the 0..1 pane. As panes the M3 GTR trunk inserts lit dark on
    # the left and bright on the right, and mirrored the left lamp lit unevenly (owner). They take the AO ramp.
    lens = ((draw.target_material.casefold().startswith(("exterior_lights/", "exterior_litglass/"))
             or draw.source_material.casefold().startswith(("detail_glass", "lights_glass"))
             # FM4 "glass" is always a lamp cover (glassLHL/LTL, headlight, taillight, bumper fog, trunk inserts:
             # the M3 GTR insert cover still lit one side); windows are "window".
             or draw.source_material.casefold() == "glass")
            and os.environ.get("EXPANDED_GARAGE_LENS_AO") != "off")
    decal = ((draw.transparent and not see_through) or lens) and os.environ.get("EXPANDED_GARAGE_DECAL_AO") != "off"
    glass = (draw.transparent and not decal) or (glass_family(draw.target_material) and not lens)
    # Glass keeps the pre-visual-29 layout: FM4's UV1 (or the planar pane) and TANGENT1 = TANGENT0.
    source_detail = os.environ.get("EXPANDED_GARAGE_DETAIL_UV") == "source" or glass or decal
    detail = draw.uv1 if source_detail else detail_uv(p, n, draw.uv1, draw.target_material)
    channels = [draw.uv0, detail]
    if draw.target_material.casefold().startswith("brakes/rotor_"):
        # Native rotor shader samples RotorGlow through TEXCOORD3, independently of livery settings.
        channels = [draw.uv0, draw.uv1, draw.uv2 if draw.uv2 is not None else np.zeros_like(draw.uv0), draw.uv0]
    elif glass:
        # Glass-family shaders (also the opaque blackglass frit) read wiper/dirt masks through TEXCOORD2-3:
        # the pane in 0..1 and a small atlas window. The livery atlas there smeared dirt over the frit and
        # made it look matte (owner, visual-35).
        channels = [draw.uv0, *glass_channels(p, draw.uv1, tri)]
        if (draw.target_material.casefold() == GAUGE_COVER
                and os.environ.get("EXPANDED_GARAGE_GAUGE_GLASS_UV") != "pane"):
            # Native gauge covers (ACU_RSXTypeS_02 glassGaugePod: TEXCOORD2 only, 0.52-0.62 x 0.39-0.42) keep the
            # glass masks' coordinates in a small window. Spread over 0..1, the whole dirt/drop mask showed on the
            # small cover as a smeared texture over the dials (owner, visual-52).
            unit = (channels[2] - 0.03) / 0.94
            channels[2] = GAUGE_COVER_WINDOW[0] + unit * GAUGE_COVER_WINDOW[1]
    elif os.environ.get("EXPANDED_GARAGE_LIVERY_UV") != "off":
        # Native TEXCOORD3 is the livery/dirt atlas (left and right doors apart, matching LiveryMasks and
        # Textures/Damage). FM4's UV0 on paint is that atlas (92% of side triangles inside their FM4 mask).
        ao_uv = draw.uv2 if draw.uv2 is not None else np.zeros_like(draw.uv0)
        if lens and draw.uv2 is None:
            # The ramp's column 0 is full occlusion: a lens without vertex AO reads the white end (native lenses
            # hold one constant texel).
            ao_uv = np.column_stack((np.full(len(draw.uv0), 255.5 / 256), np.full(len(draw.uv0), 0.5)))
        channels = [draw.uv0, detail, ao_uv, draw.uv0]
    for i, uv in enumerate(channels):
        uv_min, uv_max = uv.min(axis=0), uv.max(axis=0)
        span = np.where(uv_max - uv_min < 1e-8, 1, uv_max - uv_min)
        encoding = np.rint(np.clip((uv - uv_min) / span, 0, 1) * 65535)
        attrs[:, 4 + 4*i:8 + 4*i] = np.ascontiguousarray(encoding.astype("<u2")).view(np.uint8)
        transforms.append((uv_min[0], span[0], uv_min[1], span[1]))
    tangent = steps(p, n, draw.uv0, tri).reshape(-1, 1).view(np.uint8)
    attrs[:, 24:28] = tangent
    # Native TANGENTn follows TEXCOORDn (layouts without TEXCOORD0 carry only TANGENT1).
    attrs[:, 28:32] = tangent if source_detail else steps(p, n, channels[1], tri).reshape(-1, 1).view(np.uint8)
    # Native exterior COLOR0 varies per vertex: the carpaint weather block reads G as accumulated dirt and
    # R as exposure (fh4_dirt.vertex_colors). One median per material spread speckles evenly (owner, visual-42).
    if draw.color is not None and len(draw.color) == len(p):
        attrs[:, 32:36] = draw.color
    else:
        attrs[:, 32:36] = vertex_color(draw.target_material)
    transforms += [UV_IDENTITY] * (5 - len(transforms))
    return packed_positions.tobytes(), attrs.tobytes(), transforms, lo, hi, scale, center


# Translucent materials that still cast shadows: the native blackGlass frit has bucket-9 shadow twins.
SHADOW_FRITS = {"specificuse/blackglass.materialbin"}


def glass_family(material):
    material = material.casefold()
    return material.startswith(("exterior_glass/", "interior_glass/")) or material == "specificuse/blackglass.materialbin"


GLASS_DETAIL_DENSITY = 1.5
PROJECTION_AXES = {0: (2, 1), 1: (0, 2), 2: (0, 1)}


@lru_cache(maxsize=1)
def detail_densities():
    return json.loads(files(__package__).joinpath("fh4-detail-uv-density-v1.json").read_text(encoding="utf-8"))


def uv_density(positions, uv):
    """Largest UV extent per largest position extent (the measure of research/extract_detail_density.py)."""
    size = float(np.ptp(positions, axis=0).max())
    return float(np.ptp(uv, axis=0).max()) / size if size > 1e-6 else 0.0


TRIM_NORMAL_LIMIT = 10.0   # degrees


def geometric_normals(positions, normals, indices, limit=TRIM_NORMAL_LIMIT):
    """Vertex normals where FM4's disagree with the draw's own surface by more than `limit` degrees.

    FM4 smooths trim normals toward neighbouring geometry (window frames, the pillar edge): on the SX4
    plastic2 pillar the vertex normals sit 14 deg (median) to 30 deg (p90) off their faces, and long
    triangles spread that tilt over flat areas as lighter polygons (owner, visual-31). The replacement is
    the area-weighted mean of the faces sharing the vertex inside this draw; agreeing normals are kept."""
    tri = indices.reshape(-1, 3)
    face = np.cross(positions[tri[:, 1]] - positions[tri[:, 0]], positions[tri[:, 2]] - positions[tri[:, 0]])
    summed = np.zeros_like(positions, dtype=np.float64)
    for corner in range(3):
        np.add.at(summed, tri[:, corner], face)
    length = np.linalg.norm(summed, axis=1, keepdims=True)
    valid = length[:, 0] > 1e-12
    geometric = np.where(valid[:, None], summed / np.where(valid[:, None], length, 1), 0)
    unit = normals / np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-12)
    # Orientation follows the source normal (some FM4 trims wind the other way).
    sign = np.where(np.sum(geometric * unit, axis=1, keepdims=True) < 0, -1.0, 1.0)
    geometric *= sign
    angle = np.degrees(np.arccos(np.clip(np.sum(geometric * unit, axis=1), -1, 1)))
    replace_rows = valid & (angle > limit)
    out = normals.copy()
    out[replace_rows] = geometric[replace_rows].astype(normals.dtype)
    return out, int(replace_rows.sum())


def detail_density(material):
    record = detail_densities()
    return record["materials"].get(material.lower(), record["default"])


def projected_detail(positions, normals, uv0, indices, material):
    """(positions, normals, uv0, indices, uv1) with TEXCOORD1 as a per-triangle axis projection.

    Native TEXCOORD1 is a near-isotropic metric unwrap the detail layers (paint flakes, grain, dirt, normal
    detail) tile over, at a per-material density (fh4-detail-uv-density-v1.json: carpaint ~3 units/m,
    chrome ~2.5, leather ~5). FM4's second UV is 6-20x denser, LOD0 only, and 4-10x anisotropic on side
    panels (stretched door flakes, owner visual-29). Each triangle is projected on the plane of its
    dominant face axis in world metres x density; vertices shared by triangles with different axes are
    duplicated so no triangle blends two projections. Normals are kept, so lighting has no seams."""
    tri = indices.reshape(-1, 3)
    face = np.cross(positions[tri[:, 1]] - positions[tri[:, 0]], positions[tri[:, 2]] - positions[tri[:, 0]])
    axis = np.argmax(np.abs(face), axis=1)
    keys = tri * 3 + axis[:, None]
    unique, inverse = np.unique(keys.ravel(), return_inverse=True)
    vertex, vertex_axis = unique // 3, unique % 3
    p, n, u0 = positions[vertex], normals[vertex], uv0[vertex]
    projected = np.empty((len(vertex), 2), dtype=np.float64)
    for dominant, (u, v) in PROJECTION_AXES.items():
        rows = vertex_axis == dominant
        projected[rows] = p[rows][:, (u, v)]
    return p, n, u0, inverse.reshape(-1, 3), projected * detail_density(material)


def detail_uv(positions, normals, uv1, material):
    """TEXCOORD1 for pack_streams: the projected channel from projected_detail() when the draw has one,
    otherwise a per-vertex projection on the dominant normal axis (generated helper geometry)."""
    if np.ptp(uv1, axis=0).max() > 1e-6:
        return uv1
    axis = np.argmax(np.abs(normals), axis=1)
    projected = np.empty((len(positions), 2), dtype=np.float64)
    for dominant, (u, v) in PROJECTION_AXES.items():
        rows = axis == dominant
        projected[rows] = positions[rows][:, (u, v)]
    return projected * detail_density(material)


GAUGE_COVER = "interior_glass/gls_clear.materialbin"
GAUGE_COVER_WINDOW = (np.array([0.52, 0.39]), np.array([0.10, 0.03]))


def uv_density(positions, uv, indices):
    """UV units per metre: sqrt(total UV area / total surface area) over the draw's triangles."""
    p, t = positions[indices], uv[indices]
    surface = np.linalg.norm(np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]), axis=1).sum()
    area = np.abs((t[:, 1, 0] - t[:, 0, 0]) * (t[:, 2, 1] - t[:, 0, 1])
                  - (t[:, 2, 0] - t[:, 0, 0]) * (t[:, 1, 1] - t[:, 0, 1])).sum()
    return float(np.sqrt(area / surface)) if surface > 1e-12 else 0.0


# A glass UV1 whose local stretch (ratio of the singular values of the UV derivative per face, area-weighted median)
# passes this is not a usable detail unwrap: AUD_TT_07 glassF median 6.6, p95 20.5, max 43 (frost and cracks ran in
# streaks across the windscreen; owner, review A); the fleet's other panes 1.0-1.2.
GLASS_UV1_STRETCH = 3.0


def uv_stretch(positions, uv, indices):
    """Area-weighted median of the per-face anisotropy of `uv` over `positions` (1 = conformal)."""
    p = np.asarray(positions, np.float64)[indices]
    t = np.asarray(uv, np.float64)[indices]
    e = p[:, 1:] - p[:, :1]
    normal = np.cross(e[:, 0], e[:, 1])
    area = np.linalg.norm(normal, axis=1)
    good = area > 1e-10
    if not good.any():
        return 1.0
    # A 2D frame per face, then the 2x2 Jacobian from that frame to UV.
    x = e[good, 0] / np.linalg.norm(e[good, 0], axis=1, keepdims=True)
    y = np.cross(normal[good] / area[good, None], x)
    local = np.stack([np.einsum("nkc,nc->nk", e[good], x), np.einsum("nkc,nc->nk", e[good], y)], axis=2)
    duv = t[good, 1:] - t[good, :1]
    jac = np.linalg.solve(local, duv)
    sv = np.linalg.svd(jac, compute_uv=False)
    ratio = sv[:, 0] / np.maximum(sv[:, 1], 1e-12)
    order = np.argsort(ratio)
    weight = np.cumsum(area[good][order])
    return float(ratio[order][np.searchsorted(weight, weight[-1] / 2)])


def principal_detail(positions):
    """TEXCOORD1 as the pane projected on its two principal axes, GLASS_DETAIL_DENSITY units per metre. Each axis
    points to the vehicle's positive side of its largest component, so both camera copies and every LOD of one pane
    get the same orientation; the origin is the projected minimum."""
    p = np.asarray(positions, np.float64)
    centre = p.mean(axis=0)
    axes = np.linalg.svd(p - centre, full_matrices=False)[2][:2]
    axes *= np.sign(axes[np.arange(2), np.argmax(np.abs(axes), axis=1)])[:, None]
    planar = p @ axes.T
    return (planar - planar.min(axis=0)) * GLASS_DETAIL_DENSITY


def glass_channels(positions, uv1, indices=None):
    """TEXCOORD1-3 for translucent panes and lenses. Native glass fills them (ACU_RSXTypeS_02 windscreen:
    TEXCOORD1 a metric-scale unwrap 2.0 x 2.7 units across the pane, TEXCOORD2 the pane in 0..1,
    TEXCOORD3 a small atlas window); the car_windsheild and car_window shaders sample their shatter,
    wiper and dirt masks through them. FM4 glass carries no second UV, so project the pane on its two
    widest axes."""
    span = positions.max(axis=0) - positions.min(axis=0)
    axes = np.argsort(span)[::-1][:2]
    planar = positions[:, axes] - positions[:, axes].min(axis=0)
    unit = planar / np.where(span[axes] < 1e-6, 1, span[axes])
    if np.ptp(uv1, axis=0).max() > 1e-6:    # uv1: detail_uv()
        detail = uv1
        # RUF CTR2 glass UV1 runs at 9-18 units/m (native gls_window 2.0, planar 1.5): cracks, frost and
        # snow tiled 6-12x too fine on the windscreen (owner). Keep the layout, rescale to the planar density.
        if os.environ.get("EXPANDED_GARAGE_GLASS_UV1") != "source" and indices is not None and len(indices):
            density = uv_density(positions, uv1, indices)
            if density > 2 * GLASS_DETAIL_DENSITY:
                detail = (uv1 - uv1.min(axis=0)) * (GLASS_DETAIL_DENSITY / density)
            # A stretched unwrap is replaced by the pane's principal projection (EXPANDED_GARAGE_GLASS_UV1=stretched
            # keeps it).
            if (os.environ.get("EXPANDED_GARAGE_GLASS_UV1") != "stretched"
                    and uv_stretch(positions, uv1, indices) > GLASS_UV1_STRETCH):
                detail = principal_detail(positions)
    else:
        detail = planar * GLASS_DETAIL_DENSITY
    return [detail, 0.03 + unit * 0.94, 0.3 + unit * 0.2]


@lru_cache(maxsize=1)
def vertex_colors():
    record = json.loads(files(__package__).joinpath("fh4-vertex-colors-v1.json").read_text(encoding="utf-8"))
    return {name: bytes(entry["rgba"]) for name, entry in record["materials"].items()}


def vertex_color(material):
    """COLOR0 for a material: the roster median per channel (research/extract_vertex_colors.py).
    Glass, lenses, paint and chrome carry about (80-120, 0, 0, 255); white is native only on rotors,
    wheel materials and a few interior trims."""
    return np.frombuffer(vertex_colors().get(material.lower(), bytes((255, 255, 255, 255))), dtype=np.uint8)


@lru_cache(maxsize=1)
def render_buckets():
    record = json.loads(files(__package__).joinpath("fh4-render-buckets-v1.json").read_text(encoding="utf-8"))
    return {name: entry for name, entry in record["materials"].items()}


# Translucent layers inside a lamp housing, under its cover glass (fh4.joined_lamp_glass): in the lamp-lens bucket
# (60) FH4 ordered them against the cover by distance and the inner lens came and went with the camera angle, also
# within one model (owner: FM3 Cayman, 550 GTS). They take the window-glass bucket (28), drawn in its own pass
# before the lamp lenses. EXPANDED_GARAGE_INNER_LENS_BUCKET=60: the lamp bucket as before.
INNER_LENS = "|inner_lens"
INNER_LENS_BUCKET = int(os.environ.get("EXPANDED_GARAGE_INNER_LENS_BUCKET", "28"))


def render_bucket(material, transparent):
    """Render bucket of a mesh. The roster binds it to the material (research/extract_render_buckets.py):
    window glass 28, lamp lenses and bulbs 60, wheel blur 28, opaque 17, with 56 as the alpha-tested
    variant some trims also use. Native meshes never use 4."""
    entry = render_buckets().get(material.lower())
    if entry is None:
        return 28 if transparent else 17
    if transparent:
        return entry["translucent"]
    return 17 if "17" in entry["counts"] else max((n, int(b)) for b, n in entry["counts"].items())[1]


def mesh(draw, mat_id, bone, index_start, position_offset, vb_id, transforms, low, high, scale, center, shadow,
         lod_fields=None, role=0, weather=False):
    if shadow:
        material_id, layout, bucket = -1, 1, 9
    else:
        material_id, layout, bucket = mat_id, 0, render_bucket(draw.target_material, draw.transparent)
        if draw.transparent and draw.name.endswith(INNER_LENS):
            bucket = INNER_LENS_BUCKET
    num_indices = draw.indices.size
    # Native meshes record their LOD index next to the mask (0b11 -> 0, 0b100 -> 1, ...).
    mask, low_lod = lod_fields if lod_fields else (lod_mask(draw.lod), draw.lod)
    # Bytes 18-19: native exterior meshes carry 01 01 on LOD masks 3..32 (shadows too) and 00 00 on the
    # last LOD (mask 64); byte 18 is otherwise the wheel sizing role.
    # `weather` is (byte 18, byte 19) for exterior meshes, None for 00 00. Native 01 01 skewed whole panels on impact
    # (fleet-ao-11), and so did 00 01 (fleet-ao-14); the BMW M3 GTR lamp disc did not change with either.
    b18, b19 = weather if weather and not role and mask != 64 else (role, 0)
    # The byte after the LOD index is the last LOD the mesh is drawn at: native LOD0 meshes (mask 3) 255, every
    # LODn mesh n itself (FOR_FiestaST_14, NIS_GTR_17, HOL_530_MalooFD_16: all of them). With 255 on our LOD1-5
    # the Forzavista/showroom view drew them together with LOD0: the HON_HPDRallyFit_10 rear-window sponsor
    # sticker showed twice, its LOD1 copy from the far atlas (owner, 2026-12-13). EXPANDED_GARAGE_LOD_RANGE=open.
    top = (low_lod if 1 <= low_lod <= 5 and os.environ.get("EXPANDED_GARAGE_LOD_RANGE") != "open" else 255)
    fields = struct.pack("<5hHBBH5BH", -1, material_id, -1, -1, bone, mask,
                         low_lod, top, bucket, 0, 0, b18, b19, 1, 4)
    fields += struct.pack("<6ifIii", 0, 0, index_start, 0, num_indices, num_indices // 3,
                          len(draw.positions) / (num_indices // 3), len(draw.positions), layout,
                          1 if shadow else 2)
    fields += struct.pack("<iIII", -1, 0, 8, position_offset)
    if not shadow:
        fields += struct.pack("<iIII", vb_id, 1, 36, 0)
    # First field: the MBuf id of the morph targets (same id as the attribute stream), -1 without morphs.
    # Native wheel meshes and their shadows both point at it.
    fields += struct.pack("<3iI", vb_id if role else -1, -1, 0, 0)
    fields += struct.pack("<28f", *(x for transform in transforms for x in transform),
                          *scale, 1.0, *center, 0.0)
    return Chunk("Mesh", (1, 9), fields, (name_meta("Shadow" if shadow else draw.name), box_meta(low, high)))


PAINT = "exterior_misc/carpaint.materialbin"


FAR_MATI = "_lod15"   # fh4_source_atlas.FAR


def material_key(draw):
    """Native models bind every painted surface to one MatI named `carpaint`."""
    # EXPANDED_GARAGE_PAINT_MATI=source keeps one MatI per source name (bisection switch).
    if draw.target_material.lower() == PAINT and os.environ.get("EXPANDED_GARAGE_PAINT_MATI") != "source":
        return ("carpaint", draw.target_material)
    if draw.target_material.lower() == LAMP_MATERIAL and draw.source_material.casefold() in LAMP_FUNCTIONS:
        return (draw.source_material.casefold(), draw.target_material)
    return (draw.source_material, draw.target_material)


# Mesh header byte 11 on native stock wheels (sampled over 79 cars): 2 on wheel_* meshes and their
# shadows (4198), 1 on blurRim/blurLip (964). The game sizes only those meshes to the rim in the GameDB;
# with 0 the normalised rim drew at its raw 0.14 m radius.
WHEEL_MESH, WHEEL_BLUR = 2, 1

# Native stock wheel morph targets (MBuf per attribute stream, half4 entries, ACU_RSXTypeS_02 wheel):
#   width: X of the barrel beyond the face (x >= 0.1) moves by -0.9 at full weight;
#   radius: Y and Z grow by 1.318 at full weight; normal deltas follow the stretch (YZ x 2.318).
# wheel_* meshes store [width pos, radius pos, width normal, radius normal]; blur meshes store
# [radius pos, radius normal]. The game drives the weights from the rim size in the GameDB.
WHEEL_RADIUS_MORPH = 1.318
WHEEL_WIDTH_MORPH = -0.9
WHEEL_FACE_DEPTH = 0.1
WHEEL_RIM_RADIUS = 0.14          # normalised lip radius (fh4_wheel_model.RIM_RADIUS)
WHEEL_BARREL_SHARE = (0.85, 0.95)  # share of the lip radius over which geometry turns from hub to barrel


def wheel_barrel(positions):
    """Per vertex 0..1: how much of the vertex is barrel (stretched to the rim width) rather than spokes and hub
    (kept in metres at any depth). Deep-dish race rims mount the spokes 0.12-0.18 m behind the face (AUD_3_R18TDI_11);
    stretched as barrel to the 360 mm tyre they slid inboard of the metric brakes and the rotor showed in front of
    them (owner, fix-09). EXPANDED_GARAGE_WHEEL_HUB=barrel: every vertex past the face zone is barrel, as before."""
    if os.environ.get("EXPANDED_GARAGE_WHEEL_HUB") == "barrel":
        return np.ones(len(positions))
    lo, hi = WHEEL_BARREL_SHARE
    share = np.hypot(positions[:, 1], positions[:, 2]) / WHEEL_RIM_RADIUS
    return np.clip((share - lo) / (hi - lo), 0.0, 1.0)


def width_share(barrel, scale):
    """Share of the full width pull (back to the face zone) for vertices stored stretched by 1 + (scale - 1) * barrel.
    A vertex `barrel` of the way from hub to barrel must land `barrel` of the way from its metric depth to where
    a full barrel vertex would go: scale * barrel / (1 + (scale - 1) * barrel) of its stored depth. The plain
    `barrel` weight (fix10) left half-barrel vertices at ~2.5x their depth on an 8x stretch: an untextured ring
    reaching 0.5-0.9 m into the car (owner: VW_GolfGTi_06, POR_CaymanS_06). Without a scale: `barrel`."""
    if scale is None or os.environ.get("EXPANDED_GARAGE_WHEEL_WIDTH_SHARE") == "barrel":
        return barrel
    return scale * barrel / (1.0 + (scale - 1.0) * barrel)


def wheel_morph(draw, role):
    p = draw.positions.astype(np.float64)
    n = draw.normals.astype(np.float64)
    n = n / np.linalg.norm(n, axis=1, keepdims=True)
    count = len(p)
    radius_pos = np.zeros((count, 4))
    radius_pos[:, 1:3] = p[:, 1:3] * WHEEL_RADIUS_MORPH
    stretched = n / np.array([1.0, 1.0 + WHEEL_RADIUS_MORPH, 1.0 + WHEEL_RADIUS_MORPH])
    stretched /= np.linalg.norm(stretched, axis=1, keepdims=True)
    radius_normal = np.zeros((count, 4))
    radius_normal[:, :3] = stretched - n
    if role == WHEEL_BLUR:
        entries = [radius_pos, radius_normal]
    else:
        width_pos = np.zeros((count, 4))
        width_pos[:, 0] = WHEEL_WIDTH_MORPH * np.clip((p[:, 0] - WHEEL_FACE_DEPTH) / (1 - WHEEL_FACE_DEPTH), 0, 1) * (
            width_share(wheel_barrel(p), (draw.origin or {}).get("barrel_scale")))
        width_pos[:, 3] = 1.0
        width_normal = np.zeros((count, 4))
        width_normal[:, 3] = 1.0
        entries = [width_pos, radius_pos, width_normal, radius_normal]
    data = np.concatenate(entries, axis=1).astype("<f2")
    return len(entries), data.tobytes()


def morph_buffer(index, count, entries, data):
    stride = 8 * entries
    if len(data) != count * stride:
        raise ValueError("Invalid morph stream length")
    payload = struct.pack("<iiHBBi", count, len(data), stride, entries, 0, 10) + data
    return Chunk("MBuf", (1, 0), payload, (id_meta(index),))


def assemble(draws, bones, bone=1, shadows=True, fill_near=False, wheel=False, parameters=None, weather=False):
    """`fill_near` also draws the finest available LOD on the nearer LODs the source lacks.
    `wheel` marks the meshes of a native normalised stock wheel."""
    if not draws or not 0 <= bone < len(bones):
        raise ValueError("Modelbin needs a draw and a valid rigid bone")
    finest = min(d.lod for d in draws)
    near = 0
    for level in range(finest if fill_near else 0):
        near |= lod_mask(level)
    weights = ("weight[0]", "weight[1]") if wheel else ("weight[0]",)
    chunks = [skeleton(bones), Chunk("Mrph", (0, 0), struct.pack("<H", len(weights)) + b"".join(map(string, weights)))]
    # `parameters`: {(source name, library member): (MTPR version, bytes)} for car-owned texture slots.
    overrides = parameters or {}

    def keyed(draw):
        # FM4 LOD1-5 models read the far atlases (nodamage.xds, lights.xds, wheel.xds): their own MatI.
        key = material_key(draw)
        if (key[1].lower() == LAMP_MATERIAL and key not in overrides
                and os.environ.get("EXPANDED_GARAGE_LAMP_CANONICAL") != "off"):
            # Lamp variants share their technique's block: VW_GolfGTi_06 LOD1-5 `tail_light_on` (canonical
            # tail_light) kept the donor light_32_lite glow and no tail-lamp colour (fh4-tail-lamp-research).
            from .fh4_material_contract import canonical
            base = (canonical(key[0]), key[1])
            if base in overrides or (base[0] + FAR_MATI, key[1]) in overrides:
                key = base
        far = (key[0] + FAR_MATI, key[1])
        return far if draw.lod >= 1 and far in overrides else key

    materials = sorted({keyed(d) for d in draws})
    ids = {entry: i for i, entry in enumerate(materials)}
    translucent = {keyed(d) for d in draws if d.transparent}
    chunks.extend(material(i, name, path, (name, path) in translucent, overrides.get((name, path)))
                  for i, (name, path) in enumerate(materials))
    bindings = [vertex_layout(0, False), vertex_layout(1, True)]
    positions, indices = bytearray(), bytearray()
    mask, count = 0, 0
    minima, maxima = [], []
    for i, draw in enumerate(draws):
        pos, attr, transforms, low, high, scale, center = pack_streams(draw)
        mat_id = ids[keyed(draw)]
        # Native MBuf ids are dense (0..n-1) and equal to the id of the attribute VerB they pair
        # with; the loader indexes them by id, so morphing models number their VerBs from 0.
        vb_id = i if wheel else i + 1
        params = (draw, mat_id, bone, len(indices) // 4, len(positions), vb_id, transforms, low, high, scale, center)
        fields = (lod_mask(draw.lod) | near, 0) if near and draw.lod == finest else None
        role = (WHEEL_BLUR if draw.name.casefold().startswith("blur") else WHEEL_MESH) if wheel else 0
        chunks.append(mesh(*params, shadow=False, lod_fields=fields, role=role, weather=weather))
        count += 1
        # Native panes never cast shadows (ACU/Fiesta windows: only the opaque blackGlass frit has bucket-9
        # twins; gls_window 0 of 451 sampled meshes); wheel blur discs neither. Pane shadows fell on the
        # pillars and frames as flickering polygons (owner, visual-32). EXPANDED_GARAGE_GLASS_SHADOW=on
        # restores them (bisection switch).
        glass_shadow = os.environ.get("EXPANDED_GARAGE_GLASS_SHADOW") == "on"
        casts = glass_shadow or not draw.transparent or draw.target_material.casefold() in SHADOW_FRITS
        if shadows and not draw.name.casefold().startswith("blur") and casts:
            chunks.append(mesh(*params, shadow=True, lod_fields=fields, role=role, weather=weather))
            count += 1
        positions.extend(pos)
        indices.extend(draw.indices.astype("<u4", copy=False).tobytes())
        bindings.append(buffer("VerB", vb_id, attr, 36, 37))
        if wheel:
            bindings.append(morph_buffer(vb_id, len(draw.positions), *wheel_morph(draw, role)))
        mask |= lod_mask(draw.lod) | (near if draw.lod == finest else 0)
        minima.append(low)
        maxima.append(high)
    chunks += [buffer("IndB", 0, bytes(indices), 4, 42), buffer("VerB", -1, bytes(positions), 8, 13)]
    chunks += bindings
    # The Modl buffer count covers every IndB, VerB and MBuf (native wheel: 1 + 6 + 5 = 12).
    morph_buffers = len(draws) if wheel else 0
    chunks.append(stats(count, len(draws) + 2 + morph_buffers, 2, len(materials), mask,
                        np.min(minima, axis=0), np.max(maxima, axis=0)))
    return bundle(chunks), mask


def proxy_model(draws):
    """Native scene/ProxyLOD.modelbin: one merged exterior mesh on every LOD with an empty `shader` MatI.

    Measured on FOR_FiestaST_14 and present in 399 of 400 native archives: a single
    <root> bone, a zero-length MatI named `shader` (no library path, no MTPR), one
    render mesh plus its shadow with LOD mask 0xFFFF and minimum LOD 30, and a box
    equal to the whole car.
    """
    if not draws:
        raise ValueError("ProxyLOD needs exterior geometry")
    offsets = np.cumsum([0] + [len(d.positions) for d in draws[:-1]])
    merged = Draw("", 0, "shader", "", False,
                  np.concatenate([d.positions for d in draws]).astype(np.float32),
                  np.concatenate([d.normals for d in draws]).astype(np.float32),
                  np.zeros((sum(len(d.positions) for d in draws), 2), dtype=np.float32),
                  np.zeros((sum(len(d.positions) for d in draws), 2), dtype=np.float32),
                  np.concatenate([d.indices + o for d, o in zip(draws, offsets)]).astype(np.uint32), {})
    bones = [Bone("<root>", -1)]
    pos, attr, transforms, low, high, scale, center = pack_streams(merged)
    shader = Chunk("MatI", (1, 0), b"", (name_meta("shader"), id_meta(0)))
    params = (merged, 0, 0, 0, 0, 1, transforms, low, high, scale, center)
    chunks = [skeleton(bones), shader,
              mesh(*params, shadow=False, lod_fields=(0xFFFF, 30)),
              mesh(*params, shadow=True, lod_fields=(0xFFFF, 30)),
              buffer("IndB", 0, merged.indices.astype("<u4").tobytes(), 4, 42),
              buffer("VerB", -1, pos, 8, 13), vertex_layout(0, False), vertex_layout(1, True),
              buffer("VerB", 1, attr, 36, 37),
              # Native ProxyLOD Modl: counts, then zero LOD-range flags and mask 0xFFFF.
              Chunk("Modl", (1, 2), struct.pack("<4H?bbxHBB", 2, 3, 2, 1, False, 0, 0, 0xFFFF, 1, 0),
                    (box_meta(low, high),))]
    return bundle(chunks)
