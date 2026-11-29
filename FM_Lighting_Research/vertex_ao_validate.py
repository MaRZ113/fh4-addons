"""Read back per-vertex AO (TEXCOORD2.U through the ramp) from a staged vertex_ao_probe archive and measure seams.

Seam pairs: vertices of two models within 18 mm with normal dot > 0.85 (same LOD). Short edges: < 18 mm inside a
model. usage (PYTHONPATH=.;FM_Lighting_Research;tools): vertex_ao_validate.py <staged zip> [<installed zip>]
"""

import struct
import sys
from zipfile import ZipFile

import numpy as np

import vertex_ao_probe as V

PAIRS = [("scene/exterior/body.modelbin", "scene/exterior/skirtla.modelbin"),
         ("scene/exterior/body.modelbin", "scene/exterior/skirtra.modelbin"),
         ("scene/exterior/body.modelbin", "scene/exterior/trunk.modelbin"),
         ("scene/exterior/trunk.modelbin", "scene/exterior/bumperra.modelbin"),
         ("scene/exterior/body.modelbin", "scene/exterior/bumperra.modelbin"),
         ("scene/exterior/body.modelbin", "scene/exterior/bumperfa.modelbin"),
         ("scene/exterior/body.modelbin", "scene/cockpit/hooda.modelbin"),
         ("scene/exterior/body.modelbin", "scene/exterior/hooda.modelbin")]


def load(path):
    with ZipFile(path) as z:
        bundle = {n.lower(): z.read(n) for n in z.namelist()}
    carbin = next(v for n, v in bundle.items() if n.endswith(".carbin") and "cockpit" not in n)
    skel = next(v for n, v in bundle.items() if n.endswith("_skeleton.modelbin"))
    worlds, names = V.skeleton_worlds(skel)
    place = V.records(carbin, dict(zip(names, worlds)))
    out = {}
    for member in {m for pair in PAIRS for m in pair}:
        if member not in bundle:
            continue
        found = [m for m in V.meshes(bundle[member], place[member]) if V.eligible_material(m.material)]
        for m in found:
            _, start, stride = m.tc2
            u = np.array([struct.unpack_from("<H", bundle[member], start + int(v) * stride)[0] for v in m.vertices])
            t = struct.unpack_from("<4f", bundle[member], m.transform_at)
            m.r8 = (u / 65535 * t[1] + t[0]) * 256 - 0.5
        out[member] = found
    return out


def lod_union(meshes, lod):
    sel = [m for m in meshes if m.lod == lod]
    if not sel:
        return None
    return (np.concatenate([m.positions for m in sel]), np.concatenate([m.normals for m in sel]),
            np.concatenate([m.r8 for m in sel]))


def seam(a, b):
    pa, na, va = a
    pb, nb, vb = b
    diffs = []
    for rows in np.array_split(np.arange(len(pb)), max(1, len(pb) // 256)):
        d = pb[rows, None] - pa[None]
        dist = np.einsum("ijk,ijk->ij", d, d)
        dist[(nb[rows] @ na.T) < .85] = np.inf
        hit = np.argmin(dist, 1)
        keep = dist[np.arange(len(rows)), hit] < .018 ** 2
        diffs.extend(va[hit[keep]] - vb[rows[keep]])
    return np.array(diffs)


def short_steps(meshes):
    steps = []
    for m in meshes:
        e = np.concatenate([m.indices[:, [0, 1]], m.indices[:, [1, 2]], m.indices[:, [2, 0]]])
        e = np.unique(np.sort(e, 1), axis=0)
        short = np.linalg.norm(m.positions[e[:, 0]] - m.positions[e[:, 1]], axis=1) < .018
        steps.extend(np.abs(m.r8[e[short, 0]] - m.r8[e[short, 1]]))
    return np.array(steps)


staged = load(sys.argv[1])
for a, b in PAIRS:
    if a not in staged or b not in staged:
        continue
    for lod in (0, 1, 2):
        A, B = lod_union(staged[a], lod), lod_union(staged[b], lod)
        if A is None or B is None:
            continue
        d = seam(A, B)
        if len(d):
            print(f"{a.split('/')[-1]:14s}-{b.split('/', 1)[-1]:28s} lod{lod} pairs {len(d):4d} "
                  f"step p10/50/90 {np.percentile(d, [10, 50, 90]).round(1)}")
for member, meshes in sorted(staged.items()):
    s = short_steps([m for m in meshes if m.lod == 0]) if any(m.lod == 0 for m in meshes) else np.array([])
    paint = np.concatenate([m.r8 for m in meshes if m.material in ("body", "body_2", "paint")] or [np.zeros(0)])
    line = f"{member:36s}"
    if len(paint):
        line += f" paint r8 p10/50/90 {np.percentile(paint, [10, 50, 90]).round(0)}"
    if len(s):
        line += f" lod0 short-edge steps p95 {np.percentile(s, 95):.1f} >16: {int((s > 16).sum())}/{len(s)}"
    print(line)
