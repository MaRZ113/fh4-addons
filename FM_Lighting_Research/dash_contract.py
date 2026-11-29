"""Live elements of an FM4 car's digital dash scene: contract keys bound to elements, numbers, slides.
usage (PYTHONPATH=.): dash_contract.py <ir dir> [...]"""

import json
import sys
import tempfile
from pathlib import Path

from expanded_garage import fh4_digital_dash as D

D._driversf()
from dsfforza.convert import dash_scene  # noqa: E402

for arg in sys.argv[1:]:
    root = Path(arg)
    ir = json.loads((root / "vehicle.json").read_text(encoding="utf-8"))
    files = D.dash_files(root, ir)
    if not files:
        print(root.name, "no dash")
        continue
    with tempfile.TemporaryDirectory() as tmp:
        for name, path in files.items():
            (Path(tmp) / name).write_bytes(path.read_bytes())
        dash = dash_scene.Dash(Path(tmp), D.dash_media())
    print("==", root.name, dash.name)
    for key in dash_scene.F:
        e = dash.bound(key)
        v = dash.field(key)
        if e is not None:
            slides = [s["name"] for s in dash.slides.get(e, [])]
            print(f"   {key:24s} -> {dash.ename(e):28s} slides {slides} beh {dash.behaviours.get(e)}")
        elif v is not None:
            print(f"   {key:24s} = {dash.number(key)}")


def text_fonts(dash):
    """{key: (element, FM4 font, halign, size)} for bound text elements."""
    out = {}
    for key in dash_scene.F:
        e = dash.bound(key)
        if e is None or not key.startswith(("TEXT", "TRIP", "PLACE")):
            continue
        o = dash.objs.get(dash.E[e].id)
        p = o.props if o is not None else {}
        out[key] = (dash.ename(e), p.get("font"), p.get("halign"), p.get("size"))
    return out
