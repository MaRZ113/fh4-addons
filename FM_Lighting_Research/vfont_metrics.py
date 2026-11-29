"""Glyph metrics of FH4 UI vector fonts (media/ui/Fonts.zip <name>.vfont index + .vfont0 geometry).
Index records: ffffffff 00000000 0000 014d <u16 char> 0000 <f32 advance em> <u16 verts> <u16 indices> <u32 offset>;
geometry at offset: 12-byte header, verts x (4 x float16: x, y, u, v), indices u16.
usage: vfont_metrics.py [font ...]"""

import re
import struct
import sys
from zipfile import ZipFile

import numpy as np

z = ZipFile("C:/Forza_Research/game/ForzaHorizon4/media/ui/Fonts.zip")


def glyphs(font):
    index, geo = z.read(font + ".vfont"), z.read(font + ".vfont0")
    out = {}
    for m in re.finditer(rb"\xff\xff\xff\xff\x00\x00\x00\x00\x00\x00\x01M", index):
        o = m.end()
        if o + 16 > len(index):
            break
        char, _, advance, nv, ni, offset = struct.unpack_from("<HHfHHI", index, o)
        verts = np.frombuffer(geo, "<f2", nv * 4, offset + 12).astype(np.float32).reshape(nv, 4) if nv else None
        out[chr(char)] = (advance, verts)
    return out


def metrics(font):
    g = glyphs(font)
    adv, v = g.get("8", (None, None))
    if v is None:
        return None
    right = v[v[:, 0] >= v[:, 0].min()]  # all
    return dict(advance8=round(adv, 4), x=(round(float(right[:, 0].min()), 4), round(float(right[:, 0].max()), 4)),
                y=(round(float(right[:, 1].min()), 4), round(float(right[:, 1].max()), 4)), chars="".join(sorted(g)))


if __name__ == "__main__":
    for font in sys.argv[1:] or ["DG1_ArialBold", "DG2_LCD-BOLD", "DG3_Moire-Bold", "DG4_PF_Ronda_Seven", "DG5_QuartzMS"]:
        print(font, metrics(font))
