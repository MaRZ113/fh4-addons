"""Static analysis over the decrypted FH4 image dumped by fh4_memory_dump.py (addresses at preferred base
0x140000000). Function bounds from .pdata, RIP-relative xrefs, capstone disassembly."""
import bisect
import json
import struct
import sys
from pathlib import Path

import numpy as np

BASE = 0x140000000
DUMP = Path(sys.argv[1] if len(sys.argv) > 1 and Path(sys.argv[1]).is_dir() else ".scratch/fh4-memdump")
info = json.loads((DUMP / "image.json").read_text())
sections = []
for s in info["sections"]:
    sections.append((s["name"], BASE + int(s["rva"], 16), (DUMP / s["file"]).read_bytes()))


def mem(va, n):
    for name, start, data in sections:
        if start <= va < start + len(data):
            return data[va - start:va - start + n]
    return b""


def section(name, index=0):
    return [s for s in sections if s[0] == name][index]


def cstr(va, n=200):
    b = mem(va, n)
    return b.split(b"\0", 1)[0].decode(errors="replace")


_funcs = None


def functions():
    global _funcs
    if _funcs is None:
        _, start, data = section(".pdata")
        arr = np.frombuffer(data[:len(data) // 12 * 12], dtype="<u4").reshape(-1, 3)
        arr = arr[(arr[:, 0] > 0) & (arr[:, 1] > arr[:, 0])]
        order = np.argsort(arr[:, 0])
        _funcs = (arr[order, 0].astype(np.int64) + BASE, arr[order, 1].astype(np.int64) + BASE)
    return _funcs


def function_of(va):
    begins, ends = functions()
    i = bisect.bisect_right(begins, va) - 1
    if i >= 0 and begins[i] <= va < ends[i]:
        return int(begins[i]), int(ends[i])
    return None


def find_bytes(needle, sec=".rdata"):
    out = []
    for name, start, data in sections:
        if name != sec:
            continue
        i = data.find(needle)
        while i >= 0:
            out.append(start + i)
            i = data.find(needle, i + 1)
    return out


def rip_xrefs(targets, text_index=0):
    _, tva, t = section(".text", text_index)
    targets = np.asarray(sorted(targets), dtype=np.int64)
    hits = []
    for align in range(4):
        n = (len(t) - align) // 4
        disp = np.frombuffer(t[align:align + 4 * n], dtype="<i4").astype(np.int64)
        pos = tva + align + 4 * np.arange(n, dtype=np.int64)
        for tail in (4, 5, 8):
            dest = pos + tail + disp
            idx = np.clip(np.searchsorted(targets, dest), 0, len(targets) - 1)
            for k in np.nonzero(targets[idx] == dest)[0]:
                hits.append((int(pos[k]), int(dest[k])))
    return sorted(set(hits))


def disasm(start, end):
    import capstone
    md = capstone.Cs(capstone.CS_ARCH_X86, capstone.CS_MODE_64)
    md.detail = False
    return list(md.disasm(mem(start, end - start), start))


def annotate(ins):
    """Disassembly line with RIP-relative targets resolved to strings where they point at text."""
    txt = f"{ins.address:#x}  {ins.mnemonic:6s} {ins.op_str}"
    if "rip +" in ins.op_str or "rip -" in ins.op_str:
        import re
        m = re.search(r"rip ([+-]) 0x([0-9a-f]+)", ins.op_str)
        if m:
            d = int(m[2], 16) * (1 if m[1] == "+" else -1)
            t = ins.address + ins.size + d
            s = cstr(t, 80)
            if len(s) >= 4 and all(32 <= ord(c) < 127 for c in s):
                txt += f"    ; {t:#x} \"{s}\""
            else:
                txt += f"    ; {t:#x}"
    return txt
