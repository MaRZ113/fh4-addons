"""Dump the MTPR records (name hash, type, value) of a native livery MatI and of the converter's stripe MatI.
usage (PYTHONPATH=.;FM_Lighting_Research;tools): livery_mtpr.py <zip> <model leaf substring> <MatI name>"""

import struct
import sys
from zipfile import ZipFile

from expanded_garage import fh4_mtpr
from fh4_modelbin_geometry import blobs, maps

path, leaf, matname = sys.argv[1:4]
z = ZipFile(path)
member = next(n for n in z.namelist() if leaf in n.lower() and n.lower().endswith(".modelbin"))
raw = z.read(member)
for item in maps(raw)[0]:
    if item["tag"] != "MatI" or item.get("name") != matname:
        continue
    inner = raw[item["offset"]:item["offset"] + item["size"]]
    for b in blobs(inner):
        if b["tag"] != "MTPR":
            continue
        version = tuple(b["version"])
        block = inner[b["offset"]:b["offset"] + b["size"]]
        records, trailer = fh4_mtpr.parse(block, version)
        print(member, matname, "MTPR", version, len(records), "records")
        for key, kind, at, record in records:
            value = record[at:]
            if kind == fh4_mtpr.TEXTURE:
                n, o = fh4_mtpr._varint(record, at)
                shown = record[o:o + n].decode(errors="replace")
            elif len(value) >= 16:
                shown = struct.unpack_from("<4f", value)
            elif len(value) >= 4:
                shown = (struct.unpack_from("<f", value)[0], struct.unpack_from("<I", value)[0])
            else:
                shown = value.hex()
            print(f"   {key:#010x} type {kind} {shown}")
    break
