"""Render an FM4 car's dash scene at a state to PNG (1280 wide).
usage (PYTHONPATH=.): dash_render.py <ir dir> <out.png> [mph rpm gear]"""

import json
import sys
import tempfile
from pathlib import Path

from expanded_garage import fh4_digital_dash as D

D._driversf()
from dsfforza.convert import dash_scene  # noqa: E402

root, out = Path(sys.argv[1]), sys.argv[2]
mph, rpm, gear = (float(sys.argv[3]), float(sys.argv[4]), sys.argv[5]) if len(sys.argv) > 5 else (88.0, 5500.0, "3")
ir = json.loads((root / "vehicle.json").read_text(encoding="utf-8"))
with tempfile.TemporaryDirectory() as tmp:
    for name, path in D.dash_files(root, ir).items():
        (Path(tmp) / name).write_bytes(path.read_bytes())
    dash = dash_scene.Dash(Path(tmp), D.dash_media())
    dash.apply_state(mph, rpm, gear, tach_max_default=8000.0)
    dash_scene.render(dash, width=1280).convert("RGB").save(out)
print(out)
