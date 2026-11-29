"""Dump an FM4 car atlas (.xds raw member of an IR) as RGB and alpha PNGs.
usage (PYTHONPATH=.): dump_atlas.py <ir dir> <suffix e.g. /nodamage_lod0.xds> <out prefix>"""

import sys
from pathlib import Path

import numpy as np
from PIL import Image

from expanded_garage.fh4 import raw_member
from expanded_garage.fh4_presentation import xds_codec
import json
read_json = lambda p: json.loads(Path(p).read_text(encoding="utf-8"))

root = Path(sys.argv[1])
ir = read_json(root / "vehicle.json")
data = raw_member(root, ir, sys.argv[2])
width, height, rgba = xds_codec(None)[0](data)
a = np.frombuffer(bytes(rgba), np.uint8).reshape(height, width, 4)
Image.fromarray(a[..., :3]).save(sys.argv[3] + "_rgb.png")
Image.fromarray(a[..., 3]).save(sys.argv[3] + "_alpha.png")
print(width, height, "alpha>16 share", float((a[..., 3] > 16).mean()))
