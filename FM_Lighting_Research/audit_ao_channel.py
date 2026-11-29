"""Fleet audit of the AO channel (TEXCOORD2 U through the ramp) per model/material at LOD0:
'white' = constant 255 (no AO), 'zero' = constant 0 (unwrap missing: corner texel), 'pane' = spans 8..247
(glass-layout planar coordinate, not AO). usage (PYTHONPATH=.;FM_Lighting_Research;tools): audit_ao_channel.py <zip>..."""

import struct
import sys
from zipfile import ZipFile

import numpy as np

from fh4_modelbin_geometry import buffer_info, layout_elements, maps, mesh_info

for path in sys.argv[1:]:
    z = ZipFile(path)
    print("##", path.rsplit("/", 1)[-1])
    for member in [n for n in z.namelist() if n.lower().endswith(".modelbin")]:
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
            except Exception:
                continue
            if not info["lod"] & 1 or info.get("material") is None:
                continue
            base = blob["offset"]
            layout, count = struct.unpack_from("<ii", raw, base + 55)
            bind = {}
            for i in range(count):
                buffer, slot, stride, offset = struct.unpack_from("<iIII", raw, base + 63 + 16 * i)
                start, _, _ = buffer_info(raw, streams[buffer & 0xffffffff])
                bind[slot] = start + offset, stride
            t = struct.unpack_from("<20f", raw, base + blob["size"] - 112)
            idx = np.frombuffer(raw, "<u4" if info["index_bytes"] == 4 else "<u2", info["indices"], info["start"])
            verts = np.unique(idx).astype(np.int64) + info["base_vertex"]
            for name, semantic, slot, fmt, element in layout_elements(raw, layouts[layout]):
                if name == "TEXCOORD" and semantic == 2 and slot in bind:
                    at, stride = bind[slot]
                    u = np.array([struct.unpack_from("<H", raw, at + element + int(v) * stride)[0] for v in verts]) / 65535
                    ao = (u * t[9] + t[8]) * 255
                    lo, mean, hi = ao.min(), ao.mean(), ao.max()
                    tag = ("white" if lo > 250 else "zero" if hi < 1 else "pane" if lo < 9 and hi > 246 else "")
                    if tag:
                        print(f"   {tag:5s} {member.split('/')[-2]+'/'+member.split('/')[-1]:40s} {info['material']:28s} verts {len(verts)}")
