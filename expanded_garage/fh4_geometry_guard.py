"""Guards against cosmetic vertex moves that wreck a car's geometry (fixes16 review A, P0).

fixes16 separated crossing lamp layers by pushing vertices over the unbounded plane of a neighbouring face. On the
Saab 99 Turbo (12374) shared vertices were pushed again and again, glassLHL reached Y -4015 m and Z +3243 m, and
through the render bounds and the convex envelope the collision hull spanned X -353..174 m. These checks catch that
class of failure at three points:

- per island, after a cosmetic move: `island_faults` compares a draw with its reference (finite values, how far a
  vertex left its reference, flipped faces, stretched edges) and `revert_islands` puts the failing islands back
  whole, so a fault never ships half-applied;
- per scene, before the bounds and collision are taken: `scene_extent_faults` refuses geometry that leaves the
  authored stock body by more than a part could (the build fails rather than clipping coordinates);
- per archive, after packing (fh4_archive_guard): every LOD of every modelbin and the collision cloud are decoded
  again and compared with the body.
"""
from __future__ import annotations

import numpy as np

# A face flips when its normal turns more than 90 degrees; an edge stretches when it grows by half and by a millimetre.
STRETCH_RATIO = 1.5
STRETCH_MIN_M = 0.001
# How far a part may stand out of the stock exterior's box (big race wings, mirrors on stalks: well under 0.5 m).
SCENE_MARGIN_M = 0.5
# The collision hull is built from the stock exterior itself: it may not leave that box by more than this.
COLLISION_MARGIN_M = 0.05


def weld_keys(positions, precision=1e-6):
    """One id per welded vertex: UV and normal duplicates at one position share it."""
    key = np.round(np.asarray(positions, np.float64) / precision).astype(np.int64)
    _, inverse = np.unique(key, axis=0, return_inverse=True)
    return inverse.reshape(-1)


def islands(indices, positions):
    """Connected component of every triangle over welded vertices (union-find)."""
    tris = weld_keys(positions)[np.asarray(indices).reshape(-1, 3)]
    parent = np.arange(tris.max() + 1 if len(tris) else 0)

    def find(x):
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root
    for a, b, c in tris:
        ra, rb, rc = find(a), find(b), find(c)
        parent[rb] = ra
        parent[find(rc)] = ra
    return np.array([find(t[0]) for t in tris], dtype=np.int64)


def island_faults(reference, result, indices, limit_m):
    """{island id: reason} for the islands of `result` that left `reference` badly."""
    reference = np.asarray(reference, np.float64)
    result = np.asarray(result, np.float64)
    tris = np.asarray(indices).reshape(-1, 3)
    if not len(tris):
        return {}
    label = islands(tris, reference)
    faults = {}

    def mark(rows, reason):
        for island in np.unique(label[rows]):
            faults.setdefault(int(island), reason)
    finite = np.isfinite(result).all(axis=1)
    mark(~finite[tris].all(axis=1), "nonfinite vertex")
    moved = np.linalg.norm(np.nan_to_num(result - reference, nan=np.inf), axis=1)
    mark((moved[tris] > limit_m).any(axis=1), f"vertex moved over {limit_m * 1000:.2f} mm")
    a, b = reference[tris], np.nan_to_num(result[tris])
    na = np.cross(a[:, 1] - a[:, 0], a[:, 2] - a[:, 0])
    nb = np.cross(b[:, 1] - b[:, 0], b[:, 2] - b[:, 0])
    size = np.linalg.norm(na, axis=1)
    mark((size > 1e-12) & (np.einsum("nc,nc->n", na, nb) <= 0), "face flipped")
    for e in range(3):
        before = np.linalg.norm(a[:, (e + 1) % 3] - a[:, e], axis=1)
        after = np.linalg.norm(b[:, (e + 1) % 3] - b[:, e], axis=1)
        mark((after > before * STRETCH_RATIO) & (after - before > STRETCH_MIN_M), "edge stretched")
    return faults


def revert_islands(fallback, result, indices, faults, positions=None):
    """`result` with every vertex of the faulted islands taken from `fallback` (islands over `positions`)."""
    if not faults:
        return result
    tris = np.asarray(indices).reshape(-1, 3)
    label = islands(tris, fallback if positions is None else positions)
    out = np.array(result, copy=True)
    rows = np.isin(label, list(faults))
    vertices = np.unique(tris[rows])
    out[vertices] = np.asarray(fallback)[vertices]
    return out


def extent(arrays):
    arrays = [np.asarray(a, np.float64).reshape(-1, 3) for a in arrays if len(a)]
    if not arrays:
        raise ValueError("No geometry to bound")
    return np.min([a.min(0) for a in arrays], axis=0), np.max([a.max(0) for a in arrays], axis=0)


def scene_extent_faults(reference_box, named_arrays, margin=SCENE_MARGIN_M):
    """Names of the arrays with a nonfinite vertex or one more than `margin` out of `reference_box`."""
    low, high = np.asarray(reference_box[0]) - margin, np.asarray(reference_box[1]) + margin
    faults = []
    for name, array in named_arrays:
        p = np.asarray(array, np.float64).reshape(-1, 3)
        if not len(p):
            continue
        if not np.isfinite(p).all():
            faults.append(f"{name}: nonfinite vertex")
        elif (p < low).any() or (p > high).any():
            faults.append(f"{name}: {np.round(p.min(0), 3).tolist()}..{np.round(p.max(0), 3).tolist()} "
                          f"outside {np.round(low, 3).tolist()}..{np.round(high, 3).tolist()}")
    return faults
