"""Build the live dash page of an IR into a folder and compose a preview (base + mid-range step + text boxes).
usage (PYTHONPATH=.): live_dash_test.py <ir dir> <alias> <out dir>"""

import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from expanded_garage import fh4_live_dash as L

root, alias, out = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
ir = json.loads((root / "vehicle.json").read_text(encoding="utf-8"))
members, summary = L.build(root, ir, alias, 8000.0)
out.mkdir(parents=True, exist_ok=True)
print(json.dumps(summary, indent=1))
print({k: len(v) for k, v in members.items()})
for name, data in members.items():
    if name.endswith(".xaml"):
        (out / Path(name).name).write_bytes(data)
