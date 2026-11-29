"""Which shared materials native cars use on their digital display meshes, and which XAML bindings they use.
usage (PYTHONPATH=.;FM_Lighting_Research;tools): digital_dash_survey.py [car ...]"""

import re
import sys
from collections import Counter
from zipfile import ZipFile

from fh4_modelbin_geometry import maps

HOST = "C:/Forza_Research/game/ForzaHorizon4/media/cars/"
cars = sys.argv[1:] or ["ACU_RSXTypeS_02", "BMW_M3GTR_05", "TOY_Supra_98", "NIS_GTR_17", "POR_918_14"]
for car in cars:
    try:
        z = ZipFile(HOST + car + ".zip")
    except FileNotFoundError:
        print(car, "missing")
        continue
    mats = Counter()
    for name in z.namelist():
        if not name.lower().endswith(".modelbin") or "/interior/" not in name.lower().replace("\\", "/"):
            continue
        raw = z.read(name)
        items = maps(raw)[0]
        for item in items:
            if item["tag"] != "MatI":
                continue
            blob = raw[item["offset"]:item["offset"] + item["size"]]
            for m in re.findall(rb"[A-Za-z0-9_\\/]+\.materialbin", blob):
                low = m.decode().lower()
                if any(k in low for k in ("digit", "gauge", "screen", "display", "lcd", "ui")):
                    mats[(name.rsplit("/", 1)[-1], low.split("\\")[-1].split("/")[-1])] += 1
    xaml = [n for n in z.namelist() if n.lower().endswith(".xaml")]
    binds = Counter()
    for n in xaml:
        binds.update(re.findall(r"\{Binding (\w+)", z.read(n).decode("utf-8", "replace")))
    print("==", car, "xaml", xaml)
    print("   bindings", dict(binds))
    for (model, mat), c in sorted(mats.items()):
        print("  ", model, mat, c)
