"""Per-model AO maps: unwrap, bake and native texture layout."""

import struct
import unittest
from dataclasses import replace

import numpy as np

from . import fh4_model, fh4_part_ao, fh4_running_ao, fh4_smooth_ao


def quad(centre, size, normal_axis, sign=1.0, name="q"):
    """Two triangles of a square facing +/- along an axis."""
    u, v = [a for a in range(3) if a != normal_axis]
    corners = []
    for du, dv in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
        p = np.array(centre, float)
        p[u] += du * size / 2
        p[v] += dv * size / 2
        corners.append(p)
    positions = np.array(corners, np.float32)
    normal = np.zeros(3, np.float32)
    normal[normal_axis] = sign
    indices = np.array([[0, 1, 2], [0, 2, 3]])
    face = np.cross(positions[1] - positions[0], positions[2] - positions[0])
    if face[normal_axis] * sign < 0:
        indices = indices[:, ::-1]
    return fh4_model.Draw(name, 0, "plastic", "interior_plastic/plastic.materialbin", False, positions,
                          np.tile(normal, (4, 1)), np.zeros((4, 2), np.float32), np.zeros((4, 2), np.float32),
                          indices, {})


class PartAoTests(unittest.TestCase):
    def test_smooth_ao_skips_stock_and_optional_panels_beside_neutral_shell(self):
        paint = replace(quad((0,0,0), .25, 0), source_material="body", target_material=fh4_model.PAINT)
        frit = replace(paint,source_material="black_glass")
        grouped = {"body":[paint,frit],"bumperFa":[paint],"bumperRrace":[paint],"skirtLb":[paint]}
        self.assertEqual(fh4_smooth_ao.parts("example",grouped,{"bumperrrace","skirtlb"}), ({},{}))
        self.assertIsNone(grouped["bumperFa"][0].uv2)

    def test_neutral_shell_attenuation_preserves_white_and_limits_panel_step(self):
        image = np.array([[255,181,173,158,52]], dtype=np.uint8)
        actual = fh4_smooth_ao.attenuate(image,fh4_smooth_ao.NEUTRAL_SHELL_STRENGTH)
        np.testing.assert_array_equal(actual,[[255,239,237,234,210]])

    def test_unwrap_fills_texcoord2_inside_unit_square_without_overlap(self):
        draws = [quad((0, 0, 0), 0.5, 1), quad((0, 0.3, 0), 0.5, 1, -1.0, "lid")]
        out, side = fh4_part_ao.unwrap(draws)
        self.assertGreaterEqual(side, fh4_part_ao.MIN_SIZE)
        boxes = []
        for d in out:
            self.assertEqual(d.uv2.shape, (len(d.positions), 2))
            self.assertTrue(np.all((d.uv2 >= 0) & (d.uv2 <= 1)))
            boxes.append((d.uv2.min(axis=0), d.uv2.max(axis=0)))
        (a0, a1), (b0, b1) = boxes
        self.assertTrue(np.any(a1 <= b0 + 1e-6) or np.any(b1 <= a0 + 1e-6))   # separate charts

    def test_covered_surface_is_darker_than_open_one(self):
        floor = quad((0, 0, 0), 0.6, 1)
        open_floor = quad((2, 0, 0), 0.6, 1, name="open")
        lid = quad((0, 0.1, 0), 0.8, 1, -1.0, "lid")
        occluders = fh4_part_ao.Occluders(fh4_part_ao.occluder_triangles([[floor], [open_floor], [lid]]))
        points = np.array([[0, 0, 0], [2, 0, 0]], float)
        up = np.array([[0, 1, 0], [0, 1, 0]], float)
        covered, free = occluders.visibility(points, up)
        self.assertLess(covered, 0.3)
        self.assertGreater(free, 0.9)

    def test_texture_is_native_r8_with_mips(self):
        data = fh4_part_ao.texture("x", np.full((64, 64), 200, np.uint8))
        _, _, _, _, meta, offset, size, _ = fh4_model.BLOB.unpack_from(data, fh4_model.HEADER.size)
        _, flags, relative = struct.unpack_from("<IHH", data, meta)
        fields = struct.unpack_from("<17I", data, meta + relative)
        self.assertEqual((fields[6], fields[7], fields[16], fields[9] >> 16), (64, 64, 19, 7))
        self.assertEqual(size, sum((64 >> k) ** 2 for k in range(7)))

    def test_smooth_exterior_shares_field_across_panel_uv_charts(self):
        # The two panels see the same car-space points through unrelated texture coordinates.
        panel = replace(quad((0, .5, 0), .30, 2), target_material=fh4_model.PAINT)
        roof = quad((0, .65, -.10), .30, 1)
        field = fh4_smooth_ao.SkyField([panel, roof])
        unit = np.array([[0,0],[1,0],[1,1],[0,1]], dtype=float)
        left = replace(panel, uv2=(unit*24+22.5)/128)
        right = replace(panel, uv2=(unit*24+75.5)/128)
        a = fh4_smooth_ao.bake(field, [left], 128)
        b = fh4_smooth_ao.bake(field, [right], 128)
        np.testing.assert_array_equal(a[22:47,22:47], b[75:100,75:100])
        self.assertLess(a[34,34], 249)
        self.assertEqual(a[0,0], 255)

    def test_running_ao_preserves_native_uvs_and_leaves_decals_out(self):
        rim = replace(quad((0,0,0), .25, 0, -1.), source_material="rim")
        # A face with some depth: one point of UV2 for a whole draw is no unwrap (fh4_running_ao.mapped_uv).
        rim = replace(rim, positions=rim.positions + np.arange(len(rim.positions))[:, None] * [.01, 0, 0])
        decal = replace(rim, source_material="badge", transparent=True)
        resources = {}
        draws, path = fh4_running_ao.part("example", "wheelLF", "wheel", [rim,decal], resources)
        self.assertTrue(path.endswith("running_wheellf_ao.swatchbin"))
        self.assertEqual(len(resources),1)
        self.assertIsNotNone(draws[0].uv2)
        self.assertIs(draws[1],decal)
        self.assertEqual(fh4_running_ao.part("example", "wheelLF", "wheel", draws, {}), (draws,""))


if __name__ == "__main__":
    unittest.main()
