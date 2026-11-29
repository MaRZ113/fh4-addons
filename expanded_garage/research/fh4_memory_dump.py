"""Read-only dump of the decrypted ForzaHorizon4.exe image from the running game, without injecting anything.

ForzaHorizon4.exe keeps .text encrypted on disk; Frida injection crashed the game (2026-11-29). This opens the
process with PROCESS_VM_READ only and copies each section of the main module to <out>/<section>.bin, plus
image.json with the runtime base, so fh4_exe_static-style analysis can run on the decrypted code.

python fh4_memory_dump.py <out_dir>
"""
import ctypes
import json
import struct
import sys
from ctypes import wintypes
from pathlib import Path

EXE_NAME = "ForzaHorizon4.exe"
PROCESS_VM_READ, PROCESS_QUERY_INFORMATION = 0x0010, 0x0400
TH32CS_SNAPPROCESS, TH32CS_SNAPMODULE = 0x2, 0x8

k32 = ctypes.WinDLL("kernel32", use_last_error=True)


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]


class MODULEENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("th32ModuleID", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                ("GlblcntUsage", wintypes.DWORD), ("ProccntUsage", wintypes.DWORD),
                ("modBaseAddr", ctypes.c_void_p), ("modBaseSize", wintypes.DWORD), ("hModule", wintypes.HMODULE),
                ("szModule", wintypes.WCHAR * 256), ("szExePath", wintypes.WCHAR * 260)]


k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
k32.OpenProcess.restype = wintypes.HANDLE
k32.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                  ctypes.POINTER(ctypes.c_size_t)]


def find_pid():
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    entry = PROCESSENTRY32W(dwSize=ctypes.sizeof(PROCESSENTRY32W))
    ok = k32.Process32FirstW(snap, ctypes.byref(entry))
    while ok:
        if entry.szExeFile.lower() == EXE_NAME.lower():
            k32.CloseHandle(snap)
            return entry.th32ProcessID
        ok = k32.Process32NextW(snap, ctypes.byref(entry))
    k32.CloseHandle(snap)
    raise SystemExit(f"{EXE_NAME} is not running")


def module_base(pid):
    snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPMODULE, pid)
    entry = MODULEENTRY32W(dwSize=ctypes.sizeof(MODULEENTRY32W))
    ok = k32.Module32FirstW(snap, ctypes.byref(entry))
    while ok:
        if entry.szModule.lower() == EXE_NAME.lower():
            k32.CloseHandle(snap)
            return entry.modBaseAddr, entry.modBaseSize
        ok = k32.Module32NextW(snap, ctypes.byref(entry))
    k32.CloseHandle(snap)
    raise SystemExit("main module not found")


def read(handle, address, size, page=0x10000):
    """Copy a range page by page; unreadable pages become zeros and are reported."""
    out = bytearray(size)
    missing = 0
    buf = ctypes.create_string_buffer(page)
    got = ctypes.c_size_t()
    for off in range(0, size, page):
        n = min(page, size - off)
        if k32.ReadProcessMemory(handle, ctypes.c_void_p(address + off), buf, n, ctypes.byref(got)) and got.value:
            out[off:off + got.value] = buf.raw[:got.value]
        else:
            missing += n
    return bytes(out), missing


def main(out_dir):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    pid = find_pid()
    base, size = module_base(pid)
    handle = k32.OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, False, pid)
    if not handle:
        raise SystemExit(f"OpenProcess failed: {ctypes.get_last_error()}")
    try:
        header, _ = read(handle, base, 0x1000)
        pe = struct.unpack_from("<I", header, 0x3C)[0]
        nsec = struct.unpack_from("<H", header, pe + 6)[0]
        optsz = struct.unpack_from("<H", header, pe + 20)[0]
        info = {"pid": pid, "base": hex(base), "size": size, "sections": []}
        for i in range(nsec):
            o = pe + 24 + optsz + 40 * i
            name = header[o:o + 8].rstrip(b"\0").decode(errors="replace")
            vsz, va = struct.unpack_from("<II", header, o + 8)
            data, missing = read(handle, base + va, vsz)
            fname = f"{i:02d}{name}.bin"
            (out / fname).write_bytes(data)
            info["sections"].append({"name": name, "rva": hex(va), "size": vsz, "file": fname, "unreadable": missing})
            print(f"{name:10s} rva {va:#010x} size {vsz:>10d} unreadable {missing}")
        (out / "image.json").write_text(json.dumps(info, indent=1), encoding="utf-8")
    finally:
        k32.CloseHandle(handle)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else ".scratch/fh4-memdump")
