"""Live test: set the per-model record flag at holder+0xa0 to 1 on a car's exterior model records.

Finds model-record objects by their path string pointer (as fh4_heap_scan), keeps those whose flag block
+0x80..+0xa4 reads ffffffff,0,1,0,1,1,1,1,1,0 (exterior, flag clear) or the wheel pattern, writes 1 at +0xa4 and
records the originals in <log.json> so `--revert <log.json>` restores them.

python fh4_flag_poke.py <log.json> <alias>
python fh4_flag_poke.py --revert <log.json>
"""
import ctypes
import json
import re
import struct
import sys

sys.path.insert(0, __import__("os").path.dirname(__file__))
import fh4_memory_dump as M
import fh4_heap_scan as H

PROCESS_VM_WRITE, PROCESS_VM_OPERATION = 0x20, 0x08
FLAG = 0xa4  # record field +0x254 (side-window flags +0x258/+0x25c follow at +0xa8/+0xac)
M.k32.WriteProcessMemory.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t,
                                      ctypes.POINTER(ctypes.c_size_t)]
M.k32.WriteProcessMemory.restype = ctypes.c_int
EXTERIOR = (0xffffffff, 0, 1, 0, 1, 1, 1, 1, 1, 0)
WHEEL = (0, 1, 0, 1, 1, 1, 0, 0, 0)  # block[1:10]; block[0] is the wheel index 0..3


def write(handle, address, data):
    done = ctypes.c_size_t()
    ok = M.k32.WriteProcessMemory(handle, ctypes.c_void_p(address), data, len(data), ctypes.byref(done))
    return bool(ok) and done.value == len(data)


def open_rw():
    pid = M.find_pid()
    access = M.PROCESS_VM_READ | M.PROCESS_QUERY_INFORMATION | PROCESS_VM_WRITE | PROCESS_VM_OPERATION
    return pid, M.k32.OpenProcess(access, False, pid)


def main():
    if sys.argv[1] == "--revert":
        log = json.load(open(sys.argv[2]))
        pid, handle = open_rw()
        assert pid == log["pid"], "game was restarted; nothing to revert"
        ok = sum(write(handle, int(r["at"], 16), struct.pack("<I", r["old"])) for r in log["rows"])
        print("reverted", ok, "of", len(log["rows"]))
        return
    out, alias = sys.argv[1], sys.argv[2].lower()
    pid, handle = open_rw()
    pattern = re.compile(rb"game:\\media\\cars\\" + re.escape(alias.encode()) + rb"[^\\\0]*\\[^\0]{1,120}?\.modelbin\0", re.I)
    spans = list(H.regions(handle))
    strings = {}
    for base, size in spans:
        for off in range(0, size, 1 << 24):
            data = H.read(handle, base + off, min(1 << 24, size - off))
            for m in pattern.finditer(data):
                strings[(base + off + m.start()).to_bytes(8, "little")] = m.group()[:-1].decode(errors="replace")
    rows = []
    for base, size in spans:
        for off in range(0, size, 1 << 24):
            data = H.read(handle, base + off, min(1 << 24, size - off))
            for k in range(0, len(data) - 0xb0, 8):
                path = strings.get(data[k:k + 8])
                if path is None:
                    continue
                if struct.unpack_from("<Q", data, k + 0x38)[0] != 15:
                    continue
                block = struct.unpack_from("<10I", data, k + 0x80)
                if block != EXTERIOR and not (block[0] < 4 and block[1:] == WHEEL):
                    continue
                at = base + off + k + FLAG
                rows.append({"at": hex(at), "old": block[9], "path": path.rsplit("\\", 1)[-1]})
    written = [r for r in rows if write(handle, int(r["at"], 16), struct.pack("<I", 1))]
    json.dump({"pid": pid, "rows": written}, open(out, "w"), indent=1)
    print(len(strings), "paths;", len(rows), "exterior records with the flag clear;", len(written), "set to 1")
    print(sorted({r["path"] for r in written}))


if __name__ == "__main__":
    main()
