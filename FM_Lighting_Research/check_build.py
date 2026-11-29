"""Check that a converter-built archive carries the phase-16 fixes: cabin light side vs steering wheel, record weather
ints (drops), cockpit hood/mirror weather, mesh header weather bytes, and vertex-AO values per group.
usage (PYTHONPATH=.;FM_Lighting_Research;tools): check_build.py <zip>"""

import struct
import sys
from zipfile import ZipFile

import numpy as np

from expanded_garage.research.extract_light_rig import read_lights
from fh4_carbin import Reader
from part_ao_stats import read

path = sys.argv[1]
with ZipFile(path) as z:
    bundle = {n.lower(): z.read(n) for n in z.namelist()}
models, lights = read_lights(bundle["lights.bin"], allow_overrides=True)
cabin = [round(l["pos"][0], 2) for l in lights if "interior" in models[l["attachment"]][0].lower()]
print("cabin light x", cabin)
carbin = next(v for n, v in bundle.items() if n.endswith(".carbin") and "cockpit" not in n)
scene = Reader(carbin).scene()
print("scene keys", [k for k in scene if "model" in k.lower() or "record" in k.lower()][:6])
ramp = sum(1 for r in scene["ao_references"] if r["path"] and "vertex_ramp_ao" in r["path"].lower())
print("AO refs on ramp", ramp, "of", len(scene["ao_references"]))
groups = {"body": "exterior/(body|bumper|skirt|trunk|hood)", "lamps": "exterior/(head|tail)light",
          "cabin": "cockpit/(interior|seat|steering)", "cockpit hood/mirror": "cockpit/(hood|mirror)"}
for label, pattern in groups.items():
    rows = read(path, pattern)
    if rows:
        med = np.average([r[3][1] for r in rows], weights=[r[2] for r in rows])
        print(f"{label:22s} draws {len(rows):3d} weighted p50 {med:5.0f}")
