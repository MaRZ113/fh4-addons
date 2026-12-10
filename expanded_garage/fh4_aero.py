"""FM4 active rear wings (CarAnimationEvents.xml RearWing) on the native FH4 active-aero graph.

FM4 ships the mechanism as car_skeleton_lod05.gr2 / car_animations_lod05.gr2 (Granny, Oodle-compressed sections)
and the trigger logic as CarAnimationEvents.xml. AUD_TT_07: one clip of 3.33 s that raises the wing over its
first half and lowers it over the second, and RearWing Off -> DownforceOne at SpeedMPH >= 74, back below 50, each
in 2 s. Each mesh bone (`winga_LOD0`, `winga_arm1_LOD0`, ...) moves rigidly; its motion from the rest pose,
carried into car space (skeleton units x 0.05, skeleton Y -> car Z, Z -> car Y: bone_winga lands on the IR
`winga` offset to 13 mm), drives a bone of the same part. The graph is the POR_911TurboS_14 template
(fh4_granny_animation.aero_graph) with the source thresholds.

The curves are evaluated by Granny itself (granny2_x64.dll, GrannyEvaluateCurveAtT): the quantised spline formats
(D4nK16uC15u, D3I1K8uC8u) depend on the library's own scale tables. EXPANDED_GARAGE_GRANNY_DLL names the DLL;
without it, or with EXPANDED_GARAGE_ACTIVE_AERO=off, wings stay static.
"""

import ctypes
import os
import re
import struct
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np

from .fh4_runtime_rig import HEADER_SIZE, SECTION

SKELETON, ANIMATION, EVENTS = "/car_skeleton_lod05.gr2", "/car_animations_lod05.gr2", "/caranimationevents.xml"
UNIT_M = 0.05                       # FM4 animation skeleton units per metre (AUD_TT_07 bone_winga -> IR winga)
AXES = np.array([[1., 0., 0.], [0., 0., 1.], [0., 1., 0.]])   # skeleton (x, y, z) -> car (x, z, y)
SAMPLES = 33                        # keys per clip
DEFAULT_DLL = Path(__file__).resolve().parents[1] / "tools/ForzaTech.Studio/granny2_x64.dll"


def granny_dll():
    path = Path(os.environ.get("EXPANDED_GARAGE_GRANNY_DLL") or DEFAULT_DLL)
    if not path.is_file():
        return None
    dll = ctypes.CDLL(str(path))
    dll.GrannyDecompressData.restype = ctypes.c_bool
    dll.GrannyDecompressData.argtypes = [ctypes.c_int, ctypes.c_bool, ctypes.c_int, ctypes.c_char_p,
                                         ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_char_p]
    dll.GrannyReadEntireFileFromMemory.restype = ctypes.c_void_p
    dll.GrannyReadEntireFileFromMemory.argtypes = [ctypes.c_int, ctypes.c_char_p]
    dll.GrannyFreeFile.argtypes = [ctypes.c_void_p]
    dll.GrannyEvaluateCurveAtT.restype = None
    dll.GrannyEvaluateCurveAtT.argtypes = [ctypes.c_int, ctypes.c_bool, ctypes.c_bool, ctypes.c_void_p, ctypes.c_bool,
                                           ctypes.c_float, ctypes.c_float, ctypes.POINTER(ctypes.c_float),
                                           ctypes.POINTER(ctypes.c_float)]
    return dll


def inflate(data, dll):
    """The file with its Oodle sections expanded (relocation tables follow, uncompressed)."""
    count = struct.unpack_from("<I", data, 48)[0]
    heads = [list(SECTION.unpack_from(data, HEADER_SIZE + i * SECTION.size)) for i in range(count)]
    payloads = []
    for comp, off, size, exp, _, f16, f8, *_ in heads:
        raw = data[off:off + size]
        if comp == 0 or exp == 0:
            payloads.append(raw if comp == 0 else b"")
            continue
        buf = ctypes.create_string_buffer(exp)
        if not dll.GrannyDecompressData(comp, False, len(raw), raw, f16, f8, exp, buf):
            raise ValueError("Granny section decompression failed")
        payloads.append(buf.raw)
    tables = [(data[h[7]:h[7] + h[8] * 12], data[h[9]:h[9] + h[10] * 12]) for h in heads]
    out = bytearray(data[:HEADER_SIZE + count * SECTION.size])
    for h, payload in zip(heads, payloads):
        h[0], h[1], h[2], h[3], h[5], h[6] = 0, len(out), len(payload), len(payload), len(payload), len(payload)
        out += payload + b"\0" * (-len(payload) % 4)
    for h, (fixes, marshal) in zip(heads, tables):
        h[7] = len(out)
        out += fixes
        h[9] = len(out)
        out += marshal
    for i, h in enumerate(heads):
        SECTION.pack_into(out, HEADER_SIZE + i * SECTION.size, *h)
    struct.pack_into("<I", out, 36, len(out))
    return bytes(out)


def matrix(position, rotation, scale_shear=None):
    from scipy.spatial.transform import Rotation
    m = np.eye(4)
    m[:3, :3] = Rotation.from_quat(rotation).as_matrix() @ (np.reshape(scale_shear, (3, 3))
                                                            if scale_shear is not None else np.eye(3))
    m[:3, 3] = position
    return m


def wing_events(raw):
    """(engage, disengage, seconds) of a one-step RearWing (Off <-> DownforceOne on SpeedMPH), else a reason."""
    from .fh4_granny_animation import COMPARE_OPERATIONS
    root = ET.fromstring(raw.decode("utf-8-sig", "replace").strip())
    parts = root.findall("Part")
    if [p.get("Name") for p in parts] != ["RearWing"]:
        return f"source animates {[p.get('Name') for p in parts]}, only a lone RearWing is supported"
    states = {s.get("Name"): s.findall("Trigger") for s in parts[0].findall("State")}
    default = parts[0].get("DefaultState")
    if len(states) != 2 or default not in states or any(len(t) != 1 for t in states.values()):
        return f"RearWing has {len(states)} states; only Off <-> one downforce state is supported"
    up, = states[default]
    down, = states[up.get("Target")]
    out = []
    for trigger in (up, down):
        conditions = trigger.findall("Condition")
        if len(conditions) != 1 or conditions[0].get("InputType") != "SpeedMPH":
            return "RearWing triggers on more than speed"
        op = COMPARE_OPERATIONS.get(conditions[0].get("Operator"))
        if op is None:
            return f"Unknown FM4 operator {conditions[0].get('Operator')}"
        value = float(conditions[0].get("Value"))
        if not 0 <= value < 999:
            # NASCAR roof flaps (CHE_2_MonteCarloSS_11, FOR_1_Fusion_11) open at <= -40 mph, backwards; the native
            # graph's speedmphlongitudinal parameter spans 0..999.
            return f"RearWing triggers at {value} mph, outside the 0..999 mph the native graph reads"
        out.append((op, value))
    if down.get("Target") != default:
        return "RearWing does not return to its default state"
    return out[0], out[1], float(up.get("Duration") or 1.0)


def sample_motion(skeleton_raw, animation_raw, dll):
    """{mesh bone: [(time, 4x4 world)]} over the source clip and its duration, from Granny's own evaluation."""
    from .research.granny_reader import G
    skeleton = G(inflate(skeleton_raw, dll))
    sroot = skeleton.read(skeleton.root_obj, skeleton.root_type)
    bones = [skeleton.deref(b) for b in skeleton.deref(sroot["Skeletons"][0])["Bones"]]
    meshes = {skeleton.deref(m)["Name"].casefold() for m in sroot["Meshes"]}
    buf = ctypes.create_string_buffer(animation_raw, len(animation_raw))
    handle = dll.GrannyReadEntireFileFromMemory(len(animation_raw), buf)
    if not handle:
        raise ValueError("Granny could not load the source animation")
    try:
        head = ctypes.string_at(handle, 32)
        count = struct.unpack_from("<I", head, 20)[0]
        sections = struct.unpack_from(f"<{count}Q", ctypes.string_at(struct.unpack_from("<Q", head, 24)[0], 8 * count))
        animation = G(inflate(animation_raw, dll))
        aroot = animation.read(animation.root_obj, animation.root_type)
        clip = animation.deref(aroot["Animations"][0])
        duration = clip["Duration"]
        tracks = {}
        for track in animation.deref(aroot["TrackGroups"][0])["TransformTracks"]:
            (section, offset), name = track[1], animation.deref(track)["Name"]
            tracks[name.casefold()] = sections[section] + offset + 12   # after Name (8) and Flags (4)
        times = np.linspace(0.0, duration, int(round(duration * 60)) + 1)
        world = {}
        for time in times:
            frame = []
            for bone in bones:
                name = bone["Name"].casefold()
                transform = bone["Transform"]
                position, rotation, scale_shear = transform[1:4], transform[4:8], transform[8:17]
                if name in tracks:
                    q, p = (ctypes.c_float * 4)(), (ctypes.c_float * 3)()
                    dll.GrannyEvaluateCurveAtT(4, True, False, tracks[name], False, duration, float(time), q,
                                               (ctypes.c_float * 4)(0, 0, 0, 1))
                    dll.GrannyEvaluateCurveAtT(3, False, False, tracks[name] + 16, False, duration, float(time), p,
                                               (ctypes.c_float * 3)(*position))
                    rotation, position = tuple(q), tuple(p)
                local = matrix(position, rotation, scale_shear)
                frame.append(local if bone["ParentIndex"] < 0 else frame[bone["ParentIndex"]] @ local)
            for bone, m in zip(bones, frame):
                if bone["Name"].casefold() in meshes:
                    world.setdefault(bone["Name"].casefold(), []).append((float(time), m))
        return world, duration
    finally:
        dll.GrannyFreeFile(handle)


def car_delta(rest, now):
    """Rigid motion (R, T) in car space that takes a part from its rest world pose to `now` (x' = R x + T)."""
    delta = now @ np.linalg.inv(rest)
    rotation = AXES @ delta[:3, :3] @ AXES.T
    u, _, vt = np.linalg.svd(rotation)
    rotation = u @ vt                                  # drop the mesh bones' constant scale
    return rotation, UNIT_M * (AXES @ delta[:3, 3])


def rig_wing(root, ir, grouped):
    """({component key: rig}, conditions, report) for an FM4 active rear wing, or ({}, None, report)."""
    from scipy.spatial.transform import Rotation
    from .fh4 import raw_member
    if os.environ.get("EXPANDED_GARAGE_ACTIVE_AERO") == "off":
        return {}, None, {"mode": "off"}
    events = raw_member(root, ir, EVENTS)
    if events is None:
        return {}, None, {}
    parsed = wing_events(events)
    if isinstance(parsed, str):
        return {}, None, {"reason": parsed}
    skeleton, animation = raw_member(root, ir, SKELETON), raw_member(root, ir, ANIMATION)
    dll = granny_dll()
    if skeleton is None or animation is None or dll is None:
        return {}, None, {"reason": "missing source clip" if dll else "no granny2_x64.dll (EXPANDED_GARAGE_GRANNY_DLL)"}
    world, duration = sample_motion(skeleton, animation, dll)
    keys = {k.casefold(): k for k in grouped["exterior"]}
    rigs = {}
    for bone, frames in sorted(world.items()):
        part = re.sub(r"_lod0$", "", bone)
        if part not in keys:
            continue
        component = keys[part]
        offsets = [np.asarray(d.positions, np.float64) for d in grouped["exterior"][component] if d.lod == 0]
        if not offsets:
            continue
        vertices = np.concatenate(offsets)
        pivot = vertices.mean(axis=0)
        rest = frames[0][1]
        half = len(frames) // 2
        clips = {}
        for state, span in (("open", frames[:half + 1]), ("close", frames[half:])):
            start, end = span[0][0], span[-1][0]
            picks = np.linspace(0, len(span) - 1, SAMPLES).round().astype(int)
            out = []
            for i in picks:
                time, now = span[i]
                rotation, translation = car_delta(rest, now)
                q = Rotation.from_matrix(rotation).as_quat()
                out.append(((time - start) / (end - start), tuple(map(float, q)),
                            tuple(map(float, rotation @ pivot + translation))))
            # The clips meet the bind exactly at rest (the source loop returns there to within 0.1 mm).
            rest_key = 0 if state == "open" else -1
            out[rest_key] = (out[rest_key][0], (0.0, 0.0, 0.0, 1.0), tuple(map(float, pivot)))
            clips[state] = out
        rise = np.linalg.norm(np.array(clips["open"][-1][2]) - pivot)
        rigs[component] = {"key": component, "bone": f"boneWing_{part}", "pivot": tuple(map(float, pivot)),
                           "clips": clips, "travel_m": float(rise),
                           "span_m": float(np.ptp(vertices[:, 0])),
                           "top": (float(pivot[0]), float(vertices[:, 1].max()), float(pivot[2]))}
    if not rigs:
        return {}, None, {"reason": "no animated source bone matches an exterior part"}
    engage, disengage, seconds = parsed
    report = {"parts": {k: {"bone": r["bone"], "travel_m": round(r["travel_m"], 4)} for k, r in rigs.items()},
              "engage": engage, "disengage": disengage, "seconds": seconds, "source_clip_s": round(duration, 4)}
    return rigs, (engage, disengage, seconds), report
