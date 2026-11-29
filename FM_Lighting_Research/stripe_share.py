"""Share of each body draw's triangles over opaque atlas texels (the atlas_stripe_overlays test), per component/LOD.
usage (PYTHONPATH=.): stripe_share.py <ir dir>"""

import json
import sys
from pathlib import Path

import numpy as np

from expanded_garage import fh4
from expanded_garage.fh4_presentation import xds_codec

root = Path(sys.argv[1])
ir = json.loads((root / "vehicle.json").read_text(encoding="utf-8"))
alpha = {}
for suffix in ("/nodamage_lod0.xds", "/nodamage.xds"):
    w, h, rgba = xds_codec(None)[0](fh4.raw_member(root, ir, suffix))
    alpha[suffix] = np.frombuffer(bytes(rgba), np.uint8).reshape(h, w, 4)[..., 3]
geometry = json.loads((root / "geometry" / "geometry.json").read_text(encoding="utf-8")) if (root / "geometry" / "geometry.json").exists() else None
models = ir["sections"]["geometry"]["data"]["models"]
for source in models:
    if not source["role"].startswith("exterior") and source["role"] != "cockpit":
        continue
    for section, d in fh4.load_draws(root, source, source_game="fm4"):
        if d.source_material.casefold() not in ("body", "body_2", "liverybadge") or d.lod > 1:
            continue
        a = alpha["/nodamage_lod0.xds" if d.lod == 0 else "/nodamage.xds"]
        h, w = a.shape
        uv = (d.uv1 if sys.argv[2:] == ["uv1"] else d.uv0)[d.indices] % 1
        if sys.argv[2:] == ["flip"]:
            uv = uv * [1, -1] + [0, 1]
        s = a[np.clip((uv[..., 1] * h).astype(int), 0, h - 1), np.clip((uv[..., 0] * w).astype(int), 0, w - 1)]
        print(f"{source['role']:10s} {section:22s} lod{d.lod} {d.source_material:12s} tris {len(d.indices):6d} "
              f"share {float((s > 16).any(axis=1).mean()):.3f}")
