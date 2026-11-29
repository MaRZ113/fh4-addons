"""Find coincident triangles of different draws (z-fighting candidates) in the LOD0 exterior of an installed/staged
car whose TEXCOORD2 shading differs: per triangle centroid (1.5 mm cells, parallel facing), compare the R8 each draw
reads (vertex-AO ramp value, or its own AO map sampled at TEXCOORD2, or 255 without a map).
usage (PYTHONPATH=.;FM_Lighting_Research;tools): vertex_ao_overlap.py <zip>"""

import struct
import sys
from collections import defaultdict
from zipfile import ZipFile

import numpy as np

import vertex_ao_probe as V
from audit_ao import ao_image
from audit_sky_artifacts import sample
from fh4_carbin import Reader

with ZipFile(sys.argv[1]) as z:
    bundle = {n.lower(): z.read(n) for n in z.namelist()}
carbin = next(v for n, v in bundle.items() if n.endswith(".carbin") and "cockpit" not in n)
skel = next(v for n, v in bundle.items() if n.endswith("_skeleton.modelbin"))
worlds, names = V.skeleton_worlds(skel)
place = V.records(carbin, dict(zip(names, worlds)))
ao_path = {}
for ref in Reader(carbin).scene()["ao_references"]:
    member = ref["model"].split("\\", 4)[-1].replace("\\", "/").casefold()
    path = ref["path"].lower().replace("\\", "/").split(f"media/cars/{V.ALIAS.lower()}/", 1)[-1] if ref["path"] else ""
    ao_path.setdefault(member, path)
cells = defaultdict(list)
for member, xf in place.items():
    side = member.split("/")[1] if "/" in member else ""
    if side not in ("exterior", "cockpit") or member not in bundle:
        continue
    raw = bundle[member]
    path = ao_path.get(member, "")
    image = ao_image(bundle[path]) if path and path in bundle and "ramp" not in path else None
    for m in V.meshes(raw, xf):
        if m.lod != 0:
            continue
        _, start, stride = m.tc2
        u = np.array([struct.unpack_from("<HH", raw, start + int(v) * stride) for v in m.vertices], float) / 65535
        t = struct.unpack_from("<4f", raw, m.transform_at)
        uv = np.column_stack((u[:, 0] * t[1] + t[0], u[:, 1] * t[3] + t[2]))
        if "ramp" in path:
            r8 = uv[:, 0] * 256 - 0.5
        elif image is not None:
            r8 = sample(image, uv)
        else:
            r8 = np.full(len(uv), 255.0)
        tri = m.indices
        c = m.positions[tri].mean(1)
        n = np.cross(m.positions[tri[:, 1]] - m.positions[tri[:, 0]], m.positions[tri[:, 2]] - m.positions[tri[:, 0]])
        area = np.linalg.norm(n, axis=1)
        ok = area > 1e-8
        n = n[ok] / area[ok, None]
        val = r8[tri[ok]].mean(1)
        for ci, ni, vi in zip(np.floor(c[ok] / 0.0015).astype(int), n, val):
            cells[tuple(ci)].append((member.split("/", 1)[1], m.material, ni, vi, m.glass))
hits = defaultdict(list)
for key, items in cells.items():
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            a, b = items[i], items[j]
            if (a[0], a[1]) == (b[0], b[1]) or abs(float(a[2] @ b[2])) < 0.98 or a[4] or b[4]:
                continue
            hits[tuple(sorted([(a[0], a[1]), (b[0], b[1])]))].append(abs(a[3] - b[3]))
for pair, diffs in sorted(hits.items(), key=lambda kv: -np.median(kv[1]) * len(kv[1])):
    d = np.array(diffs)
    if len(d) >= 3:
        print(f"{pair[0]} vs {pair[1]}: coincident {len(d)}  |dR8| p50 {np.median(d):.0f} p90 {np.percentile(d, 90):.0f}")
