"""Distance of livery shell vertices from the part they cover (LOD0): native race cars push the shell out
(or not); ours copy the body triangles. usage (PYTHONPATH=tools): livery_offset.py <zip> <part> <livery> ..."""

import struct
import sys
from zipfile import ZipFile

import numpy as np

from fh4_modelbin_geometry import buffer_info, components, layout_elements, maps, mesh_info


def positions(data, lod=1):
    items, materials, streams, indices, layouts = maps(data)
    out = []
    for blob in items:
        if blob["tag"] != "Mesh":
            continue
        mesh = mesh_info(data, blob, materials, indices)
        if not mesh["lod"] & lod or mesh["material"] is None:
            continue
        start, width, count = mesh["start"], mesh["index_bytes"], mesh["indices"]
        index = sorted(set(struct.unpack_from(f"<{count}{'I' if width == 4 else 'H'}", data, start)))
        base = mesh["offset"]
        layout, usage = struct.unpack_from("<ii", data, base + 55)
        bindings = {}
        for i in range(usage):
            buffer, slot, stride, offset = struct.unpack_from("<iIII", data, base + 63 + 16 * i)
            bindings[slot] = (buffer, stride, offset)
        scale = struct.unpack_from("<4f", data, base + mesh["size"] - 32)
        translate = struct.unpack_from("<4f", data, base + mesh["size"] - 16)
        for name, semantic, slot, fmt, element in layout_elements(data, layouts[layout]):
            if name != "POSITION":
                continue
            stream, stride, shift = bindings[slot]
            stream_start, _, _ = buffer_info(data, streams[stream & 0xffffffff])
            for v in index:
                d = components(data, stream_start + shift + (mesh["base_vertex"] + v) * stride + element, fmt)
                out.append([d[i] * scale[i] + translate[i] for i in range(3)])
    return np.array(out)


def nearest(a, b):
    best = np.full(len(a), np.inf)
    for i in range(0, len(b), 2000):
        chunk = b[i:i + 2000]
        best = np.minimum(best, np.sqrt(((a[:, None, :] - chunk[None]) ** 2).sum(-1)).min(1))
    return best


args = sys.argv[1:]
for path, part, livery in zip(args[::3], args[1::3], args[2::3]):
    z = ZipFile(path)
    pick = lambda leaf: next(n for n in z.namelist() if n.lower().endswith(leaf.lower()))
    lod = 1
    l = positions(z.read(pick(livery)), lod)
    if not len(l):
        lod = 4
        l = positions(z.read(pick(livery)), lod)
    p = positions(z.read(pick(part)), lod)
    d = nearest(l[:: max(1, len(l) // 3000)], p) * 1000
    print(path.rsplit("/", 1)[-1], livery, "lodbit", lod, "verts", len(l), "mm to part: median %.2f p10 %.2f p90 %.2f zero %.0f%%"
          % (np.median(d), np.percentile(d, 10), np.percentile(d, 90), 100 * (d < 0.05).mean()))
