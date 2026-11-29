"""UV ranges of every TEXCOORD channel for meshes whose material name contains a substring.
usage (PYTHONPATH=.;FM_Lighting_Research;tools): mesh_uv_dump.py <zip> <model substring> <material substring>"""

import struct
import sys
from zipfile import ZipFile

import numpy as np

from fh4_modelbin_geometry import buffer_info, layout_elements, maps, mesh_info

path, leaf, matsub = sys.argv[1:4]
z = ZipFile(path)
for member in [n for n in z.namelist() if leaf.lower() in n.lower() and n.lower().endswith(".modelbin")]:
    raw = z.read(member)
    try:
        items, materials, streams, indices, layouts = maps(raw)
    except ValueError:
        continue
    for blob in items:
        if blob["tag"] != "Mesh":
            continue
        try:
            info = mesh_info(raw, blob, materials, indices)
        except ValueError:
            continue
        if not info["material"] or matsub.lower() not in info["material"].lower():
            continue
        base = info["offset"]
        layout, count = struct.unpack_from("<ii", raw, base + 55)
        bindings = {}
        for i in range(count):
            buffer, slot, stride, offset = struct.unpack_from("<iIII", raw, base + 63 + 16 * i)
            start, _, _ = buffer_info(raw, streams[buffer & 0xffffffff])
            bindings[slot] = start + offset, stride
        idx = np.frombuffer(raw, "<u4" if info["index_bytes"] == 4 else "<u2", info["indices"], info["start"])
        verts = np.unique(idx).astype(np.int64) + info["base_vertex"]
        transforms = struct.unpack_from("<20f", raw, base + info["size"] - 112)  # 20 UV + scale + center
        print(member.rsplit("/", 1)[-1], info["material"], "lod", info["lod"], "verts", len(verts))
        for name, semantic, slot, fmt, element in layout_elements(raw, layouts[layout]):
            if name != "TEXCOORD" or slot not in bindings:
                continue
            at, stride = bindings[slot]
            uv = np.array([struct.unpack_from("<HH", raw, at + element + int(v) * stride) for v in verts], float) / 65535
            t = transforms[4 * semantic:4 * semantic + 4] if semantic < 5 else (0, 1, 0, 1)
            real = np.column_stack((uv[:, 0] * t[1] + t[0], uv[:, 1] * t[3] + t[2]))
            print(f"   TEXCOORD{semantic} fmt {fmt} u {real[:, 0].min():.3f}..{real[:, 0].max():.3f} "
                  f"v {real[:, 1].min():.3f}..{real[:, 1].max():.3f}")
