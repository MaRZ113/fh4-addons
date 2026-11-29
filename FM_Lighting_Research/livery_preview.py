"""Paint the FM4 body draws by the atlas through a UV channel (alpha over white) and draw top and left views.
usage (PYTHONPATH=.): livery_preview.py <ir dir> <uv0|uv1> <out.png>"""

import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from expanded_garage import fh4
from expanded_garage.fh4_presentation import xds_codec

root, channel, out = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
ir = json.loads((root / "vehicle.json").read_text(encoding="utf-8"))
w, h, rgba = xds_codec(None)[0](fh4.raw_member(root, ir, "/nodamage_lod0.xds"))
atlas = np.frombuffer(bytes(rgba), np.uint8).reshape(h, w, 4).astype(float)
tris = []
for source in ir["sections"]["geometry"]["data"]["models"]:
    if source["role"] not in ("exterior-near", "cockpit"):
        continue
    for section, d in fh4.load_draws(root, source, source_game="fm4"):
        if d.lod != 0 or d.source_material.casefold() not in ("body", "body_2", "liverybadge"):
            continue
        if source["role"] == "cockpit" and not section.casefold().startswith(("hood", "mirror", "a_pillar")):
            continue
        uv = getattr(d, channel)[d.indices].mean(axis=1) % 1
        c = atlas[np.clip((uv[:, 1] * h).astype(int), 0, h - 1), np.clip((uv[:, 0] * w).astype(int), 0, w - 1)]
        a = c[:, 3:4] / 255 if "RGBONLY" not in __import__("os").environ else np.ones((len(c), 1))
        col = c[:, :3] * a + 235 * (1 - a)
        if d.source_material.casefold() == "liverybadge":
            col = c[:, :3]
        p = d.positions[d.indices]
        for t, cc in zip(p, col):
            tris.append((t, tuple(int(x) for x in cc), d.source_material.casefold() == "liverybadge"))
S = 220
img = Image.new("RGB", (2 * S * 5 + 40, S * 3), (40, 40, 40))
dr = ImageDraw.Draw(img)
for view, (ox, ax, ay, depth, sign) in enumerate([(20, 2, 0, 1, 1), (S * 5 + 20, 2, 1, 0, -1)]):
    order = sorted(tris, key=lambda t: sign * t[0][:, depth].mean())
    for t, col, badge in order:
        pts = [(ox + (S * 2.5) + v[ax] * S, S * 1.5 - (v[ay] * S if view else -v[ay] * S) * (1 if view else 1)) for v in t]
        dr.polygon(pts, fill=col)
img.save(out)
print(len(tris), "triangles ->", out)
