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


def rebase_skeleton(raw, spindle, basis=BASIS_X_TO_Z):
    loaded = load_granny(raw)
    rows = list(skeleton_rows(loaded))
    by_name = {row[0]: row for row in rows}
    wheel, shaft = by_name[STEERING_WHEEL], by_name[SPINDLE]
    if not np.allclose(shaft[-1], spindle, atol=0.002) or not np.allclose(wheel[-1][:3], spindle[:3], atol=0.002):
        raise ValueError("FM6 steering Modelbin and Granny use different bind axes")
    adapted = bytearray(loaded.sections_original[0])
    changed_binds = {i: basis @ bind for i, (name, _, _, _, _, bind) in enumerate(rows)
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


def steering_basis_matches(bind, source, basis=BASIS_X_TO_Z):
    return np.allclose(bind, basis @ source, atol=0.002)


def column_basis(spindle):
    """Signed axis permutation (4x4, rows = new axes in old local coordinates) for an X-column rig.

    The new local Z is the authored column (old local X); the new local X is whichever of the old
    +-Y/+-Z points most along the car's +X, as on native FH4 rigs (ACU, Aztek: X lateral, Z column)."""
    axes = np.asarray(spindle)[:3, :3]
    candidates = [(sign * axes[i] @ (1.0, 0.0, 0.0), i, sign) for i in (1, 2) for sign in (1.0, -1.0)]
    _, lateral, sign = max(candidates)
    basis = np.zeros((4, 4))
    basis[3, 3] = 1.0
    basis[0, lateral] = sign
    basis[2, 0] = 1.0
    basis[1, :3] = np.cross(basis[2, :3], basis[0, :3])
    if not np.allclose(np.abs(basis[:3, :3]).sum(axis=0), 1) or not np.isclose(np.linalg.det(basis), 1):
        raise ValueError("Steering basis is not a proper signed axis permutation")
    return basis


def read_skel(skel):
    """[name, parent, child, sibling, local 4x4] rows of a Modelbin Skel chunk; trailing bytes kept."""
    rows, pos = [], 2
    for _ in range(struct.unpack_from("<H", skel)[0]):
        length, = struct.unpack_from("<I", skel, pos)
        name = skel[pos + 4:pos + 4 + length].decode("ascii")
        pos += 4 + length
        parent, child, sibling, *values = struct.unpack_from("<3h16f", skel, pos)
        pos += 70
        rows.append([name, parent, child, sibling, np.asarray(values, dtype=np.float64).reshape(4, 4)])
    return rows, skel[pos:]


def write_skel(rows, tail):
    out = bytearray(struct.pack("<H", len(rows)))
    for name, parent, child, sibling, local in rows:
        out += fh4_model.string(name) + struct.pack("<3h16f", parent, child, sibling, *np.asarray(local).flat)
    return bytes(out + tail)


def skel_world(rows):
    world = []
    for _, parent, _, _, local in rows:
        world.append(local @ world[parent] if parent >= 0 else local)
    return world


def rebased_skel(skel, names, basis):
    """Skel payload with `names` rotated by `basis` in place and their children compensated."""
    rows, tail = read_skel(skel)
    world = skel_world(rows)
    changed = {i: basis @ world[i] for i, row in enumerate(rows) if row[0].casefold() in names}
    if not changed:
        return skel
    for i, row in enumerate(rows):
        parent = row[1]
        if i in changed or parent in changed:
            target = changed.get(i, world[i])
            row[4] = target @ np.linalg.inv(changed.get(parent, world[parent]) if parent >= 0 else np.eye(4))
    readback = skel_world(rows)
    for i in range(len(rows)):
        if not np.allclose(readback[i], changed.get(i, world[i]), atol=1e-5):
            raise ValueError("Steering Skel rebase moved an unrelated bone")
    return write_skel(rows, tail)


def _signed_rows(basis):
    """Signed permutation as (source axis, sign) per new axis: new_j = sign_j * old[source_j]."""
    source = np.argmax(np.abs(basis[:3, :3]), axis=1)
    return source, basis[np.arange(3), source]


def rotate_bound_vertices(raw, names, basis):
    """Express meshes bound to `names` in the rotated bone frame (positions, normals, tangents, boxes).

    Positions are int16x4 (w = normal X) with a per-mesh scale/centre, NORMAL is int16 (y, z) and
    TANGENTn is 10:10:10:2. A signed axis permutation is exact in all three encodings."""
    _, geometry = fh4.previous_readers()
    bones = fm7_assets.skeleton_world(raw)
    targets = {i for i, (name, _) in enumerate(bones) if name in names}
    if not targets:
        return raw, 0
    source, signs = _signed_rows(basis)
    out = bytearray(raw)
    base = np.frombuffer(raw, "u1").__array_interface__["data"][0]
    entries = list(geometry.blobs(raw))
    blobs = [b for b in entries if b["tag"] == "Mesh"]
    index_buffer = next((b for b in entries if b["tag"] == "IndB"), None)
    other, done, mine_rows, moved = set(), set(), set(), 0

    def flip(value):
        return int(np.clip(value, -32767, 32767))

    for blob, (views, bindings) in zip(blobs, fm7_assets.buffer_views(raw, geometry, 8), strict=True):
        bone, = struct.unpack_from("<h", raw, blob["offset"] + 8)
        indices = fm7_assets.draw_indices(raw, geometry, blob["offset"] + 8, index_buffer)
        used = np.unique(indices - indices.min()) if indices.size else np.empty(0, dtype=np.int64)
        streams = []
        for token in bindings:
            layout, block = views[token]
            start = block.__array_interface__["data"][0] - base
            streams.append((layout, start, token[3], len(block)))
            (mine_rows if bone in targets else other).update((start + used * token[3]).tolist())
        if bone not in targets:
            continue
        position = next(((s, at) for layout, s, stride, _ in streams
                         for key, (fmt, at) in layout.items() if key == ("POSITION", 0)
                         for s in [(s, stride, fmt)]), None)
        normal = next(((s, at) for layout, s, stride, _ in streams
                       for key, (fmt, at) in layout.items() if key == ("NORMAL", 0)
                       for s in [(s, stride, fmt)]), None)
        tangents = [((s, stride, fmt), at) for layout, s, stride, _ in streams
                    for key, (fmt, at) in layout.items() if key[0] == "TANGENT"]
        for (_, _, fmt), _ in [p for p in (position, normal, *tangents) if p is not None]:
            if fmt not in (13, 37, 24):
                raise ValueError(f"Unsupported steering vertex encoding {fmt}")
        if position is not None and position[0][2] != 13 or normal is not None and normal[0][2] != 37:
            raise ValueError("Unsupported steering position/normal encoding")
        for r in used.tolist():
            pos_at = position[0][0] + r * position[0][1] + position[1] if position else None
            nrm_at = normal[0][0] + r * normal[0][1] + normal[1] if normal else None
            key = pos_at if pos_at is not None else nrm_at
            if key in done:
                continue
            done.add(key)
            q = list(struct.unpack_from("<4h", out, pos_at)) if pos_at is not None else None
            if nrm_at is not None:
                ny, nz = struct.unpack_from("<2h", out, nrm_at)
                old_n = (q[3] if q else 0, ny, nz)
                new_n = [flip(signs[j] * old_n[source[j]]) for j in range(3)]
                struct.pack_into("<2h", out, nrm_at, new_n[1], new_n[2])
            if q is not None:
                new_q = [flip(signs[j] * q[source[j]]) for j in range(3)]
                struct.pack_into("<4h", out, pos_at, *new_q, new_n[0] if nrm_at is not None else q[3])
            for (s, stride, _), at in tangents:
                at_row = s + r * stride + at
                value, = struct.unpack_from("<I", out, at_row)
                fields = [(value >> (10 * k)) & 1023 for k in range(3)]
                new = [fields[source[j]] if signs[j] > 0 else 1023 - fields[source[j]] for j in range(3)]
                struct.pack_into("<I", out, at_row, new[0] | new[1] << 10 | new[2] << 20 | (value & (3 << 30)))
        end = blob["offset"] + blob["size"]
        scale = struct.unpack_from("<3f", raw, end - 32)
        center = struct.unpack_from("<3f", raw, end - 16)
        struct.pack_into("<3f", out, end - 32, *[scale[source[j]] for j in range(3)])
        struct.pack_into("<3f", out, end - 16, *[signs[j] * center[source[j]] for j in range(3)])
        moved += 1
    if mine_rows & other:
        raise ValueError("Steering vertices share rows with meshes on other bones")
    return rotate_mesh_boxes(bytes(out), targets, source, signs), moved


def rotate_mesh_boxes(raw, targets, source, signs):
    chunks = list(fm7_assets.chunks(raw))
    changed = False
    for i, chunk in enumerate(chunks):
        if chunk.name != "Mesh" or struct.unpack_from("<h", chunk.data, 8)[0] not in targets:
            continue
        meta = []
        for tag, flags, value in chunk.meta:
            if tag == "BBox" and len(value) == 24:
                lo, hi = np.asarray(struct.unpack("<3f", value[:12])), np.asarray(struct.unpack("<3f", value[12:]))
                a = np.array([signs[j] * lo[source[j]] for j in range(3)])
                b = np.array([signs[j] * hi[source[j]] for j in range(3)])
                value = struct.pack("<6f", *np.minimum(a, b), *np.maximum(a, b))
                changed = True
            meta.append((tag, flags, value))
        chunks[i] = fh4_model.Chunk(chunk.name, chunk.version, chunk.data, tuple(meta))
    return fh4_model.bundle(chunks) if changed else raw


def adapt_steering(members, media):
    model = members[f"scene/{media}_skeleton.modelbin"]
    spindle = dict(fm7_assets.skeleton_world(model)).get(SPINDLE)
    normal = steering_normal(members, spindle) if spindle is not None else None
    if normal is None:
        return {"action": "no qualified rim plane"}
    report = {"rim_normal_abs_local": normal.round(4).tolist(), "action": "source bind retained"}
    if normal[0] >= 0.98:
        member = f"scene/{media}_skeleton.gr2"
        basis = column_basis(spindle)
        legacy = os.environ.get("EXPANDED_GARAGE_FM6_STEERING") == "granny-only"
        if legacy:
            basis = BASIS_X_TO_Z
        members[member] = rebase_skeleton(members[member], spindle, basis)
        report.update(action="Granny local Z aligned with authored rim normal", member=member,
                      basis=basis[:3, :3].astype(int).tolist())
        if not legacy:
            # The Granny rest pose places the rim (owner, Celica edge-on after fm6-runtime-01): the vertices
            # bound to the wheel bones are re-expressed in the rotated frame, as is every Modelbin Skel copy.
            names = (STEERING_WHEEL, SPINDLE)
            vertices, skeletons = 0, 0
            for path, data in list(members.items()):
                if not path.endswith(".modelbin"):
                    continue
                chunks = list(fm7_assets.chunks(data))
                index = next((i for i, c in enumerate(chunks) if c.name == "Skel"), None)
                if index is None or not any(n in names for n, _ in fm7_assets.skeleton_world(data)):
                    continue
                data, count = rotate_bound_vertices(data, names, basis)
                chunks = list(fm7_assets.chunks(data))
                skel = chunks[index]
                chunks[index] = fh4_model.Chunk(skel.name, skel.version, rebased_skel(skel.data, names, basis),
                                                skel.meta)
                members[path] = fh4_model.bundle(chunks)
                vertices += count
                skeletons += 1
            report.update(rotated_meshes=vertices, rebased_modelbin_skeletons=skeletons)
    return report


ANCHOR_SIDE_LIMIT_M = 0.05


def granny_rows(raw):
    """Granny skeleton rows with exact-case names, local pose, scale/shear, inverse bind and LOD error."""
    loaded = load_granny(raw)
    section = loaded.sections_original[0]
    rows = []
    for name, offset, parent, flags, pose, bind in skeleton_rows(loaded):
        links = {p.source_offset: p.target.offset for p in loaded.pointer_fixups
                 if p.source_section == p.target.section == 0}
        at = links[offset]
        exact = section[at:section.index(0, at)].decode("ascii")
        scale = struct.unpack_from("<9f", section, offset + 8 + 8 + 28)
        lod_error, = struct.unpack_from("<f", section, offset + 144)
        rows.append({"name": exact, "parent": parent, "flags": flags, "translation": tuple(pose[:3]),
                     "rotation": tuple(pose[3:]), "scale": scale, "bind": bind, "lod_error": lod_error})
    return rows


def add_driver_anchors(members, media):
    """FH4 driver IK anchors on an FM6 rig, placed from the steering spindle with native donor offsets.

    FM6 rigs carry only a generic `driver` bone at (0, 0.1, -0.1) and FM6's own avatar clips; FH4 seats
    the avatar on anchor_butt, the pedal anchors, the shifter and both hands (Modelbin and Granny
    skeletons plus IKAnchorBones.xml, as on every native car). Without them the avatar stood at the
    default place: beside the wheel on the right-hand-drive Celica, in the air in the E23 (owner)."""
    if os.environ.get("EXPANDED_GARAGE_FM6_DRIVER_ANCHORS") == "off":
        return {"action": "EXPANDED_GARAGE_FM6_DRIVER_ANCHORS=off"}
    from . import fh4_driver_rig
    skeleton_path = f"scene/{media}_skeleton.modelbin"
    granny_path = f"scene/{media}_skeleton.gr2"
    rows, _ = read_skel(next(c.data for c in fm7_assets.chunks(members[skeleton_path]) if c.name == "Skel"))
    names = [row[0].casefold() for row in rows]
    if any(name.startswith("anchor_") for name in names):
        return {"action": "source anchors retained"}
    if SPINDLE not in names or "root" not in names:
        return {"action": "no steering spindle"}
    world = skel_world(rows)
    spindle_at = names.index(SPINDLE)
    spindle = world[spindle_at]
    x = float(spindle[3, 0])
    side = "R" if x > ANCHOR_SIDE_LIMIT_M else "L"
    centre = abs(x) <= ANCHOR_SIDE_LIMIT_M
    rig = fh4_driver_rig.load_rig()
    mirror = side != rig["driver_side"]
    added = {}   # name -> (parent name, world 4x4)
    for entry in rig["bones"]:
        rotation = tuple(entry["rotation"])
        if mirror:
            rx, ry, rz, rw = rotation
            rotation = (rx, -ry, -rz, rw)
        if entry["parent"] == "root":
            offset = np.array(entry["offset_from_steering_m"]) * ((-1.0 if mirror else 1.0), 1.0, 1.0)
            if centre and entry["name"] == "anchor_shifter":
                # Single seat on the centre line (E23): no lever beside the seat, the shift hand stays on
                # the wheel (right-hand anchor), not 0.36 m outside the tub.
                local = next(e for e in rig["bones"] if e["name"] == "anchor_righthand")["local_m"]
                offset = np.asarray(local) @ spindle[:3, :3]
            local = fh4_model.transform(tuple((spindle[3, :3] + offset).tolist()), rotation)
            added[entry["name"]] = ("root", local)
        else:
            parent = entry["parent"]
            parent_world = (spindle if parent.casefold() == SPINDLE else added[parent][1])
            local = fh4_model.transform(tuple(entry["local_m"]), rotation)
            added[entry["name"]] = (parent, local @ parent_world)
    report = {"donor": rig["donor"], "driver_side": "centre" if centre else side, "mirrored": mirror,
              "spindle_m": spindle[3, :3].round(4).tolist(), "bones": list(added)}

    def appended(skel):
        rows, tail = read_skel(skel)
        index = {row[0].casefold(): i for i, row in enumerate(rows)}
        if any(name.casefold() in index for name in added):
            raise ValueError("Driver anchor already in a Modelbin skeleton")
        world = skel_world(rows)
        for name, (parent, bone_world) in added.items():
            p = index[parent.casefold()]
            rows.append([name, p, -1, -1, bone_world @ np.linalg.inv(world[p])])
            world.append(bone_world)
            index[name.casefold()] = len(rows) - 1
            children = [i for i, row in enumerate(rows[:-1]) if row[1] == p]
            if children:
                last = children[0]
                while rows[last][3] >= 0:
                    last = rows[last][3]
                rows[last][3] = len(rows) - 1
            else:
                rows[p][2] = len(rows) - 1
        readback = skel_world(rows)
        for name, (_, bone_world) in added.items():
            if not np.allclose(readback[index[name.casefold()]], bone_world, atol=1e-5):
                raise ValueError("Driver anchor Modelbin readback")
        return write_skel(rows, tail)

    base_names = names
    patched = 0
    for path, data in list(members.items()):
        if not path.endswith(".modelbin"):
            continue
        chunks = list(fm7_assets.chunks(data))
        at = next((i for i, c in enumerate(chunks) if c.name == "Skel"), None)
        if at is None:
            continue
        own = [row[0].casefold() for row in read_skel(chunks[at].data)[0]]
        if own != base_names:
            continue
        chunks[at] = fh4_model.Chunk(chunks[at].name, chunks[at].version, appended(chunks[at].data), chunks[at].meta)
        members[path] = fh4_model.bundle(chunks)
        patched += 1
    if not patched:
        raise ValueError("Driver anchors found no Modelbin carrying the scene skeleton")

    granny = granny_rows(members[granny_path])
    lookup = {row["name"].casefold(): i for i, row in enumerate(granny)}
    identity = (1, 0, 0, 0, 1, 0, 0, 0, 1)
    if any(not np.allclose(row["scale"], identity, atol=1e-5) for row in granny):
        raise ValueError("FM6 Granny rig with scale/shear is outside the anchor writer")
    floor = min(row["lod_error"] for row in granny)
    bones, errors = [], []
    for i, row in enumerate(granny):
        bones.append(fh4_model.Bone(row["name"], row["parent"], row["translation"], _unit(row["rotation"])))
        errors.append(row["lod_error"])
    binds = [row["bind"] for row in granny]
    for name, (parent, bone_world) in added.items():
        p = lookup[parent.casefold()]
        local = bone_world @ np.linalg.inv(binds[p])
        bones.append(fh4_model.Bone(name, p, tuple(local[3, :3].tolist()), _unit(quaternion(local))))
        binds.append(bone_world)
        lookup[name.casefold()] = len(bones) - 1
        errors.append(floor)
    data = fh4_runtime_rig.skeleton_file(media, bones, grouped=False, lod_errors=errors)
    check = granny_rows(data)
    if [r["name"] for r in check] != [b.name for b in bones]:
        raise ValueError("Driver anchor Granny readback names")
    for row, bind in zip(check, binds, strict=True):
        if not np.allclose(row["bind"], bind, atol=2e-3):
            raise ValueError(f"Driver anchor Granny bind readback: {row['name']}")
    members[granny_path] = data
    members["ikanchorbones.xml"] = fh4_driver_rig.ik_anchor_xml()
    fh4_driver_rig.validate_ik_anchor_xml(members["ikanchorbones.xml"], [b.name for b in bones])
    report.update(modelbin_skeletons=patched, granny_bones=len(bones), member=granny_path)
    return report


def _unit(rotation):
    q = np.asarray(rotation, dtype=np.float64)
    return tuple((q / np.linalg.norm(q)).tolist())
