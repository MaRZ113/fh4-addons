"""Minimal Direct3D 11 compute through ctypes: no Python GPU package, only what Windows ships (d3d11.dll,
d3dcompiler_47.dll) - the same DirectCompute path texconv uses for its GPU BC7 encoder, so a player's machine that
runs FH4 runs this.

Buffers are structured buffers of 4-byte elements (uint or float); a kernel reads its inputs as t0..tN, its
parameters as the last t slot and writes floats to u0. `run` chunks the work so no single dispatch nears the
Windows GPU timeout (TDR, 2 s).

EXPANDED_GARAGE_GPU=off: every caller takes its CPU path.
"""

import ctypes
from ctypes import POINTER, Structure, byref, c_char_p, c_size_t, c_uint, c_void_p, c_wchar
import os
import threading

import numpy as np

HRESULT = ctypes.c_long

USAGE_DEFAULT, USAGE_IMMUTABLE, USAGE_STAGING = 0, 1, 3
BIND_SHADER_RESOURCE, BIND_UNORDERED_ACCESS = 0x8, 0x80
MISC_BUFFER_STRUCTURED = 0x40
CPU_ACCESS_READ = 0x20000
DIMENSION_BUFFER = 1
MAP_READ = 1
DRIVER_HARDWARE = 1
SDK_VERSION = 7
COMPILE_OPTIMIZE = 1 << 15

# vtable slots (d3d11.h / dxgi.h declaration order)
DEVICE_CREATE_BUFFER, DEVICE_CREATE_SRV, DEVICE_CREATE_UAV, DEVICE_CREATE_CS = 3, 7, 8, 18
CTX_MAP, CTX_UNMAP, CTX_DISPATCH, CTX_COPY = 14, 15, 41, 47
CTX_CS_SRV, CTX_CS_UAV, CTX_CS_SHADER = 67, 68, 69
BLOB_POINTER, BLOB_SIZE = 3, 4
DXGI_DEVICE_GET_ADAPTER, ADAPTER_GET_DESC = 7, 8
IID_DXGI_DEVICE = (0x54ec77fa, 0x1377, 0x44e6, (0x8c, 0x32, 0x88, 0xfd, 0x5f, 0x44, 0xc8, 0x4c))


class GUID(Structure):
    _fields_ = [("a", c_uint), ("b", ctypes.c_ushort), ("c", ctypes.c_ushort), ("d", ctypes.c_ubyte * 8)]


class BufferDesc(Structure):
    _fields_ = [("ByteWidth", c_uint), ("Usage", c_uint), ("BindFlags", c_uint), ("CPUAccessFlags", c_uint),
                ("MiscFlags", c_uint), ("StructureByteStride", c_uint)]


class SubresourceData(Structure):
    _fields_ = [("pSysMem", c_void_p), ("SysMemPitch", c_uint), ("SysMemSlicePitch", c_uint)]


class SrvDesc(Structure):
    _fields_ = [("Format", c_uint), ("ViewDimension", c_uint), ("FirstElement", c_uint), ("NumElements", c_uint),
                ("pad", c_uint * 2)]


class UavDesc(Structure):
    _fields_ = [("Format", c_uint), ("ViewDimension", c_uint), ("FirstElement", c_uint), ("NumElements", c_uint),
                ("Flags", c_uint)]


class Mapped(Structure):
    _fields_ = [("pData", c_void_p), ("RowPitch", c_uint), ("DepthPitch", c_uint)]


class AdapterDesc(Structure):
    _fields_ = [("Description", c_wchar * 128), ("VendorId", c_uint), ("DeviceId", c_uint), ("SubSysId", c_uint),
                ("Revision", c_uint), ("DedicatedVideoMemory", c_size_t), ("DedicatedSystemMemory", c_size_t),
                ("SharedSystemMemory", c_size_t), ("Luid", ctypes.c_ulonglong)]


assert ctypes.sizeof(SrvDesc) == 24 and ctypes.sizeof(UavDesc) == 20


def _method(obj, slot, *argtypes):
    vtable = ctypes.cast(obj, POINTER(POINTER(c_void_p)))[0]
    return ctypes.WINFUNCTYPE(HRESULT, c_void_p, *argtypes)(vtable[slot])


def _call(obj, slot, argtypes, *args, check=True):
    result = _method(obj, slot, *argtypes)(obj, *args)
    if check and result < 0:
        raise OSError(f"Direct3D call {slot} failed: 0x{result & 0xffffffff:08x}")
    return result


def _blob(blob):
    """Bytes of an ID3DBlob."""
    vtable = ctypes.cast(blob, POINTER(POINTER(c_void_p)))[0]
    pointer = ctypes.WINFUNCTYPE(c_void_p, c_void_p)(vtable[BLOB_POINTER])(blob)
    size = ctypes.WINFUNCTYPE(c_size_t, c_void_p)(vtable[BLOB_SIZE])(blob)
    return ctypes.string_at(pointer, size)


def _release(obj):
    if obj:
        _method(obj, 2)(obj)


class Device:
    """One D3D11 hardware device with compiled compute kernels."""

    def __init__(self):
        d3d11 = ctypes.WinDLL("d3d11.dll")
        self.compiler = ctypes.WinDLL("d3dcompiler_47.dll")
        device, context, level = c_void_p(), c_void_p(), c_uint()
        result = d3d11.D3D11CreateDevice(None, DRIVER_HARDWARE, None, 0, None, 0, SDK_VERSION, byref(device),
                                         byref(level), byref(context))
        if result < 0 or not device:
            raise OSError(f"D3D11CreateDevice failed: 0x{result & 0xffffffff:08x}")
        if level.value < 0xb000:
            raise OSError("Direct3D feature level 11_0 is required for compute shaders")
        self.device, self.context = device, context
        self.adapter = self._adapter_name()
        self.kernels = {}
        self.lock = threading.Lock()

    def _adapter_name(self):
        iid = GUID(IID_DXGI_DEVICE[0], IID_DXGI_DEVICE[1], IID_DXGI_DEVICE[2], (ctypes.c_ubyte * 8)(*IID_DXGI_DEVICE[3]))
        dxgi, adapter, desc = c_void_p(), c_void_p(), AdapterDesc()
        try:
            _call(self.device, 0, (POINTER(GUID), POINTER(c_void_p)), byref(iid), byref(dxgi))
            _call(dxgi, DXGI_DEVICE_GET_ADAPTER, (POINTER(c_void_p),), byref(adapter))
            _call(adapter, ADAPTER_GET_DESC, (POINTER(AdapterDesc),), byref(desc))
            return desc.Description
        except OSError:
            return "unknown adapter"
        finally:
            _release(adapter)
            _release(dxgi)

    def kernel(self, source, entry):
        key = (source, entry)
        if key not in self.kernels:
            code, errors = c_void_p(), c_void_p()
            data = source.encode("utf-8")
            result = self.compiler.D3DCompile(c_char_p(data), c_size_t(len(data)), c_char_p(b"expanded_garage"),
                                              None, None, c_char_p(entry.encode()), c_char_p(b"cs_5_0"),
                                              COMPILE_OPTIMIZE, 0, byref(code), byref(errors))
            if result < 0:
                message = _blob(errors).decode(errors="replace") if errors else ""
                _release(errors)
                raise OSError(f"Compute shader {entry} did not compile: {message}")
            bytecode = _blob(code)
            shader = c_void_p()
            _call(self.device, DEVICE_CREATE_CS, (c_char_p, c_size_t, c_void_p, POINTER(c_void_p)),
                  bytecode, c_size_t(len(bytecode)), None, byref(shader))
            _release(code)
            _release(errors)
            self.kernels[key] = shader
        return self.kernels[key]

    def _buffer(self, count, usage, bind, cpu=0, data=None):
        desc = BufferDesc(max(count, 1) * 4, usage, bind, cpu, 0 if usage == USAGE_STAGING else MISC_BUFFER_STRUCTURED,
                          0 if usage == USAGE_STAGING else 4)
        init = None
        if data is not None:
            init = byref(SubresourceData(data.ctypes.data, 0, 0))
        buffer = c_void_p()
        _call(self.device, DEVICE_CREATE_BUFFER, (POINTER(BufferDesc), c_void_p, POINTER(c_void_p)),
              byref(desc), init, byref(buffer))
        return buffer

    def _input(self, array):
        array = np.ascontiguousarray(array)
        if array.dtype not in (np.uint32, np.float32):
            raise TypeError("GPU inputs are uint32 or float32 arrays")
        if not array.size:
            array = np.zeros(1, array.dtype)
        buffer = self._buffer(array.size, USAGE_IMMUTABLE, BIND_SHADER_RESOURCE, data=array)
        view = c_void_p()
        desc = SrvDesc(0, DIMENSION_BUFFER, 0, array.size)
        _call(self.device, DEVICE_CREATE_SRV, (c_void_p, POINTER(SrvDesc), POINTER(c_void_p)),
              buffer, byref(desc), byref(view))
        return buffer, view

    def run(self, source, entry, inputs, params, items, width, chunk, group=64):
        """Run `entry` over `items` work items: inputs (uint32/float32 arrays) at t0.., params (uint32) at the
        next slot with params[0] set to each chunk's first item, `width` floats out per item -> (items, width)."""
        with self.lock:
            shader = self.kernel(source, entry)
            held = [self._input(a) for a in inputs]
            out_count = chunk * width
            out = self._buffer(out_count, USAGE_DEFAULT, BIND_UNORDERED_ACCESS)
            stage = self._buffer(out_count, USAGE_STAGING, 0, CPU_ACCESS_READ)
            uav = c_void_p()
            _call(self.device, DEVICE_CREATE_UAV, (c_void_p, POINTER(UavDesc), POINTER(c_void_p)),
                  out, byref(UavDesc(0, DIMENSION_BUFFER, 0, out_count, 0)), byref(uav))
            result = np.zeros((items, width), np.float32)
            try:
                params = np.array(params, np.uint32)
                for start in range(0, items, chunk):
                    params[0] = start
                    held_params = self._input(params)
                    views = (c_void_p * (len(held) + 1))(*[v for _, v in held], held_params[1])
                    _call(self.context, CTX_CS_SHADER, (c_void_p, c_void_p, c_uint), shader, None, 0, check=False)
                    _call(self.context, CTX_CS_SRV, (c_uint, c_uint, c_void_p), 0, len(views), views, check=False)
                    uavs = (c_void_p * 1)(uav)
                    _call(self.context, CTX_CS_UAV, (c_uint, c_uint, c_void_p, c_void_p), 0, 1, uavs, None,
                          check=False)
                    count = min(chunk, items - start)
                    _call(self.context, CTX_DISPATCH, (c_uint, c_uint, c_uint), (count + group - 1) // group, 1, 1,
                          check=False)
                    _call(self.context, CTX_COPY, (c_void_p, c_void_p), stage, out, check=False)
                    mapped = Mapped()
                    _call(self.context, CTX_MAP, (c_void_p, c_uint, c_uint, c_uint, POINTER(Mapped)),
                          stage, 0, MAP_READ, 0, byref(mapped))
                    data = np.ctypeslib.as_array(ctypes.cast(mapped.pData, POINTER(ctypes.c_float)),
                                                 shape=(out_count,))
                    result[start:start + count] = data[:count * width].reshape(count, width)
                    _call(self.context, CTX_UNMAP, (c_void_p, c_uint), stage, 0, check=False)
                    # Unbind before the views are released.
                    empty = (c_void_p * len(views))()
                    _call(self.context, CTX_CS_SRV, (c_uint, c_uint, c_void_p), 0, len(views), empty, check=False)
                    _release(held_params[1])
                    _release(held_params[0])
            finally:
                for buffer, view in held:
                    _release(view)
                    _release(buffer)
                _release(uav)
                _release(out)
                _release(stage)
            return result


_device = None
_failure = None


def device():
    """The shared Device, or None (EXPANDED_GARAGE_GPU=off, no Direct3D 11 hardware device or compiler)."""
    global _device, _failure
    if os.environ.get("EXPANDED_GARAGE_GPU") == "off" or os.name != "nt":
        return None
    if _device is None and _failure is None:
        try:
            _device = Device()
        except OSError as error:
            _failure = str(error)
    return _device


def failure():
    return _failure


def backend():
    """"gpu" or "cpu": goes into the cache keys of GPU-computed steps, so the two results never mix."""
    return "gpu" if device() is not None else "cpu"


def bits(grid):
    """Boolean grid -> uint32 words, bit k of word w = flat element 32w+k (C order)."""
    packed = np.packbits(np.ascontiguousarray(grid).ravel(), bitorder="little")
    packed = np.concatenate([packed, np.zeros((-len(packed)) % 4, np.uint8)])
    return packed.view("<u4").astype(np.uint32)


def f32bits(value):
    return int(np.float32(value).view(np.uint32))
