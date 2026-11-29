"""Rain test: set Mesh header bytes 18,19 to 01 01 on exterior meshes (not the last LOD, mask 64) of a car archive.

Native exterior meshes carry 01 01 there on LOD masks 3..32 (shadows too) and 00 00 on mask 64; the FM4 converter
writes 00 00 everywhere (byte 18 is the wheel sizing role, 2/1 on stock wheels). Leaves 01 01/02 00 meshes alone.
usage: python -B mesh_weather_bytes_patch.py <in.zip> <out.zip>
"""
import struct
import sys
from pathlib import Path
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from expanded_garage import fh4_archive, fh4_model, fm7_assets as A


def patch_model(raw):
    chunks = list(A.chunks(raw))
    changed = 0
    for i, c in enumerate(chunks):
        if c.name != "Mesh" or len(c.data) < 24 or c.data[18:20] != b"\0\0":
            continue
        mask, = struct.unpack_from("<H", c.data, 10)
        if mask == 64:
            continue
        data = bytearray(c.data)
        data[18:20] = b"\x01\x01"
        chunks[i] = fh4_model.Chunk(c.name, c.version, bytes(data), c.meta)
        changed += 1
    return (fh4_model.bundle(chunks) if changed else raw), changed


def main(src, dst):
    with ZipFile(src) as z:
        members = {n: z.read(n) for n in z.namelist()}
    total = 0
    for n in list(members):
        if n.lower().endswith(".modelbin") and "/exterior/" in n.lower():
            members[n], k = patch_model(members[n])
            total += k
    print("meshes patched", total)
    payload, directory = fh4_archive.pack(members)
    assert fh4_archive.verify(payload) == directory
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    Path(dst).write_bytes(payload)


if __name__ == "__main__":
    main(*sys.argv[1:])
