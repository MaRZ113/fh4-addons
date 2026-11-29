"""Find MSVC x64 vtables for classes whose RTTI name matches the given substrings (works on encrypted .text,
since RTTI and vtables live in plaintext .rdata)."""
import re
import struct
import sys

import numpy as np

sys.path.insert(0, __import__("os").path.dirname(__file__))
import fh4_exe_static as X

raw, base = X.raw, X.base
rdata = next(s for s in X.sections if s[0] == ".rdata")
r_va, r_vsz, r_ptr, r_rsz = base + rdata[1], rdata[2], rdata[3], rdata[4]
texts = [(base + s[1], base + s[1] + s[2]) for s in X.sections if s[0] == ".text"]
rd = raw[r_ptr:r_ptr + r_rsz]
dw = {a: np.frombuffer(rd[a:a + (len(rd) - a) // 4 * 4], dtype="<u4") for a in range(4)}
qw = {a: np.frombuffer(rd[a:a + (len(rd) - a) // 8 * 8], dtype="<u8") for a in range(0, 8, 4)}


def in_text(v):
    return any(a <= v < b for a, b in texts)


def find_dword(v):
    out = []
    for a, arr in dw.items():
        out += [r_va + a + 4 * int(k) for k in np.nonzero(arr == v)[0]]
    return out


def find_qword(v):
    out = []
    for a, arr in qw.items():
        out += [r_va + a + 8 * int(k) for k in np.nonzero(arr == v)[0]]
    return out


def read(va, n):
    o = X.va_to_off(va)
    return raw[o:o + n]


pats = sys.argv[1:]
seen = set()
for m in re.finditer(rb"\.\?AV[^\0]{1,200}?@@\0", raw):
    name = m.group()[:-1].decode(errors="replace")
    if not any(p in name for p in pats) or name in seen or "_Ref_count" in name:
        continue
    seen.add(name)
    td_va = X.off_to_va(m.start()) - 0x10
    td_rva = td_va - base
    print(f"\n{name}  TD {td_va:#x}")
    for ref in find_dword(td_rva):
        col = ref - 12
        sig, off, cdoff, td, chd, selfr = struct.unpack("<IIIIII", read(col, 24))
        if sig != 1 or selfr != col - base:
            continue
        for vref in find_qword(col):
            vt = vref + 8
            entries = []
            while True:
                (p,) = struct.unpack("<Q", read(vt + 8 * len(entries), 8))
                if not in_text(p) or len(entries) > 80:
                    break
                entries.append(p)
            print(f"  vtable {vt:#x} (subobject offset {off:#x}), {len(entries)} slots")
            for i, p in enumerate(entries):
                print(f"    [{i:2d}] {p:#x}")
