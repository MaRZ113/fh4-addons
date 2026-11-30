"""Map FM7 lamp materials to the FH4 light functions for their physical sections."""

from collections import Counter, defaultdict
from pathlib import PurePosixPath
import os
import re
import struct

import numpy as np

from . import fh4, fh4_model, fh4_mtpr, fm7_assets

FUNCTIONS = (0x493073a0, 0x19416cfe)
EXPOSURE = 0x1364de85
# FH4 906 lamp exposure override, including its typed parameter GUID.
EXPOSURE_RECORD = bytes.fromhex("030085de64130282f8e405e880ca43864207c7074e07f3")
BODY_REPEATER = re.compile(r"(?:glass_?)?(?:body|fenders?|wingmirror)[a-z_]*sidemarkers?|wingmirror[lr]_|.*turnsignal")
LAMP = re.compile(r"(glass([lr])([ht])l|(head|tail)light([lr])(?:bulbs)?)_([a-z0-9]+)(?:__slod)?$")
REAR_MARKER_GLASS = re.compile(r"glass_?bumperrsidemarkers?_[a-z0-9]+(?:__slod)?$")
MASKED_TAIL_GLASS = re.compile(r"glass[clr]tl_([a-z0-9]+)(?:__slod)?$")


# FH4 light functions are DefaultLightControllers outputs + 9 (exe enum: Offset_BrakeLightAmount ...):
# 20 RightTurn, 21 LeftTurn, 69 TailBrake, 70 Null, 71 HighHead. A Null section has no controller of its
# own; on the FM6 ports the turn sections mapped to it lit with the sidelights (owner, Aztek/Celica).
NULL_FUNCTION, RIGHT_TURN, LEFT_TURN = 70, 20, 21


def turn_function(lo, hi):
    """Side-specific turn controller for a lamp section from its car-space extent (left is -X)."""
    if os.environ.get("EXPANDED_GARAGE_TURN_FUNCTION") == "null":
        return NULL_FUNCTION
    x = (float(lo[0]) + float(hi[0])) / 2
    if abs(x) < 0.05:
        return NULL_FUNCTION
    return LEFT_TURN if x < 0 else RIGHT_TURN


def leaf(path):
    return PurePosixPath(fm7_assets.key(path)).stem


def material_sections(raw):
    """Discover lamp channels and their car-space extents from actual indexed draws."""
    sections = {}
    chunks = list(fm7_assets.chunks(raw))
    for chunk in chunks:
        if chunk.name != "MatI" or not chunk.data.startswith(b"burG"):
            continue
        params = next((c for c in fm7_assets.chunks(chunk.data) if c.name == "MTPR"), None)
        if params is None:
            continue
        values = fh4_mtpr.values(params.data, params.version)
        functions = {key: values[key] for key in FUNCTIONS if key in values}
        if functions:
            ident = next(struct.unpack("<I", value)[0] for name, _, value in chunk.meta if name == "Id  ")
            sections[ident] = functions, []
    if not sections:
        return {}
    _, geom = fh4.previous_readers()
    bones = fm7_assets.skeleton_world(raw)
    meshes = (c for c in chunks if c.name == "Mesh")
    for mesh, (views, bindings) in zip(meshes, fm7_assets.buffer_views(raw, geom, 8), strict=True):
        ident, bone, lod = struct.unpack_from("<h4xhH", mesh.data, 2)
        if ident not in sections or not (lod & 2) or not 0 <= bone < len(bones):
            continue
        pos = next((views[b] for b in bindings if ("POSITION", 0) in views[b][0] and b[-1]), None)
        if pos is None or pos[0]["POSITION", 0][0] != 13:
            continue
        at = pos[0]["POSITION", 0][1]
        xyz = pos[1][:, at:at+6].copy().view("<i2") / 32767.
        scale = struct.unpack_from("<3f", mesh.data, len(mesh.data) - 32)
        center = struct.unpack_from("<3f", mesh.data, len(mesh.data) - 16)
        matrix = bones[bone][1]
        xyz = (xyz * scale + center) @ matrix[:3, :3] + matrix[3, :3]
        sections[ident][1].append((xyz.min(axis=0), xyz.max(axis=0)))
    return {i: (functions, np.min([b[0] for b in boxes], axis=0), np.max([b[1] for b in boxes], axis=0))
            for i, (functions, boxes) in sections.items() if boxes}


def patch_sections(raw, changes):
    chunks = []
    for chunk in fm7_assets.chunks(raw):
        ident = next((struct.unpack("<I", value)[0] for name, _, value in chunk.meta if name == "Id  "), None)
        if chunk.name != "MatI" or ident not in changes:
            chunks.append(chunk)
            continue
        values, exposure = changes[ident]
        inner = []
        for item in fm7_assets.chunks(chunk.data):
            if item.name == "MTPR":
                data = fh4_mtpr.patch(item.data, values, item.version)
                if exposure is not None:
                    records, tail = fh4_mtpr.parse(data, item.version)
                    if any(r[0] == EXPOSURE for r in records):
                        data = fh4_mtpr.patch(data, {EXPOSURE: exposure}, item.version)
                    else:
                        records.append((EXPOSURE, fh4_mtpr.FLOAT, len(EXPOSURE_RECORD),
                                        EXPOSURE_RECORD + struct.pack("<f", exposure)))
                        data = fh4_mtpr.build(records, tail, item.version)
                item = fh4_model.Chunk(item.name, item.version, data, item.meta)
            inner.append(item)
        chunks.append(fh4_model.Chunk(chunk.name, chunk.version, fh4_model.bundle(inner), chunk.meta))
    return fh4_model.bundle(chunks)


def split_boundary(sections, role):
    """Identify vertically adjacent, same-width turn and position lens halves."""
    lower_functions = {13} if role == "head" else {69}
    lower = [(a, b) for f, a, b in sections.values() if lower_functions.intersection(f.values())]
    upper = [(a, b) for f, a, b in sections.values() if 71 in f.values()]
    for a, b in lower:
        for c, d in upper:
            if abs(b[1] - c[1]) < .008 and min(b[0], d[0]) - max(a[0], c[0]) > .025:
                if .012 < b[1] - a[1] < .075 and .012 < d[1] - c[1] < .075:
                    return (b[1] + c[1]) / 2, (a + b + c + d) / 4
    return None


def masked_tail_functions(raw):
    """Resolve a shared rear-lamp atlas authored for white and red lens layers."""
    groups = defaultdict(list)
    for item in fm7_assets.chunks(raw):
        if item.name != "MatI" or b"gls_ml_ch11withch1mask.materialbin" not in item.data.lower():
            continue
        paths = {PurePosixPath(path).name for path in fm7_assets.path_refs(item.data, ("swatchbin",))
                 if "taillight_mask" in path}
        if len(paths) != 1:
            continue
        mtpr = next((c for c in fm7_assets.chunks(item.data) if c.name == "MTPR"), None)
        if mtpr is None:
            continue
        values = fh4_mtpr.values(mtpr.data, mtpr.version)
        color = values.get(0x1925d9bf)
        if values.get(FUNCTIONS[0]) != 71 or not isinstance(color, tuple) or len(color) != 4:
            continue
        red, green, blue, _ = color
        role = 69 if red > .2 and max(green, blue) < red / 4 else 1 if min(red, green, blue) >= .95 else None
        if role is not None:
            ident, = [struct.unpack("<I", value)[0] for name, _, value in item.meta if name == "Id  "]
            groups[next(iter(paths))].append((ident, role))
    return {ident: ({FUNCTIONS[0]: role}, None) for group in groups.values()
            if {role for _, role in group} == {1, 69} for ident, role in group}


NORMAL_SLOT = 0xe8fe3b1c


def _texture_path(record, at):
    length, offset = fh4_mtpr._varint(record, at)
    return record[offset:offset + length].decode("ascii")


def diffuse_in_normal_slot(members):
    """Swap colour textures out of the glass normal slot for the lamp's own normal.

    The FM7 Lincoln brake layer (`gls_clear` on gls_ml_ch11withch1mask, all three tail glasses) carries
    `rotorglow_diff` in parameter 0xe8fe3b1c, which every other layer and every native lamp glass fills with a
    `*_nrml` map. FH4 reads it as normals: broken refraction in the light and yellow debris under braking
    (owner). The slot takes the most common normal map of the same model."""
    if os.environ.get("EXPANDED_GARAGE_NORMAL_SLOT") == "source":
        return 0
    fixed = 0
    for path, raw in list(members.items()):
        if not path.endswith(".modelbin") or b"_diff" not in raw:
            continue
        chunks = list(fm7_assets.chunks(raw))
        normals, wrong = Counter(), []
        for i, chunk in enumerate(chunks):
            if chunk.name != "MatI" or not chunk.data.startswith(b"burG"):
                continue
            inner = list(fm7_assets.chunks(chunk.data))
            at = next((j for j, c in enumerate(inner) if c.name == "MTPR"), None)
            if at is None:
                continue
            records, _ = fh4_mtpr.parse(inner[at].data, inner[at].version)
            for key, kind, offset, record in records:
                if key == NORMAL_SLOT and kind == fh4_mtpr.TEXTURE:
                    texture = _texture_path(record, offset)
                    leafname = texture.replace("\\", "/").rsplit("/", 1)[-1].lower()
                    if "_nrml" in leafname:
                        normals[texture] += 1
                    elif "_diff" in leafname:
                        wrong.append((i, inner, at))
        if not wrong or not normals:
            continue
        replacement = normals.most_common(1)[0][0]
        for i, inner, at in wrong:
            mtpr = inner[at]
            inner[at] = fh4_model.Chunk("MTPR", mtpr.version,
                                        fh4_mtpr.set_textures(mtpr.data, {NORMAL_SLOT: replacement}, mtpr.version),
                                        mtpr.meta)
            chunks[i] = fh4_model.Chunk(chunks[i].name, chunks[i].version, fh4_model.bundle(inner), chunks[i].meta)
            fixed += 1
        members[path] = fh4_model.bundle(chunks)
    return fixed


LITE_GLASS = b"gls_ml_ch11withch1mask.materialbin"
LITE_TEXTURE, LITE_INTENSITY, LITE_TILING, LITE_COLOR, BASE_COLOR = (
    0x44ec5833, 0x6f45c5f1, 0x2d8102b4, 0x9bced46e, 0x1925d9bf)
# Every native lit layer on LITE_GLASS names its emissive pattern; only Null-function (70) layers leave it
# out, so the "CH1" placeholder never lights on a native car. Lit layers that lack it get FH4's own flat
# white swatch (the native record header: v3.0, typed GUID; used by native lamps on this glass).
LITE_WHITE = "Game:\\Media\\_library\\textures\\test\\swatches\\flatwhite_diff_a8c0d933-6aa4-4ab3-8256-190f53595c25.swatchbin"
LITE_TEXTURE_RECORD = (bytes.fromhex("03003358ec4406d606fdf1322dc649813cd8dd863cf8ad") + bytes([len(LITE_WHITE)])
                       + LITE_WHITE.encode("ascii") + struct.pack("<I", fh4_mtpr.texture_path_hash(LITE_WHITE)))


def _lite_sections(raw):
    """(chunk index, MatI name, inner chunks, MTPR index, records) of lit lamp layers on LITE_GLASS."""
    for i, chunk in enumerate(fm7_assets.chunks(raw)):
        if chunk.name != "MatI" or not chunk.data.startswith(b"burG") or LITE_GLASS not in chunk.data.lower():
            continue
        inner = list(fm7_assets.chunks(chunk.data))
        at = next((j for j, c in enumerate(inner) if c.name == "MTPR"), None)
        if at is None:
            continue
        records = fh4_mtpr.parse(inner[at].data, inner[at].version)[0]
        name = next(value for tag, _, value in chunk.meta if tag == "Name")
        yield i, name, inner, at, records


def lit_glass_lite_defaults(members):
    """Give lit layers of the masked lamp glass their emissive-pattern parameters.

    On gls_ml_ch11withch1mask the emissive pattern defaults to the `ch1_normao_diffopac_lite` placeholder
    (the letters "CH1") at intensity 1.0, tiled 5x5, tinted orange (1, .665, .418). Native lit layers set
    intensity (0.035 on 212 of 302 sampled MatIs), and the FM7 Lincoln left/centre brake layers do too, but
    its right brake layer and every reverse layer do not: "CH1" debris and orange light in the right tail
    lamp (owner). A layer with a light function and none of texture/intensity takes the records its mirrored
    twin (same MatI name, glass l<->r) has, else intensity 0.035, tiling 1x1 and its own base colour.
    EXPANDED_GARAGE_LITE_DEFAULTS=source keeps the source."""
    if os.environ.get("EXPANDED_GARAGE_LITE_DEFAULTS") == "source":
        return 0
    lamps = {path: list(_lite_sections(raw)) for path, raw in members.items()
             if path.endswith(".modelbin") and LITE_GLASS in raw.lower()}
    templates = {}
    for sections in lamps.values():
        for *_, records in sections:
            for record in records:
                templates.setdefault(record[0], record)
    if not all(key in templates for key in (LITE_INTENSITY, LITE_TILING, LITE_COLOR)):
        return 0
    fixed = 0
    for path, sections in lamps.items():
        name = leaf(path)
        twin_name = re.sub(r"^glass([lr])", lambda m: "glass" + "rl"["lr".index(m[1])], name)
        twin = next((p for p in lamps if p != path and leaf(p) == twin_name), None)
        raw = members[path]
        chunks = list(fm7_assets.chunks(raw))
        dirty = False
        for i, mati, inner, at, records in sections:
            values = {key: (kind, offset, record) for key, kind, offset, record in records}
            function = values.get(FUNCTIONS[0])
            if function is None or struct.unpack_from("<i", function[2], function[1])[0] in (0, NULL_FUNCTION):
                continue
            if LITE_TEXTURE in values or LITE_INTENSITY in values:
                if LITE_TEXTURE not in values and os.environ.get("EXPANDED_GARAGE_LITE_TEXTURE") != "source":
                    kept, trailer = fh4_mtpr.parse(inner[at].data, inner[at].version)
                    rebuilt = [(0, 0, 0, record) for *_, record in kept] + [(0, 0, 0, LITE_TEXTURE_RECORD)]
                    inner[at] = fh4_model.Chunk("MTPR", inner[at].version,
                                                fh4_mtpr.build(rebuilt, trailer, inner[at].version), inner[at].meta)
                    chunks[i] = fh4_model.Chunk(chunks[i].name, chunks[i].version, fh4_model.bundle(inner),
                                                chunks[i].meta)
                    fixed += 1
                    dirty = True
                continue
            donor = next(({k: r for k, *_, r in recs} for _, other, _, _, recs in lamps.get(twin, ())
                          if other == mati and any(k == LITE_INTENSITY for k, *_ in recs)), None)
            added = []
            for key in (LITE_INTENSITY, LITE_TILING, LITE_COLOR):
                if key in values:
                    continue
                if donor is not None and key in donor:
                    added.append(donor[key])
                    continue
                _, _, offset, record = templates[key]
                if key == LITE_INTENSITY:
                    value = struct.pack("<f", 0.035)
                elif key == LITE_TILING:
                    value = struct.pack("<2f", 1.0, 1.0)
                elif BASE_COLOR in values:
                    _, base_at, base = values[BASE_COLOR]
                    value = base[base_at:base_at + 16]
                else:
                    value = struct.pack("<4f", 1.0, 1.0, 1.0, 1.0)
                added.append(record[:offset] + value + record[offset + len(value):])
            if os.environ.get("EXPANDED_GARAGE_LITE_TEXTURE") != "source":
                added.append(LITE_TEXTURE_RECORD)
            if not added:
                continue
            kept, trailer = fh4_mtpr.parse(inner[at].data, inner[at].version)
            rebuilt = [(0, 0, 0, record) for *_, record in kept] + [(0, 0, 0, record) for record in added]
            inner[at] = fh4_model.Chunk("MTPR", inner[at].version,
                                        fh4_mtpr.build(rebuilt, trailer, inner[at].version), inner[at].meta)
            chunks[i] = fh4_model.Chunk(chunks[i].name, chunks[i].version, fh4_model.bundle(inner), chunks[i].meta)
            fixed += 1
            dirty = True
        if dirty:
            members[path] = fh4_model.bundle(chunks)
    return fixed


def remap_masked_tail_glass(members):
    reverse_variants = set()
    for path, raw in members.items():
        tail = re.fullmatch(r"taillight[clr]_([a-z0-9]+)(?:__slod)?", leaf(path))
        if (tail and "/exterior/" in path and path.endswith(".modelbin")
                and any(1 in p.values() for p, _, _ in material_sections(raw).values())):
            reverse_variants.add(tail[1])
    result = 0
    for path, raw in members.items():
        match = MASKED_TAIL_GLASS.fullmatch(leaf(path))
        if match is None or match[1] not in reverse_variants or not path.endswith(".modelbin"):
            continue
        changes = masked_tail_functions(raw)
        if changes:
            members[path] = patch_sections(raw, changes)
            result += len(changes)
    return result


def convert_materials(members, source_rig, split_head, turn_flares):
    """Keep original glass and mask geometry while translating proven light roles."""
    attachments, emitters, overrides = source_rig
    amber = defaultdict(list)
    lit_models = set()
    for index, (flags, attachment, transform, preset) in enumerate(emitters):
        name = leaf(attachments[attachment][0])
        lit_models.add(name)
        lamp = LAMP.fullmatch(name)
        if lamp and lamp[4] and flags == 0x47 and preset == "amber_halogen":
            amber[(lamp[4], lamp[5], lamp[6])].append((index, np.array(struct.unpack_from("<3f", transform))))
    sets = defaultdict(dict)
    repeaters = []
    for path, data in members.items():
        if "/exterior/" not in path or not path.endswith(".modelbin"):
            continue
        name = leaf(path)
        lamp = LAMP.fullmatch(name)
        if lamp:
            role = lamp[4] or {"h": "head", "t": "tail"}[lamp[3]]
            sets[(role, lamp[2] or lamp[5], lamp[6])][path] = material_sections(data)
        if BODY_REPEATER.match(name):
            repeaters.append(path)
    report = Counter()
    if count := diffuse_in_normal_slot(members):
        report["diffuse_in_normal_slot"] += count
    if count := remap_masked_tail_glass(members):
        report["masked_tail_lens_roles"] += count
    if count := lit_glass_lite_defaults(members):
        report["lit_glass_lite_defaults"] += count
    for path, data in members.items():
        name = leaf(path)
        if ("/exterior/bumperr/" not in path or not REAR_MARKER_GLASS.fullmatch(name)
                or name in lit_models or name.removeprefix("glass").lstrip("_") in lit_models):
            continue
        # Paired inboard rear lenses with no light-rig source can inherit a
        # headlight function from FM7. Retain their glass and mask, darken emission.
        changes = {ident: (dict.fromkeys(params, 70), 0.0)
                   for ident, (params, lo, hi) in material_sections(data).items()
                   if set(params.values()) == {71} and lo[0] < -.1 < .1 < hi[0] and hi[2] < 0}
        if changes:
            members[path] = patch_sections(data, changes)
            report["unpowered_rear_marker_glass"] += len(changes)
    for path in repeaters:
        changes = {}
        for ident, (params, lo, hi) in material_sections(members[path]).items():
            changed = {k: turn_function(lo, hi) for k, v in params.items()
                       if v == 71 or (v == 72 and "fenderssidemarker" in leaf(path))}
            if changed:
                changes[ident] = changed, None
        if changes:
            members[path] = patch_sections(members[path], changes)
            report["repeaters"] += len(changes)
    for (role, side, variant), group in sets.items():
        candidates = amber[role, side, variant]
        if candidates and not overrides:
            for path, sections in group.items():
                changes = {}
                for ident, (params, lo, hi) in sections.items():
                    if set(params.values()) != {71}:
                        continue
                    # Bulb and lens draws sit at different depths around one emitter.
                    matched = [index for index, xyz in candidates
                               if np.all(xyz >= lo - .04) and np.all(xyz <= hi + .04)]
                    if matched:
                        changes[ident] = dict.fromkeys(params, turn_function(lo, hi)), None
                        turn_flares.update(matched)
                if changes:
                    members[path] = patch_sections(members[path], changes)
                    report[f"{role}_turn_sections"] += len(changes)
        boundary = next((found for path, sections in group.items() if leaf(path).startswith("glass")
                         if (found := split_boundary(sections, role)) is not None), None)
        if boundary is None:
            continue
        if role == "head":
            split_head.update(leaf(path) for path in group if leaf(path).startswith("headlight"))
        limit, lens = boundary
        for path, sections in group.items():
            changes = {}
            for ident, (params, lo, hi) in sections.items():
                middle = (lo + hi) / 2
                close = abs(middle[0] - lens[0]) < .1 and abs(middle[2] - lens[2]) < .085
                if close and (hi[1] <= limit + .005 or lo[1] >= limit - .005):
                    upper = middle[1] > limit
                    if upper:
                        function = turn_function(lo, hi)
                    else:
                        function = 13 if role == "head" else (69 if 69 in params.values() else 32)
                    changes[ident] = dict.fromkeys(params, function), 4.0 if role == "tail" else 16.0
                    report[f"split_{role}_{'upper' if upper else 'lower'}"] += 1
                elif (role == "head" and middle[1] > lens[1] + .08 and middle[2] < lens[2] - .12
                      and 70 in params.values()):
                    changes[ident] = dict.fromkeys(params, 13), 64.0
                    report["main_headlamp"] += 1
            if changes:
                members[path] = patch_sections(members[path], changes)
    return dict(report)
