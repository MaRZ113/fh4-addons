"""Read-only scan of the running FH4 heap for car model instances, without injecting anything.

Finds the model path strings of the given cars (game:\\media\\cars\\<alias>\\...\\<model>.modelbin), then the
objects that point at those strings, and dumps a window of each holder so instance fields (Carbin record
copies such as IsInteriorWindshield at +0x234, per-draw dirt zone / wet gate state) can be compared between a
model that shows rain drops and one that does not.

python fh4_heap_scan.py <out.json> <alias substring> [<alias substring> ...] [--window 0x600]
"""
import ctypes
import json
import re
import sys
from ctypes import wintypes

sys.path.insert(0, __import__("os").path.dirname(__file__))
import fh4_memory_dump as M

MEM_COMMIT, PAGE_GUARD, PAGE_NOACCESS = 0x1000, 0x100, 0x01
READABLE = {0x02, 0x04, 0x08, 0x20, 0x40, 0x80}


class MBI(ctypes.Structure):
    _fields_ = [("BaseAddress", ctypes.c_void_p), ("AllocationBase", ctypes.c_void_p),
                ("AllocationProtect", wintypes.DWORD), ("PartitionId", wintypes.WORD),
                ("RegionSize", ctypes.c_size_t), ("State", wintypes.DWORD), ("Protect", wintypes.DWORD),
                ("Type", wintypes.DWORD)]


M.k32.VirtualQueryEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.POINTER(MBI), ctypes.c_size_t]
M.k32.VirtualQueryEx.restype = ctypes.c_size_t


def regions(handle):
    address = 0
    info = MBI()
    while M.k32.VirtualQueryEx(handle, ctypes.c_void_p(address), ctypes.byref(info), ctypes.sizeof(info)):
        base, size = info.BaseAddress or 0, info.RegionSize
        if info.State == MEM_COMMIT and (info.Protect & 0xff) in READABLE and not info.Protect & PAGE_GUARD:
            yield base, size
        address = base + size
        if address >= 0x7FFFFFFFFFFF:
            break


def read(handle, address, size):
    buf = ctypes.create_string_buffer(size)
    got = ctypes.c_size_t()
    if M.k32.ReadProcessMemory(handle, ctypes.c_void_p(address), buf, size, ctypes.byref(got)):
        return buf.raw[:got.value]
    return b""


def main():
    args = sys.argv[1:]
    window = 0x600
    if "--window" in args:
        i = args.index("--window")
        window = int(args[i + 1], 0)
        del args[i:i + 2]
    out, aliases = args[0], [a.lower() for a in args[1:]]
    pid = M.find_pid()
    handle = M.k32.OpenProcess(M.PROCESS_VM_READ | M.PROCESS_QUERY_INFORMATION, False, pid)
    pattern = re.compile(rb"game:\\media\\cars\\(" + b"|".join(re.escape(a.encode()) for a in aliases)
                         + rb")[^\\\0]*\\[^\0]{1,120}?\.modelbin\0", re.I)
    strings = {}
    spans = list(regions(handle))
    for base, size in spans:
        for off in range(0, size, 1 << 24):
            data = read(handle, base + off, min(1 << 24, size - off))
            for m in pattern.finditer(data):
                strings[base + off + m.start()] = m.group()[:-1].decode(errors="replace")
    print(len(strings), "path strings")
    targets = {addr.to_bytes(8, "little"): addr for addr in strings}
    holders = []
    for base, size in spans:
        for off in range(0, size, 1 << 24):
            data = read(handle, base + off, min(1 << 24, size - off))
            for k in range(0, len(data) - 7, 8):
                addr = targets.get(data[k:k + 8])
                if addr is not None:
                    holders.append((base + off + k, addr))
    print(len(holders), "pointers to them")
    rows = []
    for at, addr in holders:
        start = at - window // 2
        rows.append({"holder": hex(at), "string": hex(addr), "path": strings[addr],
                     "window_start": hex(start), "bytes": read(handle, start, window).hex()})
    M.k32.CloseHandle(handle)
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"pid": pid, "aliases": aliases, "rows": rows}, f)
    print("wrote", out)


if __name__ == "__main__":
    main()
