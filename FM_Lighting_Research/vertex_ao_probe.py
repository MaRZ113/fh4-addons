"""Per-vertex exterior AO for an installed FM4 port, read through a ramp swatch (the LP640 FH2 port technique).

Native FH4 exterior AO maps are reproduced by car+ground visibility with a mild sky weighting: on ACU_RSXTypeS_02
paint r 0.87 (MAE 24 R8), and on FOR_FiestaST_14 (not fitted) r 0.80, bias +2 R8, with
    ao = 0.208 + 0.129 v + 0.703 v (1 + n_y) / 2
(v: fh4_part_ao.Occluders visibility smoothed in 3D, n_y: the smoothed surface normal, not the shading normal).
Every vertex of the opaque exterior draws takes that value (times FM4's own per-vertex scalar at half strength as
crease detail) in TEXCOORD2.U with V = 0.5, and the models' AO path points at one 256x256 ramp (value = column).
No charts, so no seams between parts, chart borders or mip bleed.

usage (PYTHONPATH=.;FM_Lighting_Research;tools): vertex_ao_probe.py stage <out dir> [--strength S] [--sigma S]
    [--floor F] [--parts body,lamp,cabin]
Lamps take the outside field, the cabin its own field (CABIN_FIT, glass fully open).
"""

import argparse
import json
import re
import struct
import sys
from pathlib import Path
from zipfile import ZipFile

import numpy as np

from expanded_garage import fh4_ao_volume, fh4_archive, fh4_part_ao as P
from fh4_modelbin_geometry import blobs, buffer_info, layout_elements, maps, mesh_info
from transfer_ao import ao_path_edits

ROOT = Path(__file__).resolve().parents[1]
HOST = ROOT / "game/ForzaHorizon4"
ALIAS = "EG_HON_IntegraR_00"
CAR = f"media/cars/{ALIAS}.zip"
RAMP_MEMBER = "Textures/AO/ext_vertex_ao_ramp.swatchbin"
RAMP_PATH = f"game:\\media\\cars\\{ALIAS.lower()}\\textures\\ao\\ext_vertex_ao_ramp.swatchbin"
FIT = (0.208, 0.129, 0.703)
SKIP_MODELS = ("glass", "plate", "gauge")
# Lamp housings: native FH4 maps put them at 110-180 R8 (inner reflectors/bulbs 7-95); ours were white. They take the
# outside field on every non-glass draw (lamp shaders read t3 .x through TEXCOORD2 as well).
LAMP_MODELS = ("headlight", "taillight")
# Cabin seen from inside (cockpit/*) and from outside (exterior interior/seat/steering LODs).
CABIN_MODELS = ("interior", "seat", "steering")
# Native cabin AO (ACU_RSXTypeS_02 / FOR_FiestaST_14 interiors, occluders without glass, 3 cm smoothing):
# ao = 0.115 - 0.094 v + 0.859 v (1 + n_y) / 2, r 0.53 / 0.71, median 35-39 vs native 33.
CABIN_FIT = (0.115, -0.094, 0.859)
CABIN_SIGMA = 0.05
SKIP_MATERIALS = ("glass", "window", "light", "lens", "emissive", "gauge", "mirror", "defrost", "reflector",
                  "shadow", "blur")
KEEP_MATERIALS = ("black_glass",)
# Cockpit models drawn in the exterior view: the FM4 hood/mirror copies (LOD0) and a_pillar (draw 38 = 32|4|2),
# which repeats ~15k body triangles: with a different value than the body they z-fight visibly (owner, vertex-ao-02).
COCKPIT_BODY = ("hood", "mirror", "a_pillar")
# Glass-family shaders read t3 .y through TEXCOORD2 (0 on an R8 map) and need their pane coordinates: untouched.
# Every other draw of a retargeted model samples the ramp's .x, so skipped ones are set to white (255).
GLASS_PATHS = (b"exterior_glass", b"interior_glass", b"blackglass")
CELL = 0.02
# 3 cm left ray/voxel noise and FM4-scalar detail as patches on the doors and trunk (owner, vertex-ao-02).
SIGMA = 0.08
# Panel edges rolling into the door/panel gaps stayed visibly dark at 8 and 11 cm alike (owner, vertex-ao-03): a vertex
# may be at most FLOOR darker than the broad (BROAD, no normal agreement, 2 cm depth) field of its panel.
FLOOR = 0.08
BROAD = 0.15
# Ground and tyres (HON_IntegraR_00 IR corners: hub y 0.182, radius 0.298, width 0.195).
CORNERS = {"LF": (-0.754, 0.182, 1.290), "RF": (0.754, 0.182, 1.289),
           "LR": (-0.754, 0.181, -1.254), "RR": (0.754, 0.182, -1.256)}
RADIUS, WIDTH = 0.29775, 0.195


def skeleton_worlds(raw):
    skel = [b for b in blobs(raw) if b["tag"] == "Skel"]
    if not skel:
        return [np.eye(4)]
    pos = skel[0]["offset"]
    count, = struct.unpack_from("<H", raw, pos)
    pos += 2
    out, names = [], []
    for _ in range(count):
        length, = struct.unpack_from("<I", raw, pos)
        pos += 4
        name = raw[pos:pos + length].decode("ascii")
        parent, _c, _s, *m = struct.unpack_from("<3h16f", raw, pos + length)
        pos += length + 70
        local = np.array(m).reshape(4, 4)
        out.append(local @ out[parent] if parent >= 0 else local)
        names.append(name)
    return out, names


def records(carbin, bones):
    pat = re.compile(rb"game:\\media\\cars\\[^\0]{4,160}?\.modelbin", re.I)
    out = {}
    for m in pat.finditer(carbin):
        if struct.unpack_from("<I", carbin, m.start() - 4)[0] != len(m.group()):
            continue
        xf = np.array(struct.unpack_from("<16f", carbin, m.end())).reshape(4, 4)
        bl, = struct.unpack_from("<I", carbin, m.end() + 66)
        bone = carbin[m.end() + 70:m.end() + 70 + bl].decode(errors="replace")
        member = m.group().decode().lower().replace("\\", "/").split(f"media/cars/{ALIAS.lower()}/", 1)[-1]
        # The converter writes the bone's world transform into the record itself (steering wheel on
        # boneSteeringWheelSpindle: xf = bone world), so the bone is not applied again (vertex-ao-05 found the wheel
        # floating at roof height).
        world = bones.get(bone, np.eye(4))
        out.setdefault(member, xf if np.allclose(xf[3, :3], world[3, :3], atol=1e-3) else xf @ world)
    return out


class Mesh:
    pass


def meshes(raw, place):
    """Meshes with car-space positions/normals, model-space positions (FM4 matching) and the TEXCOORD2 slot."""
    items, materials, streams, indices, layouts = maps(raw)
    world, _ = skeleton_worlds(raw)
    glass_ids = {item["id"] for item in items if item["tag"] == "MatI"
                 and any(k in raw[item["offset"]:item["offset"] + item["size"]].lower() for k in GLASS_PATHS)}
    for blob in items:
        if blob["tag"] != "Mesh":
            continue
        try:
            info = mesh_info(raw, blob, materials, indices)
        except ValueError:
            continue
        mask = info["lod"]
        if info["material"] is None or not mask & 127:
            continue
        base = info["offset"]
        layout, count = struct.unpack_from("<ii", raw, base + 55)
        bindings = {}
        for i in range(count):
            buffer, slot, stride, offset = struct.unpack_from("<iIII", raw, base + 63 + 16 * i)
            start, _, _ = buffer_info(raw, streams[buffer & 0xffffffff])
            bindings[slot] = start + offset, stride
        idx = np.frombuffer(raw, "<u4" if info["index_bytes"] == 4 else "<u2", info["indices"], info["start"])
        vertices, compact = np.unique(idx, return_inverse=True)
        vertices = vertices.astype(np.int64) + info["base_vertex"]
        el = {}
        for name, semantic, slot, fmt, element in layout_elements(raw, layouts[layout]):
            if slot in bindings:
                el[(name, semantic)] = (fmt, bindings[slot][0] + element, bindings[slot][1])
        if ("POSITION", 0) not in el or ("NORMAL", 0) not in el or el.get(("TEXCOORD", 2), (0,))[0] != 35:
            continue

        def read(key, dtype, width):
            _, at, stride = el[key]
            view = np.ndarray((int(vertices.max()) + 1, width), dtype, raw, offset=at, strides=(stride, 2))
            return view[vertices].astype(np.float64)

        p = np.clip(read(("POSITION", 0), "<i2", 4) / 32767, -1, 1)
        scale, center = np.frombuffer(raw, "<f4", 8, base + info["size"] - 32).reshape(2, 4)
        local = p[:, :3] * scale[:3] + center[:3]
        normals = np.column_stack((p[:, 3], np.clip(read(("NORMAL", 0), "<i2", 2) / 32767, -1, 1)))
        m = world[info["bone"]] if 0 <= info["bone"] < len(world) else np.eye(4)
        m = m @ place
        mesh = Mesh()
        mesh.local, mesh.local_normals = local, normals
        mesh.positions = local @ m[:3, :3] + m[3, :3]
        n = normals @ m[:3, :3]
        mesh.normals = n / np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-9)
        mesh.indices = compact.reshape(-1, 3)
        mesh.vertices = vertices
        mesh.tc2 = el[("TEXCOORD", 2)]
        mesh.transform_at = base + info["size"] - 80
        mesh.material = info["material"].casefold()
        mesh.glass = struct.unpack_from("<h", raw, base + 2)[0] in glass_ids
        mesh.lod = 0 if mask & 3 else int(mask & -mask).bit_length() - 2
        yield mesh


def eligible_material(name):
    return name in KEEP_MATERIALS or not any(k in name for k in SKIP_MATERIALS)


def write_u(raw, mesh, r8):
    fmt, start, stride = mesh.tc2
    u = np.rint((np.asarray(r8, float) + 0.5) / 256 * 65535).astype(int)
    u = np.broadcast_to(u, (len(mesh.vertices),))
    for k, vertex in enumerate(mesh.vertices):
        struct.pack_into("<HH", raw, start + int(vertex) * stride, int(u[k]), 32768)
    struct.pack_into("<4f", raw, mesh.transform_at, 0.0, 1.0, 0.0, 1.0)


def stock(stem):
    m = re.match(r"(bumper[fr]|skirt[lr]|hood|wing|trunk)([a-z]*)$", stem)
    return m is None or m.group(2) in ("", "a")


def field_at(cells_p, cells_n, cells_v, points, point_n, sigma=SIGMA, depth=0.004, agree_power=2):
    """Gaussian surface average of cell values (and normals) at arbitrary points (same weights as _smooth_cells)."""
    reach = 2 * sigma
    h = np.floor(cells_p / reach).astype(np.int64)
    table = {}
    for i, key in enumerate(map(tuple, h)):
        table.setdefault(key, []).append(i)
    table = {k: np.array(v) for k, v in table.items()}
    hp = np.floor(points / reach).astype(np.int64)
    value = np.ones(len(points))
    normal = np.zeros((len(points), 3))
    groups = {}
    for i, key in enumerate(map(tuple, hp)):
        groups.setdefault(key, []).append(i)
    for key, rows in groups.items():
        cand = [table.get((key[0] + dx, key[1] + dy, key[2] + dz)) for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                for dz in (-1, 0, 1)]
        cand = [c for c in cand if c is not None]
        if not cand:
            continue
        cand = np.concatenate(cand)
        rows = np.array(rows)
        d = cells_p[cand][None] - points[rows][:, None]
        cn = cells_n[cand]
        dn = np.einsum("ijk,jk->ij", d, cn)
        dt2 = np.maximum(np.einsum("ijk,ijk->ij", d, d) - dn * dn, 0)
        agree = np.clip(point_n[rows] @ cn.T, 0, 1) ** agree_power   # an inner face never averages the outer skin
        w = agree * np.exp(-dt2 / (2 * sigma * sigma) - dn * dn / (2 * depth * depth))
        total = w.sum(1)
        ok = total > 1e-6
        value[rows[ok]] = (w[ok] @ cells_v[cand]) / total[ok]
        normal[rows[ok]] = w[ok] @ cn
    length = np.linalg.norm(normal, axis=1, keepdims=True)
    return value, normal / np.maximum(length, 1e-9), length[:, 0] > 1e-6


def cell_field(points, normals, occluders, sigma, fit, floor):
    """Visibility per 2 cm surface cell, smoothed over the surface, read back at every vertex through `fit`;
    with floor < 1 no vertex is more than `floor` below the broad panel field."""
    keys, _, _ = P._cell_keys(points, normals, CELL)
    _, inverse = np.unique(keys, return_inverse=True)
    count = np.bincount(inverse).astype(float)
    centres = np.stack([np.bincount(inverse, points[:, k]) for k in range(3)], 1) / count[:, None]
    cell_n = np.stack([np.bincount(inverse, normals[:, k]) for k in range(3)], 1)
    cell_n /= np.maximum(np.linalg.norm(cell_n, axis=1, keepdims=True), 1e-9)
    print("cells", len(centres), "vertices", len(points), flush=True)
    vis = np.clip(occluders.visibility(centres, cell_n), 0, 1)
    vis = P._smooth_cells(centres, cell_n, vis, sigma)
    value, smooth_n, ok = field_at(centres, cell_n, vis, points, normals, sigma)
    ny = np.where(ok, smooth_n[:, 1], normals[:, 1])
    a, b, c = fit
    ao = a + b * value + c * value * (1 + ny) / 2
    if floor < 1:
        broad, broad_n, bok = field_at(centres, cell_n, vis, points, normals, BROAD, 0.02, 0)
        bny = np.where(bok, broad_n[:, 1], normals[:, 1])
        broad = a + b * broad + c * broad * (1 + bny) / 2
        print("seam floor lifts", int((ao < broad - floor).sum()), "of", len(ao), flush=True)
        ao = np.maximum(ao, broad - floor)
    return np.clip(ao, 0, 1), dict(centres=centres, vis=vis)


def group(side, stem):
    """'body' (exterior paint field), 'lamp' (exterior field on every non-glass lamp draw), 'cabin' (cabin field)
    or None (untouched)."""
    if side == "cockpit":
        if stem.startswith(COCKPIT_BODY):
            return "body"
        if stem.startswith(("glass", "speed_min", "tach_min", "fuel_min")) and not stem.endswith("_housing"):
            return None   # panes; animated needles keep their own look
        return "cabin"
    if stem.startswith(CABIN_MODELS):
        return "cabin"
    if stem.startswith(LAMP_MODELS):
        return "lamp"
    if stem.startswith(SKIP_MODELS):
        return None
    return "body"


def eligible(kind, mesh):
    if kind == "body":
        return eligible_material(mesh.material)
    return not mesh.glass and not any(k in mesh.material for k in ("glass", "window"))


def stage(out, strength=1.0, sigma=SIGMA, floor=FLOOR, parts=("body", "lamp", "cabin")):
    with ZipFile(HOST / CAR) as z:
        bundle = {n: z.read(n) for n in z.namelist()}
    low = {n.lower(): n for n in bundle}
    carbin_name = next(n for n in bundle if n.lower().endswith(".carbin") and "cockpit" not in n.lower())
    skeleton = next(n for n in bundle if n.lower().endswith("_skeleton.modelbin"))
    worlds, names = skeleton_worlds(bundle[skeleton])
    placement = records(bundle[carbin_name], dict(zip(names, worlds)))
    targets, occluding, glass = {}, [], []
    for member, place in placement.items():
        if member not in low:
            continue
        stem = member.rsplit("/", 1)[-1][:-9]
        side = member.split("/")[1]
        if side not in ("exterior", "cockpit"):
            continue
        found = list(meshes(bundle[low[member]], place))
        if not found:
            continue
        if stock(stem):
            finest = min(x.lod for x in found)
            occluding += [x.positions[x.indices] for x in found if x.lod == finest and not x.glass]
            glass += [x.positions[x.indices] for x in found if x.lod == finest and x.glass]
        kind = group(side, stem)
        if kind in parts:
            targets[member] = (kind, found)
    tyres = [fh4_ao_volume.tyre(np.array(c), RADIUS, WIDTH) for c in CORNERS.values()]
    ground_y = min(c[1] for c in CORNERS.values()) - RADIUS
    tris = np.concatenate(occluding + tyres)
    flat = tris.reshape(-1, 3)
    ground = P.ground_tiles(flat[:, [0, 2]].min(0) - 1.5, flat[:, [0, 2]].max(0) + 1.5, ground_y)
    solid = np.concatenate([tris, ground])
    # Outside: panes pass half the sky. Cabin: native cabin maps match full transmission through the windows.
    fields = {"outside": (P.Occluders(solid, np.concatenate(glass) if glass else None), sigma, FIT, floor),
              "cabin": (P.Occluders(solid), CABIN_SIGMA, CABIN_FIT, 1.0)}
    report = {"fit": FIT, "cabin_fit": CABIN_FIT, "strength": strength, "sigma": sigma, "cabin_sigma": CABIN_SIGMA,
              "floor": floor, "models": {}}
    changed, saved = {}, {}
    for name, (occluders, s, fit, fl) in fields.items():
        draws = [(member, m) for member, (kind, found) in targets.items() for m in found
                 if (kind == "cabin") == (name == "cabin") and eligible(kind, m)]
        if not draws:
            continue
        points = np.concatenate([m.positions for _, m in draws])
        normals = np.concatenate([m.normals for _, m in draws])
        ao, extra = cell_field(points, normals, occluders, s, fit, fl)
        ao = 1 - strength * (1 - ao)
        saved[name] = dict(points=points, ao=ao, **extra)
        at = 0
        for member, m in draws:
            n = len(m.positions)
            r8 = np.clip(ao[at:at + n] * 255, 5, 255)
            at += n
            raw = bytearray(changed.get(member, bundle[low[member]]))
            write_u(raw, m, r8)
            changed[member] = bytes(raw)
            report["models"].setdefault(member, {})[f"lod{m.lod}:{m.material}"] = {
                "vertices": n, "field": name, "r8_p10_p50_p90": np.percentile(r8, [10, 50, 90]).round(1).tolist()}
    for member, (kind, found) in targets.items():
        if member not in changed:
            continue
        raw = bytearray(changed[member])
        white, panes = set(), set()
        for m in found:
            if eligible(kind, m):
                continue
            if m.glass:
                panes.add(m.material)
            else:
                write_u(raw, m, 255)
                white.add(m.material)
        changed[member] = bytes(raw)
        if white or panes:
            report["models"].setdefault(member, {})["skipped"] = {"white": sorted(white), "glass_untouched": sorted(panes)}
    for member, raw in changed.items():
        bundle[low[member]] = raw
    ramp = np.tile(np.arange(256, dtype=np.uint8), (256, 1))
    bundle[RAMP_MEMBER] = P.texture("ext_vertex_ao_ramp", ramp)
    replacements = {member: RAMP_PATH for member in changed}
    counts = {}
    from fh4_carbin import Reader
    for ref in Reader(bundle[carbin_name]).scene()["ao_references"]:
        name = ref["model"].split("\\", 4)[-1].replace("\\", "/").casefold()
        if name in replacements:
            counts[name] = counts.get(name, 0) + 1
    bundle[carbin_name] = ao_path_edits(bundle[carbin_name], replacements, counts)
    out.mkdir(parents=True, exist_ok=True)
    payload, directory = fh4_archive.pack(bundle)
    assert fh4_archive.verify(payload) == directory
    (out / f"{ALIAS}.zip").write_bytes(payload)
    report["changed_models"] = sorted(changed)
    (out / "report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
    np.savez(out / "field.npz", **{f"{k}_{name}": v for name, d in saved.items() for k, v in d.items()})
    print("models", len(changed), "->", out / f"{ALIAS}.zip")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["stage"])
    ap.add_argument("out", type=Path)
    ap.add_argument("--sigma", type=float, default=SIGMA)
    ap.add_argument("--strength", type=float, default=1.0)
    ap.add_argument("--floor", type=float, default=FLOOR, help="max darkening below the broad panel field (1 = off)")
    ap.add_argument("--parts", default="body,lamp,cabin")
    args = ap.parse_args()
    stage(args.out, args.strength, args.sigma, args.floor, tuple(args.parts.split(",")))
