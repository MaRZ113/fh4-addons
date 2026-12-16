"""Check geometric crossings between authored FM4 lamp layers."""

from dataclasses import replace
import re

import numpy as np


AMBER = "detail_glass_amber"
REFLECTOR = "textured_reflector"


def _cuts(left, right):
    """Whether an edge of each `left` triangle crosses the interior of the paired `right` triangle."""
    origin = right[:, 0]
    ab, ac = right[:, 1] - origin, right[:, 2] - origin
    hit = np.zeros(len(left), dtype=bool)
    for edge in range(3):
        start = left[:, edge]
        direction = left[:, (edge + 1) % 3] - start
        cross = np.cross(direction, ac)
        determinant = np.sum(ab * cross, axis=1)
        valid = np.abs(determinant) > 1e-14
        scale = np.divide(1.0, determinant, out=np.zeros_like(determinant), where=valid)
        delta = start - origin
        u = np.sum(delta * cross, axis=1) * scale
        q = np.cross(delta, ab)
        v = np.sum(direction * q, axis=1) * scale
        t = np.sum(ac * q, axis=1) * scale
        margin = 1e-4
        hit |= valid & (t > margin) & (t < 1 - margin) & (u > margin) & (v > margin) & (u + v < 1 - margin)
    return hit


def paired_crossings(first, second):
    """Whether triangle first[k] crosses second[k], pair by pair (no cartesian product)."""
    if not len(first):
        return np.zeros(0, dtype=bool)
    return _cuts(first, second) | _cuts(second, first)


def crossings(first, second):
    """Indices of triangle pairs with an edge crossing the interior of the other face."""
    i, j = np.nonzero(np.all((first.min(1)[:, None] < second.max(1)) &
                             (first.max(1)[:, None] > second.min(1)), axis=2))
    hit = paired_crossings(first[i], second[j])
    return i[hit], j[hit]


def amber_clearance(lens, reflector, other_layers):
    """Find a small outward displacement with clearance from both the reflector and the cover."""
    triangles = lens.positions[lens.indices].astype(np.float64)
    backing = reflector.positions[reflector.indices].astype(np.float64)
    if not len(crossings(triangles, backing)[0]):
        return None
    normal = lens.normals.astype(np.float64).mean(axis=0)
    normal[1] = 0
    length = np.linalg.norm(normal)
    if length < .5:
        return None
    normal /= length
    others = [d.positions[d.indices].astype(np.float64) for d in other_layers]
    if any(len(crossings(triangles, other)[0]) for other in others):
        return None
    for distance in (.0005, .001, .0016, .002):
        if all(not len(crossings(triangles + normal * (distance + tolerance), other)[0])
               for other in (backing, *others) for tolerance in (-.00005, 0, .00005)):
            return normal * distance
    return None


def separate_rear_lamps(grouped):
    """Adjust a uniquely identified inner amber lens only if every neighbouring layer clears."""
    for component, draws in grouped.items():
        side = re.fullmatch(r"taillight([lr])", component.casefold())
        if not side:
            continue
        cover = next((ds for key, ds in grouped.items() if key.casefold() == f"glass{side[1]}tl"), ())
        for lod in {draw.lod for draw in draws}:
            nearby = [draw for draw in (*draws, *cover) if draw.lod == lod]
            amber = [draw for draw in draws if draw.lod == lod and draw.source_material.casefold() == AMBER]
            reflector = [draw for draw in draws if draw.lod == lod and draw.source_material.casefold() == REFLECTOR]
            if len(amber) != 1 or len(reflector) != 1 or not cover:
                continue
            lens, = amber
            backing, = reflector
            if not lens.transparent or backing.transparent or not lens.normals.size:
                continue
            delta = amber_clearance(lens, backing, [d for d in nearby if d is not lens and d is not backing])
            if delta is not None:
                draws[:] = [replace(lens, positions=(lens.positions + delta).astype(lens.positions.dtype))
                            if d is lens else d for d in draws]
