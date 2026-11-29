"""Mirror the cabin light of an installed right-hand-drive port across its interior model (the converter fix in
fh4.light_rig for archives built before it): x -> low + high - x, quaternion (x, -y, -z, w).
usage (PYTHONPATH=.): mirror_cabin_light.py <zip in> <zip out>"""

import struct
import sys
from zipfile import ZipFile

from expanded_garage import fh4_archive
from expanded_garage.fh4 import modelbin_box
from expanded_garage.research.extract_light_rig import read_lights

with ZipFile(sys.argv[1]) as z:
    bundle = {n: z.read(n) for n in z.namelist()}
low = {n.lower(): n for n in bundle}
name = low["lights.bin"]
data = bytearray(bundle[name])
models, lights = read_lights(bytes(data), allow_overrides=True)
# Re-walk to find each light record's offset.
at = 12
for path, _ in models:
    at += 4 + len(path) + 2
at += 4
for light in lights:
    path = models[light["attachment"]][0]
    if "interior" in path.lower():
        member = low[path.lower().replace("\\", "/").split("/scene/", 1)[-1].join(("scene/", ""))]
        lo, hi = modelbin_box(bundle[member])
        for base in (at + 12, at + 44):
            x, y, z, w = struct.unpack_from("<4f", data, base)
            struct.pack_into("<f", data, base, lo[0] + hi[0] - x)
            qx, qy, qz, qw = struct.unpack_from("<4f", data, base + 16)
            struct.pack_into("<4f", data, base + 16, qx, -qy, -qz, qw)
        print(path, "x", round(x, 3), "->", round(lo[0] + hi[0] - x, 3))
    at += 12 + 64
bundle[name] = bytes(data)
payload, directory = fh4_archive.pack(bundle)
assert fh4_archive.verify(payload) == directory
open(sys.argv[2], "wb").write(payload)
