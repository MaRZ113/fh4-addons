"""Blotchiness on the flat door/side band: R8 spread of LOD0 body paint vertices facing sideways (|n_x| > 0.9) at
0.35-0.85 m above the ground, 0.5 m either side of the B-pillar region, binned in 10 cm squares (mean |cell - band
median|), for one or more staged archives (plus native ACU for reference with --native).
usage (PYTHONPATH=.;FM_Lighting_Research;tools;<scratch>): vertex_ao_blotch.py <zip> [<zip> ...]"""

import struct
import sys
from zipfile import ZipFile

import numpy as np

import vertex_ao_probe as V

GROUND = -0.115


def band(points, normals, r8, ground):
    h = points[:, 1] - ground
    sel = (np.abs(normals[:, 0]) > 0.9) & (h > 0.35) & (h < 0.85) & (np.abs(points[:, 2]) < 0.9)
    p, v = points[sel], r8[sel]
    if not len(v):
        return None
    key = np.floor(p[:, [1, 2]] / 0.10).astype(int) + 1000 * (p[:, 0] > 0)[:, None]
    _, inv = np.unique(key, axis=0, return_inverse=True)
    cell = np.bincount(inv, v) / np.bincount(inv)
    return dict(n=len(v), median=float(np.median(v)), p10_p90=np.percentile(v, [10, 90]).round(0).tolist(),
                cell_dev=float(np.mean(np.abs(cell - np.median(cell)))))


for path in sys.argv[1:]:
    with ZipFile(path) as z:
        bundle = {n.lower(): z.read(n) for n in z.namelist()}
    carbin = next(v for n, v in bundle.items() if n.endswith(".carbin") and "cockpit" not in n)
    skel = next(v for n, v in bundle.items() if n.endswith("_skeleton.modelbin"))
    worlds, names = V.skeleton_worlds(skel)
    place = V.records(carbin, dict(zip(names, worlds)))
    member = "scene/exterior/body.modelbin"
    P, N, R = [], [], []
    for m in V.meshes(bundle[member], place[member]):
        if m.lod != 0 or m.material != "body":
            continue
        _, start, stride = m.tc2
        u = np.array([struct.unpack_from("<H", bundle[member], start + int(v) * stride)[0] for v in m.vertices]) / 65535
        t = struct.unpack_from("<4f", bundle[member], m.transform_at)
        P.append(m.positions)
        N.append(m.normals)
        R.append((u * t[1] + t[0]) * 256 - .5)
    print(path.split("work/")[-1], band(np.concatenate(P), np.concatenate(N), np.concatenate(R), GROUND))
