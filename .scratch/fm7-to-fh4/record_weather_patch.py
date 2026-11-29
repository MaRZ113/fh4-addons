"""Rain test: write the Carbin model record v15 int (record +0x254) = 1 on exterior and library records.

Native exterior/library records carry 1 there; the FM4 converter wrote 0 on every record (fh4.RECORD_WEATHER now
writes it). Layout after the category string: GUID(16), 16 bytes, int, then this int, then 4 bytes.
usage: python -B record_weather_patch.py <in.zip> <out.zip>
"""
import re
import struct
import sys
from pathlib import Path
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from expanded_garage import fh4_archive

CAT = re.compile(rb"([\x01-\x20])\x00\x00\x00([A-Za-z][A-Za-z0-9_]{0,31})")
PATH = re.compile(rb"game:\\media\\cars\\[^\0]{4,160}?\.modelbin", re.I)


def patch(d):
    d = bytearray(d)
    hits = [m for m in PATH.finditer(d) if m.start() >= 6 and struct.unpack_from("<I", d, m.start() - 4)[0] == len(m.group())]
    changed, kinds = 0, {}
    for i, m in enumerate(hits):
        ver = struct.unpack_from("<H", d, m.start() - 6)[0]
        end = hits[i + 1].start() - 6 if i + 1 < len(hits) else len(d)
        cands = [c for c in CAT.finditer(d, m.end(), end) if c.start(2) + c.group(1)[0] == c.end(2)]
        if ver < 15 or not cands:
            continue
        p = cands[-1].end(2) + 36
        assert p + 8 <= end, m.group()
        path = m.group().decode(errors="replace").lower()
        if "\\interior\\" in path or "\\cockpit\\" in path:
            continue
        kinds[path.split("\\")[-2]] = kinds.get(path.split("\\")[-2], 0) + 1
        if struct.unpack_from("<i", d, p)[0] == 0:
            struct.pack_into("<i", d, p, 1)
            changed += 1
    print("records set", changed, kinds)
    return bytes(d)


def main(src, dst):
    with ZipFile(src) as z:
        members = {n: z.read(n) for n in z.namelist()}
    name = next(n for n in members if n.lower().endswith(".carbin"))
    members[name] = patch(members[name])
    payload, directory = fh4_archive.pack(members)
    assert fh4_archive.verify(payload) == directory
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    Path(dst).write_bytes(payload)


if __name__ == "__main__":
    main(*sys.argv[1:])
