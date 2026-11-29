"""UV0/UV1 ranges of FM4 body draws (LOD0) of an IR.
usage (PYTHONPATH=.): uv_range.py <ir dir>"""
import json, sys
from pathlib import Path
import numpy as np
from expanded_garage import fh4
root = Path(sys.argv[1])
ir = json.loads((root / "vehicle.json").read_text(encoding="utf-8"))
for source in ir["sections"]["geometry"]["data"]["models"]:
    if source["role"] != "exterior-near":
        continue
    for section, d in fh4.load_draws(root, source, source_game="fm4"):
        if d.lod == 0 and d.source_material.casefold() in ("body", "liverybadge"):
            print(section, d.source_material, "uv0", d.uv0.min(0).round(3), d.uv0.max(0).round(3), "uv1", d.uv1.min(0).round(2), d.uv1.max(0).round(2))
