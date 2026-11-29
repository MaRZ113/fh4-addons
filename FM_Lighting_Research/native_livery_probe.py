"""How a native FH4 race car binds its factory livery: per model/mesh material name and shared material, MTPR
values and texture records of every carpaint_livery MatI, and which TEXCOORD the livery meshes span.
usage (PYTHONPATH=.;FM_Lighting_Research;tools): native_livery_probe.py <car>"""

import sys
from collections import Counter
from zipfile import ZipFile

from expanded_garage import fh4_mtpr
from fh4_modelbin_geometry import blobs, maps

car = sys.argv[1]
z = ZipFile(f"C:/Forza_Research/game/ForzaHorizon4/media/cars/{car}.zip")
uses = Counter()
shown = 0
for name in z.namelist():
    low = name.lower()
    if not low.endswith(".modelbin") or "/exterior/" not in low:
        continue
    raw = z.read(name)
    items = maps(raw)[0]
    for item in items:
        if item["tag"] != "MatI":
            continue
        inner = raw[item["offset"]:item["offset"] + item["size"]]
        lowi = inner.lower()
        if b"carpaint_livery" not in lowi and b"carpaint.materialbin" not in lowi:
            continue
        kind = "livery" if b"carpaint_livery" in lowi else "carpaint"
        uses[(kind, item.get("name", "?"))] += 1
        if kind == "livery" and shown < 2:
            shown += 1
            print("==", name.rsplit("/", 1)[-1], item.get("name"))
            for b in blobs(inner):
                if b["tag"] == "MTPR":
                    block = inner[b["offset"]:b["offset"] + b["size"]]
                    try:
                        for k, v in fh4_mtpr.values(block, tuple(b["version"])).items():
                            print("   ", k, v)
                    except Exception as e:  # noqa
                        print("    MTPR parse", e)
            import re
            print("   refs", sorted(set(m.decode() for m in re.findall(rb"[A-Za-z0-9_\\/.:-]+\.(?:swatchbin|materialbin)", inner))))
for k, v in sorted(uses.items()):
    print(k, v)
