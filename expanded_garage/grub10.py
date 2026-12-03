"""Read Grub 1.0 bundles (FM5, FH2) and lift them to the Grub 1.1 layout the FM6/FM7 path reads.

Grub 1.0 differs from 1.1 in the bundle header only: 16 bytes with a u16 blob count at +6 and no separate
count field (1.1: 20 bytes, u32 count at +16). Blob records (24 bytes) and metadata records (8 bytes) are the
same. FM5/FH2 also carry three older blob versions, lifted here to what FM6 ships, per ForzaTools.Bundles:

- Mesh 1.7 -> 1.8: 1.8 appends PositionScale and PositionTranslate (two float4). With the vertex re-encoding
  below they carry the quantisation of the position buffer; a mesh without converted positions gets identity.
- Modl 1.1 -> 1.2: 1.2 appends DecompressFlags and one padding byte (both 0).
- Skel 0.0 -> 1.0: 1.0 appends a length-prefixed attribute sidecar; an empty one is a u32 zero (FM6's value).

Blob versions of VLay 1.1, VerB/IndB/MBuf/MatI 1.0, Mrph 0.0, MATL 1.0, MTPR 2.0 and TXCB 2.0 already match FM6.
MatI (and any other blob that nests a Grub 1.0 bundle) is lifted recursively. The vertex streams themselves use
older formats in FM5/FH2 and are re-encoded to FM6's (``fm6_vertices``); after that the existing FM6/FM7 bridge
(ForzaTech Studio, FH4 target) and ``fh4_modelbin_geometry`` accept the models.
"""

import struct

import numpy as np

from . import fh4_model

MAGIC = 0x47727562
HEADER_10 = struct.Struct("<IBBHII")
IDENTITY_POSITION = struct.pack("<8f", 1, 1, 1, 1, 0, 0, 0, 0)
LIFTS = {"Mesh": ((1, 7), (1, 8)), "Modl": ((1, 1), (1, 2)), "Skel": ((0, 0), (1, 0))}


def version(raw):
    """(major, minor) of a Grub bundle, or None when the bytes are not one."""
    if len(raw) < 16 or struct.unpack_from("<I", raw)[0] != MAGIC:
        return None
    return raw[4], raw[5]


def chunks(raw):
    """Every blob of a Grub 1.0 or 1.1 bundle as fh4_model.Chunk, metadata flags and order preserved."""
    ver = version(raw)
    if ver == (1, 1):
        _, _, _, _, header, total, count = fh4_model.HEADER.unpack_from(raw)
        base = fh4_model.HEADER.size
    elif ver == (1, 0):
        _, _, _, count, header, total = HEADER_10.unpack_from(raw)
        base = HEADER_10.size
    else:
        raise ValueError(f"Expected a Grub 1.0 or 1.1 bundle, found {ver}")
    if total != len(raw):
        raise ValueError("Grub total size does not match the bytes")
    floor = base + count * fh4_model.BLOB.size
    if not floor <= header <= total:
        raise ValueError("Invalid Grub header size")
    out = []
    for i in range(count):
        tag, major, minor, fields, table, start, size, mirror = fh4_model.BLOB.unpack_from(
            raw, base + i * fh4_model.BLOB.size)
        if not header <= start <= start + size <= total or mirror != size:
            raise ValueError("Invalid Grub payload extent")
        meta = []
        for at in range(table, table + fields * fh4_model.METADATA.size, fh4_model.METADATA.size):
            item, flags, offset = fh4_model.METADATA.unpack_from(raw, at)
            stop = at + offset + (flags >> 4)
            if not floor <= at <= at + offset <= stop <= header:
                raise ValueError("Invalid Grub metadata extent")
            meta.append((item.to_bytes(4, "big").decode("ascii"), flags & 15, raw[at + offset:stop]))
        out.append(fh4_model.Chunk(tag.to_bytes(4, "big").decode("ascii"), (major, minor),
                                   raw[start:start + size], tuple(meta)))
    return out


def lift_chunk(chunk):
    if version(chunk.data) == (1, 0):  # MatI (and MATL) blobs nest a whole bundle of their own
        return fh4_model.Chunk(chunk.name, chunk.version, lift(chunk.data, vertices=False), chunk.meta)
    if (chunk.name, chunk.version) == ("MNCL", (1, 0)):
        return fh4_model.Chunk(chunk.name, (1, 1), manufacturer_colors_11(chunk.data), chunk.meta)
    rule = LIFTS.get(chunk.name)
    if rule is None or chunk.version == rule[1]:
        return chunk
    if chunk.version != rule[0]:
        raise ValueError(f"Unsupported {chunk.name} {chunk.version} in a Grub 1.0 bundle")
    tail = {"Mesh": IDENTITY_POSITION, "Modl": b"\0\0", "Skel": b"\0\0\0\0"}[chunk.name]
    return fh4_model.Chunk(chunk.name, rule[1], chunk.data + tail, chunk.meta)


def manufacturer_colors_11(data):
    """MNCL 1.0 -> 1.1 (manufacturercolors.bin): each layer's u16 id widens to u32 (FM6 and FH4 store 1.1).

    Layout: u8 colour count; per colour a u8 layer count (2 for two-tone paints) and per layer the id (u16 in 1.0,
    u32 in 1.1), three float RGB and a varint-length material path. Measured on ALF_Giulietta_11: FH2 780 bytes ->
    FM6 798 (9 one-layer colours), every other byte identical."""
    out = bytearray(data[:1])
    for start, stop, layer in mncl_layers(data, 2):
        out += data[start:layer] + struct.pack("<I", struct.unpack_from("<H", data, layer)[0]) + data[layer + 2:stop]
    return bytes(out)


def mncl_layers(data, id_size):
    """(start, stop, id offset) of each MNCL layer record; ``start`` includes a colour's layer count byte."""
    at, out = 1, []
    for _ in range(data[0]):
        layers, start = data[at], at
        at += 1
        for _ in range(layers):
            layer = at
            at += id_size + 12
            length, shift = 0, 0
            while True:
                byte = data[at]
                length |= (byte & 127) << shift
                at += 1
                shift += 7
                if byte < 128:
                    break
            at += length
            out.append((start, at, layer))
            start = at
    if at != len(data):
        raise ValueError("Unexpected MNCL tail")
    return out


def lift(raw, *, vertices=True):
    """Grub 1.1 bytes for a Grub 1.0 bundle (unchanged bytes for anything else).

    With ``vertices`` the FM5/FH2 vertex streams are also re-encoded to the FM6 formats (see ``fm6_vertices``)."""
    if version(raw) != (1, 0):
        return raw
    parsed = chunks(raw)
    if vertices:
        parsed = fm6_vertices(parsed)
    return fh4_model.bundle([lift_chunk(c) for c in parsed])


# --- Vertex streams -------------------------------------------------------------------------------------------------
# Measured on the same car in FM5 and FM6 (ALF_Giulietta_11 body, identical UVs and normals vertex for vertex):
#   FM5/FH2  slot 0 POSITION R32G32B32_FLOAT (6), Mesh 1.7 has no position transform
#            slot 1 NORMAL R16G16B16A16_FLOAT (10) = (x, y, z, 0); TANGENTn R16G16B16A16_FLOAT = (x, y, z, +-1)
#   FM6      slot 0 POSITION R16G16B16A16_SNORM (13) = ((p - translate) / scale, normal.x); Mesh 1.8 scale/translate
#            per axis with w = 0; slot 1 NORMAL R16G16_SNORM (37) = (normal.y, normal.z);
#            TANGENTn R10G10B10A2_UNORM (24) = ((t + 1) / 2 * 1023, w 3 for +1 and 0 for -1)
# VLay keeps one packed-format code per element: FM5 position 3, normal/tangent 9; FM6 0x31, 0x34, 0x30.
# ForzaTech Studio's own FH2 -> FM6 element conversion takes the normal's (x, y) and clamps tangents to [0, 1]
# before remapping, so it is not used here.
MESH_STREAMS = 53          # i32 count, then {i32 buffer id, u32 slot, u32 stride, u32 offset} (Mesh 1.7/1.8)
MESH_INDEX = 17            # i32 index buffer id, offset, first index, base vertex, index count
MESH_LAYOUT = 49
TARGET = {("POSITION", 6): (13, 0x31, 8), ("NORMAL", 10): (37, 0x34, 4), ("TANGENT", 10): (24, 0x30, 4)}
SIZES = {6: 12, 10: 8, 13: 8, 24: 4, 28: 4, 31: 4, 34: 4, 35: 4, 36: 4, 37: 4, 41: 4}


def ident(chunk):
    value = next((data for tag, _, data in chunk.meta if tag == "Id  "), None)
    return struct.unpack("<i", value)[0] if value else None


def layout(data):
    """(names, elements, code offset) of a VLay 1.1 blob; element = [name, index, slot, fmt, record offset]."""
    pos = 2
    names = []
    for _ in range(struct.unpack_from("<H", data)[0]):
        size, = struct.unpack_from("<I", data, pos)
        names.append(data[pos + 4:pos + 4 + size].decode("ascii"))
        pos += 4 + size
    count, = struct.unpack_from("<H", data, pos)
    pos += 2
    elements = []
    for _ in range(count):
        name, index, slot, _, fmt, offset, _ = struct.unpack_from("<4h3i", data, pos)
        if offset != -1:
            raise ValueError("Expected append-aligned vertex elements")
        elements.append([names[name], index, slot, fmt, pos])
        pos += 20
    return names, elements, pos


def buffer(data):
    count, size, stride, sub, fmt = struct.unpack_from("<iiHBxI", data)
    if size != count * stride or len(data) < 16 + size:
        raise ValueError("Unexpected vertex buffer header")
    return np.frombuffer(data, np.uint8, size, 16).reshape(count, stride), sub, fmt


def snorm16(values):
    return np.clip(np.rint(values * 32767), -32767, 32767).astype("<i2")


def fm6_vertices(parsed):
    """Re-encode FM5/FH2 position, normal and tangent streams of one bundle to FM6 formats (geometry unchanged)."""
    by_id = {(c.name, ident(c)): i for i, c in enumerate(parsed)}
    # Mesh.VertexLayoutIndex is the layout's position among the VLay blobs (the position-only layout carries Id -1);
    # vertex and index buffers are named by their Id metadata.
    vlay_at = [i for i, c in enumerate(parsed) if c.name == "VLay"]
    layouts = {k: layout(parsed[i].data) for k, i in enumerate(vlay_at)}
    if not any(e[3] in (6, 10) for _, els, _ in layouts.values() for e in els):
        return parsed
    meshes = []
    for i, c in enumerate(parsed):
        if c.name != "Mesh":
            continue
        d = c.data
        ib, _, first, base, count = struct.unpack_from("<5i", d, MESH_INDEX)
        lay, = struct.unpack_from("<i", d, MESH_LAYOUT)
        n, = struct.unpack_from("<i", d, MESH_STREAMS)
        streams = [list(struct.unpack_from("<iIII", d, MESH_STREAMS + 4 + 16 * s)) for s in range(n)]
        meshes.append((i, ib, first, base, count, lay, streams))
    # which layout describes each buffer, per slot
    described = {}
    for _, _, _, _, _, lay, streams in meshes:
        for buf, slot, _, _ in streams:
            els = [e for e in layouts[lay][1] if e[2] == slot]
            key = tuple((e[0], e[1], e[3]) for e in els)
            if described.setdefault(buf, key) != key:
                raise ValueError(f"Vertex buffer {buf} is read through two different layouts")
    out = list(parsed)
    # normal.x per position vertex, gathered through the index lists
    nx = {}
    for _, ib, first, base, count, lay, streams in meshes:
        pos = next((s for s in streams if s[1] == 0), None)
        att = next((s for s in streams if s[1] == 1), None)
        els = layouts[lay][1]
        if pos is None or att is None or not any(e[0] == "NORMAL" and e[3] == 10 and e[2] == 1 for e in els):
            continue
        rows, _, _ = buffer(parsed[by_id[("VerB", att[0])]].data)
        offset = 0
        for e in [e for e in els if e[2] == 1]:
            if e[0] == "NORMAL" and e[3] == 10:
                break
            offset += SIZES[e[3]]
        normal_x = rows[:, offset:offset + 2].copy().view("<f2")[:, 0].astype(np.float32)
        idx_rows, _, _ = buffer(parsed[by_id[("IndB", ib)]].data)
        indices = idx_rows.reshape(-1).view("<u4" if idx_rows.shape[1] == 4 else "<u2")[first:first + count].astype(np.int64)
        indices += base
        target = nx.setdefault(pos[0], {})
        pv = indices + pos[3] // pos[2]
        bv = indices + att[3] // att[2]
        for p, b in zip(pv.tolist(), bv.tolist()):
            target[p] = normal_x[b]
    transforms = {}
    for (name, bid), i in by_id.items():
        if name != "VerB" or bid not in described:
            continue
        key = described[bid]
        if not any((n, f) in TARGET for n, _, f in key):
            continue
        rows, sub, fmt = buffer(parsed[i].data)
        columns, offset = [], 0
        for n, index, f in key:
            size = SIZES[f]
            col = rows[:, offset:offset + size]
            offset += size
            if (n, f) == ("POSITION", 6):
                p = col.copy().view("<f4").reshape(-1, 3)
                low, high = p.min(0), p.max(0)
                scale = np.where(high > low, (high - low) / 2, 1).astype(np.float32)
                centre = ((high + low) / 2).astype(np.float32)
                transforms[bid] = (scale, centre)
                w = np.zeros(len(p), np.float32)
                for v, x in nx.get(bid, {}).items():
                    w[v] = x
                col = np.concatenate([snorm16((p - centre) / scale), snorm16(w)[:, None]], 1).view(np.uint8)
            elif (n, f) == ("NORMAL", 10):
                col = snorm16(col.copy().view("<f2").reshape(-1, 4)[:, 1:3].astype(np.float32)).view(np.uint8)
            elif (n, f) == ("TANGENT", 10):
                t = col.copy().view("<f2").reshape(-1, 4).astype(np.float32)
                bits = np.clip(np.rint((t[:, :3] + 1) / 2 * 1023), 0, 1023).astype(np.uint32)
                packed = bits[:, 0] | bits[:, 1] << 10 | bits[:, 2] << 20 | np.where(t[:, 3] < 0, 0, 3).astype(np.uint32) << 30
                col = packed.astype("<u4").view(np.uint8).reshape(-1, 4)
            columns.append(col.reshape(len(rows), -1))
        data = np.ascontiguousarray(np.concatenate(columns, 1))
        first_fmt = TARGET.get((key[0][0], key[0][2]), (key[0][2],))[0]
        header = struct.pack("<iiHBxI", len(rows), data.size, data.shape[1], sub, first_fmt)
        out[i] = fh4_model.Chunk("VerB", parsed[i].version, header + data.tobytes() + parsed[i].data[16 + rows.size:],
                                 parsed[i].meta)
    for lid, (names, elements, codes) in layouts.items():
        i = vlay_at[lid]
        data = bytearray(parsed[i].data)
        for k, (n, _, _, f, at) in enumerate(elements):
            if (n, f) in TARGET:
                fmt, code, _ = TARGET[(n, f)]
                struct.pack_into("<i", data, at + 8, fmt)
                struct.pack_into("<I", data, codes + 4 * k, code)
        out[i] = fh4_model.Chunk("VLay", parsed[i].version, bytes(data), parsed[i].meta)
    for i, _, _, _, _, lay, streams in meshes:
        data = bytearray(parsed[i].data)
        position = None
        for s, (buf, slot, stride, offset) in enumerate(streams):
            new = sum(TARGET.get((n, f), (0, 0, SIZES[f]))[2] for n, _, f in described[buf])
            if stride and offset % stride:
                raise ValueError("Stream offset is not a whole vertex")
            struct.pack_into("<II", data, MESH_STREAMS + 4 + 16 * s + 8, new, offset // stride * new if stride else 0)
            if slot == 0 and buf in transforms:
                position = transforms[buf]
        if position is not None:
            # Mesh 1.7 carries no transform; lift_chunk appends one, so stash it in the chunk for that step.
            data += struct.pack("<8f", *position[0], 0, *position[1], 0)
        out[i] = fh4_model.Chunk("Mesh", (1, 8) if position is not None else parsed[i].version, bytes(data),
                                 parsed[i].meta)
    return out


def census(raw):
    """{tag version: count} for one bundle; used by the FM5/FH2 source profiles."""
    counts = {}
    for c in chunks(raw):
        key = f"{c.name} {c.version[0]}.{c.version[1]}"
        counts[key] = counts.get(key, 0) + 1
    return counts
