"""Livery-related members and material/texture references of car archives (factory race livery study).
usage: livery_survey.py <zip> [<zip> ...]"""

import re
import sys
from collections import Counter
from zipfile import ZipFile

KEYS = ("livery", "decal", "carpaint", "sticker", "race", "sponsor", "number")
for path in sys.argv[1:]:
    z = ZipFile(path)
    names = z.namelist()
    tex = [n for n in names if n.lower().startswith("textures") and "/ao/" not in n.lower()]
    print("==", path.rsplit("/", 1)[-1], "members", len(names), "textures", len(tex))
    for n in tex:
        if any(k in n.lower() for k in KEYS):
            print("   tex", n, z.getinfo(n).file_size)
    refs = Counter()
    for n in names:
        low = n.lower().replace("\\", "/")
        if low.endswith(".modelbin") and "/exterior/" in low:
            for m in re.findall(rb"[A-Za-z0-9_\\/.:-]+\.(?:materialbin|swatchbin)", z.read(n)):
                s = m.decode().lower().replace("\\", "/")
                if any(k in s for k in KEYS):
                    refs[s.split("media/cars/")[-1]] += 1
    for k, v in refs.most_common(30):
        print("  ", v, k)
