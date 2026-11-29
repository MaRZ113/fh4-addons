"""Compare the carpaint_livery MatI blocks of a native race car and a converted one: blob tags, sizes, references.
usage (PYTHONPATH=.;FM_Lighting_Research;tools): livery_mati_compare.py <zip> <model substring> [...]"""

import re
import sys
from zipfile import ZipFile

from fh4_modelbin_geometry import blobs, maps

args = sys.argv[1:]
for path, leaf in zip(args[::2], args[1::2]):
    z = ZipFile(path)
    for member in [n for n in z.namelist() if leaf.lower() in n.lower() and n.lower().endswith(".modelbin")]:
        raw = z.read(member)
        try:
            items = maps(raw)[0]
        except ValueError:
            continue
        print("==", path.rsplit("/", 1)[-1], member)
        for item in items:
            if item["tag"] != "MatI":
                continue
            inner = raw[item["offset"]:item["offset"] + item["size"]]
            if b"livery" not in inner.lower():
                continue
            print("  MatI", item.get("name"), "size", item["size"], "version", item.get("version"))
            for b in blobs(inner):
                print("    blob", b["tag"], b.get("version"), b["size"])
            print("    refs", sorted(set(m.decode() for m in re.findall(rb"[A-Za-z0-9_\\/.:-]+\.(?:swatchbin|materialbin)", inner))))
            print("    head", inner[:48].hex())
        for item in items:
            if item["tag"] in ("Mesh",):
                pass
        print("   tags", sorted(set(i["tag"] for i in items)))
