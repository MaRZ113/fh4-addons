"""One offset for all translucent layers of a lamp, and ray coverage of lens layers.

Lifted 2 mm along its own normals, a ribbed lens comes apart: its UV and normal duplicates at one position go
different ways. HON_IntegraR_00 taillightR detail_glass_red covers 481 of 481 rays in the source and 328 after the
lift, with 81 changes between lens and gap (owner: torn ribs); 348 of 488 cars have lamp glass with such duplicates.
Two authored layers also cross (POR_997GT2_08 red/clear 0 -> 39, ForzaNSX glassRTL 0 -> 80 and 105). Moved by one
vector the whole lamp keeps its surface and the order of its layers.

A lamp whose plain lift opens nothing and crosses nothing keeps it (accepted in game). Every other lamp gets the
shortest common offset along its outward direction, zero included, that leaves the fewest conflicts with the opaque
parts and the other glass around it."""
from __future__ import annotations

import numpy as np

SEAM_GAP_M = 1e-4          # copies of one position further apart than this after the lift: a torn surface
SEAM_PRECISION_M = 1e-5
STEPS_M = (0.0, 0.0005, 0.001, 0.0015, 0.002)
TIGHT_M = 0.001            # glass closer than this to a neighbour along the lift direction: no clearance
REACH_M = 0.004
CONFLICT_WEIGHT = 3        # a crossing or an order flip against a tight spot


def outward(positions, normals, indices):
    """Area-weighted mean normal of the lamp's glass; near-opposite normals (a closed shell) cancel, and then the
    lamp faces along the car's axis, away from its centre."""
    tris = positions[indices]
    area = np.linalg.norm(np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0]), axis=1)
    total = (normals[indices].mean(axis=1) * area[:, None]).sum(axis=0)
    length = np.linalg.norm(total)
    if length < 0.3 * max(area.sum(), 1e-12):
        return np.array([0.0, 0.0, 1.0 if tris[..., 2].mean() >= 0 else -1.0])
    return total / length


def opened_seams(source, moved):
    """Largest distance between copies of one source position after the move (m)."""
    _, weld = np.unique(np.round(source / SEAM_PRECISION_M).astype(np.int64), axis=0, return_inverse=True)
    weld = weld.reshape(-1)
    shift = moved - source
    low, high = np.full((weld.max() + 1, 3), np.inf), np.full((weld.max() + 1, 3), -np.inf)
    np.minimum.at(low, weld, shift)
    np.maximum.at(high, weld, shift)
    return float(np.linalg.norm(high - low, axis=1).max())


def near_pairs(first, second, reach):
    """Triangle pairs whose boxes come within `reach`."""
    low, high = first.min(axis=(0, 1)) - reach, first.max(axis=(0, 1)) + reach
    b0, b1 = second.min(axis=1), second.max(axis=1)
    kept = np.flatnonzero(((b1 >= low) & (b0 <= high)).all(axis=1))
    rows, cols = [], []
    for start in range(0, len(first), 256):
        a = first[start:start + 256]
        a0, a1 = a.min(axis=1) - reach, a.max(axis=1) + reach
        i, j = np.nonzero(((a0[:, None] <= b1[kept]) & (a1[:, None] >= b0[kept])).all(axis=2))
        rows.append(i + start)
        cols.append(kept[j])
    if not rows:
        return np.zeros(0, int), np.zeros(0, int)
    return np.concatenate(rows), np.concatenate(cols)


def ray_offsets(points, direction, tris):
    """Signed distance along `direction` from points[k] to triangle tris[k]; nan where the line misses it."""
    e1, e2 = tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0]
    cross = np.cross(direction, e2)
    det = np.einsum("nc,nc->n", e1, cross)
    valid = np.abs(det) > 1e-14
    scale = np.divide(1.0, det, out=np.zeros_like(det), where=valid)
    delta = points - tris[:, 0]
    u = np.einsum("nc,nc->n", delta, cross) * scale
    q = np.cross(delta, e1)
    v = (q @ direction) * scale
    t = np.einsum("nc,nc->n", e2, q) * scale
    return np.where(valid & (u >= -1e-6) & (v >= -1e-6) & (u + v <= 1 + 1e-6), t, np.nan)


def common_offset(glass, others, direction, limit, crossed):
    """(distance, {step: (crossings, flips, tight)}): the shortest step up to `limit` with the fewest conflicts.

    glass, others: (n, 3, 3). `crossed`: fh4_lamp_layers.paired_crossings. A flip is a neighbour the glass passes
    through as a whole, which no edge test sees between parallel sheets."""
    steps = [s for s in STEPS_M if s <= limit + 1e-9]
    i, j = near_pairs(glass, others, REACH_M) if len(others) else (np.zeros(0, int), np.zeros(0, int))
    if not len(i):
        return 0.0, {0.0: (0, 0, 0)}
    g, o = glass[i], others[j]
    above = ray_offsets(o.mean(axis=1), direction, g)            # the glass stands this far over the neighbour
    under = -ray_offsets(g.mean(axis=1), direction, o)
    offsets = np.concatenate([above, under])
    offsets = offsets[np.isfinite(offsets) & (np.abs(offsets) < REACH_M)]
    costs = {}
    for step in steps:
        now = offsets + step
        crossings = int(crossed(g + direction * step, o).sum())
        flips = int(((offsets < -2e-5) & (now > 0)).sum())
        costs[step] = (crossings, flips, int((np.abs(now) < TIGHT_M).sum()))
    best = min(steps, key=lambda s: (CONFLICT_WEIGHT * (costs[s][0] + costs[s][1]) + costs[s][2], s))
    return best, costs


def view_samples(tris):
    """Points of `tris` and the surface each stands for: every triangle's centre and three points towards its
    corners. By surface, not by triangle: the rim of a lens is hundreds of slivers (HON_IntegraR_00)."""
    area = np.linalg.norm(np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0]), axis=1) / 2
    corners = np.array([[1, 1, 1], [2.1, .45, .45], [.45, 2.1, .45], [.45, .45, 2.1]]) / 3
    return np.einsum("kv,nvc->knc", corners, tris).reshape(-1, 3), np.tile(area / 4, 4)


def covered_samples(samples, normal, tris, reach, tilts=(0.0, 0.35)):
    """Which `samples` lie over or under a triangle of `tris` within `reach` from every view: along `normal` and
    tilted to four sides of it by each angle (radians)."""
    out = np.full(len(samples), bool(len(tris)))
    if not len(tris):
        return out
    normal = normal / np.linalg.norm(normal)
    u = np.cross(normal, np.eye(3)[np.argmin(np.abs(normal))])
    u /= np.linalg.norm(u)
    v = np.cross(normal, u)
    for tilt in tilts:
        for side in ((u, -u, v, -v) if tilt else (u,)):
            direction = np.cos(tilt) * normal + np.sin(tilt) * side
            for start in range(0, len(samples), 128):
                p = samples[start:start + 128]
                k, m = len(p), len(tris)
                t = ray_offsets(np.repeat(p, m, axis=0), direction, np.tile(tris, (k, 1, 1))).reshape(k, m)
                out[start:start + 128] &= (np.abs(np.nan_to_num(t, nan=np.inf)) <= reach).any(axis=1)
    return out
