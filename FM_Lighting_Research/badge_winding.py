"""Per-mesh side, winding and AO ramp value of decal meshes (material name filter) in a converted car zip.
usage (PYTHONPATH=.;FM_Lighting_Research;tools): badge_winding.py <zip> <material substring> [...]"""

import struct
import sys
from zipfile import ZipFile

import numpy as np

from fh4_modelbin_geometry import buffer_info, layout_elements, maps, stock_geometry

path, subs = sys.argv[1], [s.lower() for s in sys.argv[2:]]
z = ZipFile(path)
for member in [n for n in z.namelist() if n.lower().endswith(".modelbin")]:
    raw = z.read(member)
    try:
        geo = stock_geometry(raw)
        items, materials, streams, indices, layouts = maps(raw)
    except Exception:
        continue
    blobs_ = [b for b in items if b["tag"] == "Mesh"]
    for mesh, blob in zip(geo["meshes"], blobs_):
        mat = (mesh.get("material") or "")
        if not any(s in mat.lower() for s in subs) or "winding" not in mesh:
            continue
        # TEXCOORD2 U (AO ramp) mean
        base = blob["offset"]
        layout, count = struct.unpack_from("<ii", raw, base + 55)
        bind = {}
        for i in range(count):
            buffer, slot, stride, offset = struct.unpack_from("<iIII", raw, base + 63 + 16 * i)
            start, _, _ = buffer_info(raw, streams[buffer & 0xffffffff])
            bind[slot] = start + offset, stride
        t = struct.unpack_from("<20f", raw, base + blob["size"] - 112)
        idx = np.frombuffer(raw, "<u4" if mesh["index_bytes"] == 4 else "<u2", mesh["indices"], mesh["start"])
        verts = np.unique(idx).astype(np.int64) + mesh["base_vertex"]
        ao, px = None, None
        for name, semantic, slot, fmt, element in layout_elements(raw, layouts[layout]):
            if name == "POSITION" and slot in bind:
                at, stride = bind[slot]
                sc = struct.unpack_from("<4f", raw, base + blob["size"] - 32)[0]
                tr = struct.unpack_from("<4f", raw, base + blob["size"] - 16)[0]
                px = np.array([struct.unpack_from("<h", raw, at + element + int(v) * stride)[0] for v in verts]) / 32767 * sc + tr
            if name == "TEXCOORD" and semantic == 2 and slot in bind:
                at, stride = bind[slot]
                u = np.array([struct.unpack_from("<H", raw, at + element + int(v) * stride)[0] for v in verts]) / 65535
                ao = u * t[9] + t[8]
        x = mesh["position_bounds"][0]
        print(f"{member.rsplit('/',1)[-1]:28s} {mat:22s} lod {mesh['lod']:3d} x {x[0]:+.2f}..{x[1]:+.2f} {mesh['winding']} "
              f"ao {None if ao is None else (round(float(ao.min()*255)), round(float(ao.mean()*255)), round(float(ao.max()*255)))}"
              + ("" if ao is None or px is None or not (px.min() < -0.05 and px.max() > 0.05) else
                 f" left {round(float(ao[px < 0].mean()*255))} right {round(float(ao[px > 0].mean()*255))}"))
