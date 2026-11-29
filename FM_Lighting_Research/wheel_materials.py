"""Wheel model MatI names, library members and MTPR scalars/colours of converted cars.
usage (PYTHONPATH=.;FM_Lighting_Research;tools): wheel_materials.py <zip> ..."""

import re
import sys
from zipfile import ZipFile

from expanded_garage import fh4_mtpr
from fh4_modelbin_geometry import blobs, maps

for path in sys.argv[1:]:
    z = ZipFile(path)
    member = next(n for n in z.namelist() if re.search(r"wheellf\.modelbin$", n.lower()))
    raw = z.read(member)
    print("##", path.rsplit("/", 1)[-1], member)
    for it in maps(raw)[0]:
        if it["tag"] != "MatI":
            continue
        inner = raw[it["offset"]:it["offset"] + it["size"]]
        refs = sorted(set(m.decode().rsplit("\\", 1)[-1][:60] for m in re.findall(rb"[A-Za-z0-9_\/.:-]+\.(?:swatchbin|materialbin)", inner)))
        print("  ", it.get("name"), refs)
        for b in blobs(inner):
            if b["tag"] == "MTPR":
                vals = fh4_mtpr.values(inner[b["offset"]:b["offset"] + b["size"]], tuple(b["version"]))
                print("      ", {f"{k:08x}": (tuple(round(x, 3) for x in v) if isinstance(v, tuple) else round(v, 3)) for k, v in vals.items()})
