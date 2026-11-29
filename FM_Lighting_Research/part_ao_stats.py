"""Per model/material AO as the shader reads it (TEXCOORD2 through the model's AO path, LOD0, vertex-weighted):
R8 p10/p50/p90 for every model whose path matches a filter. Works on native and converted archives.
usage (PYTHONPATH=.;FM_Lighting_Research;tools): part_ao_stats.py <zip> <regex on model path>"""

import re
import struct
import sys
from zipfile import ZipFile

import numpy as np

import vertex_ao_probe as V
from audit_ao import ao_image
from audit_sky_artifacts import sample
from fh4_carbin import Reader


def read(path, pattern):
    with ZipFile(path) as z:
        bundle = {n.lower(): z.read(n) for n in z.namelist()}
    carbin = next(v for n, v in bundle.items() if n.endswith(".carbin") and "cockpit" not in n)
    refs = {}
    for ref in Reader(carbin).scene()["ao_references"]:
        model = ref["model"].lower().replace("\\", "/")
        model = "scene/" + model.split("/scene/", 1)[-1]
        p = ref["path"].lower().replace("\\", "/") if ref["path"] else ""
        if p:
            p = "/".join(p.split("/")[4:])   # strip game:/media/cars/<alias>/
        refs.setdefault(model, p)
    rows = []
    for model, aop in sorted(refs.items()):
        if not re.search(pattern, model) or model not in bundle:
            continue
        image = ao_image(bundle[aop]) if aop and aop in bundle and "ramp" not in aop else None
        raw = bundle[model]
        per = {}
        for m in V.meshes(raw, np.eye(4)):
            if m.lod != 0 or m.glass:
                continue
            _, start, stride = m.tc2
            u = np.array([struct.unpack_from("<HH", raw, start + int(v) * stride) for v in m.vertices], float) / 65535
            t = struct.unpack_from("<4f", raw, m.transform_at)
            uv = np.column_stack((u[:, 0] * t[1] + t[0], u[:, 1] * t[3] + t[2]))
            if "ramp" in aop:
                r8 = uv[:, 0] * 256 - 0.5
            elif image is not None:
                r8 = sample(image, uv)
            else:
                r8 = np.full(len(uv), 255.0)
            per.setdefault(m.material, []).append(r8)
        for mat, vals in per.items():
            v = np.concatenate(vals)
            rows.append((model, mat, len(v), np.percentile(v, [10, 50, 90]).round(0).tolist(), aop.split("/")[-1]))
    return rows


if __name__ == "__main__":
    for model, mat, n, pct, aop in read(sys.argv[1], sys.argv[2]):
        print(f"{model.split('/scene/')[-1][-48:]:48s} {mat[:26]:26s} n{n:6d} {pct} {aop}")
