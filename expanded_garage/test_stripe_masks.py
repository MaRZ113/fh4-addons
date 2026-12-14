"""Factory stripe masks (fh4_stripe_masks): fill model, subpixel edges, LOD transfer, BC4 swatch, triangle
footprints; on synthetic atlases and, when its IR is present, the CHE_CorvetteGS_10 regression fixture."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from . import fh4_stripe_masks as sm

FILLS = [(255, 255, 255), (152, 153, 152), (73, 79, 76), (238, 26, 29)]   # the Corvette's four fill colours
OUTLINE = (172, 165, 164)
SS = 8


def render(size, angle, inner, outer, rng=None, block_noise=0.0, corner=None):
    """K colour atlases (RGBA uint8) of a straight stripe edge: fill where n.p < inner, outline up to `outer`,
    transparent beyond; box-filtered by 8x8 supersampling. `corner`: (x, y) - the fill is also cut at x > corner
    (a sharp 90-degree fill corner). Returns atlases, exact fill coverage, exact alpha."""
    n = np.array([np.cos(angle), np.sin(angle)])
    ys, xs = np.mgrid[0:size * SS, 0:size * SS]
    px, py = (xs + 0.5) / SS - 0.5, (ys + 0.5) / SS - 0.5
    d = px * n[0] + py * n[1]
    fill = d < inner
    if corner is not None:
        fill &= px < corner
    solid = d < outer
    if corner is not None:
        solid &= px < corner + (outer - inner)

    def down(mask):
        return mask.reshape(size, SS, size, SS).mean(axis=(1, 3))
    v, a = down(fill & solid), down(solid)
    atlases = []
    for colour in FILLS:
        rgb = (v[..., None] * np.array(colour) + (a - v)[..., None] * np.array(OUTLINE)) / np.maximum(a, 1e-9)[..., None]
        rgb = np.where(a[..., None] > 0, rgb, 255.0)
        if block_noise:
            rgb = rgb + rng.normal(0, block_noise, rgb.shape)
        atlases.append(np.dstack([np.clip(np.rint(rgb), 0, 255), np.rint(a * 255)]).astype(np.uint8))
    return atlases, v, a


def edge_rms(image, n, level, band=3.0):
    """RMS (texels) of the edge of `image` against the straight line n.p = level, from row integrals."""
    size = image.shape[0]
    xs = []
    for y in range(size // 4, 3 * size // 4):
        x0 = (level - y * n[1]) / n[0]
        lo, hi = int(np.floor(x0 - band)), int(np.ceil(x0 + band))
        if lo < 0 or hi >= size:
            continue
        xs.append(lo - 0.5 + np.clip(image[y, lo:hi + 1], 0, 1).sum() - x0)
    xs = np.array(xs)
    return float(np.sqrt((xs ** 2).mean()))


class FillModelTests(unittest.TestCase):
    def test_unmix_recovers_the_fill_coverage_and_the_masks_add_up_to_alpha(self):
        atlases, v, a = render(96, 0.3, 40.0, 44.5)
        got = sm.unmix(a.astype(np.float32), atlases)
        inside = a > 0.5
        self.assertLess(np.abs(got - v)[inside].max(), 0.05)
        vary, fixed = a * got, a * (1 - got)
        self.assertTrue(np.allclose(vary + fixed, a, atol=1e-6))

    def test_outline_keeps_its_full_mask(self):
        # fix15's spread ramp + 5x5 blur left a 4.5-texel outline at 0.4-0.9: under the alpha test it frayed.
        atlases, v, a = render(96, 0.05, 40.0, 44.5)
        got = sm.reconstruct(a.astype(np.float32), atlases)
        fixed = a * (1 - got)
        core = (a > 0.99) & (v < 0.01)
        self.assertGreater(fixed[core].min(), 0.9)
        from .fh4_source_atlas import paint_vary_weight
        old = a * (1 - paint_vary_weight(atlases[0], atlases))
        self.assertLess(old[core].min(), fixed[core].min() - 0.25)

    def test_fixed_art_far_from_any_fill_stays_fixed(self):
        atlases, _, a = render(64, 0.0, -100.0, 20.0)      # outline-coloured art only, no fill anywhere
        self.assertEqual(float(sm.unmix(a.astype(np.float32), atlases).max()), 0.0)

    def test_transparent_texel_colour_does_not_leak_paint(self):
        atlases, v, a = render(64, 0.2, 30.0, 33.5)
        for k, atlas in enumerate(atlases):          # garbage colour under nearly transparent texels
            faint = (atlas[..., 3] > 0) & (atlas[..., 3] < 64)
            atlas[faint, :3] = FILLS[k]
        got = sm.unmix(a.astype(np.float32), atlases)
        faint = (a > 0) & (a < 0.25)
        self.assertLess(got[faint].max(), 0.05)


class ArtColourTests(unittest.TestCase):
    def test_outline_colour_carries_no_fill_colour(self):
        # The base atlas fill is white: its antialiased outline texels read lighter than the outline.
        atlases, v, a = render(96, 0.3, 40.0, 44.5)
        got = sm.unmix(a.astype(np.float32), atlases)
        rgb = sm.fixed_colour(atlases[0], got)
        mixed = (v > 0.1) & (v < 0.9) & (a > 0.99)
        self.assertGreater(np.abs(atlases[0][mixed, :3].astype(int) - OUTLINE).max(), 20)
        self.assertLessEqual(np.abs(rgb[mixed].astype(int) - OUTLINE).max(), 2)
        pure = (got <= 0.02) & (atlases[0][..., 3] >= 128)
        self.assertTrue(np.array_equal(rgb[pure], atlases[0][pure, :3]))


class EdgeTests(unittest.TestCase):
    def test_box_coverage_matches_supersampling(self):
        rng = np.random.default_rng(1)
        for _ in range(50):
            angle, s = rng.uniform(0, np.pi), rng.uniform(-1, 1)
            n = np.array([np.cos(angle), np.sin(angle)])
            g = (np.arange(64) + 0.5) / 64 - 0.5
            px, py = np.meshgrid(g, g)
            exact = (px * n[0] + py * n[1] >= -s).mean()
            self.assertAlmostEqual(float(sm.box_coverage(np.array(s), n[0], n[1])), exact, delta=0.02)

    def test_edge_samples_are_unbiased_on_a_clean_edge(self):
        for angle in (0.0, 0.4, 0.8, 1.2):
            atlases, v, a = render(64, angle, 20.25, 200)
            n = np.array([np.cos(angle), np.sin(angle)])
            samples = sm.edge_samples(v.astype(np.float32))
            self.assertGreater(len(samples), 20)
            # 8x8 supersampling of the reference itself is exact to 1/32 texel
            self.assertLess(np.abs(samples @ n - 20.25).max(), 0.04)
            self.assertLess(abs((samples @ n - 20.25).mean()), 0.005)

    def test_refine_straightens_a_noisy_diagonal_edge(self):
        rng = np.random.default_rng(7)
        angle, level = 0.35, 40.25
        n = np.array([np.cos(angle), np.sin(angle)])
        _, v, _ = render(96, angle, level, 400)
        noisy = np.clip(v + np.where((v > 0) & (v < 1), rng.normal(0, 0.12, v.shape), 0), 0, 1).astype(np.float32)
        refined, refit = sm.refine(noisy)
        self.assertGreater(refit.sum(), 50)
        before, after = edge_rms(noisy, n, level), edge_rms(refined, n, level)
        self.assertLess(after, 0.6 * before)
        self.assertLess(after, 0.06)

    def test_refine_keeps_corners_and_fine_detail(self):
        atlases, v, a = render(64, 0.0, 30.0, 200, corner=34.0)    # a sharp fill corner at (30, 34)
        v = v.astype(np.float32)
        refined, refit = sm.refine(v)
        self.assertLess(np.abs(refined - v)[26:34, 30:38].max(), 0.02)
        dots = np.zeros((32, 32), np.float32)                     # 1-texel lettering-like detail
        dots[8:24:3, 8:24:2] = 1.0
        dots[10, 10] = 0.5
        refined, refit = sm.refine(dots)
        self.assertFalse(refit.any())
        self.assertTrue(np.array_equal(refined, dots))


class LodTests(unittest.TestCase):
    def test_far_atlas_takes_the_near_coverage_where_layouts_agree(self):
        near, v0, a0 = render(128, 0.3, 60.0, 64.5)
        far = [np.dstack([sm.half(n[..., :3].astype(np.float64)), sm.half(n[..., 3].astype(np.float64))])
               .round().astype(np.uint8) for n in near]
        a1 = far[0][..., 3].astype(np.float32) / 255
        own = sm.reconstruct(a1, far)
        agree = sm.lod_agreement(a0.astype(np.float32), near, a1, far)
        self.assertGreater(agree[a1 > 0].mean(), 0.95)
        moved = sm.far_from_near(a0.astype(np.float32), v0.astype(np.float32), a1, agree, own)
        # the outline's integral coverage is the near one's at half size
        self.assertAlmostEqual(float((a1 * (1 - moved)).sum()), float((a0 * (1 - v0)).sum() / 4), delta=2.0)

    def test_far_atlas_with_another_layout_keeps_its_own_coverage(self):
        near, v0, a0 = render(128, 0.3, 60.0, 64.5)
        far, v1, a1 = render(64, 1.1, 20.0, 23.0)
        agree = sm.lod_agreement(a0.astype(np.float32), near, a1.astype(np.float32), far)
        own = sm.reconstruct(a1.astype(np.float32), far)
        moved = sm.far_from_near(a0.astype(np.float32), v0.astype(np.float32), a1.astype(np.float32), agree, own)
        forced = sm.far_from_near(a0.astype(np.float32), v0.astype(np.float32), a1.astype(np.float32),
                                  np.ones_like(agree), own)
        differ = (np.abs(forced - own) > 0.25) & (a1 > 0.5)       # where the LOD0 art is not this island's
        self.assertGreater(differ.sum(), 20)
        self.assertTrue(np.array_equal(moved[differ], own[differ]))


class SwatchTests(unittest.TestCase):
    def test_bc4_round_trip_and_edge_blocks(self):
        rng = np.random.default_rng(3)
        gray = rng.integers(0, 256, (64, 60)).astype(np.uint8)
        back = sm.bc4_decode(sm.bc4_encode(gray), 60, 64)
        self.assertLessEqual(np.abs(back.astype(int) - gray).max(), 24)   # 8 levels over a full-range block
        _, v, _ = render(64, 0.4, 30.0, 300)
        edge = np.rint(v * 255).astype(np.uint8)
        back = sm.bc4_decode(sm.bc4_encode(edge), 64, 64)
        self.assertLessEqual(np.abs(back.astype(int) - edge).max(), 18)
        # what the alpha test sees: the edge position of every row moves by less than 0.1 texel
        self.assertLess(np.abs(back.astype(int).sum(axis=1) - edge.astype(int).sum(axis=1)).max() / 255, 0.1)
        self.assertTrue(np.array_equal(back[edge == 0], edge[edge == 0]))
        self.assertTrue(np.array_equal(back[edge == 255], edge[edge == 255]))

    def test_mips_keep_the_integral_coverage(self):
        _, v, _ = render(64, 0.4, 30.0, 34.0)
        levels = sm.mips(v)
        self.assertEqual(levels[-1].shape, (1, 1))
        for level in levels:
            self.assertAlmostEqual(level.mean(), v.mean(), places=9)

    def test_swatch_is_native_bc4_with_mips_and_decodes_back(self):
        saved = os.environ.get("EXPANDED_GARAGE_CACHE")
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["EXPANDED_GARAGE_CACHE"] = tmp
            try:
                _, v, _ = render(64, 0.4, 30.0, 34.0)
                cold = sm.swatch("eg_test_opac_vary", v)
                warm = sm.swatch("eg_test_opac_vary", v)
            finally:
                if saved is None:
                    os.environ.pop("EXPANDED_GARAGE_CACHE", None)
                else:
                    os.environ["EXPANDED_GARAGE_CACHE"] = saved
        self.assertEqual(cold, warm)
        width, height, fmt, images = sm.read_swatch(cold)
        self.assertEqual((width, height, fmt, len(images)), (64, 64, sm.BC4_FORMAT, 7))
        self.assertLessEqual(np.abs(images[0].astype(int) - np.rint(v * 255)).max(), 19)
        self.assertEqual(images[-1].shape, (1, 1))


class FootprintTests(unittest.TestCase):
    def test_thin_line_under_a_large_triangle_is_found(self):
        from .fh4 import footprint_max, footprint_texels
        mask = np.zeros((1024, 1024), np.float32)
        mask[:, 517:519] = 1.0                       # a 2-texel line
        d = SimpleNamespace(uv0=np.array([[0.4, 0.4], [0.6, 0.4], [0.4, 0.6]], np.float32),
                            indices=np.array([[0, 1, 2]]))
        rows, cols = footprint_texels(d, mask.shape)
        self.assertEqual(mask[rows, cols].max(), 0.0)  # the 28 fix15 samples miss it
        self.assertEqual(float(footprint_max(d, mask)[0]), 1.0)
        far = SimpleNamespace(uv0=np.array([[0.1, 0.1], [0.2, 0.1], [0.1, 0.2]], np.float32),
                              indices=np.array([[0, 1, 2]]))
        self.assertEqual(float(footprint_max(far, mask)[0]), 0.0)


CORVETTE = Path(os.environ.get("EXPANDED_GARAGE_TEST_CORVETTE_IR",
                               r"C:\Forza_Research\.scratch\waves\fm4\CHE_CorvetteGS_10\ir"))


@unittest.skipUnless((CORVETTE / "vehicle.json").is_file(), "CHE_CorvetteGS_10 IR not present")
class CorvetteFixtureTests(unittest.TestCase):
    """The FM4 CHE_CorvetteGS_10 front fender hash marks: silver outline around the paint-coloured fill."""

    @classmethod
    def setUpClass(cls):
        from .fh4_source_atlas import Textures
        ir = json.loads((CORVETTE / "vehicle.json").read_text())
        cls.textures = Textures(CORVETTE, ir, ir["vehicle"]["media_name"])
        if cls.textures.codec is None:
            raise unittest.SkipTest("xds codec not available")
        cls.near = cls.textures.stripe_masks("/nodamage_lod0.xds")
        cls.far = cls.textures.stripe_masks("/nodamage.xds")

    @staticmethod
    def edge(image, centre, half):
        rows = range(756, 784)
        xs = np.array([int(round(centre(y))) - half - 0.5 + np.clip(
            image[y, int(round(centre(y))) - half:int(round(centre(y))) + half + 1], 0, 1).sum() for y in rows])
        y = np.array(list(rows), np.float64)
        fit = np.polyfit(y, xs, 1)
        return float(np.sqrt(((xs - np.polyval(fit, y)) ** 2).mean()))

    def test_fill_edge_is_straight_before_and_after_bc4(self):
        vary = self.near[0]
        def fill(y):
            return 621 - (y - 770) * 1.07
        self.assertLessEqual(self.edge(vary, fill, 3), 0.15)
        packed = sm.bc4_decode(sm.bc4_encode(np.clip(np.rint(vary * 255), 0, 255).astype(np.uint8)),
                               *vary.shape[::-1]) / 255
        self.assertLessEqual(self.edge(packed, fill, 3), 0.15)

    def test_outline_has_an_even_width_and_survives_on_lod1(self):
        fixed = self.near[1]
        widths = np.array([fixed[y, int(621 - (y - 770) * 1.07) - 4:int(625.5 - (y - 770) * 1.07) + 4].sum()
                           for y in range(756, 784)])
        self.assertGreater(widths.mean(), 4.0)
        self.assertLess(widths.std(), 0.25)
        near = (self.near[1][730:800, 530:744] > 0.5).sum()
        far = (self.far[1][365:400, 265:372] > 0.5).sum()
        self.assertGreater(far, 0.3 * near / 4)

    def test_lod1_fill_edge_is_continuous_after_bc4(self):
        # LOD1 rows 378-391 along x = 311 - (y - 385) * 1.07: a per-texel switch between the LOD0 coverage and the
        # LOD1 reconstruction broke the edge at (318, 378), (317, 379) (RMS 0.387 in the 2feb00c ZIP).
        vary = self.far[0]
        packed = sm.bc4_decode(sm.bc4_encode(np.clip(np.rint(vary * 255), 0, 255).astype(np.uint8)),
                               *vary.shape[::-1]) / 255
        rows = range(378, 392)
        def edge(y):
            return 311 - (y - 385) * 1.07
        for image in (vary, packed):
            xs = np.array([int(round(edge(y))) - 3.5 + np.clip(
                image[y, int(round(edge(y))) - 3:int(round(edge(y))) + 4], 0, 1).sum() for y in rows])
            y = np.array(list(rows), np.float64)
            residual = xs - np.polyval(np.polyfit(y, xs, 1), y)
            self.assertLessEqual(float(np.sqrt((residual ** 2).mean())), 0.15)
            self.assertLess(float(np.abs(np.diff(residual)).max()), 0.4)    # no step between neighbouring rows

    def test_layers_add_up_to_the_atlas_alpha(self):
        alpha = self.textures.pixels("/nodamage_lod0.xds")[..., 3] / 255
        self.assertTrue(np.allclose(self.near[0] + self.near[1], alpha, atol=1e-5))


if __name__ == "__main__":
    unittest.main()
