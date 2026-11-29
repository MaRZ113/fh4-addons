"""Align FM6 steering rigs that use their local X axis with FH4's local Z."""

from pathlib import Path
import os
import struct
import sys
import zlib

import numpy as np

from . import fh4, fh4_model, fh4_runtime_rig, fm7_assets
from .research.extract_driver_rig import quaternion


STEERING_WHEEL = "bonesteeringwheel"
SPINDLE = "bonesteeringwheelspindle"
BASIS_X_TO_Z = np.array(((0, 1, 0, 0), (0, 0, 1, 0), (1, 0, 0, 0), (0, 0, 0, 1)))


def steering_normal(members, spindle):
    """Measure the rim plane from draws attached to the spindle, in spindle space."""
    _, geometry = fh4.previous_readers()
    vertices = []
    for member, data in members.items():
        if "/interior/" not in member or not member.endswith(".modelbin"):
            continue
        bones = fm7_assets.skeleton_world(data)
        if not any(name == SPINDLE for name, _ in bones):
            continue
        meshes = (c for c in fm7_assets.chunks(data) if c.name == "Mesh")
        for mesh, (views, bindings) in zip(meshes, fm7_assets.buffer_views(data, geometry, 8), strict=True):
            bone, lod = struct.unpack_from("<hH", mesh.data, 8)
            if not 0 <= bone < len(bones) or bones[bone][0] != SPINDLE or not lod & 2:
                continue
            matrix = bones[bone][1]
            if not np.allclose(matrix, spindle, atol=0.002):
                continue
            for binding in bindings:
                layout, payload = views[binding]
                if not binding[-1] or ("POSITION", 0) not in layout:
                    continue
                kind, offset = layout["POSITION", 0][:2]
                if kind != 13:
                    continue
                scale = struct.unpack_from("<3f", mesh.data, len(mesh.data) - 32)
                center = struct.unpack_from("<3f", mesh.data, len(mesh.data) - 16)
                positions = payload[:, offset:offset + 6].copy().view("<i2") / 32767 * scale + center
                vertices.append(positions)
                break
    if not vertices:
        return None
    points = np.unique(np.vstack(vertices), axis=0)
    _, extents, axes = np.linalg.svd(points - points.mean(axis=0), full_matrices=False)
    if len(extents) != 3 or extents[1] == 0 or extents[2] > 0.4 * extents[1]:
        return None
    return abs(axes[-1])


def load_granny(raw):
    """Use the local Granny decoder for Oodle1 sections and relocation readback."""
    fallback = Path(__file__).resolve().parents[1] / ".scratch/phase7/toolchain/blendergranny"
    checkout = Path(os.environ.get("EXPANDED_GARAGE_GRANNY_TOOLS", fallback))
    if checkout.is_dir():
        sys.path.insert(0, str(checkout))
    try:
        from io_scene_gr2.gr2.file import read_gr2_bytes
        from io_scene_gr2.gr2.fixup import load_sections
    except ImportError as error:
        raise ValueError(f"FM6 steering rebase needs blendergranny: {checkout}") from error
    finally:
        if checkout.is_dir():
            sys.path.pop(0)
    return load_sections(read_gr2_bytes(raw))


def skeleton_rows(loaded):
    header = loaded.gr2.header
    raw = loaded.sections_original[0]
    if header.root_object != (0, 0) or header.pointer_size != 64 or struct.unpack_from("<I", raw, 48) != (1,):
        raise ValueError("Unexpected FM6 Granny skeleton root")
    links = {p.source_offset: p.target.offset for p in loaded.pointer_fixups
             if p.source_section == p.target.section == 0}
    root = links[links[52]]
    count, = struct.unpack_from("<I", raw, root + 8)
    start = links[root + 12]
    for offset in range(start, start + count * fh4_runtime_rig.BONE_SIZE, fh4_runtime_rig.BONE_SIZE):
        name_at = links[offset]
        name = raw[name_at:raw.index(0, name_at)].decode("ascii").casefold()
        parent, flags, *pose = struct.unpack_from("<iI3f4f", raw, offset + 8)
        bind = np.linalg.inv(np.asarray(struct.unpack_from("<16f", raw, offset + 80)).reshape(4, 4))
        yield name, offset, parent, flags, pose, bind


def rebase_skeleton(raw, spindle):
    loaded = load_granny(raw)
    rows = list(skeleton_rows(loaded))
    by_name = {row[0]: row for row in rows}
    wheel, shaft = by_name[STEERING_WHEEL], by_name[SPINDLE]
    if not np.allclose(shaft[-1], spindle, atol=0.002) or not np.allclose(wheel[-1][:3], spindle[:3], atol=0.002):
        raise ValueError("FM6 steering Modelbin and Granny use different bind axes")
    adapted = bytearray(loaded.sections_original[0])
    changed_binds = {i: BASIS_X_TO_Z @ bind for i, (name, _, _, _, _, bind) in enumerate(rows)
                     if name in (STEERING_WHEEL, SPINDLE)}
    for i, (_, offset, parent, flags, pose, bind) in enumerate(rows):
        if i not in changed_binds and parent not in changed_binds:
            continue
        if flags & ~3 or parent < 0:
            raise ValueError("FM6 steering subtree contains an unsupported transform")
        if not np.allclose(fh4_model.transform(pose[:3], pose[3:]) @ rows[parent][-1], bind, atol=0.002):
            raise ValueError("FM6 steering local pose disagrees with its inverse bind")
        world = changed_binds.get(i, bind)
        local = world @ np.linalg.inv(changed_binds.get(parent, rows[parent][-1]))
        if not np.allclose(local[:3, :3] @ local[:3, :3].T, np.eye(3), atol=0.002):
            raise ValueError("Non-rigid FM6 steering basis")
        struct.pack_into("<I3f4f", adapted, offset + 12, 3, *local[3, :3], *quaternion(local))
        if i in changed_binds:
            struct.pack_into("<16f", adapted, offset + 80, *np.linalg.inv(world).flat)

    # Keep the original container layout and fixup data. Section 0 becomes
    # uncompressed; subsequent file offsets move by its payload size delta.
    section = loaded.gr2.sections[0]
    start, end = section.data_offset, section.data_offset + section.data_size
    delta = len(adapted) - section.data_size
    out = bytearray(raw[:start] + adapted + raw[end:])
    table = 32 + loaded.gr2.header.section_array_offset
    for item in loaded.gr2.sections:
        offset = table + item.index * fh4_runtime_rig.SECTION.size
        for field in (4, 28, 36):
            original, = struct.unpack_from("<I", raw, offset + field)
            if original >= end:
                struct.pack_into("<I", out, offset + field, original + delta)
    struct.pack_into("<I", out, table, 0)
    struct.pack_into("<I", out, table + 8, len(adapted))
    struct.pack_into("<II", out, 36, len(out), zlib.crc32(out[fh4_runtime_rig.HEADER_SIZE:]))
    output = bytes(out)
    checked = load_granny(output)
    if (checked.pointer_fixups != loaded.pointer_fixups or checked.mixed_marshalling_fixups != loaded.mixed_marshalling_fixups
            or checked.sections_original[1:] != loaded.sections_original[1:]):
        raise ValueError("FM6 steering rebase changed Granny section dependencies")
    readback = list(skeleton_rows(checked))
    for i, ((name, _, parent, _, pose, bind), original) in enumerate(zip(readback, rows, strict=True)):
        if (name != original[0] or not np.allclose(bind, changed_binds.get(i, original[-1]), atol=0.002)
                or not np.allclose(bind[3], original[-1][3], atol=0.002)):
            raise ValueError("FM6 steering rebase changed an authored rest position")
        if i in changed_binds or parent in changed_binds:
            local = fh4_model.transform(pose[:3], pose[3:])
            if not np.allclose(local @ readback[parent][-1], bind, atol=0.002):
                raise ValueError("FM6 steering rebase failed local pose readback")
    return output


def steering_basis_matches(bind, source):
    return np.allclose(bind, BASIS_X_TO_Z @ source, atol=0.002)


def adapt_steering(members, media):
    model = members[f"scene/{media}_skeleton.modelbin"]
    spindle = dict(fm7_assets.skeleton_world(model)).get(SPINDLE)
    normal = steering_normal(members, spindle) if spindle is not None else None
    if normal is None:
        return {"action": "no qualified rim plane"}
    report = {"rim_normal_abs_local": normal.round(4).tolist(), "action": "source bind retained"}
    if normal[0] >= 0.98:
        member = f"scene/{media}_skeleton.gr2"
        members[member] = rebase_skeleton(members[member], spindle)
        report.update(action="Granny local Z aligned with authored rim normal", member=member)
    return report
