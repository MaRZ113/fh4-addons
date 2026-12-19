"""Generate independent FH4 render archives and explicit qualification reports."""

from collections import defaultdict
from dataclasses import dataclass, replace
from functools import lru_cache
from importlib.resources import files
from io import BytesIO
from pathlib import Path
import json
import os
import re
import struct
import sys
import uuid
from zipfile import ZipFile

import numpy as np

from . import fh4_archive, fh4_db, fh4_model, fh4_physics
from .fh4_scene_contract import NativeCarSceneContract
from .fh4_runtime_rig import NativeRuntimeRigCompiler, modelbin_view, verify_skeleton
from . import fh4_ao_volume, fh4_dirt, fh4_driver_rig, fh4_livery, fh4_paint, fh4_wheel_model
from .fh4_granny_animation import verify_gauge_graph
from . import fh1_effects, fh4_stripe_masks
from .fh4_material_contract import SHARED_BRAKE, DEFROST_SHEET, STRIPE_ART, MaterialUse, canonical, surface_binding
from .fh4_motion import GAUGES
from .fh4_wheel_transform import WheelTransformCompiler
from . import fh4_vehicle_systems as systems
from .fm4 import rows_for
from .vehicle_ir import member_path, sha256, write_json


ROOT = Path(__file__).resolve().parents[1]
TARGET_BUILD = "FH4 Steam 1.478.564.0"
AO_VOLUME = "aovolumetexture.bin"
PROXY_LOD = "scene/proxylod.modelbin"
INTERIOR_PANE = r"glass(?:f|r|[lr][fmr])"   # windshield, rear screen, side panes
PART_TYPES = {"exterior": 2, "cockpit": 2, "brake": 4, "wheel": 43}
# Carbin model record v11 block (18 bytes after the v10 byte): the roster mode per model class over
# 785 native carbins (exterior part type 2 draw 5: 48%, upgrade exterior parts 74%; interior 65%;
# _library brakes 38%; _library wheels 50%). An all-zero block (no native class uses it for exterior)
# left every Suzuki model out of the car bounds that box-space presentation cameras frame.
MODEL_FLAGS = {
    "exterior": bytes.fromhex("010101000000010000000100000001000000"),
    "cockpit": bytes.fromhex("010100000000000000000000000000000000"),
    "brake": bytes.fromhex("000000000000010000000100000001000000"),
    "wheel": bytes.fromhex("010100000000010000000100000001000000"),
}
# Carbin model record v15 int (read into record +0x254; older versions copy the v11 int at +0x240). Without it
# FH4 draws no rain drops on the model's car paint (snow still lands): rain-test-03 on EG_TOY_Prius_11 put drops
# on the body and wheels. Native records carry 1 on exterior, library and brake models (1745 of 2462 exterior
# records over 785 cars) and 0 on cabin parts; FM6/FM7-converted cars keep 1 on exterior. FM4 cockpit copies of the
# hood and mirrors are what the exterior view draws at LOD0 (draw masks 47/39), so they take 1 too.
CABIN_CATEGORIES = {"Seats", "Dash", "Gauges", "Pillar", "InteriorLOD", "InteriorWindows"}


def outside_body(part, draw):
    """Body surface seen from outside: drawn in the exterior view (draw bit 1) and not a cabin part."""
    return bool(draw & 1) and model_category(part) not in CABIN_CATEGORIES


MESH_WEATHER = {"on": (1, 1), "byte19": (0, 1), "off": None}


def record_weather(part, draw):
    if os.environ.get("EXPANDED_GARAGE_RECORD_WEATHER", "").lower() == "off":
        return 0
    return int(outside_body(part, draw))


def model_flags(part, draw):
    """MODEL_FLAGS by class. FM4 cockpit copies of body parts (hood LOD0, mirrors) are the exterior surface up close:
    with the cockpit block (v11 ints 0) the hoods of every FM4 car took no dirt or snow while the rest of the
    body did (owner, rain-test-04), so they take the exterior block. EXPANDED_GARAGE_COCKPIT_BODY_FLAGS=off."""
    if (part.kind == "cockpit" and outside_body(part, draw)
            and os.environ.get("EXPANDED_GARAGE_COCKPIT_BODY_FLAGS") != "off"):
        return MODEL_FLAGS["exterior"]
    return MODEL_FLAGS[part.kind]


KNOWN_LIMITS = {
    "geometry": "Rigid source meshes with typed stock/variant IDs. Visibility and LOD presentation need runtime qualification.",
    "materials": "Uses generic FH4 library materials. Per-car XDS-to-swatch textures and shader parameters are pending.",
    "wetness_dirt_ao": "UV2–4 and COLOR0 have diagnostic defaults. Native dirt, water, AO and splatter inputs need pass-specific calibration.",
    "wheel_blur": "Source blur draws and textures stay in the IR. Native blur materials, ordering and speed transitions need a writer.",
    "structure": "Own Modelbin and Granny rest rigs, authored locators, and donor-placed driver IK anchors and scene locators. Runtime GSF, hinges, controls and Forzavista are pending.",
    "lighting": "Geometry-derived positions are emitted as research data. Lights, presets, emitters and FX controllers need event routing.",
    "physics_damage": "The v27 stock two-cloud form is generated from the FM4 envelope. Road contacts, variant shapes and damage remain open.",
    "audio": "Source banks and tuning are indexed. The FH4 engine synth and event formats need translation.",
    "registry": "Insert-only GameDB, shared tire families, optional English localization and source artwork are staged. Registration needs runtime qualification.",
    "acceptance": "A runtime acceptance run is required after the package passes all release gates.",
}
GAUGE_POSES = {f"{label}_{phase}" for label,*_ in GAUGES for phase in ("min","mid","max")}
FH1_GAUGE_POSES = GAUGE_POSES | {"boost_min", "boost_mid", "boost_max"}


@dataclass(frozen=True)
class Model:
    member: str
    kind: str
    lod: int
    bone: int
    translation: tuple
    component: str = ""
    rotation: tuple = (0.,0.,0.,1.)
    draw: int = 0
    ao: str = ""    # Carbin AO record path of the model map (Textures/AO/<model>_ao.swatchbin)


# Native plate records (FOR_FiestaST_14, ACU_IntegraR_01, HON_CivicTypeR_97): draw 1, LOD mask 127, <root>.
PLATE_DRAW, PLATE_LOD_MASK = 1, 127
NATIVE_COPY_FOLDERS = ("scene/exterior/plate/",)


def guid(name):
    return uuid.uuid5(uuid.NAMESPACE_URL, f"urn:fh4-expanded-garage:v1:{name}").bytes_le


def virtual(alias, name):
    return f"game:\\media\\cars\\{alias.casefold()}\\" + name.replace("/", "\\").casefold()


def modelbin_box(data):
    """BBox metadata (low, high) of the Modl blob in a generated Modelbin."""
    _, _, _, _, _, _, count = struct.unpack_from("<IBBHIII", data)
    for index in range(count):
        tag, _, _, fields, metadata, _, _, _ = struct.unpack_from("<IBBHIIII", data, 20 + index * 24)
        if tag.to_bytes(4, "little") not in (b"Modl", b"ldoM"):
            continue
        for meta in range(metadata, metadata + fields * 8, 8):
            kind, _, relative = struct.unpack_from("<IHH", data, meta)
            if kind == 0x42426F78:
                values = struct.unpack_from("<6f", data, meta + relative)
                return values[:3], values[3:]
    raise ValueError("Modelbin without a Modl BBox")


# Fixed part groups whose models sit in their own local frame (brakes, wheels). Native carbins give these
# groups the union of their models' local boxes (ACU_RSXTypeS_02 brakes -0.045..0.063 x +-0.161,
# FOR_FiestaST_14 wheels 0..1 x +-0.14), not the car bounds.
LOCAL_GROUPS = (4, 43)


@lru_cache(maxsize=1)
def material_flags():
    """Roster mode of the Carbin per-MatI flag for each library material (research/extract_material_flags.py)."""
    record = json.loads(files(__package__).joinpath("fh4-material-flags-v1.json").read_text(encoding="utf-8"))
    return {name: entry["flags"] for name, entry in record["materials"].items()}


def modelbin_materials(data):
    """[(MatI name, library member)] of a generated Modelbin."""
    _, geometry = previous_readers()
    return [(block["name"], verify_material(data, block, geometry))
            for block in geometry.maps(data)[0] if block["tag"] == "MatI"]


GLASS_FOLDERS = ("exterior_glass/", "interior_glass/", "exterior_litglass/", "exterior_lights/")


def breakable_glass(materials):
    """Carbin model record float after the material lists. Native records carry 0.5 on models with
    breakable glass (windows 575 of 577, lamps 1735 of 1773, cabin glass 549 of 561 over 131 cars) and
    -1 elsewhere; it is never 0. A record written with 0 drew every pane and lens shattered (opaque black
    with the dmg_glassshatter mask) and the lamps dark."""
    glass = any(member.casefold().startswith(GLASS_FOLDERS) or "/gls_" in member.casefold()
                for _, member in materials)
    return 0.5 if glass else -1.0


# Native Carbin records carry exactly one AO-map entry per model (232 of 232 on ACU_RSXTypeS_02 and
# FOR_FiestaST_14): version 3, texture path (empty on glass, lamps and interior LOD), type -1, id -1,
# 16 zero bytes, then 01 00 1f. Without it our glass picked up a stale damage constant: honeycomb
# shatter on the windscreen and panes vanishing with the camera angle in the showroom.
AO_STUB = struct.pack("<H", 3) + fh4_model.string("") + struct.pack("<Ii", 0xFFFFFFFF, -1) + bytes(16) + b"\x01\x00\x1f"


def ao_list(path=""):
    # EXPANDED_GARAGE_AO_STUB=off writes the empty list again (bisection switch).
    if os.environ.get("EXPANDED_GARAGE_AO_STUB") == "off":
        return bytes(4)
    if path:
        # Native record with a map: same layout as the stub, the texture path in place of "".
        return (struct.pack("<I", 1) + struct.pack("<H", 3) + fh4_model.string(path)
                + struct.pack("<Ii", 0xFFFFFFFF, -1) + bytes(16) + b"\x01\x00\x1f")
    return struct.pack("<I", 1) + AO_STUB


# Carbin model record category: native records name the scene folder of the part (Windows 430,
# PrimaryLights 654, SecondaryLights 602, InteriorWindows 417, Wheels, Brakes, BumperF ... over 99 cars).
CATEGORY_RULES = (
    (r"^glass[lr]hl", "PrimaryLights"), (r"^glass[lr]tl", "SecondaryLights"),
    (r"^headlight", "PrimaryLights"), (r"^taillight", "SecondaryLights"),
    (r"^glass", "Windows"), (r"^bumperframe|^exhaust|^undercarriage", "Chassis"),
    (r"^bumperf", "BumperF"), (r"^bumperr", "BumperR"), (r"^hood", "Hood"), (r"^trunk", "Trunk"),
    (r"^skirt", "SideSkirts"), (r"^wing", "Trunk"), (r"^mirror|^door", "Doors"), (r"^body", "Platform"),
    (r"^seat", "Seats"), (r"_min", "Gauges"), (r"pillar", "Pillar"), (r"^interior", "InteriorLOD"),
    (r"^steering", "Dash"), (r"^plate", "Plate"), (r"^cage", "Floor"),   # rollCage_a: scene/Interior/Floor
)


@lru_cache(maxsize=1)
def light_rig_table():
    return json.loads(files(__package__).joinpath("fh4-light-rig-v1.json").read_text(encoding="utf-8"))


def light_role(model):
    if model.kind not in ("exterior", "cockpit"):
        return None
    stem = Path(model.member).stem.casefold()
    for name, pattern in light_rig_table()["role_patterns"].items():
        if re.search(pattern, stem) and (name == "interior") == (model.kind == "cockpit"):
            return name
    return None


def light_rig(alias, models, payloads, driver_side="L", raised=None):
    """(Lights.bin, LightPresets.bin) from the donor rig (fh4-light-rig-v1.json): each donor light is
    placed at its normalised position inside the bounding box of our models of the same role and hangs
    on the role's housing model. Roles our car lacks are left out. None without any lamp model.
    The donor (ACU_RSXTypeS_02) is left-hand drive; its cabin light sits over the driver, so a right-hand
    drive car gets it mirrored across the cabin (174 of 755 native cars, e.g. AST_*, FOR_FocusRS_09, carry it
    at +x; owner saw the Integra's cabin lit from the left).
    EXPANDED_GARAGE_CABIN_LIGHT_MIRROR=off keeps the donor side.
    `raised`: {model stem: (pivot, rotation)} of pop-up lamps. Their meshes are in bone space (Carbin identity,
    skinned to boneHeadlightL/R about the hinge pivot), so the light box is the raised lamp in car space; the
    local box put the NSX beams a metre off, low by the front wheel (owner, fix10)."""
    table = light_rig_table()
    groups = {}
    for model in models:
        name = light_role(model)
        if name:
            groups.setdefault(name, []).append(model)
    if not any(name.startswith("head_") for name in groups):
        return None
    boxes, attach, paths = {}, {}, []
    for name, members in groups.items():
        # The lamp's livery layer (headlightLupLivery) rides the same bone.
        lows, highs = zip(*(raised_box(modelbin_box(payloads[m.member]), (raised or {}).get(
            Path(m.member).stem.casefold().removesuffix("livery"))) for m in members))
        boxes[name] = (np.min(lows, axis=0), np.max(highs, axis=0))
        # Hang the light on the housing (headlight/taillight/interior) rather than its lens.
        housing = sorted(members, key=lambda m: Path(m.member).stem.casefold().startswith("glass"))[0]
        attach[name] = len(paths)
        paths.append(virtual(alias, housing.member))

    def place(point, box):
        low, high = box
        return tuple(float(l + u * (h - l)) for u, l, h in zip(point, low, high))

    lights = [light for light in table["lights"] if light["role"] in groups]
    if driver_side == "R" and os.environ.get("EXPANDED_GARAGE_CABIN_LIGHT_MIRROR") != "off":
        def mirrored(light):
            q = lambda r: [r[0], -r[1], -r[2], r[3]]
            flip = lambda p: [1 - p[0], *p[1:]]
            return dict(light, pos=flip(light["pos"]), dpos=flip(light["dpos"]), rot=q(light["rot"]),
                        drot=q(light["drot"]))
        lights = [mirrored(light) if light["role"] == "interior" else light for light in lights]
    out = bytearray(struct.pack("<III", 0xDEADBEEF, 1, len(paths)))
    for path in paths:
        out += fh4_model.string(path) + struct.pack("<H", 1)
    out += struct.pack("<I", len(lights))
    for light in lights:
        box = boxes[light["role"]]
        out += struct.pack("<III", light["id"], light["flags"], attach[light["role"]])
        out += struct.pack("<4f", *place(light["pos"], box), light["w"]) + struct.pack("<4f", *light["rot"])
        out += struct.pack("<4f", *place(light["dpos"], box), light["w"]) + struct.pack("<4f", *light["drot"])
    out += struct.pack("<I", 0)
    return bytes(out), bytes.fromhex(table["presets"])


def raised_box(box, placement):
    """`box` (low, high) of a bone-space model in car space at the raised pose (pivot, rotation), else as is."""
    if placement is None:
        return box
    from scipy.spatial.transform import Rotation
    pivot, rotation = placement
    low, high = np.asarray(box[0], float), np.asarray(box[1], float)
    corners = np.array([[x, y, z] for x in (low[0], high[0]) for y in (low[1], high[1]) for z in (low[2], high[2])])
    world = Rotation.from_quat(rotation).apply(corners) + np.asarray(pivot)
    return tuple(world.min(0)), tuple(world.max(0))


def window_part(key):
    """Window glass by the Carbin category rules (lamp glass is PrimaryLights/SecondaryLights)."""
    stem = key.casefold()
    return next((category for pattern, category in CATEGORY_RULES if re.search(pattern, stem)), None) == "Windows"


def inward(draw):
    """Native cabin panes (glass*Int) are separate models facing into the cabin; FM4's cockpit panes face
    out like the exterior ones, so from the driver's seat they were back-face culled."""
    return replace(draw, indices=np.ascontiguousarray(draw.indices[:, ::-1]),
                   normals=np.asarray(-draw.normals, dtype=np.float32))


GAUGE_BACKING_DEPTH = 0.002
GAUGE_FACES = ("gauge_emissive", "digital_gauge", "digital_gauge_unlit")
UNLIT_DASH = "digital_gauge_unlit"   # digital display of a car without a dash scene (fh4_material_contract)
LIVE_DASH = "digital_gauge_live"     # display showing the car's live UI page (fh4_live_dash)


def redline_rpm(ir, default=8000.0):
    """Stock camshaft RedlineRPM of the source (the live dash tach scale without a scene TACH_MAX)."""
    tables = ir.get("sections", {}).get("physics", {}).get("data", {}).get("tables", {})
    for row in tables.get("List_UpgradeEngineCamshaft", ()):
        value = row.get("record", {}).get("RedlineRPM")
        if value:
            return float(value)
    return default


def gauge_backing(housing, kind, key):
    """Opaque face 2 mm behind the alpha-tested gauge symbols (native gaugeCluster: plastic under
    int_gauges); without it the dial was see-through to the road."""
    material = surface_binding("gauge_backing", kind, key).member
    result = []
    for d in housing:
        # The dial's front face (by winding) faces the driver; vertex normals there are not consistent.
        p = d.positions.astype(np.float64)
        a, b, c = (p[d.indices[:, i]] for i in range(3))
        face = np.cross(b - a, c - a).sum(0)
        face /= max(np.linalg.norm(face), 1e-12)
        result.append(replace(d, name=d.name + "_backing", source_material="gauge_backing", target_material=material,
                              transparent=False,
                              positions=np.asarray(p - face * GAUGE_BACKING_DEPTH, dtype=np.float32)))
    return result


def model_category(part):
    # EXPANDED_GARAGE_CATEGORIES=off writes the empty category of builds up to 6b269a5e (bisection switch).
    if os.environ.get("EXPANDED_GARAGE_CATEGORIES") == "off":
        return ""
    if part.kind == "wheel":
        return "Wheels"
    if part.kind == "brake":
        return "Brakes"
    stem = Path(part.member).stem.casefold()
    for pattern, category in CATEGORY_RULES:
        if re.search(pattern, stem):
            if category == "Windows" and part.kind == "cockpit":
                return "InteriorWindows"
            return category
    return "Dash" if part.kind == "cockpit" else "Platform"


def interior_windshield(part):
    """Carbin record bool `IsInteriorWindshield` (record v10+, the byte before the model flags; FH4 reads it in the
    record deserializer at 0x143543830). Native interior windshields glassFInt carry 1 (447 of 447 over all cars),
    every other model 0. FH4 runs the windshield rain/snow drop and wiper simulation only on that pane.
    EXPANDED_GARAGE_INTERIOR_WINDSHIELD=off: 0 everywhere, as before."""
    if os.environ.get("EXPANDED_GARAGE_INTERIOR_WINDSHIELD") == "off" or part.kind != "cockpit":
        return 0
    return int(Path(part.member).stem.casefold() in ("glassf", "glassfint"))


def material_list(materials):
    """Carbin model record list of MatI names with their colour-slot flags.

    Native records name every MatI of the model (sorted) with a u32 bit field that ties it to a car
    colour slot: carpaint 1, livery 2, secondary paint 256, window glass 128, everything else 0.
    """
    flags = material_flags()
    names = sorted({name: flags.get(member.casefold(), 0) for name, member in materials}.items())
    return struct.pack("<I", len(names)) + b"".join(fh4_model.string(name) + struct.pack("<I", flag)
                                                    for name, flag in names)


def carbin(identity, bones, skel, models, bounds, upgrade_groups=None, model_boxes=None, model_materials=None):
    alias = identity["media_name"].casefold()
    upgrade_groups = upgrade_groups or {}
    conditional_members = {model.member for entries in upgrade_groups.values() for _, owned in entries for model in owned}
    groups = defaultdict(list)
    for model in models:
        if model.member not in conditional_members:
            groups[PART_TYPES[model.kind]].append(model)
    result = bytearray(struct.pack("<H16sBI", 5, guid(alias), 0, identity["car_id"]))
    result.extend(fh4_model.string(alias) + fh4_model.string(virtual(alias, skel)))
    mask = 0
    for model in models:
        mask |= model.lod
    result.extend(struct.pack("<HI", mask, len(groups)))
    bbox = struct.pack("<8f", *bounds[0], 0.0, *bounds[1], 0.0)

    def encode_model(part):
        path = virtual(alias, part.member)
        materials = (model_materials or {}).get(part.member, ())
        # Draw mask: 5 is the native mode for exterior parts; cockpit-only models (bit 0 clear) use 38 in
        # native carbins (169 models on 35 of 197 sampled cars). 2 occurs in no native carbin.
        draw = part.draw or (38 if part.kind == "cockpit" else 5)
        bone = bones[part.bone].name
        return (struct.pack("<H", 16) + fh4_model.string(path)
                + struct.pack("<16fH", *fh4_model.transform(part.translation,part.rotation).flat, part.lod)
                + fh4_model.string(bone) + struct.pack("<hBI", part.bone, 0, draw)
                + bytes(4) + material_list(materials) + bytes(1)
                + struct.pack("<f", breakable_glass(materials)) + ao_list(part.ao)
                + struct.pack("<B", interior_windshield(part)) + model_flags(part, draw)
                + fh4_model.string(model_category(part)) + guid(path) + bytes(20)
                + struct.pack("<i", record_weather(part, draw)) + bytes(4))

    for part_type, parts in sorted(groups.items()):
        result.extend(struct.pack("<BHII", part_type, 2, part_type, len(parts)))
        for part in parts:
            result.extend(encode_model(part))
        if part_type in LOCAL_GROUPS and model_boxes:
            boxes = [model_boxes[part.member] for part in parts]
            low = np.min([b[0] for b in boxes], axis=0)
            high = np.max([b[1] for b in boxes], axis=0)
            result.extend(struct.pack("<8f", *low, 0.0, *high, 0.0))
        else:
            result.extend(bbox)
    result.extend(struct.pack("<I", len(upgrade_groups)))
    for part_type, entries in sorted(upgrade_groups.items()):
        result.extend(struct.pack("<HII", 3, part_type, len(entries)))
        for part, _ in entries:
            parent = -1 if part_type == 9 else identity["body_id"]
            result.extend(struct.pack("<HBBiiB", 3, part.level, part.stock, part.native_key, parent, 1) + bbox)
        result.extend(struct.pack("<I", sum(len(owned) for _, owned in entries)))
        for part, owned in entries:
            for model in owned:
                result.extend(struct.pack("<Ii", 1, part.native_key) + encode_model(model))
    return bytes(result)


AO_FOLDER = "Textures/AO/"
# Cockpit parts drawn in both views (hood, mirrors) or see-through get no cabin AO; a_pillar is cockpit-only
# (draw 38) since visual-30 and is shaded with the cabin it borders.
AO_SKIP_PARTS = ("hood", "mirror", "glass", "cage")
EXTERIOR_AO_SIDE = 128
# Response of the exterior bake: linear visibility put our paint at a median of 210-219 against 149-173 under
# native paint (ACU, Fiesta); v ** 2.6 matched those numbers but read too dark and patchy in game (owner,
# visual-55). 1.5: paint median ~0.77. Applied after the cache.
EXTERIOR_AO_GAMMA = 1.5
AO_UNSHADED = set(GAUGE_FACES) | {"gauge_backing", "gauge_needle"}


def unshaded_triangles(draw, exterior):
    """Triangles that keep full AO: dial faces and their backing (the cluster read black under a recess AO),
    and cabin triangles lying on the exterior LOD0 surface (the same skin, seen from outside)."""
    tri = draw.indices.reshape(-1, 3)
    if draw.source_material.casefold() in AO_UNSHADED:
        return np.ones(len(tri), bool)
    corners = draw.positions[tri].astype(np.float64)
    normal = np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0])
    area = np.linalg.norm(normal, axis=1)
    cells = np.rint(corners.mean(axis=1) / OVERLAP_CELL).astype(np.int64)
    out = np.zeros(len(tri), bool)
    for k, (cell, n) in enumerate(zip(cells, normal)):
        if area[k] < 1e-10:
            continue
        n = n / area[k]
        for dx, dy, dz in NEIGHBOURS:
            other = exterior.get((cell[0] + dx, cell[1] + dy, cell[2] + dz))
            # Same facing only: a cabin trim backing onto the body from inside faces the other way.
            if other is not None and float(other @ n) > 0.95:
                out[k] = True
                break
    return out


def part_ao(alias, grouped, nonstock=frozenset(), exterior_sides=None, corners=None):
    """Per-model AO maps for the cabin (fh4_part_ao): unwraps the cockpit components in place (TEXCOORD2)
    and returns ({(kind, key): Carbin AO path}, {member: swatchbin}). EXPANDED_GARAGE_PART_AO=off skips it."""
    if os.environ.get("EXPANDED_GARAGE_PART_AO") == "off":
        return {}, {}
    from . import fh4_cache, fh4_gpu, fh4_gpu_ao, fh4_part_ao
    # GPU and CPU marches agree but for float rounding at voxel faces; the backend keys the cache.
    ao_modules = (fh4_part_ao.__name__, fh4_gpu_ao.__name__)
    stock = [v for kind in ("exterior", "cockpit") for key, v in grouped[kind].items() if key.casefold() not in nonstock]
    opaque, glass = fh4_part_ao.occluder_triangles(stock), fh4_part_ao.occluder_triangles(stock, glass=True)
    built = []

    def occluders():   # the voxel shells are only needed on a cache miss
        if not built:
            built.append(fh4_part_ao.Occluders(opaque, glass))
        return built[0]
    folder = "\\".join(("game:", "media", "cars", alias.casefold(), "textures", "ao", ""))
    exterior = exterior_surface_keys([d for v in grouped["exterior"].values() for d in v if d.lod == 0])
    paths, payloads = {}, {}
    cabin_keys = () if os.environ.get("EXPANDED_GARAGE_CABIN_AO") == "off" else sorted(grouped["cockpit"])
    for key in cabin_keys:
        # Gauge needles, panes and the body seen from the cabin (hood, mirrors, pillars, drawn in both views)
        # get no cabin AO: a cabin-dark map on them showed outside (owner, visual-34).
        if key in FH1_GAUGE_POSES or key.casefold().startswith(AO_SKIP_PARTS):
            continue
        draws, side = fh4_part_ao.unwrap(grouped["cockpit"][key])
        if not side:
            continue
        grouped["cockpit"][key] = draws
        bright = {id(d): unshaded_triangles(d, exterior) for d in draws if d.uv2 is not None}
        name = re.sub(r"[^a-z0-9_]+", "_", key.lower()).strip("_") + "_ao"
        inputs = (opaque, glass, side, [(d.lod, d.positions, d.normals, d.indices, d.uv2, bright.get(id(d)))
                                        for d in draws])
        image = fh4_cache.cached_array("part-ao", ao_modules, inputs + (fh4_gpu.backend(),),
                                       lambda: fh4_part_ao.bake(draws, occluders(), side, bright))
        payloads[AO_FOLDER + name + ".swatchbin"] = fh4_part_ao.texture(name, image)
        paths[("cockpit", key)] = folder + name + ".swatchbin"
    # Exterior models: native cars carry an AO map on every exterior model (ACU_RSXTypeS_02: bumperf_a_ao,
    # hood_*_ao, doorjambs_a_ao ...; panes none), read through the model's TEXCOORD2 unwrap (make_models).
    # Under native paint the map reads ~150 of 255 (ACU, Fiesta): without it our bodies took full indirect light
    # and looked brighter than natives in the same paint (owner, visual-53). One bake for the whole car with the
    # ground as occluder, smoothed in 3D across models (fh4_part_ao.bake_exterior; the visual-47 per-model chart
    # maps showed seams). Off by default since visual-57: still uneven in game (RUF tail panel, SX4 door facets
    # near the mirror and handles); EXPANDED_GARAGE_EXTERIOR_AO=on bakes it.
    if os.environ.get("EXPANDED_GARAGE_EXTERIOR_AO") == "on" and exterior_sides and corners:
        keys = [key for key in sorted(exterior_sides)
                if key.casefold() not in nonstock and not key.casefold().startswith("glass")]
        models = [(grouped["exterior"][key], exterior_sides[key]) for key in keys]
        points = np.concatenate([d.positions for draws, _ in models for d in draws])
        ground_y = min(c["origin_m"][1] - c["radius_m"] for c in corners.values())
        pad = fh4_part_ao.FAR_REACH
        ground = fh4_part_ao.ground_tiles(points[:, [0, 2]].min(0) - pad, points[:, [0, 2]].max(0) + pad, ground_y)
        inputs = ("exterior-v1", opaque, glass, ground,
                  [(side, [(d.lod, d.positions, d.normals, d.indices, d.uv2) for d in draws]) for draws, side in models])
        flat = fh4_cache.cached_array(
            "exterior-ao", ao_modules, inputs + (fh4_gpu.backend(),),
            lambda: fh4_part_ao.bake_exterior(models, fh4_part_ao.Occluders(np.concatenate([opaque, ground]), glass)))
        at = 0
        for key, (draws, side) in zip(keys, models):
            size = min(side, fh4_part_ao.EXTERIOR_MAX_SIDE)
            image = flat[at:at + size * size].reshape(size, size)
            at += size * size
            if (gamma := float(os.environ.get("EXPANDED_GARAGE_EXTERIOR_AO_GAMMA", EXTERIOR_AO_GAMMA))) != 1.0:
                image = np.clip(np.rint(255.0 * (image / 255.0) ** gamma), fh4_part_ao.EXTERIOR_FLOOR, 255).astype(np.uint8)
            name = "ext_" + re.sub(r"[^a-z0-9_]+", "_", key.lower()).strip("_") + "_ao"
            payloads[AO_FOLDER + name + ".swatchbin"] = fh4_part_ao.texture(name, image)
            paths[("exterior", key)] = folder + name + ".swatchbin"
    return paths, payloads


DEFROST_LINE_UV = (0.5, 13 / 32)
# Exterior trims whose bent FM4 normals are rebuilt from their own faces with EXPANDED_GARAGE_TRIM_NORMALS=on
# (fh4_model.geometric_normals; off by default since visual-34: it did not change the showroom pillar).
TRIM_SURFACES = {"plastic2", "plastic", "black_glass", "frame", "black", "rubber_trim", "bottom",
                 "rubber", "weatherstrip"}


def uv(data, transform):
    return data * np.asarray(transform[1::2], dtype="<f4") + np.asarray(transform[::2], dtype="<f4")


# Native seating over 706 cars (seat camera locator + CamCockpitOffset, relative to anchor_butt): the first-person
# camera sits 0.693 m over the hips and 0.167 m behind them; the wheel spindle 0.336 m ahead of the hips.
# CamCockpitOffsetY/Z correlate -0.63/-0.62 with the locator's own offset (they compensate it).
NATIVE_EYE = (0.693, -0.167)
NATIVE_WHEEL_REACH = 0.336
COCKPIT_OFFSET_LIMITS = {"CamCockpitOffsetY": (-0.03, 0.08), "CamCockpitOffsetZ": (-0.14, 0.15)}


def bone_world(bones, name):
    index = next(i for i, b in enumerate(bones) if b.name == name)
    matrix = np.eye(4)
    while index >= 0:
        matrix = matrix @ fh4_model.transform(bones[index].translation, bones[index].rotation)
        index = bones[index].parent
    return matrix[3, :3]


def cockpit_camera_offsets(bones, locators, driver_side):
    """({CameraOverrides column: value}, receipt): first-person camera offsets for this car's seating.

    With the native median offsets the camera sat where natives put it relative to the hips, but FM4 places the
    wheel 3-4 cm further ahead than native cars (0.373 vs 0.336 m), so the driver's IK pose leans forward and the
    collar rose into the view at the widest FOV (owner, visual-52). The camera moves forward by that extra reach
    and up to the native eye height, within the native 10-90 % range. EXPANDED_GARAGE_COCKPIT_CAMERA=native: medians."""
    if os.environ.get("EXPANDED_GARAGE_COCKPIT_CAMERA") == "native":
        return {}, None
    names = {b.name for b in bones}
    seat = next((item for item in locators if item["name"] == f"carLocator_seatCam{driver_side}F"), None)
    if seat is None or not {"anchor_butt", "boneSteeringWheelSpindle"} <= names:
        return {}, None
    hips = bone_world(bones, "anchor_butt")
    wheel = bone_world(bones, "boneSteeringWheelSpindle")
    camera = np.asarray(seat["matrix"][12:15], dtype=float) - hips
    reach = float(wheel[2] - hips[2])
    raw = {"CamCockpitOffsetY": NATIVE_EYE[0] - camera[1],
           "CamCockpitOffsetZ": (reach - NATIVE_WHEEL_REACH) + (NATIVE_EYE[1] - camera[2])}
    out = {k: round(float(min(max(v, COCKPIT_OFFSET_LIMITS[k][0]), COCKPIT_OFFSET_LIMITS[k][1])), 3)
           for k, v in raw.items()}
    return out, {"seat_camera_from_hips_m": camera.tolist(), "wheel_reach_m": reach, "offsets": out}


def mirror_uv(positions):
    """UV0 of a mirror glass as native mirrors lay it (ACU_RSXTypeS_02, FOR_FiestaST_14 wing and rear-view
    mirrors): u from car left to right (+X), v from top to bottom, 0..1 over the glass."""
    low, high = positions.min(axis=0), positions.max(axis=0)
    span = np.where(high - low < 1e-6, 1.0, high - low)
    return np.stack(((positions[:, 0] - low[0]) / span[0], (high[1] - positions[:, 1]) / span[1]),
                    axis=1).astype(np.float32)


def moving_pose_draws(housing, maximum):
    """Non-needle draws of a gauge's min pose that move to its max pose: the needle body itself. LAM_Gallardo_05
    draws the needle in `plastic` (74 triangles) with a 2-triangle `gauge_needle` glow line; kept as static housing,
    only the glow turned (owner, 2026-12-08). Static parts (centre caps) sit identically in both poses."""
    out = []
    for d in housing:
        same = [m for m in maximum if m.source_material.casefold() == d.source_material.casefold() and m.lod == d.lod
                and m.positions.shape == d.positions.shape and np.array_equal(m.indices, d.indices)]
        if same and min(float(np.abs(m.positions - d.positions).max()) for m in same) > 1e-3:
            out.append(d)
            continue
        if not same:
            # The same part saved in another vertex order (Gallardo speed_min/speed_max plastic, 74 triangles each,
            # while the tach pair matched): compare the boxes.
            alike = [m for m in maximum if m.source_material.casefold() == d.source_material.casefold()
                     and m.lod == d.lod and len(m.indices) == len(d.indices)]
            box = np.r_[d.positions.min(axis=0), d.positions.max(axis=0)]
            if alike and min(float(np.abs(np.r_[m.positions.min(axis=0), m.positions.max(axis=0)] - box).max())
                             for m in alike) > 1e-3:
                out.append(d)
    return out


def steering_grips(bones, grouped):
    """Hand anchors on the car's own rim (fh4_driver_rig.grip_anchors) from the near steering wheel in the
    spindle frame; {} (donor hands) when it does not slice. EXPANDED_GARAGE_GRIP=donor: the donor hands."""
    if os.environ.get("EXPANDED_GARAGE_GRIP") == "donor":
        return {}
    draws = grouped["cockpit"].get("steering_wheel") or grouped["exterior"].get("steering_wheel")
    if not draws:
        return {}
    lod = min(d.lod for d in draws)
    world = fh4_driver_rig._world(bones)[next(i for i, b in enumerate(bones) if b.name == "boneSteeringWheelSpindle")]
    inverse = np.linalg.inv(world)
    triangles = []
    for d in draws:
        if d.lod != lod:
            continue
        p = np.c_[d.positions.astype(np.float64), np.ones(len(d.positions))] @ inverse
        triangles.append(p[:, :3][d.indices])
    try:
        return fh4_driver_rig.grip_anchors(np.concatenate(triangles))
    except ValueError:
        return {}


def popup_skipped(names):
    """Casefolded section names of the pop-up lamp state not drawn. FM2/FM3 carry both states as sections
    (headlightLup + headlightLdown: ACU_42_NSX_02, FM2 RX-7/Supra/MR2) and we drew both at once, the closed lids
    through the raised lamps (owner, 2026-12-08). Native FH4 pop-ups (HON_NSXR_92, LAM_Countach_88) are one
    headlight model raised by animation, which we do not carry yet: keep the closed state.
    EXPANDED_GARAGE_POPUP=up keeps the raised lamps, =both the old behaviour. The default since fix10, =animate,
    loads both poses: fh4_popup.rig_popups fits the hinge, keeps the raised lamp in the closed pose on its bone
    and drops the closed section (or the raised one when the poses do not fit)."""
    keep = os.environ.get("EXPANDED_GARAGE_POPUP", "animate")
    if keep in ("both", "animate"):
        return set()
    names = {n.casefold() for n in names}
    drop = "up" if keep == "down" else "down"
    other = "down" if drop == "up" else "up"
    return {n for n in names if n.endswith(drop) and n[:-len(drop)] + other in names}


def shared_brake_model(src):
    """FM2 brakes come from the game-wide Media/Brakes library (<size>_caliper_<pistons>.rmb.carbin,
    <size>_rotor_<type>.rmb.carbin; FM2_M20b_Pilot.stage_fm2.brake_parts), UV-mapped to the shared
    Media/Cars/Shared/rotor0 maps, not to the car's nodamage atlas: on that atlas SEA_5_CupraGT_05 discs and calipers
    showed its XBOX livery art (audit fh4-fm2-livery-brakes-audit). FM3/FM4/FH1 brakes are the car's own
    <car>_caliperLF_LOD0.carbin parts drawn on its atlas. EXPANDED_GARAGE_FM2_SHARED_BRAKES=atlas: as before."""
    member = src.get("member", "").casefold()
    return (src.get("role") in ("caliper", "rotor") and "/" not in member and member.endswith(".rmb.carbin")
            and os.environ.get("EXPANDED_GARAGE_FM2_SHARED_BRAKES") != "atlas")


def load_draws(root, src, *, source_game="fm4"):
    arrays = root / src["arrays"]
    shared_brake = shared_brake_model(src)
    if src["arrays"] != f'geometry/{src["raw"]}.npz' or sha256(arrays) != src["arrays_sha256"]:
        raise ValueError(f"Invalid array resource for {src['member']}")
    popups = popup_skipped(section["name"] for section in src["components"])
    with np.load(arrays, allow_pickle=False) as vertices:
        for section in src["components"]:
            if section["name"].casefold() in popups:
                continue
            for draw in section["draws"]:
                triangles = vertices[draw["triangles"]]
                ids, compact = np.unique(triangles, return_inverse=True)
                p = section["pools"][draw["pool"]]["arrays"]
                positions = vertices[p["position"]][ids]
                normals = vertices[p["normal"]][ids]
                role = src["role"]
                kind = "exterior" if role.startswith("exterior") else "brake" if role in ("caliper", "rotor") else role
                label = SHARED_BRAKE if shared_brake else draw["material"]
                if source_game == "fh1" and kind == "cockpit":
                    if section["name"] in FH1_GAUGE_POSES and label.casefold() == "gauge_emissive":
                        label = "gauge_needle"
                    elif label.casefold() == "z_gauge_emissive_alpha":
                        label = "gauge_emissive"
                # FH1 trucks and buses name needle draws after their pose section (fuel_min, ...); the
                # needle split and pose fit look for gauge_needle.
                if kind == "cockpit" and canonical(label, kind, section["name"]) == "gauge_needle":
                    label = "gauge_needle"
                binding = surface_binding(label,kind,section["name"])
                uv0 = uv(vertices[p["uv0"]][ids], draw["uv_transform"][:4])
                if source_game == "fm2" and os.environ.get("EXPANDED_GARAGE_FM2_FLIP_V") != "off":
                    # FM2 textures run V the other way from FM4: the SEA_5_CupraGT_05 atlas holds mirrored and
                    # straight copies of its XBOX / SEAT art, and only 1 - V puts the straight ones on the hood
                    # and Repsol on the rear quarters as FM2 shows them (owner's FM2 shots); the grille logo, rim
                    # lip and brake art read flipped before.
                    uv0 = np.column_stack([uv0[:, 0], 1.0 - uv0[:, 1]]).astype(uv0.dtype)
                if binding.member.startswith("specificuse/mirror"):
                    uv0 = mirror_uv(positions)
                uv1 = uv(vertices[p["uv1"]][ids], draw["uv_transform"][4:])
                indices = compact.reshape(-1, 3)
                # A pane sheet reading one atlas column (ALF_Mito_09, AST_DB7Zagato_03: U fixed, V across the
                # wires) is no strip: pointed at one texel it drew a solid sheet (owner, fix02); it takes the sheet path.
                if binding.member.endswith("defrostlines.materialbin") and np.ptp(uv0, axis=0).max() < 0.01:
                    # FM4 heater wires are real strips sampling one atlas texel; native defrostlines tiles
                    # a stripe opacity mask (defrostlines_001_opac: 64x32, opaque rows 12-13) over the pane.
                    # Point the strips at the opaque row (owner, visual-29: rear-glass lines missing).
                    uv0 = np.tile(np.asarray(DEFROST_LINE_UV, dtype=uv0.dtype), (len(uv0), 1))
                elif (binding.member.endswith("defrostlines.materialbin")
                      and os.environ.get("EXPANDED_GARAGE_DEFROST_SHEET") != "native"):
                    # A sheet with a 2-D UV: the wires are the atlas alpha. Stretched over the native stripe tile
                    # they drew one smeared band on the CT200h (owner, 2026-12-08).
                    label = DEFROST_SHEET
                    binding = surface_binding(label, kind, section["name"])
                # EXPANDED_GARAGE_DETAIL_UV=source keeps FM4's second UV as TEXCOORD1 (bisection switch).
                if (kind == "exterior" and not binding.transparent and draw["material"].casefold() in TRIM_SURFACES
                        and os.environ.get("EXPANDED_GARAGE_TRIM_NORMALS") == "on"):
                    normals, _ = fh4_model.geometric_normals(positions, normals, compact.reshape(-1, 3))
                # Gauge needle poses (min/mid/max) are matched vertex by vertex: keep their vertex sets.
                # Glass-family shaders keep the pre-visual-29 channels (FM4 UV1, TANGENT1 = TANGENT0): the
                # projected detail unwrap turned every black-glass frit matte (owner, visual-36).
                if (os.environ.get("EXPANDED_GARAGE_DETAIL_UV") != "source" and section["name"] not in FH1_GAUGE_POSES
                        and not fh4_model.glass_family(binding.member)):
                    positions, normals, uv0, indices, uv1 = fh4_model.projected_detail(
                        positions, normals, uv0, indices, binding.member)
                yield section["name"], fh4_model.Draw(
                    name=f'{section["name"]}_{draw["triangles"]}', lod=draw["lod"],
                    source_material=label, target_material=binding.member, transparent=binding.transparent,
                    positions=positions, normals=normals,
                    uv0=uv0, uv1=uv1, indices=indices, origin=draw["provenance"],
                )


def one(rows, table):
    found = rows_for(rows, table)
    if len(found) != 1:
        raise ValueError(f"Expected a single source {table} row")
    return found[0]


def reflected(draw):
    return replace(draw, positions=draw.positions * (-1, 1, 1), normals=draw.normals * (-1, 1, 1),
                   indices=draw.indices[:, [0, 2, 1]])


def guess_lights(exterior):
    result = []
    tags = {"head_light": "head", "tail_light": "tail", "reverse_light": "reverse",
            "brake_light": "brake", "turn_light": "indicator", "turn_light_left": "indicator",
            "turn_light_right": "indicator"}
    for name, draws in sorted(exterior.items()):
        for kind in sorted({tags[d.source_material.lower()] for d in draws if d.source_material.lower() in tags}):
            selected = [d for d in draws if tags.get(d.source_material.lower()) == kind]
            highest = min(d.lod for d in selected)
            finest = [d for d in selected if d.lod == highest]
            triangles = np.concatenate([d.positions[d.indices] for d in finest])
            a, b, c = triangles.transpose(1, 0, 2)
            normals = np.cross(b-a, c-a)
            weights = np.linalg.norm(normals, axis=1)
            if weights.sum() < 1e-10:
                continue
            direction = normals.sum(axis=0)
            length = float(np.linalg.norm(direction))
            result.append({"component": name, "kind": kind, "position_m": np.average(triangles.mean(axis=1),
                          axis=0, weights=weights).tolist(),
                           "surface_normal": (direction / length).tolist() if length > 1e-10 else None,
                           "source": [d.origin for d in finest]})
    return result


def fh4_model_box(data, blob):
    """Return the BBox metadata of a Modl blob as ((low, high),)."""
    tag, _, _, _, header, _, count = struct.unpack_from("<IBBHIII", data)
    for index in range(count):
        _, _, _, fields, metadata, offset, _, _ = struct.unpack_from("<IBBHIIII", data, 20 + index * 24)
        if offset != blob["offset"]:
            continue
        for meta in range(metadata, metadata + fields * 8, 8):
            kind, flags, relative = struct.unpack_from("<IHH", data, meta)
            if kind == 0x42426f78:
                values = struct.unpack_from("<6f", data, meta + relative)
                return (("box", (values[:3], values[3:])),)
    raise ValueError("Modl blob without BBox")


def driver_side_from(grouped, points=None):
    # The cabin set first; FH1 trucks and vans (KEN_T440_12, BUS_TOUR_12, FOR_F350SuperDuty_08) ship no LOD0 wheel
    # in the cockpit carbin, only the LOD1+ one in the main model, which motion already falls back to.
    for kind in ("cockpit", "exterior"):
        steering = [d for k, ds in grouped[kind].items() if k.casefold() == "steering_wheel" for d in ds]
        if steering:
            break
    else:
        if points and 9 in points:
            # No drawn wheel (FH1 FOR_TaurusSHO_10): the authored steering hardpoint's side.
            return "L" if points[9].meters[0] <= 0.05 else "R"
        raise ValueError("Driver side needs the source steering wheel geometry")
    x = float(np.median(np.concatenate([d.positions[:, 0] for d in steering])))
    if abs(x) <= 0.05:
        # Centre seat (McLaren F1 GTR, single-seaters): the donor anchors hang off the wheel's own spindle, so
        # the side only mirrors the donor's lateral offsets; the left-hand layout keeps them unmirrored.
        if os.environ.get("EXPANDED_GARAGE_CENTRE_SEAT") == "reject":
            raise ValueError("Centred steering wheel: driver side is ambiguous")
        return "L"
    return "L" if x < 0 else "R"


GAUGE_MATERIAL = "interior_misc/int_gauges.materialbin"
GAUGE_FOLDER = "textures/gauges/swatches/"


@lru_cache(maxsize=1)
def gauge_donor():
    return json.loads(files(__package__).joinpath("fh4-gauge-parameters-v1.json").read_text(encoding="utf-8"))


def animation_probe():
    """EXPANDED_GARAGE_ANIMATION_PROBE=<native car ZIP>: ship its animation stack unchanged (bisection)."""
    value = os.environ.get("EXPANDED_GARAGE_ANIMATION_PROBE")
    return Path(value) if value else None


def probe_members(donor, alias):
    out = {}
    with ZipFile(donor) as archive:
        for name in archive.namelist():
            low = name.casefold()
            if low.startswith("animations/") and low.endswith(".gsf"):
                out[f"animations/{alias}.gsf"] = archive.read(name)
            elif low.startswith("animations/") and low.endswith(".gr2"):
                out[low] = archive.read(name)
            elif low.startswith("scene/") and low.endswith("_skeleton.gr2"):
                out[f"scene/{alias}_skeleton.gr2"] = archive.read(name)
    return out


def raw_member(root, ir, suffix):
    for member in ir.get("raw_members", ()):
        if member["name"].casefold().endswith(suffix):
            return (root / "blobs" / member["provenance"]["asset"]).read_bytes()
    return None


def livery_sources(root, ir):
    """{basename: bytes} of the FM4 car's liverymasks/ members."""
    out = {}
    for member in ir.get("raw_members", ()):
        name = member["name"].casefold()
        if "/liverymasks/" in name:
            out[name.rsplit("/", 1)[-1]] = (root / "blobs" / member["provenance"]["asset"]).read_bytes()
    return out


OVERLAP_CELL = 0.002   # metres


def surface_cells(draw):
    """Quantised centroids and unit normals of a draw's triangles."""
    tri = draw.positions[draw.indices]
    normal = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
    area = np.linalg.norm(normal, axis=1)
    keep = area > 1e-10
    return np.rint(tri[keep].mean(axis=1) / OVERLAP_CELL).astype(np.int64), normal[keep] / area[keep, None]


def exterior_surface_keys(draws):
    keys = {}
    for draw in draws:
        cells, normals = surface_cells(draw)
        for cell, normal in zip(map(tuple, cells), normals):
            keys.setdefault(cell, normal)
    return keys


NEIGHBOURS = [(x, y, z) for x in (-1, 0, 1) for y in (-1, 0, 1) for z in (-1, 0, 1)]


def exterior_overlap(draws, keys):
    """Share of a component's LOD0 triangles that coincide (centroid within ~2 mm, parallel) with exterior LOD0."""
    hits = total = 0
    for draw in draws:
        if draw.lod != 0:
            continue
        cells, normals = surface_cells(draw)
        total += len(cells)
        for cell, normal in zip(cells, normals):
            for dx, dy, dz in NEIGHBOURS:
                other = keys.get((cell[0] + dx, cell[1] + dy, cell[2] + dz))
                if other is not None and abs(float(other @ normal)) > 0.95:
                    hits += 1
                    break
    return hits / total if total else 0.0


# Cockpit-only parts carry draw mask 38 (2|4|32) and the body 5 (1|4): both draw in the views of bit 4. FM4's
# cabin copy of the window trim (a_pillar) lies 0.06-0.6 mm off the body's own trim, partly crossing it, and the
# two flickered along the glass edges (owner, fix11: ACU_42_NSX_02 416 pairs, POR_CaymanS_06 300;
# .scratch/fh4-wiper-pillar-audit). The coinciding triangles go to a model without bit 4: the cockpit cameras
# (32) still draw the cabin copy, every other view only the body's.
BODY_SHELL_DRAW = 34
IMPACT_MASK_GAMES = ("fh1", "fm4", "fm3", "fm2")   # fh1_effects.impact_mask from the damage atlas pair
BODY_SHELL_SUFFIX = "_bodyshell"


BODY_SHELL_STEP_M = 0.002          # exterior surface sample spacing
BODY_SHELL_REACH_M = 0.0016        # a cabin triangle point to the nearest exterior sample (in-plane <= 1.41 mm + gap)
BODY_SHELL_FACING = 0.9            # same-facing only: FM3 frit backsides (matte_colors) are authored second sides
# Window models: the outward side of the cabin frit (FM3 POR_CaymanS_06 glassFint black_glass: median 0.9 mm, P90
# 11 mm off glassF's, crossing it) belongs to the exterior's; its backside stays (fh4-cayman-autoshow-audit).
WINDOW_FRIT_REACH_M = 0.015


def surface_samples(draws, low, high, step=BODY_SHELL_STEP_M):
    """(points, unit normals) about `step` apart over the opaque triangles of `draws` inside the box low..high."""
    points, normals = [], []
    for draw in draws:
        tri = draw.positions[draw.indices].astype(np.float64)
        inside = np.all((tri.max(1) >= low) & (tri.min(1) <= high), axis=1)
        tri = tri[inside]
        if not len(tri):
            continue
        normal = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
        area = np.linalg.norm(normal, axis=1)
        keep = area > 1e-12
        tri, normal = tri[keep], normal[keep] / area[keep, None]
        edge = np.max(np.linalg.norm(tri - np.roll(tri, 1, axis=1), axis=2), axis=1)
        counts = np.maximum(1, np.ceil(edge / step).astype(int))
        for n in np.unique(counts):
            group = counts == n
            u, v = np.meshgrid(np.linspace(0, 1, n + 1), np.linspace(0, 1, n + 1))
            inside = (u + v) <= 1 + 1e-9
            u, v = u[inside], v[inside]
            a, b, c = tri[group, 0], tri[group, 1], tri[group, 2]
            grid = a[:, None] + u[None, :, None] * (b - a)[:, None] + v[None, :, None] * (c - a)[:, None]
            points.append(grid.reshape(-1, 3))
            normals.append(np.repeat(normal[group], len(u), axis=0))
    if not points:
        return np.zeros((0, 3)), np.zeros((0, 3))
    return np.concatenate(points), np.concatenate(normals)


CABIN_DECALS = ("badge", "emblem")
CABIN_DECAL_REACH_M = 0.002     # a cabin decal point to the exterior decal surface
CABIN_DECAL_SHARE = 0.8         # area share of an island on the exterior decal to move the island
# Along the cabin decal's own normal, the exterior decal may lie this deep (in front or behind) and this far aside:
# HON_HPDRallyFit_10 a_pillar badge sits 1.3-3.4 mm (-X) and 5.5-7.3 mm (+X) under bodylivery race_livery_badge,
# beyond CABIN_DECAL_REACH_M, and the right sticker still showed twice (owner, review A).
CABIN_DECAL_DEPTH_M = 0.008
CABIN_DECAL_ASIDE_M = 0.0015


def cabin_badge_split(draws, decals):
    """(copies, rest): whole islands of a cockpit part's translucent decals (badge, emblem) that repeat exterior
    decals, apart from the others. A triangle lies on the exterior when its centre and three inner points are within
    CABIN_DECAL_REACH_M of an exterior decal facing the same way; an island moves when CABIN_DECAL_SHARE of its area
    does, else it stays whole (a sticker is never cut).

    HON_HPDRallyFit_10 a_pillar `badge` repeats bodylivery race_livery_badge (62 crossing pairs, 247 centres within
    2 mm) and its `emblem` 52 of 52 exterior emblem triangles: the right-hand sticker showed twice in the showroom
    (owner, fixes16). A centre test alone claimed 419 of 453 badge triangles. EXPANDED_GARAGE_CABIN_DECALS=off."""
    from scipy.spatial import cKDTree
    if os.environ.get("EXPANDED_GARAGE_CABIN_DECALS") == "off" or not decals:
        return [], draws
    candidates = [d for d in draws if d.lod == 0 and d.source_material.casefold() in CABIN_DECALS and len(d.indices)]
    if not candidates:
        return [], draws
    p = np.concatenate([d.positions for d in candidates])
    points, normals = surface_samples(decals, p.min(0) - .01, p.max(0) + .01, step=.001)
    if not len(points):
        return [], draws
    tree = cKDTree(points)
    shell, rest = [], []
    for d in draws:
        if not any(d is c for c in candidates):
            rest.append(d)
            continue
        t = d.positions[d.indices].astype(np.float64)
        n = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
        area = np.linalg.norm(n, axis=1)
        n = n / np.maximum(area, 1e-12)[:, None]
        centre = t.mean(1)
        probes = np.stack([centre] + [(centre + t[:, k]) / 2 for k in range(3)], axis=1).reshape(-1, 3)
        distance, nearest = tree.query(probes, k=min(16, len(points)), distance_upper_bound=CABIN_DECAL_REACH_M)
        found = nearest < len(points)
        facing = np.einsum("ikj,ij->ik", normals[np.where(found, nearest, 0)], np.repeat(n, 4, axis=0))
        ok = (found & (facing > BODY_SHELL_FACING)).any(axis=1).reshape(-1, 4).all(axis=1)
        if os.environ.get("EXPANDED_GARAGE_CABIN_DECAL_DEPTH") != "off":
            # The same sticker a few millimetres deeper: an exterior sample on the probe's normal line, within
            # CABIN_DECAL_DEPTH_M along it and CABIN_DECAL_ASIDE_M off it, facing the same way.
            normal4 = np.repeat(n, 4, axis=0)
            hits = np.zeros(len(probes), bool)
            for row, near in enumerate(tree.query_ball_point(probes, r=CABIN_DECAL_DEPTH_M + CABIN_DECAL_ASIDE_M)):
                if not near:
                    continue
                rel = points[near] - probes[row]
                depth = rel @ normal4[row]
                aside = np.linalg.norm(rel - depth[:, None] * normal4[row], axis=1)
                hits[row] = ((aside <= CABIN_DECAL_ASIDE_M) & (np.abs(depth) <= CABIN_DECAL_DEPTH_M)
                             & (normals[near] @ normal4[row] > BODY_SHELL_FACING)).any()
            ok |= hits.reshape(-1, 4).all(axis=1)
        island = welded_sections(d)
        hit = np.zeros(len(t), bool)
        for label in np.unique(island):
            member = island == label
            if area[member & ok].sum() >= CABIN_DECAL_SHARE * max(area[member].sum(), 1e-12):
                hit |= member
        for group, mask in ((shell, hit), (rest, ~hit)):
            if mask.any():
                group.append(subset_draw(d, mask))
    return shell, rest


EXACT_COPY_M = 0.0003   # vertex to vertex of an exterior triangle repeating a cabin one (quantisation included)


def exact_copies(tri, normal, reference):
    """Bool per triangle of `tri` (n, 3, 3): every corner within EXACT_COPY_M of a corner of one `reference`
    triangle and each of those corners matched, in any order, facing the same way.

    The sampled test left exact repeats in the cabin copy: CHE_CamaroZ28_69 a_pillar 5 body and 2 chrome
    triangles over the hood stripe (they showed through a custom paint, owner fixes16), ALF_ZagatoTZ3Stradale_12
    14 body, 24 plastic2, 11 frame, HON_HPDRallyFit_10 28 body and 25 plastic2. EXPANDED_GARAGE_SHELL_EXACT=off."""
    from scipy.spatial import cKDTree
    out = np.zeros(len(tri), bool)
    if not len(reference) or not len(tri) or os.environ.get("EXPANDED_GARAGE_SHELL_EXACT") == "off":
        return out
    centres = reference.mean(axis=1)
    rn = np.cross(reference[:, 1] - reference[:, 0], reference[:, 2] - reference[:, 0])
    rn /= np.maximum(np.linalg.norm(rn, axis=1, keepdims=True), 1e-12)
    k = min(8, len(centres))
    dist, near = cKDTree(centres).query(tri.mean(axis=1), k=k, distance_upper_bound=4 * EXACT_COPY_M)
    near = near.reshape(len(tri), -1)
    for column in range(near.shape[1]):
        j = near[:, column]
        valid = j < len(centres)
        if not valid.any():
            continue
        rows = np.nonzero(valid)[0]
        ref = reference[j[rows]]
        d = np.linalg.norm(tri[rows][:, :, None] - ref[:, None], axis=3)            # (m, 3, 3)
        match = (d.min(axis=2) < EXACT_COPY_M).all(axis=1) & (d.min(axis=1) < EXACT_COPY_M).all(axis=1)
        facing = np.einsum("nc,nc->n", normal[rows], rn[j[rows]]) > BODY_SHELL_FACING
        out[rows] |= match & facing
    return out


FRIT_LABELS = ("black_glass", "frit")


def frit_crossings(tri, frit):
    """Bool per cabin triangle crossing an exterior windscreen frit triangle (fh4_lamp_layers.crossings).

    ALF_ZagatoTZ3Stradale_12 a_pillar black runs through glassF black_glass in 40 triangle pairs: dark triangles on
    the pillar from outside (owner, fixes16). Only the crossing triangles go to the cabin-only copy; the rest of
    the inner trim stays. EXPANDED_GARAGE_SHELL_FRIT_CROSSING=off."""
    from . import fh4_lamp_layers
    out = np.zeros(len(tri), bool)
    if not len(frit) or not len(tri) or os.environ.get("EXPANDED_GARAGE_SHELL_FRIT_CROSSING") == "off":
        return out
    for start in range(0, len(tri), 200):
        i, _ = fh4_lamp_layers.crossings(tri[start:start + 200], frit)
        out[start + np.unique(i)] = True
    return out


def body_shell_split(draws, reference, window=False):
    """(coinciding, rest): the opaque LOD0 triangles of a cockpit part lying on an exterior surface that faces the
    same way, apart from the others. A triangle coincides when its centroid and three inner points (halfway to
    each corner) all lie within BODY_SHELL_REACH_M of the exterior `reference` surface (sampled every
    BODY_SHELL_STEP_M), facing within BODY_SHELL_FACING.

    The first test matched centroids in 2 mm cells keeping one normal per cell: in the dense FM3 POR_CaymanS_06
    cowl another face took the cell and 28 white matte_colors triangles stayed on both passes (owner, wp01;
    .scratch/fh4-cayman-autoshow-audit), and it never matched a frit triangulated otherwise (glassF / glassFint:
    156 crossing pairs). `window`: a pane model, whose opaque triangles go by their centre alone within
    WINDOW_FRIT_REACH_M, facing as the exterior. EXPANDED_GARAGE_BODY_SHELL=off: none."""
    from scipy.spatial import cKDTree
    from .fh4_wiper import _subset
    opaque = [d for d in draws if d.lod == 0 and not d.transparent]
    if os.environ.get("EXPANDED_GARAGE_BODY_SHELL") == "off" or not opaque or not reference:
        return [], list(draws)
    corners = np.concatenate([d.positions[d.indices].reshape(-1, 3) for d in opaque]).astype(np.float64)
    margin = WINDOW_FRIT_REACH_M if window else 0.005
    low, high = corners.min(0) - margin, corners.max(0) + margin
    trees = {}

    def surface(material):
        """(tree, normals) of the reference; on pane models only its draws of the same source material."""
        if material not in trees:
            chosen = [d for d in reference if not window or d.source_material.casefold() == material]
            points, normals = surface_samples(chosen, low, high)
            trees[material] = (cKDTree(points), normals, len(points)) if len(points) else None
        return trees[material]
    cached = []

    def reference_triangles():
        if not cached:
            chosen = [d.positions[d.indices].astype(np.float64) for d in reference if len(d.indices)]
            ref = np.concatenate(chosen) if chosen else np.zeros((0, 3, 3))
            keep = np.all((ref.max(1) >= low) & (ref.min(1) <= high), axis=1)
            cached.append(ref[keep])
        return cached[0]
    frits = []

    def frit_triangles():
        if not frits:
            chosen = [d.positions[d.indices].astype(np.float64) for d in reference
                      if len(d.indices) and d.source_material.casefold().startswith(FRIT_LABELS)]
            ref = np.concatenate(chosen) if chosen else np.zeros((0, 3, 3))
            frits.append(ref[np.all((ref.max(1) >= low) & (ref.min(1) <= high), axis=1)])
        return frits[0]
    shell, rest = [], []
    for draw in draws:
        if draw.lod != 0 or draw.transparent:
            rest.append(draw)
            continue
        found_surface = surface(draw.source_material.casefold() if window else None)
        if found_surface is None:
            rest.append(draw)
            continue
        tree, normals, count = found_surface
        tri = draw.positions[draw.indices].astype(np.float64)
        normal = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
        area = np.linalg.norm(normal, axis=1)
        normal = normal / np.maximum(area, 1e-12)[:, None]
        centre = tri.mean(1)
        probes = np.stack([centre] + [(centre + tri[:, k]) / 2 for k in range(3)], axis=1)   # (n, 4, 3)
        # Any same-facing sample in reach among the nearest: other faces crowd the cowl and the frit band.
        reach = WINDOW_FRIT_REACH_M if window else BODY_SHELL_REACH_M
        distance, nearest = tree.query(probes.reshape(-1, 3), k=min(64 if window else 16, count),
                                       distance_upper_bound=reach)
        distance, nearest = distance.reshape(len(probes) * 4, -1), nearest.reshape(len(probes) * 4, -1)
        found = nearest < count
        facing = np.einsum("ikj,ij->ik", normals[np.where(found, nearest, 0)], np.repeat(normal, 4, axis=0))
        ok = (found & (facing >= BODY_SHELL_FACING)).any(axis=1).reshape(-1, 4)
        ok = ok[:, 0] if window else ok.all(axis=1)
        if not window:
            ok |= exact_copies(tri, normal, reference_triangles())
            ok |= frit_crossings(tri, frit_triangles())
        hit = ok & (area > 1e-12)
        for part, mask in ((shell, hit), (rest, ~hit)):
            sub = _subset(draw, mask)
            if sub is not None:
                part.append(sub)
    return shell, rest


def gauge_texture_parameters(root, ir, alias, library=None):
    """({(gauge_emissive, int_gauges): (version, MTPR)}, {member: swatchbin}) for the car's own dial art.

    FM4 dial faces (`gauge_emissive`) sample the cockpit atlas interior_LOD0.xds with atlas UVs (the IR draws
    already carry the FM4 UV transform). Its alpha is FM4's label cut-out mask, 0 over the dials, so the
    diffuse is written opaque (int_gauges alpha-tests). The night illumination keeps the bright marks only.
    EXPANDED_GARAGE_GAUGE_TEXTURES=off falls back to the untextured dial (bisection switch)."""
    if os.environ.get("EXPANDED_GARAGE_GAUGE_TEXTURES") == "off":
        return {}, {}
    atlas = raw_member(root, ir, "/interior_lod0.xds")
    from .fh4_presentation import swatch_bc7 as swatch, xds_codec
    codec = xds_codec(None)
    if atlas is None or codec is None:
        return {}, {}
    width, height, rgba = codec[0](atlas)
    pixels = np.frombuffer(bytes(rgba), np.uint8).reshape(height, width, 4).copy()
    pixels[..., 3] = 255
    luminance = pixels[..., :3].astype(np.float32).mean(axis=2)
    # Native illumination (ACU_RSXTypeS_02 gauges LITE): coloured marks on black, alpha = the same marks
    # (correlation 0.96 with their brightness); an all-255 alpha lit nothing.
    glow = np.clip((luminance - 120) / 80, 0, 1)
    lit = np.zeros_like(pixels)
    lit[..., :3] = np.where((glow > 0)[..., None], pixels[..., :3], 0)   # swatch() premultiplies by alpha
    lit[..., 3] = np.round(255 * glow).astype(np.uint8)
    donor = gauge_donor()
    folder = "\\".join(("Game:", "Media", "cars", alias.casefold(), *GAUGE_FOLDER.strip("/").split("/"), ""))
    textures, members = {}, {}
    for role, image in (("diff", pixels), ("lite", lit)):
        name = f"{alias.casefold()}_gauges_{role}_{uuid.uuid5(uuid.NAMESPACE_URL, f'urn:fh4-expanded-garage:{alias}:gauges:{role}')}"
        members[GAUGE_FOLDER + name + ".swatchbin"] = swatch(name, width, height, image.tobytes())
        textures[donor["diffuse" if role == "diff" else "illumination"]] = folder + name + ".swatchbin"
    from . import fh4_mtpr
    mtpr = fh4_mtpr.set_textures(bytes.fromhex(donor["mtpr"]), textures, tuple(donor["version"]))
    parameters = {("gauge_emissive", GAUGE_MATERIAL): (tuple(donor["version"]), mtpr)}
    from . import fh4_digital_dash
    dash_parameters, dash_members = fh4_digital_dash.parameters(root, ir, alias, donor, GAUGE_MATERIAL)
    parameters.update(dash_parameters)
    members.update(dash_members)
    if library is not None:
        parameters.update(cockpit_atlas_parameters(library, textures[donor["diffuse"]],
                                                   cockpit_texel_scales(raw_member(root, ir, "/shadersettings.xml"),
                                                                       ir["vehicle"].get("source_game", "fm4"))))
        parameters.update(needle_parameters(library, textures[donor["diffuse"]]))
    return parameters, members


NEEDLE_MATERIAL = "interior_misc/gauge_needle.materialbin"
NEEDLE_GLOW_FALLBACK = (1.0, 1.0, 1.0)   # the library block's EmissiveColorColorParam


def needle_glow(root, ir, needles):
    """Linear RGB of the needle's lit colour: the area-weighted median of the bright cockpit-atlas texels
    under the FM4 needle triangles (SX4: the red face, not the dark hub).

    The lit needle draws EmissiveColorColorParam: natives with red needles set it red (BMW_M5_95, AUD_R8Plus_13:
    0.58, 0, 0, even over a grey diffuse). The library white turned our textured red needles white once the
    dash lights came on (owner, visual-42: red in ForzaVista, white on the road)."""
    atlas = raw_member(root, ir, "/interior_lod0.xds")
    from .fh4_presentation import xds_codec
    codec = xds_codec(None)
    if atlas is None or codec is None or not needles:
        return NEEDLE_GLOW_FALLBACK
    width, height, rgba = codec[0](atlas)
    pixels = np.frombuffer(bytes(rgba), np.uint8).reshape(height, width, 4)[..., :3].astype(np.float64)
    colours, weights = [], []
    for draw in needles:
        corners = draw.positions[draw.indices]
        area = np.linalg.norm(np.cross(corners[:, 1] - corners[:, 0], corners[:, 2] - corners[:, 0]), axis=1) / 2
        for bary in ((1/3, 1/3, 1/3), (0.6, 0.2, 0.2), (0.2, 0.6, 0.2), (0.2, 0.2, 0.6)):
            point = sum(draw.uv0[draw.indices[:, k]] * bary[k] for k in range(3))
            x = np.clip((point[:, 0] % 1) * width, 0, width - 1).astype(int)
            y = np.clip((point[:, 1] % 1) * height, 0, height - 1).astype(int)
            colours.append(pixels[y, x])
            weights.append(area)
    colours, weights = np.concatenate(colours), np.concatenate(weights)
    bright = colours.max(axis=1) > 60
    if not bright.any() or weights[bright].sum() <= 0:
        return NEEDLE_GLOW_FALLBACK
    colours, weights = colours[bright], weights[bright]
    order = np.argsort(colours.mean(axis=1))
    cumulative = np.cumsum(weights[order])
    median = colours[order][np.searchsorted(cumulative, cumulative[-1] / 2)]
    return tuple(float(round((c / 255) ** 2.2, 4)) for c in median)


def needle_parameters(library, atlas_path):
    """{(gauge_needle, gauge_needle): (version, MTPR)}: the needle's colour from the FM4 cockpit atlas.

    FM4 needles carry no colour of their own: UV0 points at the needle strip of interior_LOD0.xds (SX4: red
    face, dark hub; RUF: white; Integra: yellow). The library block draws DiffuseColorColorParam 0.58 grey
    with its diffuse texture off, so every converted needle read white (owner, visual-40). Native red
    needles set the same colour parameter (FOR_EscortRSCosworth_92, BMW_M5_95: 0.72, 0, 0). Here the
    library block's own diffuse slot (CH1, the slot int_gauges and the cabin atlas use) takes the atlas,
    switched on, under a white colour. EXPANDED_GARAGE_NEEDLE_TEXTURE=off keeps the library needle."""
    if os.environ.get("EXPANDED_GARAGE_NEEDLE_TEXTURE") == "off":
        return {}
    from . import fh4_mtpr
    body, version = library_mtpr(library, NEEDLE_MATERIAL)
    patched = fh4_mtpr.patch(body, {"CH1DiffColTextureSwitchBool": 1,
                                    "DiffuseColorColorParam": (1.0, 1.0, 1.0, 0.0)}, version)
    return {("gauge_needle", NEEDLE_MATERIAL): (tuple(version), fh4_mtpr.set_textures(patched, {ATLAS_DIFFUSE: atlas_path}, version))}


ATLAS_DIFFUSE = 0x810e7224   # int_ch1diffnormglossalpha CH1 diffuse texture (same slot as int_gauges)
EXTERIOR_FOLDER = "textures/exterior/swatches/"


@lru_cache(maxsize=None)
def _library_archive(path, stamp):
    return ZipFile(path)


@lru_cache(maxsize=4096)
def library_member(library, member):
    """A member of the shared material library. One open archive per build: reopening Materials.zip for every
    material parsed its directory 1,143 times per car (75 s of a 292 s ACU_TSX_10 build)."""
    path = Path(library).resolve()
    return _library_archive(str(path), path.stat().st_mtime_ns).read(member)


def library_mtpr(library, member):
    data = library_member(str(library), member)
    _, geometry = previous_readers()
    return next((data[b["offset"]:b["offset"] + b["size"]], b["version"])
                for b in geometry.blobs(data) if b["tag"] == "MTPR")


def exterior_atlas_parameters(root, ir, alias, library):
    """({(emblem|badge, m_002): (version, MTPR)}, {member: swatchbin}): FM4 nodamage_LOD0.xds as the
    opaque diffuse of the native badge shader. EXPANDED_GARAGE_EXTERIOR_ATLAS=off keeps plain chrome."""
    if os.environ.get("EXPANDED_GARAGE_EXTERIOR_ATLAS") == "off" or library is None:
        return {}, {}
    atlas = raw_member(root, ir, "/nodamage_lod0.xds") or raw_member(root, ir, "/nodamage.xds")
    from .fh4_presentation import swatch_bc7 as swatch, xds_codec
    codec = xds_codec(None)
    if atlas is None or codec is None:
        return {}, {}
    width, height, rgba = codec[0](atlas)
    pixels = np.frombuffer(bytes(rgba), np.uint8).reshape(height, width, 4).copy()
    pixels[..., 3] = 255   # swatch() premultiplies; FM4 alpha here is a paint/dirt mask, not coverage
    name = f"{alias.casefold()}_nodamage_diff_{uuid.uuid5(uuid.NAMESPACE_URL, f'urn:fh4-expanded-garage:{alias}:nodamage:diff')}"
    folder = "\\".join(("Game:", "Media", "cars", alias.casefold(), *EXTERIOR_FOLDER.strip("/").split("/"), ""))
    from . import fh4_mtpr
    from .fh4_material_contract import EXTERIOR_ATLAS_GLOSS, EXTERIOR_ATLAS_MATERIAL
    member = EXTERIOR_ATLAS_MATERIAL + ".materialbin"
    body, version = library_mtpr(library, member)
    out = {}
    for label, gloss in EXTERIOR_ATLAS_GLOSS.items():
        patched = fh4_mtpr.patch(body, {"CH1DiffColTextureSwitchBool": 1, "CH1OpacityMaskSwitchBool": 0,
                                        "DiffuseColorGroupColorParam": (1.0, 1.0, 1.0, 1.0),
                                        "GlossA_floatVal": gloss}, version)
        out[(label, member)] = (tuple(version), fh4_mtpr.set_textures(
            patched, {ATLAS_DIFFUSE: folder + name + ".swatchbin"}, version))
    return out, {EXTERIOR_FOLDER + name + ".swatchbin": swatch(name, width, height, pixels.tobytes())}


SHADER_SECTION = re.compile(r"<\s*(cockpit_\w+)\s*>(.*?)<\s*/\s*\1\s*>", re.S | re.I)
SHADER_VALUE = re.compile(r'<\s*(\w+)\s+value\s*=\s*"([^"]+)"', re.I)


COCKPIT_PROFILE = {"fm3": "fm3", "fm2": "fm2"}   # source game -> shared Normal.xml profile; others (FH1 = FM4) fm4


def cockpit_texel_scales(car_settings=None, source_game="fm4"):
    """{cockpit class: texel multiplier (linear)}: the source game's shared Normal.xml profile
    (<game>-cockpit-shading-v1.json; FM4 and FH1 share one) overridden by the car's own ShaderSettings.xml.
    FM3 scales only plastic and mottled: FM4's metal 0.002 times the FH4 shader's 0.02 floor turned the FM3
    POR_997GT2_08 steering crest into flat grey (fh4-badge-research). EXPANDED_GARAGE_COCKPIT_PROFILE=fm4: the FM4
    profile for every game. EXPANDED_GARAGE_COCKPIT_SCALE=off gives 1 everywhere."""
    if os.environ.get("EXPANDED_GARAGE_COCKPIT_SCALE") == "off":
        return {}
    profile = "fm4"
    if os.environ.get("EXPANDED_GARAGE_COCKPIT_PROFILE") != "fm4":
        profile = COCKPIT_PROFILE.get(str(source_game).casefold(), "fm4")
    record = json.loads(files(__package__).joinpath(f"{profile}-cockpit-shading-v1.json").read_text(encoding="utf-8"))
    priority = record["priority"]
    scales = {name: entry["scale"] for name, entry in record["techniques"].items()}
    if car_settings:
        for technique, body in SHADER_SECTION.findall(car_settings.decode("utf-8", "replace")):
            values = {k: float(v) for k, v in SHADER_VALUE.findall(body)}
            key = next((k for k in priority if k in values), None)
            if key is not None and np.isfinite(values[key]):
                scales[technique.casefold()[len("cockpit_"):]] = values[key]
    return scales


LAMP_FOLDER = "textures/lights/swatches/"
LIVERY_FOLDER = "textures/livery/swatches/"   # race livery diffuse (fh4_source_atlas)
REFLECTOR_GLOSS = 0.85
LAMP_DETAIL_MATERIAL = "exterior_lights/lbk_ch1_custom.materialbin"   # fh4_source_atlas.textured_lamps
LAMP_DETAIL_UPGRADES = {
    "exterior_lights/lights_smooth_ch1.materialbin": (LAMP_DETAIL_MATERIAL,
                                                      "exterior_donotuse/emissive_001.materialbin"),
    "exterior_glass/gls_colored.materialbin": ("exterior_litglass/gls_ch1diffusemasklite_ch2normalpha.materialbin",),
    "exterior_glass/gls_clear.materialbin": ("exterior_litglass/gls_ch1diffusemasklite_ch2normalpha.materialbin",)}
LAMP_GLOW_TEXTURE = 0x8f890e20   # lights_smooth_ch1 texture slot (donor: _library lightglows/light_32_lite)


def unmasked_headlights(root, ir, pixels, far=False):
    """Glow mask (atlas alpha) under lamp faces the source left at zero, opened to full. FM3 PAN_50_LMP01_02
    authored alpha 0 under every `head_light` and `tail_light_lod0` texel (FM3 had no night racing), so its lamps
    never lit in FH4 (owner: headlights, then the tail lamps, which threw light but stayed dark). Only draws whose
    texels are all dark (90th percentile < 16) change. EXPANDED_GARAGE_HEADLIGHT_MASK=source keeps the source alpha;
    =head opens headlights only, as before."""
    if os.environ.get("EXPANDED_GARAGE_HEADLIGHT_MASK") == "source":
        return pixels
    from PIL import Image, ImageDraw
    from .fh4_material_contract import LAMP_SURFACES
    heads_only = os.environ.get("EXPANDED_GARAGE_HEADLIGHT_MASK") == "head"
    height, width = pixels.shape[:2]
    mask = None
    for model in ir["sections"]["geometry"]["data"]["models"]:
        if not model["role"].startswith("exterior"):
            continue
        for _, d in load_draws(root, model, source_game=ir["vehicle"]["source_game"]):
            surface = d.source_material.casefold()
            if (d.lod > 0) != far or not (surface.startswith("head_light") if heads_only else surface in LAMP_SURFACES):
                continue
            uv = d.uv0[d.indices] % 1                                     # (n, 3, 2)
            x = np.clip((uv[..., 0] * width).astype(int), 0, width - 1)
            y = np.clip((uv[..., 1] * height).astype(int), 0, height - 1)
            if np.percentile(pixels[y, x, 3], 90) >= 16:
                continue
            if mask is None:
                mask = Image.new("L", (width, height), 0)
            draw = ImageDraw.Draw(mask)
            for tri in uv:
                draw.polygon([(float(u * width), float(v * height)) for u, v in tri], fill=255, outline=255)
    if mask is None:
        return pixels
    out = pixels.copy()
    out[..., 3] = np.maximum(out[..., 3], np.asarray(mask))
    return out


def lamp_glow_path(alias, role):
    """(member, Game: path) of the car's lamp glow swatch: role `lite` (lights_LOD0.xds) or `lite_lod15`."""
    name = f"{alias.casefold()}_lights_{role}_{uuid.uuid5(uuid.NAMESPACE_URL, f'urn:fh4-expanded-garage:{alias}:lights:{role}')}"
    path = "\\".join(("Game:", "Media", "cars", alias.casefold(), *LAMP_FOLDER.strip("/").split("/"), "")) + name + ".swatchbin"
    return LAMP_FOLDER + name + ".swatchbin", path


def lamp_texture_parameters(root, ir, alias, library=None):
    """({(lamp label, lights_smooth_ch1): (version, MTPR)}, {member: swatchbin}): the donor lamp block with its
    glow texture pointed at the car's own FM4 lamp atlas (lights_LOD0.xds; alpha is FM4's glow mask).

    The donor slot held _library lightglows/light_32_lite (256x256); FM4 lamp UV0 addresses its own atlas, so
    the donor pattern was stretched into blocks on the lenses (owner, visual-35: the high-mount stop lamp).
    LOD1-5 draws read lights.xds, a separate layout, through `<label>_lod15` MatIs (fh4_source_atlas).
    EXPANDED_GARAGE_LAMP_TEXTURE=off keeps the donor texture."""
    if os.environ.get("EXPANDED_GARAGE_LAMP_TEXTURE") == "off":
        return {}, {}
    from .fh4_presentation import swatch_bc7, xds_codec
    from .fh4_source_atlas import far_name, reflector_template
    codec = xds_codec(None)
    near = raw_member(root, ir, "/lights_lod0.xds") or raw_member(root, ir, "/lights.xds")
    if near is None or codec is None:
        return {}, {}
    far = raw_member(root, ir, "/lights.xds") or near
    from . import fh4_mtpr
    out, payloads = {}, {}
    if library is not None:
        from .fh4_material_contract import EXTERIOR_ATLAS_MATERIAL
        member = EXTERIOR_ATLAS_MATERIAL + ".materialbin"
        reflector, badge_version = reflector_template(library)
    for role, atlas in (("lite", near), ("lite_lod15", far)):
        width, height, rgba = codec[0](atlas)
        pixels = np.frombuffer(bytes(rgba), np.uint8).reshape(height, width, 4)
        pixels = unmasked_headlights(root, ir, pixels, far=role != "lite")
        swatch, path = lamp_glow_path(alias, role)   # not `member`: the reflector loop below reads that name
        payloads[swatch] = swatch_bc7(Path(swatch).stem, width, height, pixels.tobytes())
        named = (lambda label: label) if role == "lite" else far_name
        for label in fh4_model.LAMP_FUNCTIONS:
            block = fh4_model.lamp_parameters(label, fh4_model.LAMP_MATERIAL,
                                              source_game=ir["vehicle"]["source_game"])
            version = tuple(fh4_model.lamp_donor()["version"])
            out[(named(label), fh4_model.LAMP_MATERIAL)] = (version, fh4_mtpr.set_textures(block, {LAMP_GLOW_TEXTURE: path}, version))
        if library is not None:
            # textured_reflector / reflector: the badge shader with the lamp atlas as its diffuse.
            for label in ("textured_reflector", "reflector"):
                out[(named(label), member)] = (tuple(badge_version), fh4_mtpr.set_textures(
                    reflector, {ATLAS_DIFFUSE: path}, badge_version))
    return out, payloads


def cockpit_atlas_parameters(library, atlas_path, scales=None):
    """{(FM4 class, plastic_perforated_004): (version, MTPR)}: the library block with its diffuse texture
    switched on and pointed at the car's cockpit atlas, normal/AO/opacity layers off, the FM4 class texel scale as tint and the
    class gloss. EXPANDED_GARAGE_COCKPIT_ATLAS=off keeps the untextured library materials."""
    if os.environ.get("EXPANDED_GARAGE_COCKPIT_ATLAS") == "off":
        return {}
    from . import fh4_mtpr
    from .fh4_material_contract import COCKPIT_ATLAS_GLOSS, COCKPIT_ATLAS_MATERIAL
    member = COCKPIT_ATLAS_MATERIAL + ".materialbin"
    body, version = library_mtpr(library, member)
    out = {}
    for label, gloss in COCKPIT_ATLAS_GLOSS.items():
        patched = fh4_mtpr.patch(body, {
            "CH1DiffColTextureSwitchBool": 1, "CH1NormalMapSwitchBool": 0, "CH1LocalAOSwitchBool": 0,
            "CH1OpacityMaskSwitchBool": 0,
            "DiffuseColorGroupColorParam": (1.0, 1.0, 1.0, 1.0), "GlossA_floatVal": gloss,
            # FM4 cockpit_<class> scales the atlas texel in linear light (cockpit_texel_scales).
            "DiffTintColorParam": (*(min(1.0, max(0.0, (scales or {}).get(label, 1.0))),) * 3, 1.0),
            "GlossB_floatVal": gloss}, version)
        out[(label, member)] = (tuple(version), fh4_mtpr.set_textures(patched, {ATLAS_DIFFUSE: atlas_path}, version))
    return out


def wood_parameters(root, ir, alias, library):
    """({(CABIN_WOOD, material): (version, MTPR)}, {member: swatchbin}): the car's wood.xds on the textured cabin
    shader, times the source cockpit_wood texel scale. Empty without the texture or with
    EXPANDED_GARAGE_COCKPIT_WOOD=off (the plain fallback)."""
    if library is None or os.environ.get("EXPANDED_GARAGE_COCKPIT_WOOD") == "off":
        return {}, {}
    from . import fh4_mtpr, fh4_source_atlas
    from .fh4_material_contract import CABIN_WOOD, CABIN_WOOD_GLOSS, COCKPIT_ATLAS_MATERIAL
    textures = fh4_source_atlas.Textures(root, ir, alias)
    diffuse = textures.swatch("/wood.xds", "diff")
    if diffuse is None:
        return {}, {}
    scale = cockpit_texel_scales(raw_member(root, ir, "/shadersettings.xml"),
                                 ir["vehicle"].get("source_game", "fm4")).get("wood", 1.0)
    member = COCKPIT_ATLAS_MATERIAL + ".materialbin"
    body, version = library_mtpr(library, member)
    patched = fh4_mtpr.patch(body, {
        "CH1DiffColTextureSwitchBool": 1, "CH1NormalMapSwitchBool": 0, "CH1LocalAOSwitchBool": 0,
        "CH1OpacityMaskSwitchBool": 0, "DiffuseColorGroupColorParam": (1.0, 1.0, 1.0, 1.0),
        "GlossA_floatVal": CABIN_WOOD_GLOSS, "GlossB_floatVal": CABIN_WOOD_GLOSS,
        "DiffTintColorParam": (*(min(1.0, max(0.0, scale)),) * 3, 1.0)}, version)
    block = fh4_mtpr.set_textures(patched, {ATLAS_DIFFUSE: diffuse}, version)
    return {(CABIN_WOOD, member): (tuple(version), block)}, dict(textures.payloads)


def make_models(root, ir, identity, library):
    rows = ir["sections"]["physics"]["data"]["tables"]
    points = systems.hardpoints(root, ir)
    authored = {corner: points[p].meters for p, corner in systems.CORNER_IDS.items() if p in points}
    bones, corners = WheelTransformCompiler().compile(rows,authored)
    native_rig = NativeRuntimeRigCompiler()
    contract = NativeCarSceneContract(ir, identity["body_id"], root)
    geometry = ir["sections"]["geometry"]["data"]
    car_parameters, texture_payloads = gauge_texture_parameters(root, ir, identity["media_name"], library)
    lamp_parameters, lamp_payloads = lamp_texture_parameters(root, ir, identity["media_name"], library)
    car_parameters.update(lamp_parameters)
    texture_payloads.update(lamp_payloads)
    grouped = {category: defaultdict(list) for category in ("exterior", "cockpit", "wheel", "brake")}
    filtered = set()
    source_game = ir["vehicle"]["source_game"]
    gauge_poses = FH1_GAUGE_POSES if source_game == "fh1" else GAUGE_POSES
    # Sections differing only in case (FM4 SAT_SkyRedLine_07 wingRace/wingrace, FH1 NIS_R390_HZN_98
    # headlightR/headlightr) are one part: the first spelling keeps the draws of both.
    spelling = {category: {} for category in grouped}
    for source in geometry["models"]:
        role = source["role"]
        kind = "exterior" if role.startswith("exterior") else "brake" if role in ("caliper", "rotor") else role
        for section, draw in load_draws(root, source, source_game=source_game):
            if ((contract.use_component(role, section) or role=="cockpit" and section in gauge_poses)
                    and (kind == "wheel" and os.environ.get("EXPANDED_GARAGE_WHEEL_BLUR") != "off"
                         or not draw.source_material.casefold().startswith(("blur", "chrome_blur")))
                    and 0 <= draw.lod <= 5):
                section = spelling[kind].setdefault(section.casefold(), section)
                # Wheel blur MatIs go by the native names (blur_rim / blur_lip: ACU_NSX_16, ALF_8C_08, FOR_FiestaST_14):
                # FH1 chrome_blur_rim / chrome_blur_lip stayed drawn at rest with the wheel badge texture over the
                # whole rim (owner, ALF_ZagatoTZ3Stradale_12). EXPANDED_GARAGE_BLUR_NAMES=source keeps them.
                if (kind == "wheel" and draw.source_material.casefold().startswith("chrome_blur_")
                        and os.environ.get("EXPANDED_GARAGE_BLUR_NAMES") != "source"):
                    draw = replace(draw, source_material=draw.source_material[len("chrome_"):])
                grouped[kind][section].append(draw)
            else:
                filtered.add((role, section, draw.source_material))
    if not grouped["exterior"]:
        raise ValueError("No source exterior geometry available")
    if not any(d.lod == 0 for draws in grouped["exterior"].values() for d in draws):
        # FH1 BUS_TOUR_12 ships a near carbin of placeholder draws only (no UV bounds, no vertices); the game drew
        # LOD1 up close. Without LOD0 we showed only the shadow, tyres and the proxy (owner, 2026-12-08): the
        # finest exterior LOD of each part stands in for LOD0. EXPANDED_GARAGE_NEAR_FROM_FAR=off.
        if os.environ.get("EXPANDED_GARAGE_NEAR_FROM_FAR") != "off":
            for key, draws in grouped["exterior"].items():
                finest = min(d.lod for d in draws)
                draws += [replace(d, lod=0, name=d.name + "_near") for d in draws if d.lod == finest]
    # The collision hull is taken from the authored exterior, frozen here before any cosmetic move (lamp lift,
    # decal and badge lifts, frit lift): a cosmetic fault cannot reach the physics (Saab 99 Turbo collision X -353 m,
    # review A P0). Every part with the LOD it was authored at, in the FH4 frame.
    physics_exterior = {component: [(d.lod, d.positions.copy()) for d in draws]
                        for component, draws in grouped["exterior"].items()}
    from . import fh4_popup
    popups, popup_report = fh4_popup.rig_popups(grouped)
    # Not on race-livery cars: their body atlas is the livery, whose black areas went with a repaint only when
    # they stayed in the livery shell (owner, fix04d: POR_31_911GT3RSR_05 kept black patches in a custom colour).
    if (source_game != "fm2" and os.environ.get("EXPANDED_GARAGE_DARK_PAINT") != "off"
            and not race_livery(ir, root)):
        dark_paint_split(root, ir, grouped)
    # Stripes painted into the body atlas (FH1 FOR_GTX1_06: nodamage_<scheme> alpha over 14.5% of the body):
    # native FOR_GT_05 draws them as separate livery models over the body (carpaint_livery_stripe, slot flag 2).
    if os.environ.get("EXPANDED_GARAGE_ATLAS_STRIPES") != "off":
        # The front lid is a cockpit-role part in FH1/FM4 (`hooda`, seen from the seat): its stripes too. So are
        # the near mirror shells (FM3 ACU_ForzaNSX_05 cockpit/mirrorL/R, seen from outside too): they kept the base
        # paint beside the livery while the far exterior mirrors had it (fh4-mirror-livery-research: 107 cars).
        cabin_parts = ("hood",) if os.environ.get("EXPANDED_GARAGE_MIRROR_LIVERY") == "off" else ("hood", "mirror")
        min_share = (0.0 if os.environ.get("EXPANDED_GARAGE_STRIPE_SHARE") != "part"
                     and car_stripe_share(root, ir, grouped) >= STRIPE_MIN_SHARE else None)
        single_atlas_tone(root, ir, grouped)
        for kind in ("exterior", "cockpit"):
            for key, draws in grouped[kind].items():
                if kind == "exterior" or key.casefold().startswith(cabin_parts):
                    draws.extend(atlas_stripe_overlays(root, ir, draws, min_share=min_share))
        race_livery_badges(ir, grouped)

    # FM2 words on bumpers are ordinary `badge` decals, not liveryBadge: SEA_5_CupraGT_05 bumperRa's 8 triangles
    # cross body_2 (10 pairs) and the livery shell (21): the lettering sank into the bumper (owner, fixes16). A badge
    # that crosses its part's paint shells is lifted off them as the race decals are (decal_clearance); badges that
    # clear them are left where they are. EXPANDED_GARAGE_FM2_BADGE_LIFT=off: none.
    if source_game == "fm2" and os.environ.get("EXPANDED_GARAGE_FM2_BADGE_LIFT") != "off":
        from . import fh4_lamp_layers
        for key, draws in grouped["exterior"].items():
            if not key.casefold().startswith("bumper"):
                continue
            for i, d in enumerate(draws):
                if d.source_material.casefold() != "badge" or not len(d.indices):
                    continue
                shells = [b for b in draws if b.lod == d.lod and b.source_material.casefold() in ("body", "body_2")]
                tri = d.positions[d.indices].astype(np.float64)
                if not shells or not any(len(fh4_lamp_layers.crossings(tri, b.positions[b.indices].astype(np.float64))[0])
                                         for b in shells):
                    continue
                n = d.normals / np.maximum(np.linalg.norm(d.normals, axis=1, keepdims=True), 1e-9)
                lift = LIVERY_BADGE_LIFT_M + decal_clearance(d, n, shells)
                draws[i] = replace(d, positions=(d.positions + lift * n).astype(np.float32))

    chromatic_clear_lenses(root, ir, grouped)
    # The near exterior windscreen (Xbox 360 sources without an exterior LOD0 glassF): the exterior LOD1 raised to
    # near, or the cockpit's own LOD0 pane and frit when the cabin stands out of the former and not of the latter
    # (FM3 POR_CaymanS_06: dash plastic 10.4 mm over the LOD1 frit; fh4_pane). Before every pass that reads the
    # exterior windscreen: the frit lift, the wiper plan and fit, shell_reference, the wiper ramps.
    from . import fh4_pane
    pane_report = fh4_pane.choose_windscreen(grouped, source_game)
    lift_coplanar_frit(grouped)
    lit_lamp_covers(grouped)
    shared_bumper_frames(root, ir, grouped)
    signal_report = []
    split_turn_lamps(grouped, ir["vehicle"]["source_game"], signal_report)
    amber_report = []
    separate_body_lamp_layers(grouped["exterior"], amber_report)
    for draws in grouped["wheel"].values():
        drop_covered_wheel_faces(draws)
        draws.extend(rim_layer_overlays(root, ir, draws))
    # Live digital dash (fh4_live_dash): the FM4 scene as the car's native UI page, shown through
    # specificuse/digitalgauge, which reads the page via TEXCOORD2 (here the display's frame UV).
    from . import fh4_live_dash
    live_dash, live_summary = fh4_live_dash.build(root, ir, identity["media_name"], redline_rpm(ir))
    if live_dash:
        texture_payloads.update(live_dash)
        for kind in ("cockpit", "exterior"):
            for draws in grouped[kind].values():
                draws[:] = [replace(d, source_material=LIVE_DASH, target_material=surface_binding(LIVE_DASH, kind, "").member)
                            if d.source_material.casefold() == "digital_gauge" else d for d in draws]
    elif ("digital_gauge", GAUGE_MATERIAL) not in car_parameters:
        # No dash scene to draw (or EXPANDED_GARAGE_DIGITAL_DASH=off): a dark, unlit display.
        for kind in ("cockpit", "exterior"):
            for draws in grouped[kind].values():
                draws[:] = [replace(d, source_material=UNLIT_DASH,
                                    target_material=surface_binding(UNLIT_DASH, kind, "").member)
                            if d.source_material.casefold() == "digital_gauge" else d for d in draws]
    # Lamp glass: FM4 Integra glassLTL carries a clear cover (`glass` -> gls_clear) 4-30 mm over its red lens
    # (detail_glass_red -> gls_colored). Both translucent in the same bucket (60): drawn cover-first, the red lens
    # vanished with the camera angle (owner, visual-57). Clear triangles lying over a tinted lens of the same
    # lamp are dropped. EXPANDED_GARAGE_LAMP_COVER=keep keeps them.
    if os.environ.get("EXPANDED_GARAGE_LAMP_COVER") != "keep":
        lamps = defaultdict(list)
        for key, draws in grouped["exterior"].items():
            m = re.match(r"glass([lr])(hl|tl)$|(head|tail)light([lr])$", key.casefold())
            if m:
                side = m.group(1) or m.group(4)
                lamps[(side, m.group(2) or ("hl" if m.group(3) == "head" else "tl"))].append(key)
        # A cover glass (glassLTL `glass`) 3-12 mm over its housing's ribbed clear lens (FM3 Cayman taillightL
        # detail_glass_clear): two translucent layers in one bucket, drawn in a distance order that flipped with the
        # camera, so the ribs came and went (owner, cayman-15). The cover's triangles over the housing's translucent
        # layers are dropped too, leaving one layer at every pixel.
        # Lenses modelled in the body (FM4 LAM_Gallardo_05: the tail lamps' detail_glass_red/clear are body draws,
        # under the glassLTL cover): the same layering, the rear texture came and went (owner, 2026-12-08).
        body_key = next((k for k in grouped["exterior"] if k.casefold() == "body"), None)
        body_lenses = [d for d in grouped["exterior"].get(body_key, ()) if d.transparent and
                       d.source_material.casefold().startswith(("detail_glass", "lights_glass", "lights_gls"))]
        for (_, lamp), keys in lamps.items():
            group = [d for key in keys for d in grouped["exterior"][key]]
            # Tail lamps only: on headlights it would open a third of the Integra cover (reflections gone).
            housing = [d for key in keys if not key.casefold().startswith("glass")
                       for d in grouped["exterior"][key] if d.transparent] if lamp == "tl" else []
            for key in keys:
                draws = grouped["exterior"][key]
                under = housing if key.casefold().startswith("glass") else ()
                # The cover reaches 4-5 cm over the housing's red lens on AUD_S5_DLC (two models: the clear sheen
                # over the inner section came and went with the camera, owner 2026-12-10); 15 mm held for the
                # Cayman only. EXPANDED_GARAGE_COVER_HOUSING_REACH (m) overrides.
                housing_reach = float(os.environ.get("EXPANDED_GARAGE_COVER_HOUSING_REACH", COVER_HOUSING_REACH_M))
                draws[:] = [d for d in (uncovered_lamp_glass(d, group, reach=housing_reach if under else 0.012,
                                                             under=under,
                                                             islands=True if lamp == "tl" else HEAD_COVER_ISLAND_SHARE,
                                                             plain=bool(under) and uniform_lens(root, ir, d))
                                        for d in draws) if d is not None]
                if under and os.environ.get("EXPANDED_GARAGE_COINCIDENT_LENS") != "keep":
                    # A cover's own lenses lying on the housing's lens (AST_DB7Zagato_03 glassLTL detail_glass_red
                    # 0.5-1.4 mm over taillightL lights_glass): the same surface twice in two models, its rings
                    # swapped with the camera (owner, 2026-12-10). The cover's copy goes; the housing keeps the lens.
                    draws[:] = [d for d in (uncovered_lamp_glass(d, group, reach=COINCIDENT_LENS_M, under=under,
                                                                 islands=True, near=0.0, lens_cover=True)
                                            for d in draws) if d is not None]
                if lamp == "tl" and body_lenses and key.casefold().startswith("glass"):
                    # The body's lenses lie 1-8 cm under the cover (Gallardo red lens median 14 mm, clear 83 mm).
                    draws[:] = [d for d in (uncovered_lamp_glass(d, body_lenses, reach=BODY_LENS_REACH_M,
                                                                 under=body_lenses, islands=True)
                                        for d in draws) if d is not None]
        # A cover dropped whole leaves its part empty: no model for it.
        for key in [k for k, v in grouped["exterior"].items() if not v]:
            del grouped["exterior"][key]
    # Lamp glass lifted off the housing: the POR_80_GT3RSR_07 reflector rim lies within 2 mm of the headlight lens
    # (29 of 264 lens triangles) and pierced it, the glass broke into triangles (owner, fix04). Every translucent
    # layer of a lamp moves out along its normals, the layers keep their order. EXPANDED_GARAGE_LAMP_LIFT=0: off.
    lift = float(os.environ.get("EXPANDED_GARAGE_LAMP_LIFT", LAMP_GLASS_LIFT_M))
    lamp_lift_report = {}
    if lift:
        lamps = defaultdict(list)
        for key, draws in grouped["exterior"].items():
            m = re.match(r"glass([lr])(hl|tl)$|(head|tail)light([lr])$", key.casefold())
            if m:
                lamps[m.group(1) or m.group(4), m.group(2) or m.group(3)[0] + "l"].append(draws)
        around = [d for draws in grouped["exterior"].values() for d in draws]
        for name, parts in sorted(lamps.items()):
            lamp_report = []
            lift_lamp_glass(parts, lift, lamp_report, around)
            if lamp_report:
                lamp_lift_report["".join(name)] = lamp_report
    # Translucent layers of a lamp housing (taillightL detail_glass_clear/red) under its cover glass (glassLTL):
    # as two models FH4 sorted them by distance, and with the cover first the inner lens failed the depth test, so
    # its ribbed texture came and went with the camera angle (owner: FM3 Cayman, 550 GTS). The housing's
    # translucent draws join the cover's model ahead of its own, drawn inner first in a fixed order.
    # EXPANDED_GARAGE_LAMP_GLASS_MODEL=split keeps them in the housing.
    # Off by default: in the cover's model the BMW M3 GTR red lenses (bucket 28) sorted differently per side, left and
    # right tail lamps lit unlike (owner, fleet-ao-12), and the Cayman ribs still vanished. =joined restores it.
    if os.environ.get("EXPANDED_GARAGE_LAMP_GLASS_MODEL") == "joined":
        joined_lamp_glass(grouped["exterior"])
    # Diagnostic, front lamps whose lenses are body draws (both Cobalts: the round section's orange goes with the
    # camera): =joined draws them in the glassLHL/RHL model ahead of the clear cover; =uncovered keeps them in the
    # body and leaves the cover out, to tell the sorting from the lens itself.
    if os.environ.get("EXPANDED_GARAGE_BODY_LENS_MODEL") in ("joined", "uncovered"):
        body_head_lenses(grouped["exterior"], os.environ["EXPANDED_GARAGE_BODY_LENS_MODEL"])
    if source_game == "fm4" and os.environ.get("EXPANDED_GARAGE_FM4_LAMP_CLEARANCE") == "on":
        from . import fh4_lamp_layers

        fh4_lamp_layers.separate_rear_lamps(grouped["exterior"])
    # Cabin wood with the car's own texture (wood_parameters), on the cockpit models and their exterior-view copies.
    wood_entries, wood_payloads = wood_parameters(root, ir, identity["media_name"], library)
    if wood_entries:
        from .fh4_material_contract import CABIN_WOOD
        car_parameters.update(wood_entries)
        texture_payloads.update(wood_payloads)
        wood_binding = surface_binding(CABIN_WOOD, "cockpit", "")
        for kind in ("cockpit", "exterior"):
            for key, draws in grouped[kind].items():
                draws[:] = [replace(d, source_material=CABIN_WOOD, target_material=wood_binding.member)
                            if d.source_material.casefold() == "wood" else d for d in draws]
    # Cabin badges get their own MatI label, on the cockpit models and on their exterior-view copies.
    from .fh4_material_contract import CABIN_BADGE, COCKPIT_EXTERIOR_PARTS as _BODY_PARTS
    if os.environ.get("EXPANDED_GARAGE_CABIN_BADGE") != "atlas":
        cabin_parts = {k.casefold() for k in grouped["cockpit"] if not k.casefold().startswith(_BODY_PARTS)}
        badge_binding = surface_binding(CABIN_BADGE, "cockpit", "")
        for kind in ("cockpit", "exterior"):
            for key, draws in grouped[kind].items():
                if key.casefold() in cabin_parts:
                    draws[:] = [replace(d, source_material=CABIN_BADGE, target_material=badge_binding.member,
                                        transparent=badge_binding.transparent)
                                if d.source_material.casefold() == "badge" else d for d in draws]
    # Native exterior models carry TEXCOORD2 as their own non-overlapping 0..1 unwrap (ACU body_a carPaint
    # 0.01-0.98, bumpers their own square); FH4's DynamicRainDropRenderer draws the drops into a texture through
    # TexCoord2. Ours was zero outside the cabin, and the car never got rain or splash drops (owner, visual-43).
    # Same unwrap as the cabin AO maps (fh4_part_ao.unwrap), no map baked. EXPANDED_GARAGE_EXTERIOR_UV2=off.
    exterior_sides = {}
    smooth_paths, smooth_payloads = {}, {}
    nonstock = {n.casefold() for part in contract.parts if not part.stock for n in part.components}
    exterior_uv2 = os.environ.get("EXPANDED_GARAGE_EXTERIOR_UV2") != "off"
    smooth = (exterior_uv2 and os.environ.get("EXPANDED_GARAGE_EXTERIOR_AO") == "smooth"
              and os.environ.get("EXPANDED_GARAGE_PART_AO") != "off")
    if exterior_uv2:
        if smooth:
            from . import fh4_smooth_ao
            smooth_paths, smooth_payloads = fh4_smooth_ao.parts(identity["media_name"], grouped["exterior"], nonstock)
        from . import fh4_part_ao
        for key in sorted(grouped["exterior"]):
            if ("exterior", key) in smooth_paths:
                continue
            draws, side = fh4_part_ao.unwrap(grouped["exterior"][key])
            if side:
                grouped["exterior"][key] = draws
                exterior_sides[key] = side
    # Exterior surfaces sheltered inside the cabin (FM3 Cayman: the body's `frame` floor and chrome strip under
    # the rear hatch glass) take the cabin material: exterior shaders carry the weather layer, so snow settled
    # inside the car (owner, phase 14). EXPANDED_GARAGE_SHELTERED=keep: exterior materials everywhere.
    if os.environ.get("EXPANDED_GARAGE_SHELTERED") != "keep":
        sheltered_cabin_surfaces(grouped)
    # Per-vertex COLOR0 (dirt by height, exposure) on the opaque exterior, like native carPaint meshes.
    # EXPANDED_GARAGE_DIRT=off keeps one median colour per material (visual-42).
    if os.environ.get("EXPANDED_GARAGE_DIRT") != "off" and corners:
        wheels = [(np.asarray(c["origin_m"], float), c["radius_m"], c["width_m"]) for c in corners.values()]
        ground = min(c[1] - r for c, r, _ in wheels)
        from .fh4_material_contract import COCKPIT_EXTERIOR_PARTS
        cabin = {name.casefold() for name in grouped["cockpit"]   # cabin parts also drawn in the exterior view
                 if not name.casefold().startswith(COCKPIT_EXTERIOR_PARTS)}
        targets = [(s, d) for s, d in grouped["exterior"].items() if s.casefold() not in cabin]
        # The cockpit copies of body parts (FM hood LOD0, mirrors, pillars) are what the exterior view draws up
        # close: without the weather colours the Cayman and RUF hoods never took dirt (owner, phase 14).
        if os.environ.get("EXPANDED_GARAGE_COCKPIT_BODY_DIRT") != "off":
            targets += [(s, d) for s, d in grouped["cockpit"].items()
                        if s.casefold().startswith(COCKPIT_EXTERIOR_PARTS)]
        for section, draws in targets:
            draws[:] = [d if d.transparent or fh4_model.glass_family(d.target_material)
                        or d.target_material.startswith("interior_") else
                        replace(d, color=fh4_dirt.vertex_colors(d.positions, d.normals, wheels, ground))
                        for d in draws]
    # FM4 source textures (car/lamp/wheel atlases per LOD, shared grille tiles) on native shaders.
    from . import fh4_source_atlas
    source_parameters, component_parameters, source_payloads = fh4_source_atlas.parameters(
        root, ir, identity["media_name"], library, grouped)
    car_parameters.update(source_parameters)
    texture_payloads.update(source_payloads)
    for part, entries in fh4_source_atlas.uncovered_lamps(root, ir, identity["media_name"], grouped,
                                                          car_parameters).items():
        component_parameters.setdefault(part, {}).update(entries)
    lamp_entries, lamp_surface_payloads, lamp_detail_report = fh4_source_atlas.textured_lamps(
        root, ir, identity["media_name"], grouped, car_parameters, library)
    for part, entries in lamp_entries.items():
        component_parameters.setdefault(part, {}).update(entries)
    texture_payloads.update(lamp_surface_payloads)
    lens_entries, lens_payloads, lens_report = fh4_source_atlas.textured_lenses(
        root, ir, identity["media_name"], grouped, library)
    for part, entries in lens_entries.items():
        component_parameters.setdefault(part, {}).update(entries)
    texture_payloads.update(lens_payloads)
    lamp_detail_report["lenses"] = lens_report["lenses"]
    if os.environ.get("EXPANDED_GARAGE_DIAG_FRAME") == "quadrants":
        frame_entries, frame_payloads = fh4_source_atlas.frame_quadrants(identity["media_name"], grouped, car_parameters)
        for part, entries in frame_entries.items():
            component_parameters.setdefault(part, {}).update(entries)
        texture_payloads.update(frame_payloads)
    if source_game == "fm4" and os.environ.get("EXPANDED_GARAGE_SOURCE_FINISH") == "on":
        settings = fh4_source_atlas.finish_settings(root,ir)
        car_parameters = {key:(version,fh4_source_atlas.source_finish(block,version,*key,settings))
                          for key,(version,block) in car_parameters.items()}
    needle_key = ("gauge_needle", NEEDLE_MATERIAL)
    if needle_key in car_parameters:
        glow = needle_glow(root, ir, [d for draws in grouped["cockpit"].values() for d in draws
                                      if d.source_material.casefold() == "gauge_needle"])
        from . import fh4_mtpr
        version, block = car_parameters[needle_key]
        car_parameters[needle_key] = (version, fh4_mtpr.patch(block, {"EmissiveColorColorParam": (*glow, 1.0)}, version))
    ao_paths, ao_payloads = part_ao(identity["media_name"], grouped, nonstock, exterior_sides, corners)
    ao_paths.update(smooth_paths)
    ao_payloads.update(smooth_payloads)
    # Per-vertex AO through a ramp (fh4_vertex_ao) on body, lamps and cabin; replaces their maps.
    # EXPANDED_GARAGE_VERTEX_AO=off keeps the maps above.
    from . import fh4_vertex_ao
    vertex_paths, vertex_payloads = fh4_vertex_ao.apply(identity["media_name"], grouped, nonstock, corners,
                                                        FH1_GAUGE_POSES)
    if vertex_paths:
        replaced = {path for key, path in ao_paths.items() if key in vertex_paths}
        ao_paths.update(vertex_paths)
        still = set(ao_paths.values())
        for path in replaced - still:
            ao_payloads.pop(AO_FOLDER + path.rsplit("\\", 1)[-1], None)
        ao_payloads.update(vertex_payloads)
    # The live display reads its page through TEXCOORD2: the frame UV, set after the AO unwraps above.
    for kind in ("cockpit", "exterior"):
        for draws in grouped[kind].values():
            draws[:] = [replace(d, uv2=np.asarray(d.uv0, dtype=np.float32)) if d.source_material == LIVE_DASH else d
                        for d in draws]
    aliases = identity["media_name"].lower()
    from . import fh4_running_ao
    running_mode = os.environ.get("EXPANDED_GARAGE_RUNNING_AO")
    # A wheel without its own AO map gets the geometric profile whatever the body's AO mode is (all 81 FM2 cars, the
    # M20b pilot included, and FM3/FM4 wheels shipped with UV2 at one point and no map).
    # EXPANDED_GARAGE_RUNNING_AO=off: none; =smooth: wheels only with EXTERIOR_AO=smooth, as before.
    running_ao = running_mode != "off" and (running_mode != "smooth" or smooth)
    # A lamp pair dropped as unauthored (fh4_vehicle_systems.hardpoints) is refilled from the centres of its
    # exterior lamps when those are mirror images (FH1 FOR_F350SuperDuty_08's taillightR is a centre lamp).
    for pair in (((0, "headlightL"), (1, "headlightR")), ((2, "taillightL"), (3, "taillightR"))):
        if any(part in points for part, _ in pair) or not all(grouped["exterior"].get(name) for _, name in pair):
            continue
        filled = {}
        for part, name in pair:
            lamp = grouped["exterior"][name]
            lod = min(d.lod for d in lamp)
            centre = np.concatenate([d.positions for d in lamp if d.lod == lod]).astype(np.float64).mean(0)
            filled[part] = systems.Hardpoint(name, tuple(map(float, centre)), "exterior-lamp-geometry", part)
        (_, a), (_, b) = sorted(filled.items())
        if systems.mirrored(a.meters, b.meters):
            points.update(filled)
    driver_side = driver_side_from(grouped, points)
    # Front wipers (Xbox 360 sources only): planned, fitted and validated before anything is cut out of the cowl
    # onto their arm (and blade) bones, every LOD at once (fh4_wiper); a refused plan leaves them parked.
    from . import fh4_wiper
    wipers, wiper_report = fh4_wiper.rig_wipers(grouped, driver_side, identity["media_name"], source_game=source_game)
    # Every wiper model ({model key: rig}): the arm, and the blade when it pitches on its own bone.
    wiper_models = {model: rig for rig in wipers.values() for model in rig["models"]}
    if not wipers:
        # What cleans the windscreen while the wipers stay parked (fh4_dirt.members): unverified in game.
        wiper_report["static_cleaning"] = ("none" if os.environ.get("EXPANDED_GARAGE_WIPER_STATIC_RAMPS") == "none"
                                           else "generic ramps, no wiperFront clip")
    # FM3 matte_colors on the atlas's white paint area (the wipers, cut out above): the source PaintColor.
    paint_area = fh4_source_atlas.paint_area_parameters(
        root, ir, identity["media_name"], grouped, car_parameters,
        {k: v["view_key"] for k, v in wiper_models.items() if v["source_kind"] == "cockpit"})
    for part, entries in paint_area.items():
        component_parameters.setdefault(part, {}).update(entries)
    wiper_report["paint_area"] = sorted("/".join(part) for part in paint_area)
    # FM4 wiper parts on the empty white of the LOD0 atlas (ACU_NSX_97): the far atlas's dark colour.
    empty_atlas = fh4_source_atlas.empty_atlas_parameters(
        root, ir, identity["media_name"], grouped, car_parameters,
        {k: v["view_key"] for k, v in wiper_models.items()})
    for part, entries in empty_atlas.items():
        component_parameters.setdefault(part, {}).update(entries)
    wiper_report["empty_atlas"] = sorted("/".join(part) for part in empty_atlas)
    # FM4 active rear wings (CarAnimationEvents.xml RearWing) on the native active-aero graph.
    from . import fh4_aero
    aero_rigs, aero_conditions, aero_report = fh4_aero.rig_wing(root, ir, grouped)
    attachments, animation_payloads, motion = native_rig.bind_motion(aliases,ir,bones,points,grouped,popups=popups,
                                                                     wipers=wipers, aero=(aero_rigs, aero_conditions))
    motion["aero_fit"] = aero_report
    motion["popup_fit"] = popup_report
    motion["wiper_fit"] = wiper_report
    # Parked wipers say why (driven ones carry no unresolved entry): fleet05 listed all 487 cars as unresolved.
    motion["wiper_status"] = fh4_wiper.status(wipers, wiper_report)
    for entry in motion.get("unresolved", ()):
        if entry.get("role") == "wipers":
            entry.update(status=motion["wiper_status"]["status"], reason=motion["wiper_status"]["reason"]
                         or entry["reason"])
    motion["windscreen"] = pane_report
    motion["turn_signals"], motion["body_lamp_layers"] = signal_report, amber_report
    motion["lamp_detail"] = lamp_detail_report   # build report only (fh4_source_atlas.textured_lamps)
    popup_keys = {lamp["key"] for lamp in popups.values()} | ({rig["key"] for rig in aero_rigs.values()}
                                                              if motion.get("aero") else set())
    if not any(bone.name == "boneSteeringWheelSpindle" for bone in bones):
        reasons = [item["reason"] for item in motion.get("unresolved", []) if item.get("role") == "steering"]
        raise ValueError("Driver anchors need the steering spindle bone: "
                         + ("; ".join(reasons) or "no steering_wheel geometry"))
    driver_rig = fh4_driver_rig.add_driver_bones(bones, driver_side, grips=steering_grips(bones, grouped))
    driver_rig["lamp_lift"] = lamp_lift_report
    skel = f"scene/{aliases}_skeleton.modelbin"
    payloads = {skel: fh4_model.rig_model(bones), **animation_payloads}
    models, references = [], {}
    materials = {}
    library_hash = sha256(library)
    with ZipFile(library) as archive:
        available = {name.lower(): name for name in archive.namelist()}

        wheel_mask = [0]
        body_shell = motion.setdefault("body_shell", {})   # build report: triangles moved per part (body_shell_split)
        exterior_finest = {k.casefold(): min(d.lod for d in v) for k, v in grouped["exterior"].items()}
        cockpit_keys = {k.casefold() for k in grouped["cockpit"]}
        exterior_near = exterior_surface_keys([d for v in grouped["exterior"].values() for d in v if d.lod == 0])
        # Each exterior part at its finest LOD (the windscreen frit is the source LOD1 raised to near).
        # Per material: glassF's pane is LOD0 but its frit only LOD1.
        shell_reference = [d for v in grouped["exterior"].values() for d in v if not d.transparent
                           and d.lod == min(x.lod for x in v if not x.transparent
                                            and x.source_material == d.source_material)]

        def view_split(kind, key):
            """Native split of near and far geometry between the exterior and cockpit views.

            FM4 leaves LOD0 of interior, seats, mirrors, side and front glass and hoods to the cockpit set.
            Native carbins draw such parts with one model in both views (draw 39, LOD0/1: 3,697 models), and
            give exterior glass every LOD while the inner glass stays cockpit-only (glass*int, draw 38).
            """
            name = key.casefold()
            glass = name.startswith("glass")
            if kind == "exterior" and glass and exterior_finest.get(name, 0) > 0 and name in cockpit_keys:
                return "fill"
            if kind == "cockpit" and not glass and exterior_finest.get(name, 99) > 0:
                # FM4 cockpit parts that are the body seen from inside (a_pillar: the B-pillar applique and
                # roof edge) repeat exterior LOD0 triangles; drawn in both views they z-fight with the body
                # (owner, visual-29). Those stay cockpit-only. EXPANDED_GARAGE_COCKPIT_OVERLAP=keep: old rule.
                if (os.environ.get("EXPANDED_GARAGE_COCKPIT_OVERLAP") != "keep"
                        and exterior_overlap(grouped["cockpit"][key], exterior_near) >= 0.5):
                    return None
                return "both_views"
            return None

        def view_mask(kind, key, near):
            """Carbin draw mask by camera (bits over 40 native carbins: 1|4 exterior, 2 shadow/reflection,
            8 bonnet camera, 16 driver camera, 32 cockpit/dashboard cameras). Steering wheels are 23 on 30 of 30
            sampled cars (no 32: hidden in the dashboard camera; ours drew in every view, owner); bonnets 47
            (+8: drawn in the bonnet camera; FM4 keeps hood LOD0 in the cockpit set, our both-view copy, so
            the bonnet camera showed no hood, owner). EXPANDED_GARAGE_VIEW_MASKS=off: the visual-49 masks."""
            name = key.casefold()
            if os.environ.get("EXPANDED_GARAGE_VIEW_MASKS") == "off":
                return 39 if near == "both_views" else 0
            if kind == "cockpit" and name.startswith("steering"):
                return 23 if near == "both_views" else 22
            if name.startswith("hood"):
                return 47 if near == "both_views" else (13 if kind == "exterior" else 0)
            return 39 if near == "both_views" else 0

        def emit(kind, key, draws, bone=0, translation=(0.0, 0.0, 0.0), attachment=None, component=None,
                 path=None, rig=None, mesh_bone=False, rotation=(0.,0.,0.,1.), view_key=None, draw_mask=None,
                 source_kind=None):
            # view_key: the part a split model (race livery) shares camera masks, AO and parameters with;
            # source_kind: the view that part belongs to (FM2 wipers: exterior/body, emitted as a cockpit model).
            part_key = view_key or key
            bind_kind = source_kind or kind
            role = "wheel" if kind=="wheel" else key.casefold()[:-2]
            # Brakes without source AO read a white corner texel (Gumpert discs far too bright, owner; no car of
            # fleet-ao-01 had rotor or caliper AO): the geometric profile is on for them by default.
            # EXPANDED_GARAGE_RUNNING_AO=off skips it.
            if (running_ao and kind in ("wheel", "brake")) or (kind == "brake" and running_mode != "off"):
                if role in fh4_running_ao.LABELS and not ao_paths.get((kind,key)):
                    # Brake coordinates use the outward-facing left-wheel frame.
                    unturned_right = (kind == "brake" and key[-2:].upper().startswith("R")
                                      and os.environ.get("EXPANDED_GARAGE_BRAKE_TURN") == "off")
                    if not unturned_right:
                        draws, ao_paths[kind,key] = fh4_running_ao.part(
                            aliases,key,role,draws,ao_payloads,native_level=role == "wheel" and not smooth)
            if kind == "brake" and role == "rotor" and os.environ.get("EXPANDED_GARAGE_ROTOR_HEAT") != "off":
                from .fh4_rotor import thermal_faces
                draws = thermal_faces(draws, key[-2:].upper(), rows, subset_draw)
            if attachment:
                bone, translation, rotation = attachment.index, attachment.point, attachment.rotation
                axes = fh4_model.transform(translation,rotation)[:3,:3]
                draws = [replace(d,positions=np.asarray((d.positions-translation) @ axes.T,dtype=np.float32),
                                 normals=np.asarray(d.normals @ axes.T,dtype=np.float32)) for d in draws]
            for draw in draws:
                # Sheltered `_cabin` splits of exterior parts carry the cockpit binding of the same section.
                sheltered = kind == "exterior" and draw.name.endswith("_cabin")
                mat = surface_binding(draw.source_material,"cockpit" if sheltered else bind_kind,part_key)
                # The per-car upgrades of a binding: patterned rear lamp faces on a material that reads the lamp
                # atlas as their surface (fh4_source_atlas.textured_lamps), patterned lenses on lit glass that
                # takes it as their transmission colour (textured_lenses).
                upgraded = draw.target_material in LAMP_DETAIL_UPGRADES.get(mat.member, ())
                if upgraded:
                    mat = replace(mat, member=draw.target_material)
                if mat.member != draw.target_material:
                    raise ValueError("Inconsistent material semantics during scene emission: "
                                     f"{kind}/{key}/{draw.name} {draw.source_material!r} binds {mat.member}, "
                                     f"draw carries {draw.target_material}")
                materials[(kind,key,draw.source_material,mat.member)] = {"role":kind,"component":key,"source":draw.source_material,
                    "member":mat.member,"category":mat.use.value,"drive_resolved":mat.drive_resolved,
                    "fidelity":mat.fidelity,"trial_compatibility":mat.trial_compatibility}
            supported = sorted({d.target_material for d in draws})
            for material in supported:
                if material not in available:
                    raise ValueError(f"Missing shared FH4 material {material}")
                if material not in references:
                    item = archive.getinfo(available[material])
                    references[material] = {"member": item.filename, "crc32": f"{item.CRC:08x}"}
            if rig is not None:
                # Native stock wheel: one normalised model at the convention path.
                if path in payloads:
                    raise ValueError(f"Duplicate output model name {path}")
                # EXPANDED_GARAGE_WHEEL_MORPH=off drops the morph targets and the wheel mesh role (bisection switch).
                morph = os.environ.get("EXPANDED_GARAGE_WHEEL_MORPH") != "off"
                payloads[path], wheel_mask[0] = fh4_model.assemble(draws, rig, 0, shadows=True, wheel=morph,
                                                                   parameters=car_parameters)
                return
            local = re.sub(r"[^a-z0-9_]+", "_", key.lower()).strip("_")
            path = f"scene/{kind}/{local}.modelbin"
            # FH4 CarModelInstance::Bind recognises interior panes by path (`interiorwindows\glasslfint`, ...;
            # native: scene/interior/interiorwindows/glass<pane>int_a). Our scene/cockpit/glass<pane> panes were
            # never flagged as windshield or side windows, the candidate cause of missing rain drops on glass.
            # EXPANDED_GARAGE_INTERIOR_GLASS_PATH=cockpit: the old path.
            if (kind == "cockpit" and re.fullmatch(INTERIOR_PANE, local)
                    and os.environ.get("EXPANDED_GARAGE_INTERIOR_GLASS_PATH") != "cockpit"):
                path = f"scene/interior/interiorwindows/{local}int.modelbin"
            if path in payloads:
                raise ValueError(f"Duplicate output model name {path}")
            # The scene attachment is in the chassis rig. Rigid wheel and brake files have their own local frame.
            local_rig = kind in ("wheel", "brake") or attachment is not None
            component_rig = bones[:2] if local_rig else bones
            rigid_bone = 0 if local_rig else 1
            if mesh_bone and attachment:
                # Native needles: a <root> model whose meshes are rigidly bound (RigidBoneIndex) to the gauge
                # bone, vertices in that bone's frame; the GSF pose reaches meshes, not Carbin attachments.
                component_rig, rigid_bone = bones, attachment.index
                bone, translation, rotation = 0, (0.0, 0.0, 0.0), (0., 0., 0., 1.)
            near = view_split(kind, part_key)
            if kind == "cockpit" and key in wiper_models:
                # Native wipers are one model in every view (POR_CaymanGTS_15 wipers_a: mask 39).
                near = "both_views"
            parameters = {**car_parameters, **component_parameters.get((bind_kind, part_key.casefold()), {}),
                          # A model's own entries over those of the part it shares a view with (wipers: a_pillar).
                          **(component_parameters.get((kind, key.casefold()), {}) if key != part_key else {})}
            # Native cabins cast shadows (BMW_X5M_11: Shadow meshes on dash, doors, seats, console); ours did
            # not, and with the panes shadowless too (visual-32) the sun lit the road and the cabin through the
            # car (owner, 2026-12-08: X6 M, 8C). Transparent draws still cast none (fh4_model.assemble).
            # EXPANDED_GARAGE_COCKPIT_SHADOW=off: no cabin shadows, as before.
            cabin_shadow = os.environ.get("EXPANDED_GARAGE_COCKPIT_SHADOW") != "off"
            payloads[path], mask = fh4_model.assemble(draws, component_rig, rigid_bone,
                                                      shadows=kind != "cockpit" or cabin_shadow,
                                                      fill_near=near == "fill", parameters=parameters,
                                                      # Native exterior bytes 18-19 (01 01) deform the mesh under
                                                      # damage from data our models lack: panels skewed whole on
                                                      # every impact (owner, fleet-ao-11). Rain needs only the
                                                      # Carbin record int. =on restores the native bytes.
                                                      # =on: native 01 01, =byte19: 00 01 (also deformed panels, fleet-ao-14), default off: 00 00.
                                                      weather=MESH_WEATHER.get(
                                                          os.environ.get("EXPANDED_GARAGE_MESH_WEATHER", "off"))
                                                      if kind == "exterior" else None)
            models.append(Model(path, kind, mask, bone, translation, component or key.casefold(), rotation,
                                draw=draw_mask or view_mask(kind, part_key, near),
                                ao=ao_paths.get((bind_kind, part_key), "")))

        for kind in ("exterior", "cockpit"):
            for key, draws in sorted(grouped[kind].items()):
                if key in gauge_poses:
                    if not key.endswith("_min"):
                        continue
                    needles = [d for d in draws if d.source_material.casefold()=="gauge_needle"]
                    housing = [d for d in draws if d.source_material.casefold()!="gauge_needle"]
                    moving = moving_pose_draws(housing, grouped[kind].get(key[:-4] + "_max", ()))
                    needles += moving
                    housing = [d for d in housing if all(d is not m for m in moving)]
                    if housing:
                        emit(kind,key+"_housing",housing+gauge_backing(housing,kind,key+"_housing"))
                    if needles:
                        emit(kind,key,needles,attachment=attachments.get(key),mesh_bone=True)
                else:
                    if kind == "cockpit" and window_part(key):
                        # Only the panes face the cabin; opaque bands on the pane (BMW_6_M3GTR_01 windscreen strip,
                        # FM4 `black`) stay outward-facing and are culled from inside, as in FM4 (owner, visual-62).
                        # The opaque frit (black_glass -> blackglass) is outward too: the band stayed (owner, visual-63).
                        draws = [inward(d) if d.transparent else d for d in draws]
                    if kind == "cockpit":
                        # Dial faces also live in the cabin body (FM4 `interior`: gauge_emissive, digital_gauge).
                        faces = [d for d in draws if d.source_material.casefold() in GAUGE_FACES]
                        draws = draws + gauge_backing(faces, kind, key)
                    if kind == "cockpit" and key in wiper_models:
                        emit(kind, key, draws, attachment=attachments.get(key), mesh_bone=True,
                             view_key=wiper_models[key]["view_key"], source_kind=wiper_models[key]["source_kind"])
                        continue
                    if kind == "cockpit" and view_split(kind, key) is None:
                        # Window models too: the cabin windscreen's outward frit repeats the exterior's (glassFint
                        # over glassF, otherwise triangulated; .scratch/fh4-cayman-autoshow-audit).
                        shell, draws = body_shell_split(draws, shell_reference, window_part(key))
                        if key.casefold() == "a_pillar":
                            decals = [d for v in grouped["exterior"].values() for d in v
                                      if d.lod == 0 and (d.source_material == RACE_LIVERY_BADGE
                                                         or d.source_material.casefold() in CABIN_DECALS)]
                            copies, draws = cabin_badge_split(draws, decals)
                            shell.extend(copies)
                            if copies:
                                wiper_report.setdefault("cabin_decals", {})[key] = sum(len(d.indices) for d in copies)
                        if shell:
                            body_shell[key] = sum(len(d.indices) for d in shell)
                            # What the cabin copy keeps of its own (the POR_CaymanS_06 a_pillar wiper housings).
                            for part, entries in fh4_source_atlas.paint_area_parameters(
                                    root, ir, identity["media_name"], {kind: {key: draws}}, car_parameters).items():
                                component_parameters.setdefault(part, {}).update(entries)
                                wiper_report.setdefault("paint_area", []).append("/".join(part))
                            emit(kind, key + BODY_SHELL_SUFFIX, shell, attachment=attachments.get(key),
                                 component=key.casefold(), view_key=key, draw_mask=BODY_SHELL_DRAW)
                    draws, livery = livery_draws(draws)
                    # Pop-up lamps: meshes rigidly bound to boneHeadlightL/R, as native pop-ups and our needles;
                    # the graph's pose reaches meshes, not Carbin attachments.
                    animated = kind == "exterior" and key in popup_keys
                    if draws:
                        emit(kind, key, draws,attachment=attachments.get(key), mesh_bone=animated)
                    if livery:
                        emit(kind, key + LIVERY_MODEL, livery, attachment=attachments.get(key),
                             component=key.casefold(), view_key=key, mesh_bone=animated)
        paint = None
        colors = livery_colors(root, ir, rows_for(rows, "Combo_Colors")) if "Combo_Colors" in rows else []
        if colors:
            stripes = None
            if source_game == "fh1":
                from .fh1_effects import factory_stripes
                # FH1 authors each colour's stripe (Combo_Colors_Exceptions HasStripe/ColorStripe): the texel
                # estimate missed DOD_ChallengerSRT8392_12 and FOR_ShelbyGT500_13 entirely and put 83 levels off
                # (and 11 stripes too many) on MIN_Coopers_11 (fh4-factory-paint-audit VERDICT.md).
                stripes = fh1_effects.authored_stripes(root, ir, grouped["exterior"])
                if stripes is None:
                    stripes = factory_stripes(root, ir, aliases, grouped["exterior"], colors)
            elif os.environ.get("EXPANDED_GARAGE_FACTORY_STRIPES") != "fh1":
                # FM4/FM3 bodies are paint x atlas: the stripe overlay's colour is the atlas colour under it, per
                # paint combination (BaseTexture). Without slot 2 the carpaint_livery stripe took the paint colour,
                # and the POR_997GT3RS_07 GT3 RS side stripe vanished on every colour (owner, fix-08).
                # EXPANDED_GARAGE_FACTORY_STRIPES=fh1: FH1 only, as before.
                from .fh1_effects import factory_stripes
                # A single atlas can supply the same mask for distinct secondary paints.
                # BUG_Veyron_09 has eight authored stripes. Its atlas only shows red.
                stripes = fh1_effects.authored_stripes(root, ir, grouped["exterior"])
                if stripes is None:
                    stripes = factory_stripes(root, ir, aliases, grouped["exterior"], colors, strict=False) or None
            # Race liveries: each colour's slot 2 names exterior_misc/carpaint_livery (KOE_CCGT_08, PEU_207Super2000_07);
            # without it the livery models never drew, in Autoshow or the garage (owner, livery-03).
            livery = race_livery(ir, root) and os.environ.get("EXPANDED_GARAGE_LIVERY_SLOT") != "off"
            fh4_paint.LIBRARY = library
            # FM4 per-colour body finish (ColorShaderSettings<Sequence>.xml): the colour scale.
            finishes = ({} if os.environ.get("EXPANDED_GARAGE_PAINT_SCALE") == "off"
                        else fh4_paint.finish_settings(lambda name: raw_member(root, ir, name)))
            colors = [{**c, "Finish": finishes[c["Sequence"]],
                       **({"PaintScale": finishes[c["Sequence"]]["PaintScale"]}
                          if "PaintScale" in finishes[c["Sequence"]] else {})}
                      if c["Sequence"] in finishes else c for c in colors]
            matte = fh4_paint.matte_colors(lambda name: raw_member(root, ir, name))
            colors = [{**c, "Matte": True} if c["Sequence"] in matte else c for c in colors]
            payloads["ManufacturerColors.bin"], paint = fh4_paint.manufacturer_colors(
                colors, set(available), stripes, livery=livery, owner=identity["media_name"], payloads=payloads)
        wheel = [d for draws in grouped["wheel"].values() for d in draws]
        wheel_model = None
        if wheel and os.environ.get("EXPANDED_GARAGE_WHEELS", "native") == "carbin":
            # Bisection switch: the pre-v1.4.6 metre-scale wheels bound in the Carbin.
            for corner, binding in corners.items():
                local = [reflected(d) for d in wheel] if corner.startswith("R") else wheel
                emit("wheel", f"wheel{corner}", local, binding["spindle"], binding["origin_m"])
        elif wheel:
            mount = brake_mounts(grouped["brake"])
            normalised, wheel_bones, wheel_model = fh4_wheel_model.normalise(wheel, mount.get("LF"))
            wheel_model["member"] = fh4_wheel_model.wheel_path(identity["media_name"])
            emit("wheel", "wheelLF", normalised, path=wheel_model["member"], rig=wheel_bones)
            # Native carbins reference that one model four times in part group 43 (785 of 785 sampled):
            # bone spindleXX, origin at the outer rim face, right side turned 180 degrees about Y.
            # Across 32 sampled cars the entry X sits within a few cm of ModelFrontTrackOuter / 2.
            outer = -wheel_model["outer_face_m"]
            entries = []
            for corner, binding in sorted(corners.items()):
                right = corner.startswith("R")
                hub = np.asarray(binding["origin_m"], dtype=float)
                point = (hub[0] + (outer if right else -outer), hub[1], hub[2])
                rotation = (0.0, 1.0, 0.0, 0.0) if right else (0.0, 0.0, 0.0, 1.0)
                models.append(Model(wheel_model["member"], "wheel", wheel_mask[0], binding["spindle"],
                                    tuple(map(float, point)), f"wheel{corner}".casefold(), rotation,
                                    ao=ao_paths.get(("wheel","wheelLF"),"")))
                entries.append({"corner": corner, "bone": bones[binding["spindle"]].name,
                                "origin_m": [float(v) for v in point]})
            wheel_model["carbin_entries"] = entries
        spoke_clearance = brake_spoke_clearance(wheel, grouped["brake"]) if wheel_model else {}
        for key, draws in sorted(grouped["brake"].items()):
            corner = key[-2:].upper()
            if corner in corners:
                bone = corners[corner]["hub" if key.lower().startswith("caliper") else "spindle"]
                origin = corners[corner]["origin_m"]
                shift = rear_brake_shift(rows, wheel_model) if corner.endswith(("LR", "RR")) else 0.0
                shift = max(shift, spoke_clearance.get(corner, 0.0))
                if shift:
                    # One wheel model (the LF one) on every corner: the source scales the wheel by its axle's tyre
                    # width, so a wider rear wheel's face stands that much further out from its hub. Keep the rear
                    # brakes as far behind the face as in the source (AST_Virage_12 245/295 mm: the rear caliper
                    # reached into the spokes; owner). The geometry moves: the placement must stay on the bone.
                    step = np.array([shift if corner.startswith("L") else -shift, 0.0, 0.0], np.float32)
                    draws = [replace(d, positions=np.asarray(d.positions + step, dtype=np.float32)) for d in draws]
                # Native right-side brakes (FOR_FiestaST_14, ACU_RSXTypeS_02) are placed turned 180 degrees about Y,
                # like the right wheels, with the model in that turned frame. Ours sat unturned and the right discs
                # showed their hub hat outboard (owner, visual-51 RUF). EXPANDED_GARAGE_BRAKE_TURN=off: unturned.
                if corner.startswith("R") and os.environ.get("EXPANDED_GARAGE_BRAKE_TURN") != "off":
                    turned = [replace(d, positions=np.asarray(d.positions * (-1, 1, -1), dtype=np.float32),
                                      normals=np.asarray(d.normals * (-1, 1, -1), dtype=np.float32)) for d in draws]
                    emit("brake", key, turned, bone, origin, rotation=(0.0, 1.0, 0.0, 0.0))
                else:
                    emit("brake", key, draws, bone, origin)
    nonstock = {name for part in contract.parts if not part.stock for name in part.components}
    # Native licence plate and plate lamp in the FM4 plate recess (fh4_plate; EXPANDED_GARAGE_PLATE=off).
    from . import fh4_plate
    omitted = plate_omitted(rows) if os.environ.get("EXPANDED_GARAGE_PLATE") != "on" else False
    if omitted is True:
        plate_payloads, driver_rig["plate"] = {}, {"generated": False, "reason": "race car or hypercar class"}
    else:
        plate_payloads, driver_rig["plate"] = fh4_plate.plate_models(
            Path(library).parents[1], fh4_plate.plate_draws(grouped["exterior"], nonstock),
            require_recess=omitted == "recess")
    with ZipFile(library) as archive:
        available = {name.casefold(): name for name in archive.namelist()}
        for member, data in sorted(plate_payloads.items()):
            payloads[member] = data
            component = Path(member).stem.casefold()
            models.append(Model(member, "exterior", PLATE_LOD_MASK, 0, (0.0, 0.0, 0.0), component, draw=PLATE_DRAW))
            for mati, library_member in modelbin_materials(data):
                if library_member not in available:
                    raise ValueError(f"Missing shared FH4 material {library_member}")
                item = archive.getinfo(available[library_member])
                references[library_member] = {"member": item.filename, "crc32": f"{item.CRC:08x}"}
                materials[("exterior", component, mati)] = {
                    "role": "exterior", "component": component, "source": mati, "member": library_member,
                    "category": MaterialUse.FIDELITY.value, "drive_resolved": True,
                    "fidelity": "native_plate_model", "trial_compatibility": "native_shared_binding"}
    from . import fh4_geometry_guard
    physics_geometry = [p for component, draws in physics_exterior.items() if component.casefold() not in nonstock
                        for lod, p in draws if lod == min(x for x, _ in draws)]
    physics_box = fh4_geometry_guard.extent(physics_geometry)
    # Every shipped vertex, all LODs, against the authored stock body: a part far outside it is a broken move, and
    # the build stops here rather than writing bounds, a collision hull or an archive around it.
    faults = fh4_geometry_guard.scene_extent_faults(
        physics_box, [(f"{kind}/{component}/{d.name}", d.positions) for kind in ("exterior", "cockpit")
                      for component, draws in grouped[kind].items() for d in draws])
    if faults:
        raise ValueError("Geometry outside the authored body: " + "; ".join(faults[:8]))
    surface_geometry = [d.positions for component, draws in grouped["exterior"].items()
                        if component.casefold() not in nonstock
                        for d in draws if d.lod == min(x.lod for x in draws)]
    bounds = fh4_geometry_guard.extent(surface_geometry)
    payloads[f"{aliases}.carbin"] = carbin(identity, bones, skel, models, bounds, contract.groups(models),
                                          {m.member: modelbin_box(payloads[m.member]) for m in models},
                                          {m.member: modelbin_materials(payloads[m.member]) for m in models})
    payloads.update(texture_payloads)
    payloads.update(ao_payloads)
    # Vinyl/decal editor projection masks (native LiveryMasks/, carried over from FM4 liverymasks/).
    payloads.update(fh4_livery.livery_members(livery_sources(root, ir)))
    # EXPANDED_GARAGE_LIGHT_RIG=off leaves the car without light sources (bisection switch).
    if os.environ.get("EXPANDED_GARAGE_LIGHT_RIG") != "off":
        raised = {lamp["key"].casefold(): (lamp["pivot"], lamp["rotation"]) for lamp in popups.values()}
        rig_files = light_rig(aliases, models, payloads, driver_side, raised)
        if rig_files:
            payloads["Lights.bin"], payloads["LightPresets.bin"] = rig_files
    # Native scene/ProxyLOD.modelbin (convention-loaded): coarsest LOD of every stock exterior part.
    proxy_draws = [d for component, draws in sorted(grouped["exterior"].items())
                   if component.casefold() not in nonstock
                   for d in draws if d.lod == max(x.lod for x in draws)]
    payloads[PROXY_LOD] = fh4_model.proxy_model(proxy_draws)
    # Ground AO / soft shadow under the car (native aovolumetexture.bin, convention-loaded): occluder
    # proxy = coarsest stock exterior plus a cylinder per tyre. EXPANDED_GARAGE_AO_VOLUME=off skips it.
    if os.environ.get("EXPANDED_GARAGE_AO_VOLUME") != "off":
        occluders = [d.positions.astype(np.float64)[d.indices] for d in proxy_draws]
        occluders += [fh4_ao_volume.tyre(np.asarray(c["origin_m"], float), c["radius_m"], c["width_m"])
                      for c in corners.values()]
        from . import fh4_cache
        triangles = np.concatenate(occluders)
        template = json.loads(files(__package__).joinpath("fh4-ground-ao-v1.json").read_text(encoding="utf-8"))
        from . import fh4_gpu, fh4_gpu_ao
        modules = (fh4_ao_volume.__name__, fh4_gpu_ao.__name__)
        payloads[AO_VOLUME] = fh4_cache.cached_bytes("ao-volume", modules, (triangles, fh4_gpu.backend()),
                                                     lambda: fh4_ao_volume.build(triangles))
        payloads[fh4_ao_volume.GROUND_MEMBER] = fh4_cache.cached_bytes(
            "ao-ground", modules, (triangles, template, fh4_gpu.backend()), lambda: fh4_ao_volume.ground_texture(triangles, template))
    # Dirt mask and wiper ramps (native Textures/Damage, Textures/Wiper; convention-loaded, fh4_dirt).
    stock_exterior = {component: draws for component, draws in grouped["exterior"].items()
                      if component.casefold() not in nonstock}
    dirt_draws = [d for draws in stock_exterior.values() for d in draws
                  if d.lod == min(x.lod for x in draws) and not d.transparent
                  and not fh4_model.glass_family(d.target_material)]
    panes = [d for component, draws in stock_exterior.items() if component.casefold() == "glassf"
             for d in draws if d.lod == min(x.lod for x in draws) and d.transparent]
    windscreen = [max(panes, key=lambda d: len(d.indices))] if panes else []
    payloads.update(fh4_dirt.members(
        dirt_draws, windscreen,
        [(c["origin_m"], c["radius_m"], c["width_m"]) for c in corners.values()], driver_side, wipers=wipers))
    # Every Xbox 360 source ships the pristine/damaged atlas pair FH1's mask is estimated from (FM4 246 cars,
    # FM2/FM3 145: none had an impactMask; .scratch/fm4-transfer-audit). EXPANDED_GARAGE_IMPACT_MASK=fh1: FH1 only.
    impact_games = ("fh1",) if os.environ.get("EXPANDED_GARAGE_IMPACT_MASK") == "fh1" else IMPACT_MASK_GAMES
    if source_game in impact_games:
        from .fh1_effects import impact_mask
        payloads.update(impact_mask(root, ir, aliases, strict=source_game == "fh1"))
    if points:
        authored = {"carLocator_" + point.name for point in points.values()}
        extra, driver_rig["locators"] = fh4_driver_rig.transferred_locators(
            points, authored, driver_side, spindle=fh4_driver_rig.steering_spindle(bones))
        # Backfire flames at the FM4 tail pipes, not at the donor's (EXPANDED_GARAGE_EXHAUST_LOCATORS=donor).
        if os.environ.get("EXPANDED_GARAGE_EXHAUST_LOCATORS") != "donor":
            tips = systems.exhaust_tips(stock_exterior)
            upgrades = None
            # A race rear bumper with tail pipes of its own (M20b bumperRrace; the stock `exhaust` then belongs to
            # the stock bumper, fh4_scene_contract): the flames came out of the stock pipe's place, 22 cm inboard
            # and 15 cm under the race outlets (owner, review A). Each bumper gets its own locators, bound to its
            # upgrade row as native cars bind theirs; only the fitted bumper's are active.
            # EXPANDED_GARAGE_RACE_EXHAUST_LOCATORS=off: the stock tips for every bumper.
            rear = [p for p in contract.parts if p.family.table == "List_UpgradeCarBodyRearBumper"]
            stock_rear = next((p for p in rear if p.stock), None)
            race_rear = next((p for p in rear if "bumperrrace" in p.components), None)
            if (tips and contract.race_pipes and stock_rear and race_rear
                    and os.environ.get("EXPANDED_GARAGE_RACE_EXHAUST_LOCATORS") != "off"):
                # The inner and outer skins of one pipe are separate islands (M20b: 2 outlets 3.6 cm apart along
                # Z at one X/Y): outlets closer than EXHAUST_SPLIT_M across the car are one, at their rearmost point.
                race_tips = []
                for outlet in sorted(tuple(pipe[3]) for pipe in contract.race_pipes):
                    if race_tips and abs(outlet[0] - race_tips[-1][0]) <= systems.EXHAUST_SPLIT_M:
                        last = race_tips.pop()
                        outlet = ((last[0] + outlet[0]) / 2, (last[1] + outlet[1]) / 2, min(last[2], outlet[2]))
                    race_tips.append(outlet)
                upgrades = ([systems.bumper_upgrade(stock_rear.level, stock_rear.native_key, stock_rear.native_key)]
                            * len(tips) + [systems.bumper_upgrade(race_rear.level, race_rear.native_key,
                                                                  stock_rear.native_key)] * len(race_tips))
                driver_rig["exhaust_race_tips_m"] = race_tips
                tips = tips + race_tips
            extra, driver_rig["exhaust"] = systems.exhaust_locators(extra, tips, upgrades)
            driver_rig["exhaust_tips_m"] = tips
        lid_parts = [(component.casefold(), d) for component, draws in [*stock_exterior.items(), *grouped["cockpit"].items()]
                     if component.casefold().startswith(("hood", "body")) for d in draws
                     if not d.transparent and not fh4_model.glass_family(d.target_material)]
        # Finest LOD of each part only (FM keeps the hood's LOD0 in the cockpit set): the coarse LODs of the 550
        # GTS hood mast are flat enough to pass bonnet_surface.
        finest_lod = {}
        for component, d in lid_parts:
            finest_lod[component] = min(finest_lod.get(component, d.lod), d.lod)
        bonnet = [bonnet_surface(d) for component, d in lid_parts if d.lod == finest_lod[component]]
        extra, driver_rig["hood_locator"] = systems.hood_locator(
            extra, np.concatenate(bonnet) if bonnet else np.zeros((0, 3)))
        payloads["Locators.xml"] = systems.locator_xml(aliases, points, extra)
        identity["cockpit_camera"], driver_rig["cockpit_camera"] = cockpit_camera_offsets(bones, extra, driver_side)
        locator_names = authored | {item["name"] for item in extra}
        # Lamps without hardpoints (FM2 ACU_RLAspec_06: lamps moulded into the body) take the rig fit's lamp
        # locators for the Autovista fit, whose donor has no wheel locators.
        fitted = {item["name"]: item["matrix"][12:15] for item in extra}
        view_points = dict(points)
        for part, name in ((0, "headlightL"), (1, "headlightR"), (2, "taillightL"), (3, "taillightR")):
            if part not in view_points and "carLocator_" + name in fitted:
                view_points[part] = systems.Hardpoint(name, tuple(fitted["carLocator_" + name]), "donor-fit", part)
        anchor = None
        if motion.get("aero"):
            # The wing pins sit beside the wing's top at rest: the moving part with the widest span.
            wing_key = max(aero_rigs, key=lambda k: aero_rigs[k]["span_m"])
            anchor = aero_rigs[wing_key]["top"]
        avpins, driver_rig["autovista"] = fh4_driver_rig.autovista(
            view_points, locator_names, driver_side, popups=bool(popups),
            rear_doors=fh4_driver_rig.four_door(ir["vehicle"]["media_name"]), aero_anchor=anchor)
        # Bisection (visual-48): the Integra, which gets no .avpins (right-hand drive), shows rain drops; the
        # SX4 and RUF, which do, never did. EXPANDED_GARAGE_AUTOVISTA=off ships none.
        if os.environ.get("EXPANDED_GARAGE_AUTOVISTA") == "off":
            avpins = None
        if avpins is not None:
            payloads[f"{aliases}.avpins"] = avpins
    payloads["IKAnchorBones.xml"] = fh4_driver_rig.ik_anchor_xml()
    steering = next((d for k, ds in grouped["cockpit"].items() if k.casefold() == "steering_wheel"
                     for d in ds), None)
    seat = {}
    if steering is not None and abs(x := float(np.median(steering.positions[:, 0]))) > 0.05:
        side = "L" if x < 0 else "R"
        seat_draws = [d for key, ds in grouped["cockpit"].items() if key.casefold() == f"seat{side.lower()}" for d in ds]
        if seat_draws:
            p = np.concatenate([d.positions for d in seat_draws])
            seat = {"driver_side": side, "steering_center_x_m": x, "seat_bounds_m": [p.min(0).tolist(), p.max(0).tolist()],
                    "source": [steering.origin, seat_draws[0].origin]}
    material_contract = [materials[key] for key in sorted(materials)]
    fallback = sorted({m["source"] for m in material_contract if not m["drive_resolved"]})
    analysis = {
        "mechanical": fh4_physics.stock_mechanical(rows),
        "collision_spheres": fh4_physics.maxdata_spheres(ir["sections"]["structure"]["data"]),
        "convex_envelope": fh4_physics.hull_envelope(np.concatenate(physics_geometry)),
        "convex_envelope_frame": "FH4 frame, meters; approximate support envelope of selected exterior geometry",
        "source": sorted({d.origin["asset"] for ds in grouped["exterior"].values() for d in ds}),
    }
    payloads["physicsdefinition.bin"], analysis["native_collision"] = systems.build_collision(
        analysis["convex_envelope"]["vertices_m"])
    collision = np.concatenate([c for _, c in systems.read_collision(payloads["physicsdefinition.bin"])[1]])
    if faults := fh4_geometry_guard.scene_extent_faults(physics_box, [("collision", collision)],
                                                        fh4_geometry_guard.COLLISION_MARGIN_M):
        raise ValueError("Collision hull outside the authored body: " + "; ".join(faults))
    gr2, rig_report = native_rig.compile(aliases, bones, grouped["exterior"].keys() | grouped["cockpit"].keys(), seat)
    rig_report["motion_contract"] = motion
    if animation_payloads:
        rig_report["gsf"] = {"state":"structurally_verified","member":f"animations/{aliases}.gsf",
                             "runtime":"unverified","clips":[g["member"] for g in motion["gauges"]]}
    elif not motion["gauges"]:
        # No needle to animate: digital or race dash (TOY_Prius_11, BMW_6_M3GTR_01) or no FM4 dial calibration
        # (SAL_S281_06). Like the first fleet before visual-23, the car ships without a GSF, needles at rest.
        rig_report["gsf"] = {"state": "not_required", "member": f"animations/{aliases}.gsf",
                             "reason": "; ".join(sorted({u["reason"] for u in motion["unresolved"]
                                                         if u["role"] in ("speedometer", "tachometer")}))}
    payloads[rig_report["gr2"]["member"]] = gr2
    if probe := animation_probe():
        # Diagnostic: the donor's whole animation stack, byte for byte (skeleton GR2, GSF, clips).
        for member in [m for m in payloads if m.startswith("animations/")]:
            del payloads[member]
        payloads.update(probe_members(probe, aliases))
        rig_report["animation_probe"] = str(probe)
    return payloads, {
        "modelbins": len(models) + 1, "models_by_role": {k: sum(m.kind == k for m in models) for k in PART_TYPES},
        "bone_names": [bone.name for bone in bones], "scene_contract": contract.receipt(),
        "driver_rig": driver_rig, "stock_wheel_model": wheel_model, "manufacturer_colors": paint,
        "material_library": {"sha256": library_hash, "references": references},
        "materials_with_diagnostic_fallback": fallback,"material_contract":material_contract,
        "retained_in_ir_only": sorted(filtered),
        "geometry_bounds_m": [x.tolist() for x in bounds], "driver_geometry": seat, "runtime_rig": rig_report,
        "inferred_wheel_hubs": corners, "inferred_lamp_surfaces": guess_lights(grouped["exterior"]),
        "authored_hardpoints": [vars(point) for point in points.values()],
        "wheel_rest_frame": "Chassis-space placement and bone rest are serialized separately as in stock scenes. Runtime composition is unverified.",
    }, analysis


def joined_lamp_glass(exterior):
    """Move each lamp housing's translucent draws into its cover-glass component, ahead of the cover's own."""
    keys = {k.casefold(): k for k in exterior}
    moved = 0
    for key in list(exterior):
        m = re.match(r"(head|tail)light([lr])$", key.casefold())
        cover = m and keys.get(f"glass{m.group(2)}{'hl' if m.group(1) == 'head' else 'tl'}")
        if not cover:
            continue
        inner = [d for d in exterior[key] if d.transparent]
        if not inner or len(inner) == len(exterior[key]):   # a housing that is all glass keeps its model
            continue
        exterior[key][:] = [d for d in exterior[key] if not d.transparent]
        exterior[cover][:0] = [replace(d, name=d.name + fh4_model.INNER_LENS) for d in inner]
        moved += len(inner)
    return moved


def body_head_lenses(exterior, mode):
    """The body's front lamp lenses into the head lamp covers' models, inner first (`joined`), or the covers left out
    (`uncovered`)."""
    keys = {k.casefold(): k for k in exterior}
    body = exterior.get(keys.get("body"), [])
    moved = 0
    for side, sign in (("l", -1), ("r", 1)):
        cover = keys.get(f"glass{side}hl")
        if cover is None:
            continue
        low, high = (f(np.concatenate([d.positions for d in exterior[cover]]), axis=0) for f in (np.min, np.max))
        taken = []
        for i, d in enumerate(list(body)):
            if not d.transparent or not d.source_material.casefold().startswith(("detail_glass", "lights_gl")):
                continue
            centre = d.positions[d.indices].mean(axis=1)
            pick = (centre[:, 0] * sign > 0) & ((centre > low - 0.05) & (centre < high + 0.05)).all(axis=1)
            if pick.any():
                taken.append(replace(d, indices=d.indices[pick], name=d.name + fh4_model.INNER_LENS))
                if mode == "joined":
                    body[i] = replace(d, indices=d.indices[~pick])
                moved += int(pick.sum())
        if mode == "joined":
            exterior[cover][:0] = taken
        elif taken:
            exterior[cover][:] = []
    if mode == "joined":
        body[:] = [d for d in body if len(d.indices)]
    for key in [k for k, v in exterior.items() if not v]:
        del exterior[key]
    return moved


DARK_PAINT = "body_dark"
DARK_PAINT_MATERIAL = "wheelmaterials/paint_glossblack.materialbin"
DARK_PAINT_LUMA = 40


def subset_draw(draw, keep):
    """`draw` with only the triangles where `keep` is set, vertices compacted; None if none are kept."""
    tris = draw.indices.reshape(-1, 3)[keep]
    if not len(tris):
        return None
    used, remap = np.unique(tris, return_inverse=True)
    pick = lambda a: None if a is None else a[used]
    return replace(draw, positions=draw.positions[used], normals=draw.normals[used], uv0=draw.uv0[used],
                   uv1=draw.uv1[used], uv2=pick(draw.uv2), color=pick(draw.color),
                   indices=remap.reshape(-1, 3).astype(draw.indices.dtype))


def dark_paint_split(root, ir, grouped):
    """Painted triangles (body, body_2, body_3 -> carpaint) whose atlas is black at every corner and the centre
    become gloss black. FM4 multiplies the paint by the body atlas (nodamage[_LOD0]): POR_CaymanR_12 mirror caps
    (cockpit `mirrorL/R` body) and rear wing (`winga` body_2) sit on black texels and stay black in every colour;
    on carpaint they took the player's paint (owner, 2026-12-08). EXPANDED_GARAGE_DARK_PAINT=off."""
    from .fh4_source_atlas import ATLASES, Textures
    textures = Textures(root, ir, ir["vehicle"]["media_name"])
    # Cockpit copies only (mirrors, pillars): on the exterior and the hoods the stripe overlay (atlas_stripe_overlays)
    # already draws the opaque atlas texels, the black ones included; split there, the POR_997GT3RS_07 side
    # lettering lost the triangles under it (owner, fix05).
    for kind in ("cockpit",):
        for key, draws in grouped[kind].items():
            if key.casefold().startswith("hood"):
                continue
            out = []
            for d in draws:
                if not d.target_material.lower().endswith("carpaint.materialbin") or len(d.indices) == 0:
                    out.append(d)
                    continue
                order = ATLASES["body"] if d.lod == 0 else ATLASES["body"][::-1]
                pixels = next((p for p in (textures.pixels(s) for s in order) if p is not None), None)
                if pixels is None:
                    out.append(d)
                    continue
                h, w = pixels.shape[:2]
                corners = d.uv0[d.indices.reshape(-1, 3)] % 1
                samples = np.concatenate([corners, corners.mean(axis=1, keepdims=True)], axis=1)
                rgb = pixels[np.clip((samples[..., 1] * h).astype(int), 0, h - 1),
                             np.clip((samples[..., 0] * w).astype(int), 0, w - 1), :3].astype(np.float32)
                dark = (rgb @ np.array([0.299, 0.587, 0.114], np.float32) < DARK_PAINT_LUMA).all(axis=1)
                # Every texel under the triangle (its UV box) black and opaque: a black decal band with the letters
                # cut out of it (POR_997GT3RS_07 "GT3 RS", alpha < 255 at its edges) keeps its paint; the corner
                # test turned the triangles over the letters black (owner, fix04d).
                for t in np.flatnonzero(dark):
                    lo = np.floor(corners[t].min(axis=0) * (w, h)).astype(int)
                    hi = np.ceil(corners[t].max(axis=0) * (w, h)).astype(int) + 1
                    box = pixels[max(lo[1], 0):min(hi[1], h), max(lo[0], 0):min(hi[0], w)]
                    if box.size and ((box[..., :3].astype(np.float32) @ np.array([0.299, 0.587, 0.114], np.float32)).max()
                                     >= DARK_PAINT_LUMA or box[..., 3].min() < 250):
                        dark[t] = False
                if not dark.any():
                    out.append(d)
                    continue
                lit = subset_draw(d, ~dark)
                if lit is not None:
                    out.append(lit)
                out.append(replace(subset_draw(d, dark), source_material=DARK_PAINT, target_material=DARK_PAINT_MATERIAL,
                                   transparent=False))
            draws[:] = out


BODY_LENS_REACH_M = 0.10
# Tail-lamp cover glass over its housing's translucent layers (AUD_S5_DLC 38-50 mm; FM3 Cayman 3-12 mm).
COVER_HOUSING_REACH_M = 0.06
# A cover lens this close over a housing layer is the same surface modelled twice (AST_DB7Zagato_03 p90 1.4 mm;
# the FM3 Cayman cover red lens lies 2.9 mm and more over its housing).
COINCIDENT_LENS_M = 0.0025
COINCIDENT_LENS_COVERAGE = 0.95   # of the copy's view the housing's own layers must cover before the copy goes
COVER_ISLAND_SHARE = 0.2
# Head lamp covers: whole islands too, but only when half of one lies over the tinted lens (a third of the
# Integra cover over its amber repeater stays); dropped triangle by triangle, POR_80_GT3RSR_07 headlight glass
# broke into reflecting triangles (owner, fix04).
HEAD_COVER_ISLAND_SHARE = 0.5
LAMP_GLASS_LIFT_M = 0.002
LAMP_LAYER_GAP_M = 0.0003      # what a locally separated translucent layer clears the other by
# The most a separated layer moves beyond the plain lift (review A: a start value, fitted on GT2/GT3 RS/Cayman R/NSX).
LAMP_LAYER_EXTRA_M = 0.0005


def lift_lamp_glass(parts, lift, report=None, others=()):
    """Move the translucent layers of one lamp (its housing and cover models, `parts`: their draw lists) `lift` m
    out along their normals; with EXPANDED_GARAGE_LAMP_LAYER_SEPARATE=bounded, then separate the translucent triangle
    pairs that cross after the move and did not cross in the source, locally and by at most LAMP_LAYER_EXTRA_M.

    Lifted along its own normals each layer can cross the next: POR_997GT2_08 taillightL detail_glass_red and
    detail_glass_clear never cross in the source and crossed in 39 triangle pairs after the 2 mm lift (owner,
    fixes16). The fixes16 separation pushed vertices over the unbounded plane of the other face, pair after pair, with
    no limit: the Saab 99 Turbo head lamp glass left for Y -4015 m and took the collision hull with it, the NSX amber
    lens rose 35 mm out of its section (owner, review A P0). The plain lift is the default again; every result is
    checked island by island against the plain lift (fh4_geometry_guard) and a failing island goes back whole.
    Where the plain lift tears a lens (copies of one position going different ways) or makes two layers cross, all
    the lamp's layers of that LOD move by one vector instead (fh4_lamp_lift), as far as `others`, the draws around
    the lamp, allow. EXPANDED_GARAGE_LAMP_LIFT_MODE=plain: along the normals as before.
    `report` (a list) receives what moved and what was reverted."""
    glass = [(p, i) for p, draws in enumerate(parts) for i, d in enumerate(draws) if d.transparent and len(d.positions)]
    if not glass:
        return
    from . import fh4_geometry_guard as guard
    flat = {k: parts[k[0]][k[1]] for k in glass}
    unit = {k: d.normals / (np.linalg.norm(d.normals, axis=1, keepdims=True) + 1e-12) for k, d in flat.items()}
    source = {k: flat[k].positions.astype(np.float64) for k in glass}
    if os.environ.get("EXPANDED_GARAGE_LAMP_SEAM_LIFT") != "off":
        unit = seam_directions(flat, unit, source)
    plain = {k: source[k] + unit[k] * lift for k in glass}
    if os.environ.get("EXPANDED_GARAGE_LAMP_LIFT_MODE") != "plain":
        common_lamp_lift(parts, flat, source, plain, lift, others, report)
    moved = {k: plain[k].copy() for k in glass}
    if os.environ.get("EXPANDED_GARAGE_LAMP_LAYER_SEPARATE", "off") == "bounded":
        for lod in sorted({d.lod for d in flat.values()}):
            chosen = [k for k in glass if flat[k].lod == lod]
            summary = separate_lamp_layers(flat, {k: moved[k] for k in chosen}, unit, lift)
            if report is not None:
                report.append({"lod": lod, **summary})
    for k in glass:
        # The plain lift is the reference: a separated island may stand at most LAMP_LAYER_EXTRA_M off it.
        faults = guard.island_faults(plain[k], moved[k], flat[k].indices, LAMP_LAYER_EXTRA_M + 1e-6)
        if faults:
            moved[k] = guard.revert_islands(plain[k], moved[k], flat[k].indices, faults, positions=source[k])
            if report is not None:
                report.append({"draw": flat[k].name, "reverted_islands": len(faults),
                               "reasons": sorted(set(faults.values()))})
    for p, i in glass:
        parts[p][i] = replace(parts[p][i], positions=np.asarray(moved[p, i], dtype=np.float32))


def common_lamp_lift(parts, flat, source, plain, lift, others, report):
    """Replace `plain` in place, LOD by LOD, with one common offset where the lift along the normals tears a lens or
    crosses two layers. The direction is the nearest LOD's, so the LODs stay in line."""
    from . import fh4_lamp_lift, fh4_lamp_layers
    direction = None
    for lod in sorted({d.lod for d in flat.values()}):
        keys = [k for k in sorted(flat) if flat[k].lod == lod and len(flat[k].indices)]
        if not keys:
            continue
        tris = {k: flat[k].indices.reshape(-1, 3) for k in keys}
        if direction is None:
            offset = np.cumsum([0] + [len(source[k]) for k in keys])
            direction = fh4_lamp_lift.outward(
                np.concatenate([source[k] for k in keys]),
                np.concatenate([flat[k].normals / (np.linalg.norm(flat[k].normals, axis=1, keepdims=True) + 1e-12)
                                for k in keys]), np.concatenate([tris[k] + o for k, o in zip(keys, offset)]))
        opened = fh4_lamp_lift.opened_seams(np.concatenate([source[k] for k in keys]),
                                            np.concatenate([plain[k] for k in keys]))
        fresh = 0
        for n, a in enumerate(keys):
            for b in keys[n + 1:]:
                i, j = fh4_lamp_layers.crossings(plain[a][tris[a]], plain[b][tris[b]])
                if len(i):
                    fresh += int((~fh4_lamp_layers.paired_crossings(source[a][tris[a][i]],
                                                                    source[b][tris[b][j]])).sum())
        if opened <= fh4_lamp_lift.SEAM_GAP_M and not fresh:
            continue
        own = {id(d) for draws in parts for d in draws if d.transparent}
        around = [d.positions[d.indices].astype(np.float64) for d in others
                  if d.lod == lod and id(d) not in own and len(d.indices)]
        glass = np.concatenate([source[k][tris[k]] for k in keys])
        distance, costs = fh4_lamp_lift.common_offset(
            glass, np.concatenate(around) if around else np.zeros((0, 3, 3)), direction, lift,
            fh4_lamp_layers.paired_crossings)
        for k in keys:
            plain[k] = source[k] + direction * distance
        if report is not None:
            report.append({"lod": lod, "common_offset_mm": round(distance * 1000, 3),
                           "direction": np.round(direction, 4).tolist(), "plain_opens_mm": round(opened * 1000, 3),
                           "plain_crossings": fresh,
                           "conflicts": {f"{s * 1000:g}": list(c) for s, c in costs.items()}})


def seam_directions(flat, unit, source, precision=1e-5):
    """Lift directions with the vertices that two or more translucent layers of one LOD share (to `precision`, 10 um)
    moving along the mean of their normals, every other vertex along its own: the layers stay joined at a seam."""
    out = dict(unit)
    for lod in sorted({d.lod for d in flat.values()}):
        keys = sorted(k for k in flat if flat[k].lod == lod)
        if len(keys) < 2:
            continue
        stacked = np.concatenate([source[k] for k in keys])
        normals = np.concatenate([unit[k] for k in keys])
        owner = np.concatenate([np.full(len(source[k]), n) for n, k in enumerate(keys)])
        _, weld = np.unique(np.round(stacked / precision).astype(np.int64), axis=0, return_inverse=True)
        weld = weld.reshape(-1)
        layers = np.zeros((weld.max() + 1, len(keys)), bool)
        layers[weld, owner] = True
        shared = layers.sum(axis=1) > 1
        mean = np.zeros((weld.max() + 1, 3))
        np.add.at(mean, weld, normals)
        mean /= np.linalg.norm(mean, axis=1, keepdims=True) + 1e-12
        blended = np.where(shared[weld][:, None], mean[weld], normals)
        start = 0
        for k in keys:
            out[k] = blended[start:start + len(source[k])]
            start += len(source[k])
    return out


def separate_lamp_layers(draws, moved, unit, lift=LAMP_GLASS_LIFT_M, passes=4, extra=LAMP_LAYER_EXTRA_M):
    """Separate translucent layers that cross after the lift and did not cross in the source, in place in `moved`.

    Only crossing pairs i[k], j[k] are looked at, each against its own partner (fh4_lamp_layers.paired_crossings),
    never every chosen face against every other. Per pass, from one snapshot: the outer triangle of a pair (by the
    source offset along the inner face's normal) has those corners that project inside the inner face and lie under
    it moved out along their normals to LAMP_LAYER_GAP_M over it; the corrections are aggregated once per welded
    vertex (its UV duplicates move alike), by the largest, and no vertex moves more than `extra` beyond the plain
    lift. Independent of the order of the draws. If the layers end up crossing more than after the plain lift, the
    plain lift is restored for this LOD."""
    from . import fh4_geometry_guard as guard
    from . import fh4_lamp_layers
    keys = sorted(moved)
    plain = {k: moved[k].copy() for k in keys}
    source = {k: moved[k] - unit[k] * lift for k in keys}
    tris = {k: draws[k].indices.reshape(-1, 3) for k in keys}
    weld = {k: guard.weld_keys(source[k]) for k in keys}
    # The welded vertex moves along its duplicates' mean normal, by one amount: no crack opens at a hard edge.
    direction = {}
    for k in keys:
        mean = np.zeros((weld[k].max() + 1, 3))
        np.add.at(mean, weld[k], unit[k])
        direction[k] = mean / (np.linalg.norm(mean, axis=1, keepdims=True) + 1e-12)
    shift = {k: np.zeros(weld[k].max() + 1) for k in keys}

    def fresh_pairs(state):
        for n, a in enumerate(keys):
            for b in keys[n + 1:]:
                i, j = fh4_lamp_layers.crossings(state[a][tris[a]], state[b][tris[b]])
                if len(i):
                    authored = fh4_lamp_layers.paired_crossings(source[a][tris[a][i]], source[b][tris[b][j]])
                    if (~authored).any():
                        yield a, b, i[~authored], j[~authored]

    def count(state):
        return sum(len(i) for _, _, i, _ in fresh_pairs(state))
    before = count(plain)
    for _ in range(passes):
        snapshot = {k: moved[k].copy() for k in keys}
        need = {k: np.zeros(len(moved[k])) for k in keys}
        found = False
        for a, b, i, j in fresh_pairs(snapshot):
            found = True
            sa, sb = source[a][tris[a][i]], source[b][tris[b][j]]
            # Symmetric in a and b: the pair's mean normal, so the draw order cannot pick the outer layer.
            nab = unit[a][tris[a][i]].mean(axis=1) + unit[b][tris[b][j]].mean(axis=1)
            a_outer = np.einsum("nc,nc->n", sa.mean(axis=1) - sb.mean(axis=1), nab) > 0
            for outer, inner, rows, others, flag in ((a, b, i, j, a_outer), (b, a, j, i, ~a_outer)):
                if not flag.any():
                    continue
                face = snapshot[inner][tris[inner][others[flag]]]
                e1, e2 = face[:, 1] - face[:, 0], face[:, 2] - face[:, 0]
                plane = np.cross(e1, e2)
                plane /= np.linalg.norm(plane, axis=1, keepdims=True) + 1e-12
                facing = np.sign(np.einsum("nc,nc->n", unit[inner][tris[inner][others[flag]]].mean(axis=1), plane) + 1e-12)
                plane *= facing[:, None]
                d00, d01, d11 = (e1 * e1).sum(1), (e1 * e2).sum(1), (e2 * e2).sum(1)
                den = np.maximum(d00 * d11 - d01 * d01, 1e-24)
                for corner in range(3):
                    v = tris[outer][rows[flag], corner]
                    q = snapshot[outer][v] - face[:, 0]
                    side = np.einsum("nc,nc->n", q, plane)
                    flat_q = q - side[:, None] * plane
                    d20, d21 = (flat_q * e1).sum(1), (flat_q * e2).sum(1)
                    bu = (d11 * d20 - d01 * d21) / den
                    bv = (d00 * d21 - d01 * d20) / den
                    inside = (bu >= -1e-3) & (bv >= -1e-3) & (bu + bv <= 1 + 1e-3)
                    # Along the vertex's own normal, how far until it clears the plane by the gap.
                    along = np.einsum("nc,nc->n", unit[outer][v], plane)
                    step = np.where(along > 0.2, (LAMP_LAYER_GAP_M - side) / np.maximum(along, 0.2), 0.0)
                    take = inside & (side < LAMP_LAYER_GAP_M) & (step > 0)
                    np.maximum.at(need[outer], v[take], step[take])
        if not found:
            break
        for k in keys:
            if not need[k].any():
                continue
            # One correction per welded vertex, applied to all its duplicates.
            per_weld = np.zeros(len(shift[k]))
            np.maximum.at(per_weld, weld[k], need[k])
            shift[k] = np.clip(shift[k] + per_weld, 0.0, extra)
            moved[k][:] = plain[k] + (direction[k] * shift[k][:, None])[weld[k]]
    after = count(moved)
    if after > before:
        for k in keys:
            moved[k][:] = plain[k]
        after = before
    return {"fresh_crossings_plain": int(before), "fresh_crossings_separated": int(after),
            "moved_vertices": int(sum((np.abs(moved[k] - plain[k]).max(axis=1) > 0).sum() for k in keys))}


def lenses_under(draw, lenses, reach, near=0.0015):
    """Triangles of `draw` with a centre of a `lenses` triangle `near` (1.5 mm) to `reach` under them."""
    c = draw.positions[draw.indices].astype(np.float64)
    a, ab, ac = c[:, 0], c[:, 1] - c[:, 0], c[:, 2] - c[:, 0]
    normal = np.cross(ab, ac)
    normal /= np.linalg.norm(normal, axis=1, keepdims=True) + 1e-12
    d00, d01, d11 = np.sum(ab * ab, 1), np.sum(ab * ac, 1), np.sum(ac * ac, 1)
    den = np.where(np.abs(d00 * d11 - d01 * d01) < 1e-18, 1e-18, d00 * d11 - d01 * d01)
    centres = np.concatenate([d.positions[d.indices].astype(np.float64).mean(axis=1) for d in lenses])
    hit = np.zeros(len(c), bool)
    for start in range(0, len(centres), 256):
        q = centres[start:start + 256][:, None] - a[None]
        along = np.abs(np.sum(q * normal[None], axis=2))
        d20, d21 = np.sum(q * ab[None], axis=2), np.sum(q * ac[None], axis=2)
        v = (d11[None] * d20 - d01[None] * d21) / den[None]
        w = (d00[None] * d21 - d01[None] * d20) / den[None]
        ok = (v >= -0.02) & (w >= -0.02) & (v + w <= 1.02) & (along >= near) & (along <= reach)
        hit |= ok.any(axis=0)
    return hit


def cover_islands(draw, covered, share=None):
    """`covered` grown to whole connected islands (welded at 0.1 mm) whose covered area share reaches
    COVER_ISLAND_SHARE; islands below it are uncovered."""
    tris = draw.indices.reshape(-1, 3)
    _, weld = np.unique(np.round(draw.positions.astype(np.float64) * 1e4).astype(np.int64), axis=0,
                        return_inverse=True)
    weld = weld.ravel()
    parent = np.arange(weld.max() + 1)

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for a, b, c in weld[tris]:
        ra, rb, rc = find(a), find(b), find(c)
        parent[rb] = ra
        parent[find(rc)] = ra
    island = np.array([find(weld[t[0]]) for t in tris])
    p = draw.positions[tris].astype(np.float64)
    area = np.linalg.norm(np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]), axis=1) / 2
    out = np.zeros_like(covered)
    for root in np.unique(island):
        members = island == root
        total = area[members].sum()
        if total > 0 and area[members & covered].sum() / total >= (COVER_ISLAND_SHARE if share is None else share):
            out |= members
    return out


UNIFORM_LENS_STD = 3.0   # sRGB brightness std of a lens's lamp-atlas texels below which it is a plain sheet


def uniform_lens(root, ir, draw):
    """An FM lens-technique draw (detail_glass_*) whose lamp-atlas texels do not vary: a plain cover sheet, not a
    ribbed or patterned lens. FM4 HON_PreludeSiR_00 glassLTL detail_glass_clear (std 0) lies 2-12 mm over the
    housing's ribbed taillightL detail_glass_clear (std 28); kept as a lens, the two layers swapped with the
    camera and the ribs came and went as on the Cayman (owner, 2026-12-13). EXPANDED_GARAGE_UNIFORM_LENS_COVER=keep."""
    if (os.environ.get("EXPANDED_GARAGE_UNIFORM_LENS_COVER") == "keep" or not draw.transparent
            or not draw.source_material.casefold().startswith("detail_glass") or not len(draw.indices)):
        return False
    textures = stripe_textures(root, ir)
    pixels = next((textures.pixels(s) for s in (("/lights.xds", "/lights_lod0.xds") if draw.lod else
                                                 ("/lights_lod0.xds", "/lights.xds")) if textures.pixels(s) is not None), None)
    if pixels is None:
        return False
    rows, cols = footprint_texels(draw, pixels.shape[:2])
    brightness = pixels[rows.ravel(), cols.ravel(), :3].max(axis=1).astype(np.float32)
    return float(brightness.std()) < UNIFORM_LENS_STD


def uncovered_lamp_glass(draw, draws, reach=0.012, under=(), islands=False, near=0.0015, lens_cover=False,
                         plain=False):
    """`draw` without the clear-glass triangles lying `near` (1.5 mm) to `reach` over a tinted lens of the same lamp
    and LOD, or over any of `under` (a cover glass over its housing's translucent layers). `lens_cover`: `draw` is a
    tinted lens of the cover model lying on the housing's layers (`under` only, any translucent material)."""
    if lens_cover:
        if not draw.transparent:
            return draw
        draws = ()
    elif not draw.target_material.endswith("gls_clear.materialbin"):
        return draw
    # Only plain cover glass goes. FM lens techniques (detail_glass_clear: the FM3 Cayman's ribbed reversing and
    # indicator lens, a few mm over its red lens in the same housing) are lenses to be seen: with the islands of
    # fix03 the whole ribbed lens went (owner, fix10). EXPANDED_GARAGE_LAMP_LENS_COVER=on drops them as before.
    if (not lens_cover and not plain and draw.source_material.casefold().startswith("detail_glass")
            and os.environ.get("EXPANDED_GARAGE_LAMP_LENS_COVER") != "on"):
        return draw
    lenses = [d for d in draws if d.lod == draw.lod and d.target_material.endswith("gls_colored.materialbin")]
    lenses += [d for d in under if d.lod == draw.lod and d is not draw]
    if not lenses:
        return draw
    lens = np.concatenate([d.positions[d.indices].astype(np.float64) for d in lenses])
    a, ab, ac = lens[:, 0], lens[:, 1] - lens[:, 0], lens[:, 2] - lens[:, 0]
    normal = np.cross(ab, ac)
    length = np.linalg.norm(normal, axis=1)
    keep_lens = length > 1e-10
    a, ab, ac, normal = a[keep_lens], ab[keep_lens], ac[keep_lens], normal[keep_lens] / length[keep_lens, None]
    d00, d01, d11 = np.sum(ab * ab, 1), np.sum(ab * ac, 1), np.sum(ac * ac, 1)
    den = np.where(np.abs(d00 * d11 - d01 * d01) < 1e-18, 1e-18, d00 * d11 - d01 * d01)
    tri = draw.positions[draw.indices].astype(np.float64).mean(axis=1)
    covered = np.zeros(len(tri), bool)
    for start in range(0, len(tri), 256):
        q = tri[start:start + 256][:, None] - a[None]                       # (n, m, 3)
        along = np.abs(np.sum(q * normal[None], axis=2))
        d20, d21 = np.sum(q * ab[None], axis=2), np.sum(q * ac[None], axis=2)
        v = (d11[None] * d20 - d01[None] * d21) / den[None]
        w = (d00[None] * d21 - d01[None] * d20) / den[None]
        inside = (v >= -0.05) & (w >= -0.05) & (v + w <= 1.05)
        covered[start:start + 256] = np.any(inside & (along >= near) & (along <= reach), axis=1)
    if islands:
        # And the cover triangles a lens triangle's centre lies under: a large cover triangle over small lens
        # triangles has its own centre off every lens (LAM_Gallardo_05: 6% found forward, 62% of the area this way).
        covered |= lenses_under(draw, lenses, reach, near)
    if not covered.any():
        return draw
    if islands and os.environ.get("EXPANDED_GARAGE_LAMP_COVER_ISLANDS") != "off":
        # Whole islands of the cover: dropped triangle by triangle, the rest of the cover reflected the sky in
        # triangular patches (owner, 2026-12-08: LAM_Murcielago_05, 25% of the cover gone). An island goes when
        # at least COVER_ISLAND_SHARE of its area lies over the layers, else it stays whole.
        covered = cover_islands(draw, covered, COVER_ISLAND_SHARE if islands is True else float(islands))
        if not covered.any():
            return draw
    if lens_cover and os.environ.get("EXPANDED_GARAGE_COINCIDENT_LENS_COVERAGE") != "off":
        # A cover's copy of a lens goes where the housing's layers show in its place, from straight ahead and 20
        # degrees to each side: whole only if they cover nearly all of it. An island went whole when 20 % of it lay
        # on the housing's lens, and with it 60 % of the HON_IntegraR_00 glassRTL red lens that nothing replaces.
        from .fh4_lamp_lift import covered_samples, outward, view_samples
        gone = draw.indices[covered]
        samples, weights = view_samples(draw.positions[gone].astype(np.float64))
        direction = outward(draw.positions.astype(np.float64), draw.normals.astype(np.float64), gone)
        seen = covered_samples(samples, direction, lens, 4 * reach)
        if weights[seen].sum() < COINCIDENT_LENS_COVERAGE * weights.sum():
            covered[np.flatnonzero(covered)[~seen.reshape(4, -1).all(axis=0)]] = False
            if not covered.any():
                return draw
    keep = draw.indices[~covered]
    if not len(keep):
        return None
    used, remap = np.unique(keep, return_inverse=True)
    return replace(draw, positions=draw.positions[used], normals=draw.normals[used], uv0=draw.uv0[used],
                   uv1=draw.uv1[used], indices=remap.reshape(-1, 3).astype(draw.indices.dtype))


PLATELESS_BUCKETS = {"hypercars", "extreme track toys"}


def plate_omitted(rows):
    """FM4 has no plates, the converter finds a rear recess. On race cars and hypercars it found grilles and
    vents: the GUM_ApolloS_10 plate sank into the rear mesh (owner, visual-59). Those classes get none
    (EXPANDED_GARAGE_PLATE=on: place it anyway)."""
    from .fh4_db_compiler import catalogue_bucket, learned_bucket, stock_slicks
    car, = rows_for(rows, "Data_Car")
    drive, = rows_for(rows, "Data_Drivetrain")
    tires = rows_for(rows, "List_UpgradeTireCompound")
    buckets = {(catalogue_bucket(car, drive, tires) or "").casefold(), (learned_bucket(car) or "").casefold()}
    # Stock race slicks mark a race car as CarTypeID 3 does: BMW_Z4GT3_10 kept its plate after it moved to the
    # track toys (owner, 2026-12-13). EXPANDED_GARAGE_SLICK_BUCKET=off: as before.
    if car["CarTypeID"] == 3 or (stock_slicks(tires) and os.environ.get("EXPANDED_GARAGE_SLICK_BUCKET") != "off"):
        return True
    if not buckets & PLATELESS_BUCKETS:
        return False
    # A learned class is a nearest-neighbour vote on year, weight and PI: the tuned FH1 Abarth 500 SS ShowCase
    # came out "extreme track toys" and lost its plate (owner, 2026-12-08). Such cars keep a plate where the
    # rear shows a measured recess or a plate lamp (fh4_plate require_recess); none is forced into a vent.
    return "recess"


STRIPE_OFFSET_M = 0.001
LIVERY_BADGE_LIFT_M = 0.0015   # race decal shells over the livery shell
STRIPE_SHARE_MIN_TRIANGLES = 200
STRIPE_MIN_SHARE = 0.02    # FM4 road bodies: 0-1 % of body triangles over atlas alpha (SX4 0, BMW 0, Apollo 1)
RACE_LIVERY = "race_livery"
RACE_LIVERY_BADGE = "race_livery_badge"
LIVERY_MODEL = "livery"


# FM2 paints its full-colour liveries over a hot-pink placeholder stock colour (Combo_Colors RGB 0xff0090:
# SEA_5_CupraGT_05, AUD_1_R8_02, DOD_58_ViperGTSR_01, DOD_77_ViperACR_05, POR_22_996GT3Cup_03,
# POR_23_911GT3RSR_04, POR_57_996GT3Cup_02; no other FM2 car uses it). The adapted Data_Car.HasRaceLivery is the
# FM4 compatibility donor's (KOE_CCGT_08: 1, the Porsche Cups' donors: 0), so it is not FM2 evidence.
FM2_LIVERY_MARKER = 0xff0090
LIVERY_GROUND = {}


def fm2_livery_marker(ir):
    if ir.get("vehicle", {}).get("source_game") != "fm2" or os.environ.get("EXPANDED_GARAGE_FM2_LIVERY") == "donor":
        return False
    tables = ir.get("sections", {}).get("physics", {}).get("data", {}).get("tables", {})
    return any(isinstance(r.get("record", {}).get("RGB"), int) and r["record"]["RGB"] & 0xffffff == FM2_LIVERY_MARKER
               for r in tables.get("Combo_Colors", ()))


def livery_ground(root, ir):
    """The livery's ground colour on the LOD0 body (the most common 32-level colour bin of the body texels under
    the triangle centroids, averaged): the paint under the livery shell, where the shell leaves the body visible
    at panel edges and cut-outs. SEA_5_CupraGT_05: black. None when the car has no FM2 marker livery."""
    key = (ir["vehicle"]["source_game"], ir["vehicle"]["media_name"])
    if key in LIVERY_GROUND:
        return LIVERY_GROUND[key]
    rgb = None
    if fm2_livery_marker(ir) and race_livery(ir, root) and os.environ.get("EXPANDED_GARAGE_LIVERY_GROUND") != "off":
        samples = body_texels(root, ir)
        if samples is not None and len(samples):
            bins = (samples // 32).astype(np.int32)
            code = bins[:, 0] * 64 + bins[:, 1] * 8 + bins[:, 2]
            values, counts = np.unique(code, return_counts=True)
            mean = samples[code == values[counts.argmax()]].mean(axis=0)
            rgb = int(round(mean[0])) << 16 | int(round(mean[1])) << 8 | int(round(mean[2]))
    LIVERY_GROUND[key] = rgb
    return rgb


def livery_colors(root, ir, colors):
    """Combo_Colors rows with the FM2 livery marker replaced by the livery ground (GameDB and ManufacturerColors.bin
    alike); the alpha byte and every other field stay."""
    ground = livery_ground(root, ir)
    if ground is None:
        return colors
    return [{**c, "RGB": (c["RGB"] & ~0xffffff) | ground}
            if isinstance(c.get("RGB"), int) and c["RGB"] & 0xffffff == FM2_LIVERY_MARKER else c for c in colors]


RACE_LIVERY_MIN_TINT = 0.02   # tinted share; below it a HasRaceLivery car has a plain atlas (0-0.1% in the fleet)
RACE_LIVERY_CHECKED = {}


def livery_tint_share(root, ir):
    """Share of the LOD0 body texels (nodamage_LOD0 under `body` / `race_livery`) that tint the paint."""
    rgb = body_texels(root, ir)
    if rgb is None:
        return 1.0
    lum = rgb @ np.array([0.299, 0.587, 0.114], np.float32)
    return float(((lum < 200) | (np.ptp(rgb, axis=1) > 40)).mean())


def body_texels(root, ir):
    """RGB of the body atlas under the LOD0 `body` / `race_livery` triangle centroids (None: no atlas or body)."""
    from .fh4_source_atlas import ATLASES, Textures
    textures = Textures(root, ir, ir["vehicle"]["media_name"])
    pixels = next((p for p in (textures.pixels(s) for s in ATLASES["body"]) if p is not None), None)
    if pixels is None:
        return None
    h, w = pixels.shape[:2]
    samples = []
    for model in ir["sections"]["geometry"]["data"]["models"]:
        if not model["role"].startswith("exterior"):
            continue
        for _, d in load_draws(root, model, source_game=ir["vehicle"]["source_game"]):
            if d.lod == 0 and d.source_material.casefold() in ("body", RACE_LIVERY):
                uv = d.uv0[d.indices.reshape(-1, 3)].mean(axis=1) % 1
                samples.append(pixels[np.clip((uv[:, 1] * h).astype(int), 0, h - 1),
                                      np.clip((uv[:, 0] * w).astype(int), 0, w - 1), :3].astype(np.float32))
    return np.concatenate(samples) if samples else None


def race_livery(ir, root=None):
    """FM4 race cars (Data_Car.HasRaceLivery, BMW_6_M3GTR_01) paint their factory livery into the body atlas RGB
    (paint = colour x atlas): the stars, roof and nose colours and sponsor art, with alpha 0 there. Native race
    cars (PEU_207Super2000_07, KOE_CCGT_08) draw it as separate shells over the paint with
    exterior_misc/carpaint_livery and a full-colour <car>_Livery_00N_DIFF; HasLivery/HasRaceLivery = 1 shows it
    on the factory colour only. EXPANDED_GARAGE_RACE_LIVERY=off: the stripe-mask path as before (only the
    alpha-cut stickers showed, owner)."""
    if os.environ.get("EXPANDED_GARAGE_RACE_LIVERY") == "off":
        return False
    key = (ir.get("vehicle", {}).get("source_game"), ir.get("vehicle", {}).get("media_name"))
    if key in RACE_LIVERY_CHECKED:
        return RACE_LIVERY_CHECKED[key]
    tables = ir.get("sections", {}).get("physics", {}).get("data", {}).get("tables", {})
    if fm2_livery_marker(ir) or any(int(r.get("record", {}).get("HasRaceLivery") or 0)
                                    for r in tables.get("Data_Car", ())):
        # The flag alone is not a livery: FM3 POR_Cayenne_09 carries HasRaceLivery 1 on a plain white body atlas
        # (0% tinted texels; POR_31_911GT3RSR_05 45%) and the white livery shell hid every paint but the mirrors
        # (owner). EXPANDED_GARAGE_LIVERY_CHECK=off: the flag decides.
        if root is not None and os.environ.get("EXPANDED_GARAGE_LIVERY_CHECK") != "off":
            RACE_LIVERY_CHECKED[key] = livery_tint_share(root, ir) >= RACE_LIVERY_MIN_TINT
            return RACE_LIVERY_CHECKED[key]
        return True
    # FM3 has no HasRaceLivery; its race cars carry the same single "Odd" (class 24) stock colour with the
    # livery in the body atlas (FER_11_550Maranello_05, SAL_11_S7R_02, PAN_50_LMP01_02).
    colors = [r.get("record", {}) for r in tables.get("Combo_Colors", ())]
    return (ir.get("vehicle", {}).get("source_game") == "fm3" and bool(colors)
            and all(int(c.get("ColorClassId") or 0) == 24 for c in colors))


def livery_alpha(pixels, paint=(255, 255, 255)):
    """Livery coverage of an FM4 race atlas: texels that tint the paint (away from the factory colour, soft over
    20..60 levels), plus the atlas alpha of the decal shells (liveryBadge)."""
    rgb = pixels[..., :3].astype(np.float32)
    away = np.abs(rgb - np.asarray(paint, np.float32)).max(axis=-1)
    tint = np.clip((away - 20.0) / 40.0, 0, 1) * 255
    return np.maximum(tint, pixels[..., 3]).astype(np.uint8)


SHELTER_CELL_M = 0.04
SHELTER_GAP_M = (0.05, 0.6)


def grow_surface(positions, indices, seed, allowed):
    """Extend `seed` triangles over vertex-sharing neighbours that are `allowed`. The 5 cm gap rule left the
    rear edge of the Cayman parcel shelf, closer under the glass, on the exterior material: dark teeth beside
    the cabin-shaded shelf in the showroom (owner, phase 16). EXPANDED_GARAGE_SHELTERED_GROW=off: no growth."""
    key = np.unique(np.round(positions * 1e4).astype(np.int64), axis=0, return_inverse=True)[1].ravel()
    corners = key[indices]
    covered = seed.copy()
    while True:
        marked = np.zeros(key.max() + 1, bool)
        marked[corners[covered].ravel()] = True
        grow = allowed & ~covered & marked[corners].any(axis=1)
        if not grow.any():
            return covered
        covered |= grow


def sheltered_cabin_surfaces(grouped):
    """Move upward-facing exterior triangles that lie under the car's own glass or roof, inside the cabin
    footprint, into separate draws bound to the cabin material of the same FM technique (LOD0/1)."""
    lamp_glass = re.compile(r"hl|tl|fog|marker|light|lamp", re.I)
    finest = [d for key, draws in grouped["exterior"].items() for d in draws
              if d.lod == 0 and key.casefold().startswith("glass") and not lamp_glass.search(key[5:])
              and (d.transparent or fh4_model.glass_family(d.target_material))]
    if not finest:
        return 0
    def roof_like(d):   # glass sloped like a roof or hatch, not side windows or upright rear screens
        tri = d.positions[d.indices]
        n = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
        return tri[np.abs(n[:, 1]) > 0.75 * np.maximum(np.linalg.norm(n, axis=1), 1e-12)]
    shelters = [t for t in map(roof_like, finest) if len(t)]
    if not shelters:
        return 0
    points = np.concatenate([t.reshape(-1, 3) for t in shelters] + [t.mean(axis=1) for t in shelters])
    lo = points[:, [0, 2]].min(axis=0)
    cells = np.floor((points[:, [0, 2]] - lo) / SHELTER_CELL_M).astype(int)
    shape = cells.max(axis=0) + 3
    top = np.full(shape, -np.inf)
    np.maximum.at(top, (cells[:, 0] + 1, cells[:, 1] + 1), points[:, 1])
    # One-cell dilation closes gaps between sparse vertices of large roof and glass triangles.
    padded = np.pad(top, 1, constant_values=-np.inf)
    top = np.max([padded[1 + dx:shape[0] + 1 + dx, 1 + dz:shape[1] + 1 + dz]
                  for dx in (-1, 0, 1) for dz in (-1, 0, 1)], axis=0)
    half_width = np.abs(points[:, 0]).max() / 0.75   # the glass itself bounds the cabin across
    moved = 0
    skipped = ("head", "tail", "fog", "bumper", "wing", "undercarriage", "glass", "exhaust", "spoiler", "diffuser")
    for section, draws in grouped["exterior"].items():
        if section.casefold().startswith(skipped):
            continue
        out = []
        for d in draws:
            if (d.lod > 1 or d.transparent or fh4_model.glass_family(d.target_material)
                    or d.source_material.casefold() == "black_glass"
                    or d.target_material.startswith("interior_")):
                out.append(d)
                continue
            tri = d.positions[d.indices]
            centre = tri.mean(axis=1)
            normal = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0])
            normal /= np.maximum(np.linalg.norm(normal, axis=1, keepdims=True), 1e-12)
            cell = np.floor((centre[:, [0, 2]] - lo) / SHELTER_CELL_M).astype(int) + 1
            inside = np.all((cell >= 0) & (cell < np.array(shape)), axis=1)
            cell = np.clip(cell, 0, np.array(shape) - 1)
            gap = np.where(inside, top[cell[:, 0], cell[:, 1]] - centre[:, 1], -np.inf)
            near = (normal[:, 1] > 0.3) & (np.abs(centre[:, 0]) < 0.75 * half_width) & (gap < SHELTER_GAP_M[1])
            covered = near & (gap > SHELTER_GAP_M[0])
            if covered.any() and os.environ.get("EXPANDED_GARAGE_SHELTERED_GROW") != "off":
                covered = grow_surface(d.positions, d.indices, covered, near & (gap > 0))
            binding = surface_binding(d.source_material, "cockpit", section)
            if covered.sum() < 8 or binding.member.startswith("exterior_") or binding.transparent:
                out.append(d)
                continue
            out.append(replace(d, indices=d.indices[~covered]))
            out.append(replace(d, name=d.name + "_cabin", target_material=binding.member,
                               indices=d.indices[covered]))
            moved += int(covered.sum())
        draws[:] = [d for d in out if len(d.indices)]
    return moved


LAMP_COVER_CELL_M = 0.01
LAMP_COVER_SHARE = 0.6
LAMP_COVER_PIECE = 0.3   # share of a connected reflector piece over the lamp that takes the whole piece


BONNET_FACE_UP = 0.3          # minimum upward share of a bonnet triangle's normal
BONNET_FACE_AREA_M2 = 0.5e-4  # minimum horizontal area (0.5 cm2)


def bonnet_surface(draw):
    """Vertices of the draw's upward-facing triangles with a real footprint: the bonnet camera stands on the lid,
    not on what sticks out of it. The FM3 550 GTS hood mast (chrome, 0.93 m against a 0.62 m lid) put the
    camera 30 cm too high (owner). EXPANDED_GARAGE_BONNET_SURFACE=all: every vertex as before."""
    if os.environ.get("EXPANDED_GARAGE_BONNET_SURFACE") == "all" or not len(draw.indices):
        return draw.positions
    tri = draw.positions[draw.indices].astype(np.float64)
    normal = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]) / 2
    keep = (np.abs(normal[:, 1]) >= BONNET_FACE_UP * np.linalg.norm(normal, axis=1)) & (
        np.abs(normal[:, 1]) >= BONNET_FACE_AREA_M2)
    return tri[keep].reshape(-1, 3).astype(draw.positions.dtype)


FRIT_PLANE_M = 0.0005     # a black-glass vertex this close to a pane's plane lies on the pane
FRIT_LIFT_M = 0.001


def lift_coplanar_frit(grouped):
    """Black-glass frit lying on a window pane moves 1 mm out along its normal. FH1 draws the side-window frit in
    the pane's plane (DOD_ChallengerSRT8392_12 glassLR/RR: 0.01 mm; 98% of its points within 0.3 mm), and the
    opaque frit and the translucent pane fought in FH4: the frit edge showed in triangles (owner, 2026-12-10).
    Only the vertices on a pane move. EXPANDED_GARAGE_FRIT_LIFT=off: none."""
    if os.environ.get("EXPANDED_GARAGE_FRIT_LIFT") == "off":
        return
    from scipy.spatial import cKDTree
    panes = [d for draws in grouped["exterior"].values() for d in draws
             if d.transparent and d.source_material.casefold() in ("window", "glass", "glass_breakable",
                                                                    "window_breakable") and len(d.indices)]
    if not panes:
        return
    for lod in sorted({d.lod for d in panes}):
        tris = np.concatenate([d.positions[d.indices] for d in panes if d.lod == lod]).astype(np.float64)
        centres = tris.mean(axis=1)
        normals = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
        normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-12)
        reach = np.linalg.norm(tris - centres[:, None], axis=2).max(axis=1)
        tree = cKDTree(centres)
        k = min(8, len(centres))
        for draws in grouped["exterior"].values():
            for i, d in enumerate(draws):
                if d.lod != lod or not d.source_material.casefold().startswith("black_glass") or not len(d.positions):
                    continue
                points = d.positions.astype(np.float64)
                dist, near = tree.query(points, k=k)
                near = near.reshape(len(points), -1)
                dist = dist.reshape(len(points), -1)
                plane = np.abs(np.einsum("nkc,nkc->nk", points[:, None] - centres[near], normals[near]))
                on = ((plane < FRIT_PLANE_M) & (dist <= reach[near] * 1.5)).any(axis=1)
                if not on.any():
                    continue
                unit = d.normals / np.maximum(np.linalg.norm(d.normals, axis=1, keepdims=True), 1e-9)
                lifted = d.positions + np.where(on[:, None], unit * FRIT_LIFT_M, 0.0)
                draws[i] = replace(d, positions=np.asarray(lifted, dtype=np.float32))


WHEEL_COVER_PLANE_M = 0.0005


def covered_by(covers, draw, tol=WHEEL_COVER_PLANE_M):
    """Bool per triangle of `draw`: lies within `tol` of the plane of, faces the same way as, and with its centre and
    corners (pulled 1% to the centre) inside one triangle of the `covers` draws."""
    from scipy.spatial import cKDTree
    cover = np.concatenate([d.positions[d.indices] for d in covers]).astype(np.float64)
    centres = cover.mean(axis=1)
    e1, e2 = cover[:, 1] - cover[:, 0], cover[:, 2] - cover[:, 0]
    normals = np.cross(e1, e2)
    normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-12)
    reach = np.linalg.norm(cover - centres[:, None], axis=2).max(axis=1)
    tris = draw.positions[draw.indices].astype(np.float64)
    own = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    own /= np.maximum(np.linalg.norm(own, axis=1, keepdims=True), 1e-12)
    mid = tris.mean(axis=1)
    points = np.concatenate([mid[:, None], mid[:, None] + 0.99 * (tris - mid[:, None])], axis=1)   # (n, 4, 3)
    k = min(16, len(centres))
    _, near = cKDTree(centres).query(mid, k=k)
    near = near.reshape(len(mid), -1)
    out = np.zeros(len(tris), bool)
    for j in range(near.shape[1]):
        c = near[:, j]
        rel = points - cover[c, 0][:, None]
        plane = np.abs(np.einsum("npc,nc->np", rel, normals[c])).max(axis=1)
        facing = np.einsum("nc,nc->n", own, normals[c])
        # barycentric inside test in the cover triangle's plane
        d00 = np.einsum("nc,nc->n", e1[c], e1[c]); d01 = np.einsum("nc,nc->n", e1[c], e2[c])
        d11 = np.einsum("nc,nc->n", e2[c], e2[c])
        d20 = np.einsum("npc,nc->np", rel, e1[c]); d21 = np.einsum("npc,nc->np", rel, e2[c])
        den = np.maximum(d00 * d11 - d01 * d01, 1e-18)[:, None]
        v = (d11[:, None] * d20 - d01[:, None] * d21) / den
        w = (d00[:, None] * d21 - d01[:, None] * d20) / den
        inside = ((v >= -1e-6) & (w >= -1e-6) & (v + w <= 1 + 1e-6)).all(axis=1)
        out |= (plane < tol) & (facing > 0.9) & inside & (np.linalg.norm(mid - centres[c], axis=1) <= reach[c])
    return out


TURN_SIDE_X_M = 0.05   # |x| of a triangle centre below which a turn lamp is a centre lamp (function 70)


def split_turn_lamps(grouped, source_game, report=None):
    """Amber turn-lamp draws that FH4 would light with function 70 (Null) split by side: triangles left of the
    centre line (-X) become `turn_light_left` (21), right ones `turn_light_right` (20), centre ones keep their
    technique. FM4 `turn_light` often covers both sides in one draw; FM2/FM3/FM4 indicator techniques and the
    FH1 `turn_light`/`slin*` all wrote 70, so signals could never light (owner, 2026-12-13: Extra Options port).
    FH1 `indicator_left/right` keep their own 21/20. EXPANDED_GARAGE_TURN_SIDES=off: function 70 as before.

    These are explicit signals. A reflector behind an amber lens is an inferred one (amber_lens_reflectors): it is
    the reflector the owner sees with the lamp off, and giving it the lamp material changed 96486 LOD0 triangles on
    169 of 488 cars from the atlas reflector (m_002) to flat lamp metal, across the middle of a reflector. It keeps
    its material, texture and label unless EXPANDED_GARAGE_TURN_INFERRED asks for the binding; `report` lists every
    inferred section with what was done."""
    if os.environ.get("EXPANDED_GARAGE_TURN_SIDES") == "off":
        return 0
    from .fh4_material_contract import canonical
    functions = dict(fh4_model.LAMP_FUNCTIONS)
    if source_game == "fh1":
        functions.update(fh4_model.FH1_LAMP_FUNCTIONS)
    turn = {name for name, (function, colour) in functions.items()
            if function == 70 and colour == fh4_model.AMBER and name not in fh4_model.TURN_SIDES.values()}
    behind = amber_lens_reflectors(grouped) if source_game != "fh1" else {}
    bind = os.environ.get("EXPANDED_GARAGE_TURN_INFERRED", "off") != "off"
    split = 0
    for kind in ("exterior", "cockpit"):
        for key, draws in grouped[kind].items():
            out = []
            for i, d in enumerate(draws):
                lit = d.target_material.lower() == fh4_model.LAMP_MATERIAL and canonical(d.source_material) in turn
                under = behind.get((kind, key, i))
                if not len(d.indices) or (not lit and under is None):
                    out.append(d)
                    continue
                x = d.positions[d.indices].mean(axis=1)[:, 0]
                chosen = np.ones(len(x), bool) if lit else under
                sides = {"left": chosen & (x < -TURN_SIDE_X_M), "right": chosen & (x > TURN_SIDE_X_M)}
                if not lit and report is not None:
                    report.append({"kind": kind, "component": key, "lod": d.lod, "label": d.source_material,
                                   "origin": "inferred", "bound": bind,
                                   **{side: int(mask.sum()) for side, mask in sides.items()}})
                if not lit and not bind:
                    out.append(d)
                    continue
                centre = ~(sides["left"] | sides["right"])
                # An inferred lamp goes on the textured lit surface that keeps its atlas at rest
                # (fh4_source_atlas.textured_lamps), an explicit one keeps its technique's material.
                lamp = d if lit else replace(d, target_material=fh4_model.LAMP_MATERIAL, transparent=False)
                if centre.any():
                    out.append(replace(d, indices=d.indices[centre]))
                for side, mask in sides.items():
                    if mask.any():
                        label = fh4_model.TURN_SIDES[side]
                        signal = fh4_model.Signal(side, fh4_model.LAMP_FUNCTIONS[label][0],
                                                  "explicit" if lit else "inferred", d.source_material,
                                                  d.target_material, d.transparent)
                        out.append(replace(lamp, indices=lamp.indices[mask], source_material=label,
                                           name=d.name + "|" + side, signal=signal))
                        split += int(mask.sum())
            draws[:] = out
    return split


AMBER_LENS_REACH_M = 0.03     # reflector triangle centre to the nearest amber lens triangle centre
AMBER_LENS_DEPTH_M = 0.004    # how far in front of the lens plane a reflector centre may still lie
AMBER_SECTION_SHARE = 0.9     # area share of a connected reflector section behind the lens to light all of it
AMBER_MIRROR_M = 0.005        # mirrored section centre to its counterpart on the other side


def welded_sections(draw, step=1e-4):
    """Connected-section label per triangle: triangles sharing a vertex position (welded to `step` m)."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    _, vertex = np.unique(np.round(draw.positions / step).astype(np.int64), axis=0, return_inverse=True)
    vertex = vertex.ravel()
    tri = vertex[draw.indices.reshape(-1, 3)]
    n, m = len(tri), int(vertex.max()) + 1
    graph = coo_matrix((np.ones(tri.size), (np.repeat(np.arange(n), 3), tri.ravel() + n)), shape=(n + m, n + m))
    return connected_components(graph, directed=False)[1][:n]


def seen_through(points, lens, directions):
    """Whether the line from each point along its own direction (the lens normal there) really meets the amber lens:
    the nearest lens triangle may lie beside the reflector, not in front of it."""
    from .fh4_lamp_lift import near_pairs, ray_offsets
    i, j = near_pairs(np.repeat(points[:, None], 3, axis=1), lens, AMBER_LENS_REACH_M)
    out = np.zeros(len(points), bool)
    for k in np.unique(i):
        offsets = ray_offsets(np.repeat(points[k][None], (i == k).sum(), axis=0), directions[k], lens[j[i == k]])
        offsets = np.nan_to_num(offsets, nan=np.inf)
        out[k] = ((offsets > -AMBER_LENS_DEPTH_M) & (offsets < AMBER_LENS_REACH_M)).any()
    return out


BODY_LAMP_STEPS_M = (0.0, 0.00025, 0.0005, 0.00075, 0.001)
BODY_LAMP_MARGIN_M = 0.0001     # stays clear with this much more or less
BODY_LAMP_GRID_M = 0.00007      # what the packed body's vertices round to (2.3 m over 16 bits)
BODY_LAMP_REGION_M = 0.06       # around the amber lens: the layers of that lamp section


def separate_body_lamp_layers(exterior, report=None):
    """Amber lenses modelled in the body or a head lamp housing whose reflector pierces them or its textured half,
    moved apart by the least that clears them.

    CHE_Cobalt_05 (FM3) round outer section: the reflector crosses the textured reflector in 6 triangle pairs and the
    amber lens in one more; CHE_CobaltSS_10 31 and 10. The seams showed as torn triangles round the section (owner).
    Nine cars have the authored lens crossing. Per side and LOD, the lens moves out and whole connected reflector
    sections of that lamp move in along the lens's mean normal, in steps of 0.25 mm up to 1 mm, the shortest pair
    of moves with the fewest crossings that adds none with any layer around. EXPANDED_GARAGE_BODY_LAMP_LAYERS=off."""
    if os.environ.get("EXPANDED_GARAGE_BODY_LAMP_LAYERS") == "off":
        return
    from .fh4_lamp_layers import AMBER, paired_crossings
    from .fh4_lamp_lift import near_pairs, outward
    for key, draws in exterior.items():
        if not re.fullmatch(r"body|headlight[lr]?", key.casefold()):
            continue
        for lod in sorted({d.lod for d in draws}):
            for sign in (-1, 1):
                def rows(d):
                    return d.positions[d.indices].astype(np.float64)
                lens = {i: np.flatnonzero((rows(d).mean(axis=1)[:, 0] * sign > 0))
                        for i, d in enumerate(draws) if d.lod == lod and d.source_material.casefold() == AMBER
                        and len(d.indices)}
                lens = {i: r for i, r in lens.items() if len(r)}
                if not lens:
                    continue
                amber = np.concatenate([rows(draws[i])[r] for i, r in lens.items()])
                low, high = amber.min(axis=(0, 1)) - BODY_LAMP_REGION_M, amber.max(axis=(0, 1)) + BODY_LAMP_REGION_M

                def local(d):
                    t = rows(d)
                    return np.flatnonzero(((t.max(axis=1) >= low) & (t.min(axis=1) <= high)).all(axis=1))
                plain, textured = {}, []
                for i, d in enumerate(draws):
                    if d.lod != lod or not len(d.indices):
                        continue
                    if d.source_material.casefold() == "reflector":
                        # Whole sections lying in the region; one running out of it (a panel) stays.
                        label = welded_sections(d, 1e-5)
                        t = rows(d)
                        inside = ((t.min(axis=1) >= low) & (t.max(axis=1) <= high)).all(axis=1)
                        whole = [s for s in np.unique(label[inside]) if inside[label == s].all()]
                        pick = np.flatnonzero(np.isin(label, whole))
                        if len(pick):
                            plain[i] = pick
                    elif d.source_material.casefold() == "textured_reflector":
                        textured.append(rows(d)[local(d)])
                textured = np.concatenate(textured) if textured else np.zeros((0, 3, 3))
                reflector = (np.concatenate([rows(draws[i])[r] for i, r in plain.items()]) if plain
                             else np.zeros((0, 3, 3)))
                others = []
                for name, around in exterior.items():
                    for i, d in enumerate(around):
                        if d.lod != lod or not len(d.indices) or d.source_material.casefold() == "textured_reflector":
                            continue
                        t, keep = rows(d), local(d)
                        if name == key and i in plain:
                            keep = np.setdiff1d(keep, plain[i])
                        if name == key and i in lens:
                            keep = np.setdiff1d(keep, lens[i])
                        others.append(t[keep])
                others = np.concatenate(others) if others else np.zeros((0, 3, 3))
                first = next(iter(lens))
                direction = outward(draws[first].positions.astype(np.float64), draws[first].normals.astype(np.float64),
                                    draws[first].indices[lens[first]])
                reach = BODY_LAMP_STEPS_M[-1] * 2 + BODY_LAMP_MARGIN_M

                def pairs(a, b):
                    i, j = near_pairs(a, b, reach) if len(a) and len(b) else (np.zeros(0, int),) * 2
                    return a[i], b[j]
                layers = [(pairs(amber, textured), 1, 0), (pairs(amber, reflector), 1, 1),
                          (pairs(reflector, textured), 0, -1)]
                around = [(pairs(amber, others), 1, 0), (pairs(reflector, others), 0, -1)]

                def crossed(group, out, inward):
                    # The first layer moves by `out` (lens) or `inward` (reflector), relative to the second.
                    # Both rounded as the packed body is, on two phases of the grid: layers the source joins edge to
                    # edge cross only there.
                    found = []
                    for (a, b), lens_part, back_part in group:
                        a = a + direction * (lens_part * out + back_part * inward)
                        found.append(max(int(paired_crossings(*(
                            (np.rint(x / BODY_LAMP_GRID_M - phase) + phase) * BODY_LAMP_GRID_M for x in (a, b))).sum())
                            for phase in (0.0, 0.5)) if len(a) else 0)
                    return found
                def worst_of(group, out, inward):
                    # Layers the source draws in contact cross once the body is packed: with the margin either way.
                    return [max(c) for c in zip(*(crossed(group, out + m, inward + m) for m in
                                                  (-BODY_LAMP_MARGIN_M, 0.0, BODY_LAMP_MARGIN_M)))]
                before, beside = worst_of(layers, 0.0, 0.0), worst_of(around, 0.0, 0.0)
                if not sum(before):
                    continue
                best = sum(before), 0.0, 0.0, 0.0
                for out in BODY_LAMP_STEPS_M:
                    for inward in BODY_LAMP_STEPS_M if len(reflector) else (0.0,):
                        left = sum(worst_of(layers, out, inward))
                        if (left, out + inward) < best[:2] and not any(
                                n > o for n, o in zip(worst_of(around, out, inward), beside)):
                            best = left, out + inward, out, inward
                worst, _, out, inward = best
                if report is not None:
                    report.append({"component": key, "lod": lod, "side": "left" if sign < 0 else "right",
                                   "crossings": before, "left_over": worst, "lens_out_mm": out * 1000,
                                   "reflector_in_mm": inward * 1000})
                for moves, distance in ((lens, out), (plain, -inward)):
                    if not distance:
                        continue
                    for i, r in moves.items():
                        position = draws[i].positions.astype(np.float64)
                        position[np.unique(draws[i].indices[r])] += direction * distance
                        draws[i] = replace(draws[i], positions=position.astype(np.float32))


def whole_sections(grouped, picked):
    """Keep only whole connected reflector sections behind the lens, mirrored on the other side.

    The per-triangle test cut lit triangles out of large smooth reflectors: TOY_Prius_11 130 of 4059 taillight
    triangles from three sections of 125, 1259 and 2316, BUG_Veyron_09 61 of a 72-triangle repeater, ACU_ForzaNSX_05
    60 of 393; the cut edges showed as dark triangles with the lamp off (owner, fixes16)."""
    sections = []
    for (kind, key, i), hit in picked.items():
        d = grouped[kind][key][i]
        label = welded_sections(d)
        tris = d.positions[d.indices.reshape(-1, 3)].astype(np.float64)
        area = np.linalg.norm(np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0]), axis=1) / 2
        for section in np.unique(label[hit]):
            mask = label == section
            if area[mask & hit].sum() >= AMBER_SECTION_SHARE * max(area[mask].sum(), 1e-12):
                sections.append(((kind, key, i), mask, d.lod, int(mask.sum()), tris[mask].mean(axis=(0, 1))))
    out = {}
    for index, mask, lod, count, centre in sections:
        mirrored = centre * (-1.0, 1.0, 1.0)
        if any(l == lod and c == count and np.linalg.norm(x - mirrored) < AMBER_MIRROR_M
               for _, _, l, c, x in sections):
            out[index] = out.get(index, np.zeros(len(mask), bool)) | mask
    # A far LOD alone (ACU_ForzaNSX_05 LOD4-5 caps) would light the indicator only from a distance.
    near = {(kind, key) for kind, key, i in out if grouped[kind][key][i].lod == 0}
    return {k: v for k, v in out.items() if grouped[k[0]][k[1]][k[2]].lod == 0 or k[:2] in near}


def amber_lens_reflectors(grouped):
    """{(kind, component, draw index): bool per triangle} of `reflector`/`textured_reflector` draws whose
    triangles lie behind an FM `detail_glass_amber` lens of the same LOD. FM2/FM3/FM4 have no turn-lamp technique:
    the indicator is the reflector seen through an amber lens and never lit (115 FM4, 33 FM3, 35 FM2 cars). Native
    FH4 indicators are lit reflectors with light function 21/20.
    Only whole mirrored sections (whole_sections) seen through the lens (seen_through) count.
    EXPANDED_GARAGE_TURN_INFERRED: off (default) they are found and reported, and the reflectors keep their material
    (split_turn_lamps); strict: they light; triangles: every triangle that passes, as before fixes16."""
    from scipy.spatial import cKDTree
    mode = os.environ.get("EXPANDED_GARAGE_TURN_INFERRED", "off")
    lenses = {}
    for kind in ("exterior", "cockpit"):
        for draws in grouped[kind].values():
            for d in draws:
                if d.source_material.casefold() == "detail_glass_amber" and len(d.indices):
                    lenses.setdefault(d.lod, []).append(d)
    out = {}
    for lod, found in lenses.items():
        tris = np.concatenate([d.positions[d.indices] for d in found]).astype(np.float64)
        centres = tris.mean(axis=1)
        normals = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
        normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-12)
        # Lens normals point out of the car: flip those facing the car centre.
        normals *= np.where(np.einsum("nc,nc->n", normals, centres - centres.mean(axis=0)) < 0, -1.0, 1.0)[:, None]
        tree = cKDTree(centres)
        for kind in ("exterior", "cockpit"):
            for key, draws in grouped[kind].items():
                for i, d in enumerate(draws):
                    if (d.lod != lod or d.source_material.casefold() not in ("reflector", "textured_reflector")
                            or not len(d.indices)):
                        continue
                    mid = d.positions[d.indices].mean(axis=1).astype(np.float64)
                    dist, near = tree.query(mid)
                    depth = np.einsum("nc,nc->n", mid - centres[near], normals[near])
                    hit = (dist < AMBER_LENS_REACH_M) & (depth < AMBER_LENS_DEPTH_M)
                    if mode != "triangles" and hit.any():
                        hit[hit] = seen_through(mid[hit], tris, normals[near[hit]])
                    if hit.any():
                        out[(kind, key, i)] = hit
    return out if mode == "triangles" else whole_sections(grouped, out)


def drop_covered_wheel_faces(draws):
    """Opaque wheel triangles lying inside a `rim` triangle in its plane, facing the same way, are dropped: FM4
    draws `rim` after them and it wins the depth tie; FH4 z-fought them. DET_Pantera_71 inner_rim: 960 of 1690
    LOD0 triangles on the rim face (owner, 2026-12-13); no other FM4 wheel has any.
    EXPANDED_GARAGE_WHEEL_COVERED=keep: all kept."""
    if os.environ.get("EXPANDED_GARAGE_WHEEL_COVERED") == "keep":
        return
    for lod in sorted({d.lod for d in draws}):
        rims = [d for d in draws if d.lod == lod and d.source_material.casefold() == "rim" and len(d.indices)]
        if not rims:
            continue
        for i, d in enumerate(draws):
            if d.lod != lod or d.transparent or any(d is r for r in rims) or not len(d.indices):
                continue
            hit = covered_by(rims, d)
            if hit.any():
                draws[i] = replace(d, indices=d.indices[~hit])


CLEAR_LENS_SATURATION = 0.6   # (max - min) / max of the lens's linear atlas colour


def chromatic_clear_lenses(root, ir, grouped):
    """Exterior `detail_glass_clear` lenses whose lamp-atlas texels are strongly coloured take the tinted lens role
    (gls_colored, fh4_source_atlas.lens_tints): DOD_91_ViperGTSR_00 lexanLHL/RHL sample yellow (~220/210/2) and
    showed as clear glass (owner, 2026-12-10). FM lens techniques all colour the lens from the lamp atlas; plain
    white or grey clear lenses stay clear. EXPANDED_GARAGE_CLEAR_LENS_TINT=off: none."""
    if os.environ.get("EXPANDED_GARAGE_CLEAR_LENS_TINT") == "off":
        return
    from .fh4_material_contract import TINTED_CLEAR_LENS
    from .fh4_source_atlas import ATLASES, Textures
    textures = Textures(root, ir, ir["vehicle"]["media_name"])
    for component, draws in grouped["exterior"].items():
        lenses = [d for d in draws if d.transparent and d.source_material.casefold() == "detail_glass_clear"]
        if not lenses:
            continue
        finest = min(d.lod for d in lenses)
        pixels = textures.pixels(ATLASES["lights"][0 if finest == 0 else 1])
        if pixels is None:
            pixels = textures.pixels(ATLASES["lights"][1 if finest == 0 else 0])
        if pixels is None:
            continue
        height, width = pixels.shape[:2]
        total, weight = np.zeros(3), 0.0
        for d in lenses:
            if d.lod != finest:
                continue
            centres = d.uv0[d.indices].mean(axis=1) % 1
            p = d.positions[d.indices]
            area = np.linalg.norm(np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]), axis=1) / 2
            texels = pixels[np.clip((centres[:, 1] * height).astype(int), 0, height - 1),
                            np.clip((centres[:, 0] * width).astype(int), 0, width - 1), :3]
            total += (((texels.astype(float) / 255) ** 2.2) * area[:, None]).sum(axis=0)
            weight += area.sum()
        if weight <= 0:
            continue
        colour = total / weight
        if colour.max() < 0.05 or (colour.max() - colour.min()) / colour.max() < CLEAR_LENS_SATURATION:
            continue
        binding = surface_binding(TINTED_CLEAR_LENS, "exterior", component)
        chosen = {id(d) for d in lenses}
        draws[:] = [replace(d, source_material=TINTED_CLEAR_LENS, target_material=binding.member,
                            transparent=binding.transparent) if id(d) in chosen else d for d in draws]


def shared_bumper_frames(root, ir, grouped):
    """FM `bumper_frame` draws on the shared bumper_frame.xds picture when the IR carries it
    (fh4_material_contract.SHARED_FRAME)."""
    from .fh4_material_contract import SHARED_FRAME
    if (os.environ.get("EXPANDED_GARAGE_BUMPER_FRAME") == "undercarriage"
            or raw_member(root, ir, "/shared/bumper_frame.xds") is None):
        return
    for kind in ("exterior", "cockpit"):
        for key, draws in grouped[kind].items():
            draws[:] = [replace(d, source_material=SHARED_FRAME,
                                target_material=surface_binding(SHARED_FRAME, kind, key).member)
                        if d.source_material.casefold() == "bumper_frame" else d for d in draws]


def lit_lamp_covers(grouped):
    """Reflector plates (lamp-atlas `textured_reflector`/`reflector`) standing in front of most of a headlight's
    `head_light` face. FM3 FER_11_550Maranello_05 covers 83 % of its lamp cells with an opaque reflector dish, so
    the lamp never showed lit (owner); other cars cover 1-39 % and are untouched. The covering triangles light with
    the lamp, the yellow lens looking as in FM3 by day. =drop removes them to show the white bulb behind, =off keeps
    them as reflectors."""
    mode = os.environ.get("EXPANDED_GARAGE_LAMP_COVERS", "lit")
    if mode == "off":
        return 0
    moved = 0
    for section, draws in grouped["exterior"].items():
        if not re.match(r"(?i)headlight[lr]?$", section):
            continue
        for lod in sorted({d.lod for d in draws}):
            lamp = [d for d in draws if d.lod == lod and d.source_material.casefold().startswith("head_light")]
            if not lamp:
                continue
            front = {}
            for d in lamp:
                c = d.positions[d.indices].mean(axis=1)
                for key, z in zip(map(tuple, np.floor(c[:, :2] / LAMP_COVER_CELL_M).astype(int)), c[:, 2]):
                    front[key] = max(front.get(key, -np.inf), float(z))
            # One cell of margin: the dish rim reaches past the lamp disc's own cells (stray blades otherwise).
            grown = dict(front)
            for (cx, cy), z in front.items():
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        key = (cx + dx, cy + dy)
                        grown[key] = max(grown.get(key, -np.inf), z)
            out = []
            for d in draws:
                if d.lod != lod or d.source_material.casefold() not in ("textured_reflector", "reflector"):
                    out.append(d)
                    continue
                # Whole triangles: any corner standing over the lamp. By centroid, the long thin fan triangles of
                # the 550 dish kept every other blade, a white spiked crown over the lamp (owner, fm3-unique-04).
                # The gate stays on the strict centroid share (550 0.83, Cayman 0.39, Aveo 0.09): measured on the
                # grown footprint and whole pieces the Cayman passed and both its lamps lit solid white (owner).
                centre = d.positions[d.indices].mean(axis=1)
                strict = {k for k, z in zip(map(tuple, np.floor(centre[:, :2] / LAMP_COVER_CELL_M).astype(int)),
                                            centre[:, 2]) if k in front and z > front[k] + 0.001}
                if len(strict) / len(front) < LAMP_COVER_SHARE:
                    out.append(d)
                    continue
                corners = d.positions[d.indices]                                  # (n, 3, 3)
                cells = np.floor(corners[..., :2] / LAMP_COVER_CELL_M).astype(int)
                over = np.array([[tuple(k) in grown and z > grown[tuple(k)] + 0.001 for k, z in zip(tri, zs)]
                                 for tri, zs in zip(cells, corners[..., 2])])
                hit = over.any(axis=1)
                # Whole connected pieces (each 550 dish with its rim is one): a piece mostly over the lamp goes
                # entirely, so no ragged edge is left.
                welded = np.unique(np.round(d.positions, 5), axis=0, return_inverse=True)[1].ravel()
                parent = np.arange(welded.max() + 1)
                def root(i):
                    while parent[i] != i:
                        parent[i] = parent[parent[i]]
                        i = parent[i]
                    return i
                for a, b, c in welded[d.indices]:
                    parent[root(b)] = root(a)
                    parent[root(c)] = root(a)
                piece = np.array([root(welded[t[0]]) for t in d.indices])
                for p in np.unique(piece):
                    member = piece == p
                    hit[member] = hit[member].mean() >= LAMP_COVER_PIECE
                label = lamp[0].source_material
                binding = surface_binding(label, "exterior", section)
                out.append(replace(d, indices=d.indices[~hit]))
                moved += int(hit.sum())
                if mode != "lit":
                    continue
                out.append(replace(d, name=d.name + "_lit", source_material=label, target_material=binding.member,
                                   transparent=binding.transparent, indices=d.indices[hit]))
            draws[:] = [d for d in out if len(d.indices)]
    return moved


# Barycentric points at which a triangle's UV footprint is tested against the atlas alpha: corners, centre and an
# interior grid. Corners and centre alone missed thin stripes crossing large triangles (FOR_GTX1_06 side stripes
# broke off: 24 triangles; CHE_CorvetteGS_10 17; owner, 2026-12-10).
STRIPE_SAMPLES = np.array([(1 - u - v, u, v) for u in np.linspace(0, 1, 7) for v in np.linspace(0, 1, 7)
                           if u + v <= 1 + 1e-9], np.float32)


def stripe_alpha(root, ir, suffix, race, cache={}):
    """The body atlas coverage the stripe/livery layers use (`suffix` nodamage[_lod0].xds), cached per car."""
    key = id(ir), suffix, race
    if key not in cache:
        from .fh4_presentation import xds_codec
        data = raw_member(root, ir, suffix)
        codec = xds_codec(None)
        if data is None or codec is None:
            cache[key] = None
        else:
            width, height, rgba = codec[0](data)
            pixels = np.frombuffer(bytes(rgba), np.uint8).reshape(height, width, 4)
            cache[key] = livery_alpha(pixels) if race else pixels[..., 3]
            if not race and cache[key] is not None:
                # FH1 paints its stripes into each colour's own atlas alpha (DOD_ChallengerSRT8392_12
                # nodamageBlack/Red/Silver/Grey: 22.7% opaque, nodamage 15.9%; the body shader lerps PaintColor to
                # StripeColor by it). The overlay covers every colour's stripe; slot 2 shows it per colour.
                for stem in fh1_effects.stripe_atlases(root, ir):
                    other = raw_member(root, ir, suffix.replace("/nodamage", "/" + stem, 1))
                    if other is None:
                        continue
                    w2, h2, rgba2 = codec[0](other)
                    if (h2, w2) == cache[key].shape:
                        cache[key] = np.maximum(cache[key],
                                                np.frombuffer(bytes(rgba2), np.uint8).reshape(h2, w2, 4)[..., 3])
    return cache[key]


def draw_stripe_alpha(root, ir, d, race):
    alpha = stripe_alpha(root, ir, "/nodamage_lod0.xds" if d.lod == 0 else "/nodamage.xds", race)
    if alpha is None:
        # FM2 ships nodamage.xds only, LOD0 included (SEA_5_CupraGT_05: no livery shells, the stock pink
        # placeholder colour showed; owner).
        alpha = stripe_alpha(root, ir, "/nodamage.xds" if d.lod == 0 else "/nodamage_lod0.xds", race)
    return alpha


def footprint_texels(d, shape):
    """(rows, cols) of the STRIPE_SAMPLES points of every triangle of `d` on an atlas of `shape`: (n, k)."""
    height, width = shape
    uv = np.einsum("kb,nbc->nkc", STRIPE_SAMPLES, d.uv0[d.indices].astype(np.float32)) % 1
    if os.environ.get("EXPANDED_GARAGE_STRIPE_SAMPLES") == "sparse":
        uv = np.concatenate([d.uv0[d.indices] % 1, (d.uv0[d.indices] % 1).mean(axis=1, keepdims=True)], axis=1)
    return (np.clip((uv[..., 1] * height).astype(int), 0, height - 1),
            np.clip((uv[..., 0] * width).astype(int), 0, width - 1))


STRIPE_MASK_MIN = 16 / 255      # a layer's mask below this draws nothing (the atlas alpha test of `hit`)
FOOTPRINT_MAX_STEPS = 256


def footprint_max(d, mask):
    """(n,) maximum of `mask` (H, W) over each triangle's whole atlas footprint: barycentric samples at most
    one texel apart on the mask's 3x3 maximum, so no texel a triangle draws from (bilinear) is missed."""
    from scipy import ndimage
    height, width = mask.shape
    grown = ndimage.maximum_filter(mask, 3)
    uv = d.uv0[d.indices].astype(np.float64) * np.array([width, height])
    edges = np.stack([np.linalg.norm(uv[:, i] - uv[:, (i + 1) % 3], axis=1) for i in range(3)], 1)
    steps = np.clip(np.ceil(edges.max(axis=1)).astype(int), 1, FOOTPRINT_MAX_STEPS)
    out = np.zeros(len(uv), np.float32)
    for n in np.unique(steps):
        pick = np.nonzero(steps == n)[0]
        grid = np.array([(n - a - b, a, b) for a in range(n + 1) for b in range(n + 1 - a)], np.float64) / n
        for chunk in np.array_split(pick, max(1, len(pick) * len(grid) // 4_000_000 + 1)):
            points = np.einsum("kb,nbc->nkc", grid, uv[chunk]) % np.array([width, height])
            rows = np.clip(points[..., 1].astype(int), 0, height - 1)
            cols = np.clip(points[..., 0].astype(int), 0, width - 1)
            out[chunk] = grown[rows, cols].max(axis=1)
    return out


def stripe_hits(root, ir, d, race=False):
    """Triangles of a body draw over opaque atlas texels (None: no atlas)."""
    alpha = draw_stripe_alpha(root, ir, d, race)
    if alpha is None:
        return None
    rows, cols = footprint_texels(d, alpha.shape)
    return (alpha[rows, cols] > 16).any(axis=1)


TONE_MIN_SAMPLES = 2000    # opaque atlas samples under the body: a few dark duct triangles are no tone
TONE_MIN_SHARE = 0.3       # of the opaque atlas samples under the car's body triangles
TONE_STEP = 32


def single_atlas_tone(root, ir, grouped):
    """The second paint tone of a one-atlas FM car: the largest uniform colour among the opaque atlas
    texels under its body triangles (BUG_Veyron_09 red side panels 128/0/0, CHE_CamaroZ28_69 black and
    CHE_CorvetteGrandSport_96 white stripes). Registered with fh4_source_atlas.register_tone, which makes those
    texels the paint-dependent part (Textures.varying): drawn as the stripe in colour slot 2, which FH4's
    secondary colour repaints, with the atlas colour as each manufacturer colour's default (factory_stripes).
    fix14 drew them as fixed art and the Veyron side could not be painted (owner, 2026-12-13).
    EXPANDED_GARAGE_SINGLE_ATLAS_TONE=off: fixed art as in fix14."""
    from . import fh4_source_atlas
    game = ir.get("vehicle", {}).get("source_game")
    # FM2 has only nodamage.xds. Splitting off its dominant colour removes it
    # from the near fixed decal without a corresponding LOD0 stripe or slot 2.
    if (game in ("fh1", "fm2") or race_livery(ir, root) or os.environ.get("EXPANDED_GARAGE_SINGLE_ATLAS_TONE") == "off"
            or len(fh4_source_atlas.combination_stems(ir)) >= 3):
        return None
    textures = stripe_textures(root, ir)
    suffix = next((s for s in ("/nodamage_lod0.xds", "/nodamage.xds") if textures.pixels(s) is not None), None)
    if suffix is None or textures.varying(suffix) is not None:
        return None
    pixels = textures.pixels(suffix)
    samples = []
    for draws in grouped["exterior"].values():
        for d in draws:
            if d.lod == 0 and d.source_material.casefold() in ("body", "body_2") and len(d.indices):
                rows, cols = footprint_texels(d, pixels.shape[:2])
                texels = pixels[rows.ravel(), cols.ravel()]
                samples.append(texels[texels[:, 3] > 16, :3])
    if not samples:
        return None
    rgb = np.concatenate(samples).astype(np.int32)
    if len(rgb) < TONE_MIN_SAMPLES:
        return None
    keys, counts = np.unique(rgb // TONE_STEP, axis=0, return_counts=True)
    best = keys[counts.argmax()]
    near = np.abs(rgb - (best + 0.5) * TONE_STEP).max(axis=1) <= TONE_STEP
    if near.mean() < TONE_MIN_SHARE:
        return None
    tone = tuple(int(v) for v in np.rint(rgb[near].mean(axis=0)))
    fh4_source_atlas.register_tone(ir, tone)
    for key in [k for k in textures.decoded if isinstance(k, tuple) and k[0] in ("varying", "vary_weight")]:
        del textures.decoded[key]
    return tone


def car_stripe_share(root, ir, grouped):
    """Largest share of stripe triangles over the car's exterior body draws: the STRIPE_MIN_SHARE test for the whole
    car. Per part, a panel with a small piece of a stripe lost it (DEV_GTX_10 arch flares on the front bumper:
    40 of 6,966 triangles, 0.6%; owner, 2026-12-10)."""
    best = 0.0
    for draws in grouped["exterior"].values():
        hits = [h for h in (stripe_hits(root, ir, d) for d in draws
                            if d.lod == 0 and d.source_material.casefold() in ("body", "body_2")) if h is not None]
        total = sum(len(h) for h in hits)
        # Panels only: a small piece lying wholly on art (exhaust tip rings, mirror caps) is no stripe.
        share = sum(int(h.sum()) for h in hits) / total if total else 0.0
        # A panel wholly on art goes to atlas plastic (CHE_CorvetteZ06_06 `interior` body pieces), not a stripe.
        if total >= STRIPE_SHARE_MIN_TRIANGLES and share < 0.98:
            best = max(best, share)
    return best


def atlas_stripe_overlays(root, ir, draws, cache={}, min_share=None):
    """Copies of the body triangles lying on opaque texels of the car atlas, 1 mm out, as `stripe_badge`
    (race cars: on livery texels, as `race_livery`; their liveryBadge decal shells join the livery).
    `min_share`: the part-level STRIPE_MIN_SHARE test (None: per part as before; 0 once the car passed it)."""
    from .fh4_material_contract import surface_binding as bind_surface
    race = race_livery(ir, root)
    label = RACE_LIVERY if race else "stripe_badge"
    threshold = STRIPE_MIN_SHARE if min_share is None else min_share
    game = ir.get("vehicle", {}).get("source_game")

    out = []
    for index, d in enumerate(list(draws)):
        if d.source_material.casefold() not in ("body", "body_2"):
            continue
        # LOD1-5 address their own atlas (nodamage.xds). The GTX1 front lid is drawn in the exterior view
        # by its LOD1 model, so LOD0-only stripes stopped at the nose (owner, visual-65).
        lod0_only = os.environ.get("EXPANDED_GARAGE_ATLAS_STRIPES") == "lod0"
        if d.lod != 0 and lod0_only:
            continue
        alpha = draw_stripe_alpha(root, ir, d, race)
        if alpha is None:
            continue
        if race:
            # FM4 race cars carry one stock colour of class 24 ("Odd", BMW_6_M3GTR_01): the colour stands for the
            # livery, and the whole painted body is the atlas, white included. The shell covers every body
            # triangle with the opaque atlas; a repaint hides it and leaves the plain paint (owner).
            hit = np.ones(len(d.indices), bool)
            full = hit
        else:
            rows, cols = footprint_texels(d, alpha.shape)
            hit = (alpha[rows, cols] > 16).any(axis=1)
            full = (alpha[rows, cols] > 16).all(axis=1)
            if game == "fm2" and not fh4_stripe_masks.legacy():
                # Sparse samples miss isolated strokes on a large bumper face.
                hit |= footprint_max(d, alpha) > 16
        if not hit.any() or (not race and hit.mean() < threshold):
            continue
        suffix_atlas = "/nodamage_lod0.xds" if d.lod == 0 else "/nodamage.xds"
        vary = None if race else stripe_textures(root, ir).varying(suffix_atlas)
        # One atlas (FM4/FM3/FM2): nothing varies with the paint and no colour gets a stripe slot, so a
        # paint-coloured layer never drew: the BUG_Veyron_09 second tone, the CHE_CorvetteGrandSport_96 and
        # CHE_CamaroZ28_69 white stripes, the CHE_CorvetteZ06_06 grey tip rings (owner, 2026-12-10); FM2 decals
        # (fix13). They are the atlas art. FH1 keeps its authored stripe colours. EXPANDED_GARAGE_SINGLE_ATLAS_ART=stripe:
        # the paint-coloured layer as before.
        single_art = (not race and game != "fh1" and (vary is None or vary.shape != alpha.shape)
                      and os.environ.get("EXPANDED_GARAGE_SINGLE_ATLAS_ART") != "stripe")
        if (not race and full.all() and (d.source_material.casefold() == "body_2" or single_art)
                and os.environ.get("EXPANDED_GARAGE_OPAQUE_BODY2") != "paint"):
            # A part lying wholly on opaque texels shows only the art: FM3 body_2 (CHE_Aveo5_09 antenna mast: one
            # black texel), a single-atlas `body` piece (CHE_CorvetteZ06_06 exhaust tip rings). Drawn with the
            # textured atlas plastic, not paint or a sticker over it.
            binding = bind_surface("plastic2", "exterior", "body")
            draws[index] = replace(d, source_material="plastic2", target_material=binding.member,
                                   transparent=binding.transparent)
            continue
        parts = [(STRIPE_ART if single_art else label, hit, "_art" if single_art else "_stripe")]
        if not race and not single_art:
            # FM4 draws the atlas colour on its opaque texels whatever the paint. Texels that change with the
            # manufacturer colour (its BaseTexture atlas) are the paint-dependent stripe (`stripe_badge`, colour in
            # slot 2); the rest is fixed art drawn from the atlas (`stripe_art`). POR_997GT3RS_07: the sill stripe
            # (black/orange) is stripe, the black wing and trim art fixed; averaged together the orange stripe came
            # out half black (owner, fix-09).
            masks = (stripe_textures(root, ir).stripe_masks(suffix_atlas)
                     if vary is not None and vary.shape == alpha.shape and not fh4_stripe_masks.legacy() else None)
            if masks is not None:
                # Every triangle whose atlas footprint reaches a layer's mask gets that layer: 28 samples a
                # triangle missed the 4-texel CHE_CorvetteGS_10 outline on large triangles (fh4_stripe_masks).
                parts = [(label, footprint_max(d, masks[0]) > STRIPE_MASK_MIN, "_stripe"),
                         (STRIPE_ART, footprint_max(d, masks[1]) > STRIPE_MASK_MIN, "_art")]
            elif vary is not None and vary.shape == alpha.shape:
                rows, cols = footprint_texels(d, alpha.shape)
                opaque = alpha[rows, cols] > 16
                changing = vary[rows, cols]
                parts = [(label, hit & (opaque & changing).any(axis=1), "_stripe"),
                         (STRIPE_ART, hit & (opaque & ~changing).any(axis=1), "_art")]
        # Diagnostic A/B (CHE_CorvetteGS_10 outline left on a custom paint, owner fixes16): EXPANDED_GARAGE_STRIPE_LAYERS
        # =stripe keeps only the paint-dependent layer, =art only the fixed art; default both.
        layers = os.environ.get("EXPANDED_GARAGE_STRIPE_LAYERS", "both")
        for part_label, part_hit, suffix in parts:
            if not part_hit.any() or len(parts) > 1 and layers != "both" and suffix != "_" + layers:
                continue
            tri = d.indices[part_hit]
            used, remap = np.unique(tri, return_inverse=True)
            normals = d.normals[used] / np.maximum(np.linalg.norm(d.normals[used], axis=1, keepdims=True), 1e-9)
            binding = bind_surface(part_label, "exterior", "body")
            # Keep the outline above the fill. Their antialiased boundary
            # shares triangles, so placing both at 1 mm makes them coplanar.
            offset = STRIPE_OFFSET_M + (0.0002 if part_label == STRIPE_ART and len(parts) > 1 else 0.0)
            out.append(replace(d, name=d.name + suffix, source_material=part_label,
                               target_material=binding.member, transparent=binding.transparent,
                               positions=np.asarray(d.positions[used] + normals * offset, dtype=np.float32),
                               normals=d.normals[used], uv0=d.uv0[used], uv1=d.uv1[used],
                               indices=remap.reshape(-1, 3).astype(d.indices.dtype),
                               **({"color": d.color[used]} if getattr(d, "color", None) is not None else {})))
    return out


def stripe_textures(root, ir, cache={}):
    """One fh4_source_atlas.Textures per car for the stripe split (decoded atlases stay cached)."""
    from .fh4_source_atlas import Textures
    key = (str(root), ir["vehicle"].get("media_name"))
    if key not in cache:
        cache.clear()
        cache[key] = Textures(root, ir, ir["vehicle"]["media_name"])
    return cache[key]


# Gap of the rim layer in game. 0.5 mm in source metres before the wheel was normalised came out at 0.3 mm on the
# stretched LOD0 rim (DET_Pantera_71: LOD0 at the tyre radius 0.308 against the true lip 0.207) and the layer
# fought the rim (owner, 2026-12-10). The offset now scales with each LOD's stretch, as the stripe layers' 1 mm.
RIM_LAYER_OFFSET_M = float(os.environ.get("EXPANDED_GARAGE_RIM_LAYER_OFFSET", "0.001"))


def rim_layer_overlays(root, ir, draws):
    """Copies of the painted rim triangles 0.5 mm out as `<rim>_layer` (fh4_material_contract.RIM_LAYERS): the
    FM4 rim atlas's shading and logos over the paintable rim, as native livery models lie over the body paint.
    Only for cars whose IR carries the wheel atlas (no sticker without its texture)."""
    from .fh4_material_contract import RIM_LAYERS, surface_binding as bind_surface
    if not RIM_LAYERS or (raw_member(root, ir, "/wheel_lod0.xds") or raw_member(root, ir, "/wheel.xds")) is None:
        return []
    from .fh4_wheel_model import rim_radii
    try:
        lips = rim_radii(draws)
    except ValueError:
        lips = {}
    true_lip = min(lips.values()) if lips else None
    out = []
    for d in list(draws):
        label = d.source_material.casefold() + "_layer"
        if label not in RIM_LAYERS or len(d.indices) == 0:
            continue
        binding = bind_surface(label, "wheel", "")
        normals = d.normals / np.maximum(np.linalg.norm(d.normals, axis=1, keepdims=True), 1e-9)
        stretch = lips[d.lod] / true_lip if true_lip and d.lod in lips else 1.0
        out.append(replace(d, name=d.name + "_layer", source_material=label, target_material=binding.member,
                           transparent=binding.transparent,
                           positions=np.asarray(d.positions + normals * RIM_LAYER_OFFSET_M * stretch,
                                                dtype=np.float32)))
    return out


def race_livery_badges(ir, grouped):
    """FM4 liveryBadge decal shells of a race car (sponsor stickers, the A-pillar stars) join the factory livery
    as `race_livery_badge` (atlas colour cut by the atlas alpha), so a repaint removes them with the livery."""
    from .fh4_material_contract import surface_binding as bind_surface
    if not race_livery(ir):
        return 0
    moved = 0
    for kind in ("exterior", "cockpit"):
        for key, draws in grouped[kind].items():
            for i, d in enumerate(draws):
                if d.source_material.casefold() == "liverybadge":
                    binding = bind_surface(RACE_LIVERY_BADGE, kind, key)
                    # Above the livery shell (body copy STRIPE_OFFSET_M out): the decals lie closer to the body and
                    # sank under it in pieces (owner: FM3/FM4 race Porsches, torn sponsor names).
                    offset = 0.0 if os.environ.get("EXPANDED_GARAGE_BADGE_LIFT") == "off" else LIVERY_BADGE_LIFT_M
                    n = d.normals / (np.linalg.norm(d.normals, axis=1, keepdims=True) + 1e-12)
                    if offset and os.environ.get("EXPANDED_GARAGE_BADGE_CONFORM") != "off":
                        offset = offset + decal_clearance(d, n, [b for b in draws if b.lod == d.lod and
                                                                 b.source_material.casefold() in ("body", "body_2")])
                    else:
                        offset = np.full((len(d.positions), 1), offset)
                    draws[i] = replace(d, source_material=RACE_LIVERY_BADGE, target_material=binding.member,
                                       transparent=binding.transparent,
                                       positions=np.asarray(d.positions + n * offset, dtype=np.float32))
                    moved += 1
    return moved


DECAL_CLEARANCE_M = 0.0005   # decal above the livery shell where the body rises under a flat decal
DECAL_REACH_M = (0.01, 0.005)   # lateral, height: body points that count as under a decal vertex


def decal_clearance(decal, normals, bodies):
    """(n, 1) extra metres per decal vertex, so the vertex clears the livery shell (body + STRIPE_OFFSET_M) by
    DECAL_CLEARANCE_M beyond LIVERY_BADGE_LIFT_M. FM4 decals are flat shells about 1.5 mm off a curved body and
    FM4 draws them after it; at the edges of a curved panel the body runs within 0.5 mm of the decal (AUD_3_R18TDI_11:
    4 % of the side-pod decal vertices, 10 % on the trunk) and the shell cut straight-edged pieces out of the Audi
    rings and the drivers' names (owner, fix-09). EXPANDED_GARAGE_BADGE_CONFORM=off: the flat lift."""
    from scipy.spatial import cKDTree
    extra = np.zeros((len(decal.positions), 1))
    samples = []
    for b in bodies:
        p = b.positions[b.indices]
        for u, v in ((1 / 3, 1 / 3), (0.6, 0.2), (0.2, 0.6), (0.2, 0.2), (0.45, 0.45), (0.1, 0.45), (0.45, 0.1),
                     (0, 0), (1, 0), (0, 1)):
            samples.append(p[:, 0] * (1 - u - v) + p[:, 1] * u + p[:, 2] * v)
    if not samples:
        return extra
    points = np.concatenate(samples)
    lateral, height = DECAL_REACH_M
    near = cKDTree(points).query_ball_point(decal.positions, r=float(np.hypot(lateral, height)))
    for k, idx in enumerate(near):
        if not idx:
            continue
        rel = points[idx] - decal.positions[k]
        up = rel @ normals[k]
        side = np.linalg.norm(rel - up[:, None] * normals[k], axis=1)
        above = up[(side <= lateral) & (up <= height)]
        if above.size:
            need = above.max() + STRIPE_OFFSET_M + DECAL_CLEARANCE_M - LIVERY_BADGE_LIFT_M
            extra[k, 0] = max(0.0, float(need))
    return extra


def livery_draws(draws):
    """(rest, livery) split of a section: native race cars draw the livery as separate models next to the part
    (PEU_207Super2000_07 hood_a + hoodLivery_a, material flag 2). Inside the part model our shells never
    showed in game (owner, live-dash-01). EXPANDED_GARAGE_LIVERY_MODELS=off: keep them in the part model."""
    if os.environ.get("EXPANDED_GARAGE_LIVERY_MODELS") == "off":
        return draws, []
    livery = [d for d in draws if d.source_material.casefold() in (RACE_LIVERY, RACE_LIVERY_BADGE)]
    return [d for d in draws if d.source_material.casefold() not in (RACE_LIVERY, RACE_LIVERY_BADGE)], livery


BRAKE_SPOKE_MARGIN_M = 0.004
MAX_BRAKE_SPOKE_SHIFT_M = 0.12


def brake_spoke_clearance(wheel, brakes):
    """{corner: metres to move that corner's brakes inboard} so its calipers stay behind the spokes of the wheel.

    FM4 centres the wheel and the brakes each on the hub and keeps no offset between them. A rim authored for a
    wider tyre has its spokes at the hub centre: DOD_RampageChallenger_11 (405 mm rear tyre model on the 275 mm
    front) has its spoke face at x -0.05..+0.007 and the LF caliper reaches x -0.038 at radius 0.215, through the
    spokes (owner, 2026-12-10). Per 1 cm radius band, the caliper must stay behind the rearmost spoke point
    (radii under 85% of the lip; the barrel is not a spoke). EXPANDED_GARAGE_BRAKE_SPOKE_CLEARANCE=off: none."""
    if not wheel or os.environ.get("EXPANDED_GARAGE_BRAKE_SPOKE_CLEARANCE") == "off":
        return {}
    from .fh4_wheel_model import is_tyre, radii
    lods = sorted({d.lod for d in wheel if d.lod > 0 and not is_tyre(d)}) or [0]
    rim = [d for d in wheel if d.lod == lods[0] and not is_tyre(d) and "blur" not in d.source_material.casefold()]
    if not rim:
        return {}
    points = np.concatenate([d.positions for d in rim]).astype(np.float64)
    r = radii(points)
    lip = float(r.max())
    spokes = r < 0.85 * lip
    if not spokes.any():
        return {}
    bands = np.full(int(lip / 0.01) + 2, -np.inf)
    np.maximum.at(bands, (r[spokes] / 0.01).astype(int), points[spokes, 0])
    out = {}
    for key, draws in brakes.items():
        if not key.casefold().startswith("caliper"):
            continue
        corner = key[-2:].upper()
        finest = min(d.lod for d in draws)
        caliper = np.concatenate([d.positions for d in draws if d.lod == finest]).astype(np.float64)
        x = caliper[:, 0] * (1 if corner.startswith("L") else -1)   # the LF frame: outward -X
        band = np.minimum((radii(caliper) / 0.01).astype(int), len(bands) - 2)
        behind = np.max([bands[np.maximum(band - 1, 0)], bands[band], bands[band + 1]], axis=0)
        need = float(np.max(behind + BRAKE_SPOKE_MARGIN_M - x, initial=0.0))
        if need > 0.002:
            out[corner] = min(need, MAX_BRAKE_SPOKE_SHIFT_M)
    return out


def rear_brake_shift(rows, wheel_model):
    """Metres to move the rear brakes inboard: the hub-to-face distance of the LF wheel model times (rear tyre
    width / front tyre width - 1); 0 for equal widths, a rotor-face spindle or EXPANDED_GARAGE_REAR_BRAKE_SHIFT=off."""
    if (not wheel_model or os.environ.get("EXPANDED_GARAGE_REAR_BRAKE_SHIFT") == "off"
            or os.environ.get("EXPANDED_GARAGE_BRAKE_MOUNT", "hub") == "face"):
        return 0.0
    try:
        car, = rows_for(rows, "Data_Car")
        front, rear = float(car["FrontTireWidthMM"]), float(car["RearTireWidthMM"])
    except Exception:
        return 0.0
    if front <= 0 or rear <= front:
        return 0.0
    return float(-wheel_model["outer_face_m"]) * (rear / front - 1.0)


def brake_mounts(brakes):
    """Hub-frame X of each corner's brake mounting plane: the outboard face of its rotor (hat), LOD0.

    Left corners face outward along -X, right corners along +X (FM4 hub frames).

    Off by default (empty: spindle at the hub centre). The game seats the wheel by its `spindle` bone on the
    corner's spindle, where our brakes keep their FM4 hub-centre origin; a spindle at the rotor face put the
    wheel that far inboard and the AST_DB7Zagato_03 hub hat (r 0.121 m) filled the wheel centre; the hub-centre
    A/B was right (owner, fix03). The visual-54 RUF deep disc came from the barrel stretch of that spindle,
    gone since fix01b. EXPANDED_GARAGE_BRAKE_MOUNT=face: the visual-54 rotor-face spindle.
    """
    if os.environ.get("EXPANDED_GARAGE_BRAKE_MOUNT", "hub") != "face":
        return {}
    mounts = {}
    for key, draws in brakes.items():
        if not key.lower().startswith("rotor"):
            continue
        finest = min(d.lod for d in draws)
        xs = np.concatenate([d.positions[:, 0] for d in draws if d.lod == finest])
        corner = key[-2:].upper()
        mounts[corner] = float(xs.max() if corner.startswith("R") else xs.min())
    return mounts


def previous_readers():
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        from fh4_carbin import Reader
        import fh4_modelbin_geometry as geometry
    finally:
        sys.path.pop(0)
    return Reader, geometry


def skeleton_bones(original, record):
    offset = record["offset"]
    stop = offset + record["size"]
    count, = struct.unpack_from("<H", original, offset)
    offset += 2
    bones = []
    for _ in range(count):
        length, = struct.unpack_from("<I", original, offset)
        start = offset + 4
        offset = start + length + 70
        if offset > stop:
            raise ValueError("Skeleton bone exceeds its declared range")
        matrix = start + length + 6
        parent, = struct.unpack_from("<h", original, start + length)
        transform = struct.unpack_from("<16f", original, matrix)
        bones.append((original[start:start+length].decode("utf-8"),parent,transform))
    if not bones or len({b[0] for b in bones}) != len(bones) or offset + 4 != stop:
        raise ValueError("Unexpected generated skeleton record")
    return bones


def skeleton_names(original, record):
    return [b[0] for b in skeleton_bones(original, record)]


def verify_material(original, blob, geometry):
    nested = original[blob["offset"]:blob["offset"] + blob["size"]]
    reference, = [r for r in geometry.blobs(nested) if r["tag"] == "MATI"]
    offset = reference["offset"]
    length = nested[offset]
    encoded = nested[offset + 1:offset + reference["size"]]
    if length >= 128 or len(encoded) != length:
        raise ValueError("Invalid shared material path length")
    prefix = "game:\\media\\cars\\_library\\materials\\"
    path = encoded.decode("ascii").casefold()
    if not path.startswith(prefix) or not path.endswith(".materialbin"):
        raise ValueError(f"Nonlibrary Modelbin material {path}")
    return member_path(path.removeprefix(prefix))


def validate_zip(blob, name, car_id, *, trial=None):
    directory = fh4_archive.verify(blob)
    reader, geometry = previous_readers()
    with ZipFile(BytesIO(blob)) as archive:
        names = {member.casefold(): member for member in archive.namelist()}
        aliases = name.casefold()
        bindings = {}
        placements = {}

        class SceneReader(reader):
            def model(self):
                start = self.pos
                entry = super().model()
                self.pos, end = start, self.pos
                self.take(2)
                self.take(self.number("I"))
                transform = struct.unpack("<16f", self.take(64))
                placements[entry["path"]] = np.asarray(transform).reshape(4,4)
                self.take(2)
                bone_name = self.take(self.number("I")).decode("utf-8")
                bindings[entry["path"]] = self.number("h"), bone_name
                self.pos = end
                return entry

        scene = SceneReader(archive.read(names[f"{aliases}.carbin"])).scene()
        if (scene["media_name"], scene["ordinal"]) != (aliases, car_id):
            raise ValueError("FH4 Carbin identity failed readback")
        prefix = virtual(aliases, "")
        references = [scene["skeleton"]] + [m["path"] for p in scene["fixed"] for m in p["models"]]
        for group in scene["groups"]:
            keys = {part["id"] for part in group["upgrades"]}
            if len(keys) != len(group["upgrades"]) or sum(bool(part["stock"]) for part in group["upgrades"]) != 1:
                raise ValueError("Inconsistent FH4 upgrade group")
            for binding in group["shared"]:
                if not binding["ids"] or any(item["id"] not in keys for item in binding["ids"]):
                    raise ValueError("Invalid shared upgrade model binding")
                references.append(binding["model"]["path"])
        used, scene_bones, scene_rest = set(), [], []
        material_members = set()
        mesh_bound = set()   # bones that mesh RigidBoneIndex drives (native needles)
        for path in references:
            if not path.startswith(prefix):
                raise ValueError(f"Nonlocal Carbin binding {path}")
            key = path[len(prefix):].replace("\\", "/")
            if key in used and key == fh4_wheel_model.wheel_path(aliases):
                continue   # the native stock wheel is referenced once per corner
            if key in used:
                raise ValueError(f"Duplicate Carbin model {key}")
            used.add(key)
            original = archive.read(names[key])
            chunks = list(geometry.blobs(original))
            skel, = [b for b in chunks if b["tag"] == "Skel"]
            local_rest = skeleton_bones(original, skel)
            local_bones = [b[0] for b in local_rest]
            if path == scene["skeleton"]:
                scene_bones = local_bones
                scene_rest = local_rest
                continue
            bone, label = bindings[path]
            if not 0 <= bone < len(scene_bones) or scene_bones[bone] != label:
                raise ValueError(f"Carbin scene attachment mismatch in {key}")
            chunks, materials, streams, indices, layouts = geometry.maps(original)
            for b in chunks:
                if b["tag"] == "VLay":
                    list(geometry.layout_elements(original, b))
                elif b["tag"] == "MatI":
                    material_members.add(verify_material(original, b, geometry))
                elif b["tag"] == "Mesh":
                    mesh = geometry.mesh_info(original, b, materials, indices)
                    if not 0 <= mesh["bone"] < len(local_bones):
                        raise ValueError(f"Unknown rigid bone index in {key}")
                    mesh_bound.add(local_bones[mesh["bone"]])
                    raw = original[mesh["start"]:mesh["start"] + mesh["indices"] * 4]
                    maximum = int(np.frombuffer(raw, dtype="<u4").max())
                    if key.startswith(NATIVE_COPY_FOLDERS):
                        continue   # native models byte for byte (base-vertex offsets the check does not model)
                    layout, slots = struct.unpack_from("<ii", original, b["offset"] + 55)
                    if not 0 <= layout < len(layouts) or slots not in (1, 2):
                        raise ValueError(f"Invalid mesh layout in {key}")
                    for i in range(slots):
                        stream, slot, stride, offset = struct.unpack_from("<iIII", original, b["offset"] + 63 + 16*i)
                        _, count, width = geometry.buffer_info(original, streams[stream & 0xffffffff])
                        if slot != i or offset % stride or stride != width or offset + (maximum+1)*stride > count*width:
                            raise ValueError(f"Mesh vertex stream range mismatch in {key}")
        if "locators.xml" in names:
            systems.validate_locator_xml(archive.read(names["locators.xml"]), scene_bones)
            used.add("locators.xml")
        if f"{aliases}.avpins" in names:
            if "locators.xml" not in names:
                raise ValueError("Autovista file without Locators.xml")
            located = set(systems.validate_locator_xml(archive.read(names["locators.xml"]), scene_bones))
            fh4_driver_rig.validate_autovista(archive.read(names[f"{aliases}.avpins"]), located)
            used.add(f"{aliases}.avpins")
        if "ikanchorbones.xml" in names:
            fh4_driver_rig.validate_ik_anchor_xml(archive.read(names["ikanchorbones.xml"]), scene_bones)
            used.add("ikanchorbones.xml")
        gr2 = scene["skeleton"][len(prefix):].replace("\\", "/").removesuffix(".modelbin") + ".gr2"
        if animation_probe() and gr2 in names:
            used.update(m for m in names if m == gr2 or m.startswith("animations/"))
        elif gr2 in names:
            rig = modelbin_view(verify_skeleton(archive.read(names[gr2]), aliases))
            if len(rig) != len(scene_rest) or any(
                    (bone["name"],bone["parent"]) != ("GrannyRootBone" if i==0 else label,parent)
                    or not np.allclose(matrix,fh4_model.transform(bone["local_m"],
                        bone.get("local_rotation",(0.,0.,0.,1.))).ravel(),atol=2e-6,rtol=0)
                    for i,(bone,(label,parent,matrix)) in enumerate(zip(rig,scene_rest))):
                raise ValueError("Modelbin rest rig and Granny skeleton disagree")
            world = []
            for record in rig:
                local = fh4_model.transform(record["local_m"],record.get("local_rotation",(0.,0.,0.,1.)))
                world.append(local @ world[record["parent"]] if record["parent"]>=0 else local)
            for path, (bone, label) in bindings.items():
                if path == virtual(aliases, fh4_wheel_model.wheel_path(aliases)):
                    continue   # native wheel entries sit at the outer rim face, not at the spindle
                # Right-side brakes sit at their bone turned 180 degrees about Y, like native right brakes.
                turned = fh4_model.transform((0.0, 0.0, 0.0), (0.0, 1.0, 0.0, 0.0)) @ world[bone]
                right_brake = "\\scene\\brake\\" in path and label.endswith(("RF", "RR"))
                if label.startswith(("hub","spindle","boneSteeringWheel","boneFuel","boneTach","boneSpeed")) and not (
                        np.allclose(placements[path],world[bone],rtol=0,atol=2e-6)
                        or right_brake and np.allclose(placements[path],turned,rtol=0,atol=2e-6)):
                    raise ValueError(f"Component placement disagrees with its Granny bind point: {path}")
            used.add(gr2)
            gsf = f"animations/{aliases}.gsf"
            if gsf in names:
                clips = verify_gauge_graph(archive.read(names[gsf]),lambda p: archive.read(names[p.casefold()]),
                                           {b["name"]:b for b in rig},
                                           {label for _,label in bindings.values()} | mesh_bound)
                used.update({c.casefold() for c in clips} | {gsf})
        if PROXY_LOD in names:
            data = archive.read(names[PROXY_LOD])
            kinds = [b["tag"] for b in geometry.blobs(data)]
            if kinds.count("Mesh") != 2 or kinds.count("MatI") != 1:
                raise ValueError("Unexpected ProxyLOD structure")
            for b in geometry.blobs(data):
                if b["tag"] == "Modl":
                    low, high = dict(fh4_model_box(data, b))["box"]
                    if not all(h - l > 0.5 for l, h in zip(low, high)):
                        raise ValueError(f"Degenerate ProxyLOD bounds {low} {high}")
            used.add(PROXY_LOD)
        if AO_VOLUME in names:
            volume = fh4_ao_volume.read(archive.read(names[AO_VOLUME]))
            if volume["dims"] != (128, 64, 128) or not len(volume["vertices"]):
                raise ValueError("Unexpected aovolumetexture.bin shape")
            used.add(AO_VOLUME)
        ground = fh4_ao_volume.GROUND_MEMBER.casefold()
        if ground in names:
            if len(archive.read(names[ground])) != 248 + 349525:
                raise ValueError("Unexpected ground_AO.swatchbin size")
            used.add(ground)
        carbin_bytes = archive.read(names[f"{aliases}.carbin"]).lower()
        for name in names:
            if name.startswith(AO_FOLDER.casefold()) and name.endswith("_ao.swatchbin") and name != ground:
                data = archive.read(names[name])
                _, _, _, _, meta, _, _, _ = fh4_model.BLOB.unpack_from(data, fh4_model.HEADER.size)
                _, flags, relative = struct.unpack_from("<IHH", data, meta)
                fields = struct.unpack_from("<17I", data, meta + relative)
                if fields[16] != 19 or fields[6] != fields[7] or fields[9] >> 16 < 2:
                    raise ValueError(f"Unexpected model AO map layout {name}")
                stem = name.rsplit("/", 1)[-1]
                if ("\\textures\\ao\\" + stem).encode() not in carbin_bytes:
                    raise ValueError(f"Model AO map without a Carbin AO record: {name}")
                used.add(name)
            # Live dash page (fh4_live_dash): UI/<car>.xaml and the UI/Textures/ swatches it names.
            if name == f"ui/{aliases}.xaml":
                page = archive.read(names[name]).decode("utf-8")
                for source in re.findall(r'Source="game:/media/cars/[^/]+/(UI/Textures/[^"]+)\.png"', page):
                    member = (source + ".swatchbin").casefold()
                    if member not in names:
                        raise ValueError(f"Live dash page names a missing texture {member}")
                    used.add(member)
                used.add(name)
            if name.startswith((GAUGE_FOLDER, EXTERIOR_FOLDER, LAMP_FOLDER, LIVERY_FOLDER)) and name.endswith(".swatchbin"):
                if len(archive.read(names[name])) <= 140:
                    raise ValueError(f"Empty gauge texture {name}")
                used.add(name)
        if "lights.bin" in names or "lightpresets.bin" in names:
            from .research.extract_light_rig import read_lights
            presets = archive.read(names["lightpresets.bin"])
            magic, size, version, count = struct.unpack_from("<4sIII", presets)
            if (magic, version, size) != (b"LDFB", 1, len(presets)):
                raise ValueError("LightPresets.bin is not an LDFB v1 preset library")
            attachments, lights = read_lights(archive.read(names["lights.bin"]))
            models_here = {virtual(aliases, n) for n in names if n.endswith(".modelbin")}
            if any(path not in models_here for path, _ in attachments):
                raise ValueError("Lights.bin hangs a light on a model the archive lacks")
            if any(light["attachment"] >= len(attachments) or light["id"] >= count for light in lights):
                raise ValueError("Lights.bin references a missing attachment or preset")
            used.update({"lights.bin", "lightpresets.bin"})
        used.update(fh4_livery.verify(lambda n: archive.read(n), names))
        used.update(fh4_dirt.verify(lambda n: archive.read(n), names))
        if "manufacturercolors.bin" in names:
            palette_rows = fh4_paint.read_manufacturer_colors(archive.read(names["manufacturercolors.bin"]), owner=aliases)
            if not palette_rows:
                raise ValueError("Empty ManufacturerColors.bin")
            used.add("manufacturercolors.bin")
            for _, member in palette_rows:
                if member.startswith("self:"):
                    own = member[len("self:"):]
                    if own not in names or not {b["tag"] for b in geometry.blobs(archive.read(names[own]))} >= {"MATL", "MTPR"}:
                        raise ValueError(f"ManufacturerColors names a missing or invalid own paint {own}")
                    used.add(own)
        wheel_member = fh4_wheel_model.wheel_path(aliases)
        wheel_model = False
        if wheel_member in names:
            data = archive.read(names[wheel_member])
            for b in geometry.blobs(data):
                if b["tag"] == "Modl":
                    meta = dict(fh4_model_box(data, b))
                    fh4_wheel_model.check_bounds(*meta["box"])
                    wheel_model = True
                elif b["tag"] == "MatI":
                    material_members.add(verify_material(data, b, geometry))
            used.add(wheel_member)
        if "physicsdefinition.bin" in names:
            _, clouds, tail = systems.read_collision(archive.read(names["physicsdefinition.bin"]))
            if tail != bytes(12) or [flags for flags, _ in clouds] != [0xe05, 0xb05]:
                raise ValueError("Unexpected generated v27 shape pairing")
            primary, elevated = (points for _, points in clouds)
            if (not np.array_equal(primary[:, (0, 2)], elevated[:, (0, 2)])
                    or not np.array_equal(np.maximum(primary[:, 1], np.float32(0.2)), elevated[:, 1])):
                raise ValueError("Generated v27 ground shells disagree")
            used.add("physicsdefinition.bin")
        if trial is not None:
            # Native handlers are separate from the accessory GSF motion graph.
            carbin_wheels = sorted(path for path in bindings if path.startswith(virtual(aliases,"scene/wheel/")))
            trial.update(material_members=sorted(material_members), stock_wheel_model=wheel_model,
                         carbin_wheel_models=carbin_wheels,
                         steering_binding=any(label=="boneSteeringWheelSpindle" for _,label in bindings.values()),
                         locator_xml="locators.xml" in used, gsf=f"animations/{aliases}.gsf" in used,
                         gr2=gr2 in used)
        if used != set(names) - {f"{aliases}.carbin"}:
            raise ValueError(f"Unreferenced model resources {sorted(set(names) - {f'{aliases}.carbin'} - used)[:8]}")
    return directory


def build(root, ir, output, registry, db, manifest, library, *, catalogue=True, strings=None, source_tools=None):
    identity = fh4_db.reserve(registry, db, ir["vehicle"])
    payloads, render, analysis = make_models(root, ir, identity, library)
    package, directory = fh4_archive.pack(payloads)
    name, car_id = identity["media_name"], identity["car_id"]
    if directory != validate_zip(package, name, car_id):
        raise ValueError("FH4 ZIP directory check disagrees with the archive writer")
    (output / f"{name}.zip").write_bytes(package)
    mount = fh4_archive.add_mount(manifest.read_bytes(), name, directory)
    (output / "zipmanifest.xml").write_bytes(mount)
    rows = ir["sections"]["physics"]["data"]["tables"]
    write_json(output / "catalogue.json", fh4_db.catalogue_report(db, rows, identity))
    write_json(output / "physics-input.json", analysis)
    receipt = {
        "target": TARGET_BUILD, "state": "integration-preview", "installable": False,
        "identity": identity, "archive": f"{name}.zip", "archive_directory": vars(directory),
        "archive_sha256": sha256(output / f"{name}.zip"),
        "baseline_database_sha256": sha256(db), "baseline_manifest_sha256": sha256(manifest),
        "limits": KNOWN_LIMITS, "render": render,
    }
    if catalogue:
        from .fh4_db_compiler import Vehicle, compile_database
        from .fh4_presentation import presentation_mount
        from .fh4_validation import integrated_report

        receipt["database"] = compile_database(db, [Vehicle(root, ir, identity)], output, strings=strings,
                                                source_tools=source_tools)
        mount = presentation_mount(mount, receipt["database"]["presentation"])
        (output / "zipmanifest.xml").write_bytes(mount)
        report = integrated_report(db, manifest, library, output, mount, [(output, receipt)])
        write_json(output / "validation.json", report)
        receipt["installable"] = report["installable"]
        receipt["state"] = report["state"]
    write_json(output / "build.json", receipt)
    return identity
