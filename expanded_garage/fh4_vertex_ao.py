"""Per-vertex AO through a ramp swatch (the technique of the LP640 FH2 port, prototyped in
FM_Lighting_Research/vertex_ao_probe.py on the Integra, vertex-ao-02..05).

FH4 shades indirect light by the model's AO map read at TEXCOORD2 (carpaint: t3 .x). Native paint maps sit at
150-177 R8; our ports had none (255) and looked ~1.5x brighter. Native AO is reproduced by car + ground visibility:
    outside: ao = 0.208 + 0.129 v + 0.703 v (1 + n_y) / 2   (ACU paint r 0.87, Fiesta r 0.80)
    cabin:   ao = 0.115 - 0.094 v + 0.859 v (1 + n_y) / 2   (ACU r 0.53, Fiesta r 0.71; panes fully open)
v is the visibility of 2 cm surface cells, smoothed over the surface (only faces pointing the same way average,
so an inner face never darkens the outer skin), n_y the smoothed normal. Every vertex stores its value in
TEXCOORD2.U (V = 0.5) and the model's AO path points at one 256x256 R8 ramp (value = column): no charts, so no
seams, chart borders or mip bleed. Outside, a vertex is at most FLOOR below the broad panel field (door gaps).

Groups: body (exterior paint and trim, and the cockpit hood/mirror/a_pillar copies drawn outside: they repeat
body triangles and z-fight unless shaded alike), lamp (headlight/taillight housings, outside field on every
non-glass draw), cabin (cockpit parts and the exterior interior/seat/steering LODs). Panes, plates, gauge
needles, wheels and brakes keep what they had. EXPANDED_GARAGE_VERTEX_AO=off: the previous maps."""

import os
import re

import numpy as np

from . import fh4_ao_volume, fh4_cache, fh4_gpu, fh4_gpu_ao, fh4_part_ao as P
from .fh4_model import glass_family

FIT = (0.208, 0.129, 0.703)
CABIN_FIT = (0.115, -0.094, 0.859)
CELL = 0.02
SIGMA = 0.08
CABIN_SIGMA = 0.05
FLOOR = 0.08
BROAD = 0.15
RAMP = "vertex_ramp_ao"   # the archive validator takes Textures/AO/*_ao.swatchbin
COCKPIT_BODY = ("hood", "mirror", "a_pillar")
LAMPS = ("headlight", "taillight")
CABIN = ("interior", "seat", "steering")
SKIP = ("glass", "plate", "gauge")
# Reflectors take the field: fog lamps sit in the bumper models (body group), and their reflectors read 255
# next to the lamp-model reflectors (Prius, owner). EXPANDED_GARAGE_REFLECTOR_AO=off: skipped as before.
SKIP_MATERIALS = ("glass", "window", "light", "lens", "emissive", "gauge", "mirror", "defrost", "shadow", "blur") + (
    ("reflector",) if os.environ.get("EXPANDED_GARAGE_REFLECTOR_AO") == "off" else ())
KEEP_MATERIALS = ("black_glass",)
# Dial faces and needles keep full AO, as the AO-map path (fh4.AO_UNSHADED): static needles in the cabin `interior`
# model (oil, water; 111 FM4 cars) read the cowl's 0.1-0.3 and did not glow next to the moving ones, whose own
# models take no AO (owner, 2026-12-13). EXPANDED_GARAGE_GAUGE_AO=shade: shaded as before.
GAUGE_UNSHADED = () if os.environ.get("EXPANDED_GARAGE_GAUGE_AO") == "shade" else (
    "gauge_emissive", "digital_gauge", "digital_gauge_unlit", "gauge_backing", "gauge_needle")


def group(kind, key, needles=()):
    k = key.casefold()
    if kind == "cockpit":
        if k.startswith(COCKPIT_BODY):
            return "body"
        if k.startswith("glass") or key in needles or (k.endswith("_min") and not k.endswith("_housing")):
            return None
        return "cabin"
    if kind != "exterior":
        return None
    if k.startswith(CABIN):
        return "cabin"
    if k.startswith(LAMPS):
        return "lamp"
    if k.startswith(SKIP):
        return None
    return "body"


def pane(draw):
    m = draw.source_material.casefold()
    return glass_family(draw.target_material) or ("glass" in m and m not in KEEP_MATERIALS) or "window" in m


def keeps_uv2(draw):
    """Draws whose TEXCOORD2 is not AO: panes (glass masks) and live digital displays (the UI page)."""
    return pane(draw) or draw.target_material.casefold().startswith("specificuse/digitalgauge")


def eligible(kind, draw):
    if keeps_uv2(draw) or draw.source_material.casefold() in GAUGE_UNSHADED:
        return False
    if kind == "body":
        m = draw.source_material.casefold()
        return m in KEEP_MATERIALS or not any(k in m for k in SKIP_MATERIALS)
    return True


def field_at(cells_p, cells_n, cells_v, points, point_n, sigma, depth=0.004, agree_power=2):
    """Gaussian surface average of cell values (and normals) at arbitrary points; faces only average cells
    pointing the same way (agree_power 0: any). On the GPU (fh4_gpu_ao.field) when available: 91 s of a 292 s
    ACU_TSX_10 build on the CPU."""
    from . import fh4_gpu_ao
    result = fh4_gpu_ao.field(cells_p, cells_n, cells_v, points, point_n, sigma, depth, agree_power)
    if result is not None:
        return result
    return field_at_cpu(cells_p, cells_n, cells_v, points, point_n, sigma, depth, agree_power)


def field_at_cpu(cells_p, cells_n, cells_v, points, point_n, sigma, depth=0.004, agree_power=2):
    reach = 2 * sigma
    table = {}
    for i, key in enumerate(map(tuple, np.floor(cells_p / reach).astype(np.int64))):
        table.setdefault(key, []).append(i)
    table = {k: np.array(v) for k, v in table.items()}
    value = np.ones(len(points))
    normal = np.zeros((len(points), 3))
    groups = {}
    for i, key in enumerate(map(tuple, np.floor(points / reach).astype(np.int64))):
        groups.setdefault(key, []).append(i)
    for key, rows in groups.items():
        cand = [table.get((key[0] + dx, key[1] + dy, key[2] + dz))
                for dx in (-1, 0, 1) for dy in (-1, 0, 1) for dz in (-1, 0, 1)]
        cand = [c for c in cand if c is not None]
        if not cand:
            continue
        cand = np.concatenate(cand)
        cn = cells_n[cand]
        # Rows in blocks: the broad pass over a dense lamp reached 13531 x 8451 x 3 doubles (2.7 GB) at once.
        for start in range(0, len(rows), FIELD_BLOCK):
            block = np.array(rows[start:start + FIELD_BLOCK])
            d = cells_p[cand][None] - points[block][:, None]
            dn = np.einsum("ijk,jk->ij", d, cn)
            dt2 = np.maximum(np.einsum("ijk,ijk->ij", d, d) - dn * dn, 0)
            agree = np.clip(point_n[block] @ cn.T, 0, 1) ** agree_power
            w = agree * np.exp(-dt2 / (2 * sigma * sigma) - dn * dn / (2 * depth * depth))
            total = w.sum(1)
            ok = total > 1e-6
            value[block[ok]] = (w[ok] @ cells_v[cand]) / total[ok]
            normal[block[ok]] = w[ok] @ cn
    length = np.linalg.norm(normal, axis=1, keepdims=True)
    return value, normal / np.maximum(length, 1e-9), length[:, 0] > 1e-6


FIELD_BLOCK = 1024


def cell_field(points, normals, occluders, sigma, fit, floor):
    keys, _, _ = P._cell_keys(points, normals, CELL)
    _, inverse = np.unique(keys, return_inverse=True)
    count = np.bincount(inverse).astype(float)
    centres = np.stack([np.bincount(inverse, points[:, k]) for k in range(3)], 1) / count[:, None]
    cell_n = np.stack([np.bincount(inverse, normals[:, k]) for k in range(3)], 1)
    cell_n /= np.maximum(np.linalg.norm(cell_n, axis=1, keepdims=True), 1e-9)
    vis = np.clip(occluders().visibility(centres, cell_n), 0, 1)
    vis = P._smooth_cells(centres, cell_n, vis, sigma)
    value, smooth_n, ok = field_at(centres, cell_n, vis, points, normals, sigma)
    a, b, c = fit
    ny = np.where(ok, smooth_n[:, 1], normals[:, 1])
    ao = a + b * value + c * value * (1 + ny) / 2
    if floor < 1:
        broad, broad_n, bok = field_at(centres, cell_n, vis, points, normals, BROAD, 0.02, 0)
        bny = np.where(bok, broad_n[:, 1], normals[:, 1])
        ao = np.maximum(ao, a + b * broad + c * broad * (1 + bny) / 2 - floor)
    return np.clip(ao, 0, 1)


def ramp_uv(r8):
    r8 = np.asarray(r8, float)
    return np.column_stack(((r8 + 0.5) / 256, np.full(len(r8), 0.5))).astype(np.float32)


def apply(alias, grouped, nonstock, corners, needles=()):
    """Rewrites TEXCOORD2 of every targeted draw in `grouped` (car space, before emission) and returns
    ({(kind, key): Carbin AO path}, {member: swatchbin})."""
    if os.environ.get("EXPANDED_GARAGE_VERTEX_AO") == "off" or not corners:
        return {}, {}
    from dataclasses import replace
    targets = {(kind, key): g for kind in ("exterior", "cockpit") for key in grouped[kind]
               if (g := group(kind, key, needles))}
    if not targets:
        return {}, {}
    opaque, glass = [], []
    for kind in ("exterior", "cockpit"):
        for key, draws in grouped[kind].items():
            if key.casefold() in nonstock or not draws:
                continue
            finest = min(d.lod for d in draws)
            for d in draws:
                if d.lod == finest:
                    tri = d.positions[d.indices.reshape(-1, 3)].astype(np.float64)
                    # Panes pass half the sky; other see-through draws (decal and livery shells 1 mm over the
                    # paint) do not occlude at all.
                    if pane(d):
                        glass.append(tri)
                    elif not d.transparent:
                        opaque.append(tri)
    wheels = [(np.asarray(c["origin_m"], float), c["radius_m"], c["width_m"]) for c in corners.values()]
    tyres = [fh4_ao_volume.tyre(o, r, w) for o, r, w in wheels]
    solid = np.concatenate(opaque + tyres)
    flat = solid.reshape(-1, 3)
    ground_y = min(o[1] - r for o, r, _ in wheels)
    solid = np.concatenate([solid, P.ground_tiles(flat[:, [0, 2]].min(0) - 1.5, flat[:, [0, 2]].max(0) + 1.5, ground_y)])
    panes = np.concatenate(glass) if glass else None
    built = {}

    def occluders(name):
        def get():
            if name not in built:
                built[name] = P.Occluders(solid, panes if name == "outside" else None)
            return built[name]
        return get

    fields = {"outside": (SIGMA, FIT, FLOOR), "cabin": (CABIN_SIGMA, CABIN_FIT, 1.0)}
    for name, (sigma, fit, floor) in fields.items():
        draws = [(kind, key, i, d) for (kind, key), g in sorted(targets.items())
                 for i, d in enumerate(grouped[kind][key]) if (g == "cabin") == (name == "cabin") and eligible(g, d)]
        if not draws:
            continue
        points = np.concatenate([d.positions for *_, d in draws]).astype(np.float64)
        normals = np.concatenate([d.normals for *_, d in draws]).astype(np.float64)
        normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-12)
        inputs = ("vertex-ao-v1", name, solid, panes if name == "outside" else None, points, normals, sigma, fit, floor)
        ao = fh4_cache.cached_array("vertex-ao", (__name__, P.__name__, fh4_gpu_ao.__name__),
                                    inputs + (fh4_gpu.backend(),),
                                    lambda: cell_field(points, normals, occluders(name), sigma, fit, floor))
        r8 = np.clip(np.asarray(ao) * 255, 5, 255)
        at = 0
        for kind, key, i, d in draws:
            n = len(d.positions)
            grouped[kind][key][i] = replace(d, uv2=ramp_uv(r8[at:at + n]))
            at += n
    folder = "\\".join(("game:", "media", "cars", alias.casefold(), "textures", "ao", ""))
    paths = {}
    for (kind, key), g in targets.items():
        draws = grouped[kind][key]
        # Every draw of a retargeted model reads the ramp: skipped opaque draws are set to white; panes keep their
        # own coordinates (glass shaders read t3 .y).
        grouped[kind][key] = [d if eligible(g, d) or keeps_uv2(d) else replace(d, uv2=ramp_uv(np.full(len(d.positions), 255)))
                              for d in draws]
        paths[(kind, key)] = folder + RAMP + ".swatchbin"
    ramp = np.tile(np.arange(256, dtype=np.uint8), (256, 1))
    return paths, {"Textures/AO/" + RAMP + ".swatchbin": P.texture(RAMP, ramp)}
