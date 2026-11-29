"""Minimal static helper for ForzaHorizon4.exe: sections, string search, RIP-relative xrefs, disassembly."""
import re
import struct
import sys

import numpy as np

EXE = __import__("os").environ.get("FH4_EXE", r"game/ForzaHorizon4/ForzaHorizon4.exe")
raw = open(EXE, "rb").read()
pe = struct.unpack_from("<I", raw, 0x3C)[0]
nsec = struct.unpack_from("<H", raw, pe + 6)[0]
optsz = struct.unpack_from("<H", raw, pe + 20)[0]
base = struct.unpack_from("<Q", raw, pe + 24 + 24)[0]
sections = []
for i in range(nsec):
    o = pe + 24 + optsz + 40 * i
    name = raw[o:o + 8].rstrip(b"\0").decode(errors="replace")
    vsz, va, rsz, rptr = struct.unpack_from("<IIII", raw, o + 8)
    sections.append((name, va, vsz, rptr, rsz))


def va_to_off(va):
    rva = va - base
    for n, s_va, vsz, rptr, rsz in sections:
        if s_va <= rva < s_va + max(vsz, rsz):
            return rptr + rva - s_va
    return None


def off_to_va(off):
    for n, s_va, vsz, rptr, rsz in sections:
        if rptr <= off < rptr + rsz:
            return base + s_va + off - rptr
    return None


def text():
    n, va, vsz, rptr, rsz = next(s for s in sections if s[0] == ".text")
    return base + va, raw[rptr:rptr + rsz]


def find_strings(pat):
    out = []
    for m in re.finditer(pat.encode(), raw):
        s = m.start()
        while s > 0 and 32 <= raw[s - 1] < 127:
            s -= 1
        e = raw.index(b"\0", m.end())
        out.append((off_to_va(s), raw[s:e].decode(errors="replace")))
    return sorted(set(out))


_TEXT = None


def rip_xrefs(targets):
    """Instruction sites whose disp32 at some position resolves RIP-relatively to a target VA.
    Checks disp positions 2..6 bytes into an instruction ending 4..9 bytes after the disp start."""
    global _TEXT
    if _TEXT is None:
        _TEXT = text()
    tva, t = _TEXT
    arr = np.frombuffer(t, dtype=np.uint8)
    targets = np.asarray(sorted(targets), dtype=np.int64)
    hits = []
    for align in range(4):
        n = (len(arr) - align) // 4
        disp = np.frombuffer(t[align:align + 4 * n], dtype="<i4").astype(np.int64)
        pos = tva + align + 4 * np.arange(n, dtype=np.int64)
        for tail in (4, 5, 8):   # bytes after disp start until next instruction (disp + imm0/imm8/imm32)
            dest = pos + tail + disp
            idx = np.searchsorted(targets, dest)
            idx = np.clip(idx, 0, len(targets) - 1)
            ok = np.nonzero(targets[idx] == dest)[0]
            for k in ok:
                hits.append((int(pos[k]), tail, int(dest[k])))
    return sorted(set(hits))


def disasm(va, size=0x200):
    import capstone
    md = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_64)
    off = va_to_off(va)
    return list(md.disasm(raw[off:off + size], va))


if __name__ == "__main__":
    for s in sections:
        print(s)
    for pat in sys.argv[1:]:
        for va, s in find_strings(pat):
            print(hex(va), s)
