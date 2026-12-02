"""Grub 1.0 (FM5/FH2) -> Grub 1.1 with FM6 vertex formats, on a synthetic two-triangle bundle."""
import struct
import unittest

import numpy as np

from . import fh4_model, fm7_assets, grub10


def bundle10(chunks):
    """Write chunks as a Grub 1.0 bundle (16-byte header, u16 blob count)."""
    one_one = fh4_model.bundle(chunks)
    _, _, _, _, header, total, count = fh4_model.HEADER.unpack_from(one_one)
    body = one_one[fh4_model.HEADER.size:]
    shift = fh4_model.HEADER.size - grub10.HEADER_10.size
    out = bytearray(grub10.HEADER_10.pack(grub10.MAGIC, 1, 0, count, header - shift, total - shift) + body)
    for i in range(count):
        at = grub10.HEADER_10.size + i * fh4_model.BLOB.size
        tag, major, minor, fields, table, start, size, mirror = fh4_model.BLOB.unpack_from(out, at)
        # metadata offsets are relative to their own record, so only the table and payload starts move
        fh4_model.BLOB.pack_into(out, at, tag, major, minor, fields, table - shift, start - shift, size, mirror)
    return bytes(out)


def vlay(elements, codes, mask):
    names = sorted({e[0] for e in elements}, key=[e[0] for e in elements].index)
    data = struct.pack("<H", len(names)) + b"".join(struct.pack("<I", len(n)) + n.encode() for n in names)
    data += struct.pack("<H", len(elements))
    for name, index, slot, fmt in elements:
        data += struct.pack("<4h3i", names.index(name), index, slot, 0, fmt, -1, 0)
    return data + b"".join(struct.pack("<I", c) for c in codes) + struct.pack("<I", mask)


def verb(rows, fmt, sub):
    rows = np.ascontiguousarray(rows)
    return struct.pack("<iiHBxI", len(rows), rows.size, rows.shape[1], sub, fmt) + rows.tobytes()


def mesh17(layout, streams, index_count):
    head = struct.pack("<hhHBBHBBBBBH", 0, 1, 3, 0, 255, 1, 0, 0, 1, 1, 1, 4)
    head += struct.pack("<6i", 0, 0, 0, 0, index_count, index_count // 3) + struct.pack("<fI", .65, 4)
    head += struct.pack("<ii", layout, len(streams)) + b"".join(struct.pack("<iIII", *s) for s in streams)
    return head + struct.pack("<ii", -1, -1) + struct.pack("<i", 0) + struct.pack("<I", 0) + bytes(80)


class Grub10Test(unittest.TestCase):
    def setUp(self):
        self.positions = np.array([[0, 0, 0], [2, 0, 0], [0, 1, -3], [2, 1, -3]], np.float32)
        normals = np.array([[0, 1, 0, 0], [0.6, 0.8, 0, 0], [0, 0, 1, 0], [-1, 0, 0, 0]], np.float16)
        tangents = np.array([[1, 0, 0, 1], [0, -1, 0, -1], [0, 0, 1, 1], [0.6, 0.8, 0, -1]], np.float16)
        uv = np.array([[0, 0], [65535, 0], [0, 65535], [65535, 65535]], np.uint16)
        self.normals = normals.astype(np.float32)
        attributes = np.concatenate([normals.view(np.uint8), uv.view(np.uint8), tangents.view(np.uint8)], 1)
        indices = np.array([0, 1, 2, 2, 1, 3], np.uint32).reshape(-1, 1).view(np.uint8)
        ident = fh4_model.id_meta
        self.raw = bundle10([
            fh4_model.Chunk("Modl", (1, 1), bytes(14)),
            fh4_model.Chunk("Skel", (0, 0), struct.pack("<H", 0)),
            fh4_model.Chunk("IndB", (1, 0), verb(indices, 42, 1), (ident(0),)),
            fh4_model.Chunk("VLay", (1, 1), vlay([("POSITION", 0, 0, 6), ("NORMAL", 0, 1, 10), ("TEXCOORD", 0, 1, 35),
                                                  ("TANGENT", 0, 1, 10)], (3, 9, 0x2E, 9), 0x21), (ident(0),)),
            fh4_model.Chunk("VLay", (1, 1), vlay([("POSITION", 0, 0, 6)], (3,), 0), (ident(-1),)),
            fh4_model.Chunk("VerB", (1, 0), verb(self.positions.view(np.uint8).reshape(4, 12), 6, 1), (ident(-1),)),
            fh4_model.Chunk("VerB", (1, 0), verb(attributes, 10, 3), (ident(0),)),
            fh4_model.Chunk("Mesh", (1, 7), mesh17(0, [(-1, 0, 12, 0), (0, 1, 20, 0)], 6)),
            fh4_model.Chunk("Mesh", (1, 7), mesh17(1, [(-1, 0, 12, 0)], 6)),
        ])

    def test_reads_grub_10(self):
        self.assertEqual(grub10.version(self.raw), (1, 0))
        self.assertEqual([c.name for c in grub10.chunks(self.raw)][:2], ["Modl", "Skel"])

    def test_lift_is_readable_as_grub_11_with_fm6_versions(self):
        lifted = grub10.lift(self.raw)
        chunks = {c.name: c for c in fm7_assets.chunks(lifted)}
        self.assertEqual(chunks["Mesh"].version, (1, 8))
        self.assertEqual(chunks["Modl"].version, (1, 2))
        self.assertEqual(chunks["Skel"].version, (1, 0))
        self.assertEqual(len(chunks["Modl"].data), 16)

    def test_vertices_round_trip(self):
        out = grub10.chunks(grub10.lift(self.raw))
        meshes = [c for c in out if c.name == "Mesh"]
        scale = np.array(struct.unpack_from("<8f", meshes[0].data, len(meshes[0].data) - 32), np.float32)
        self.assertEqual(scale[3], 0)
        buffers = {grub10.ident(c): grub10.buffer(c.data) for c in out if c.name == "VerB"}
        rows, _, fmt = buffers[-1]
        self.assertEqual((fmt, rows.shape[1]), (13, 8))
        q = rows.copy().view("<i2").astype(np.float32) / 32767
        np.testing.assert_allclose(q[:, :3] * scale[:3] + scale[4:7], self.positions, atol=1e-4)
        attr, _, fmt = buffers[0]
        self.assertEqual((fmt, attr.shape[1]), (37, 12))
        yz = attr[:, :4].copy().view("<i2").astype(np.float32) / 32767
        np.testing.assert_allclose(np.column_stack([q[:, 3], yz]), self.normals[:, :3], atol=1e-3)
        packed = attr[:, 8:12].copy().view("<u4")[:, 0]
        self.assertEqual(list(packed >> 30), [3, 0, 3, 0])
        streams = struct.unpack_from("<iIII", meshes[0].data, grub10.MESH_STREAMS + 4 + 16)
        self.assertEqual(streams[2], 12)
        layout = grub10.layout([c for c in out if c.name == "VLay"][0].data)
        self.assertEqual([e[3] for e in layout[1]], [13, 37, 35, 24])

    def test_grub_11_passes_through(self):
        one_one = fh4_model.bundle([fh4_model.Chunk("Modl", (1, 2), bytes(16))])
        self.assertIs(grub10.lift(one_one), one_one)


if __name__ == "__main__":
    unittest.main()
