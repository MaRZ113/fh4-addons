"""Wheels after fixes18: blur UV0, fallback AO, coloured rims."""
import os
import unittest
from dataclasses import replace
from unittest import mock

import numpy as np

from . import fh4_model, fh4_running_ao, fh4_source_atlas, fh4_wheel_model


def ring(material, r0, r1, x=0.0, lod=0, uv=None, n=48, scale=2.0):
    """An annulus in YZ at depth x, hub frame (metres before normalisation)."""
    a = np.linspace(0, 2 * np.pi, n, endpoint=False)
    p = np.concatenate([np.c_[np.full(n, x), r * np.cos(a), r * np.sin(a)] for r in (r0, r1)]) * (1, scale, scale)
    i = np.arange(n)
    j = (i + 1) % n
    tri = np.concatenate([np.c_[i, j, i + n], np.c_[j, j + n, i + n]])
    uv = np.random.default_rng(1).random((len(p), 2)) if uv is None else uv(p)
    return fh4_model.Draw("w", lod, material, "t", material.startswith("blur") or "blur" in material,
                          p.astype(np.float32), np.tile([-1.0, 0, 0], (len(p), 1)).astype(np.float32),
                          uv.astype(np.float32), np.zeros((len(p), 2), np.float32), tri.astype(np.uint32), {},
                          uv2=np.full((len(p), 2), 0.5, np.float32))


def wheel(source_scale=None):
    flat = None if source_scale is None else (lambda p: np.c_[0.5 - source_scale * p[:, 1], 0.5 + source_scale * p[:, 2]])
    out = [ring("tire", 0.14, 0.18)]
    for lod in (0, 1):
        out += [ring("rim", 0.01, 0.12, 0.02, lod), ring("rim", 0.13, 0.14, 0.2, lod),
                ring("blur_rim", 0.02, 0.12, 0.01, lod, flat), ring("chrome_blur_lip", 0.12, 0.14, 0.0, lod)]
    return out


class BlurUV(unittest.TestCase):
    def check(self, draws, scale):
        blur = [d for d in draws if d.source_material in fh4_wheel_model.BLUR_NAMES]
        self.assertEqual(len(blur), 4)
        for d in blur:
            np.testing.assert_allclose(d.uv0, np.c_[0.5 - scale * d.positions[:, 2], 0.5 - scale * d.positions[:, 1]],
                                       atol=1e-6)

    def test_lip_and_rim_share_one_centred_projection(self):
        source = wheel()
        with mock.patch.dict(os.environ, {"EXPANDED_GARAGE_WHEEL_BLUR_UV": "source"}):
            before, _, _ = fh4_wheel_model.normalise(source)
        after, _, receipt = fh4_wheel_model.normalise(source)
        self.check(after, fh4_wheel_model.BLUR_SCALE)
        for a, b in zip(before, after, strict=True):
            for field in ("positions", "normals", "uv1", "uv2", "indices"):
                np.testing.assert_array_equal(getattr(a, field), getattr(b, field))
            if a.source_material not in fh4_wheel_model.BLUR_NAMES:
                np.testing.assert_array_equal(a.uv0, b.uv0)
        self.assertIsNone(receipt["source_blur_uv_scale"])

    def test_source_scale_counts_only_when_the_lip_fills_the_picture(self):
        # Hub-frame lip 0.28 m: s * 0.5 per metre there is s per normalised metre.
        for scale, used in ((3.5, 3.5), (2.6, fh4_wheel_model.BLUR_SCALE), (4.4, fh4_wheel_model.BLUR_SCALE)):
            after, _, receipt = fh4_wheel_model.normalise(wheel(scale / 2))
            self.assertAlmostEqual(receipt["source_blur_uv_scale"], scale, places=3)
            self.check(after, receipt["blur_uv_scale"])
            self.assertAlmostEqual(receipt["blur_uv_scale"], used, places=3)


class FallbackAO(unittest.TestCase):
    def test_constant_uv_takes_the_profile_and_blur_does_not(self):
        rim, blur, decal = ring("rim", 0.01, 0.1), ring("blur_rim", 0.01, 0.1), ring("wheel_emblem", 0.0, 0.02)
        payloads = {}
        draws, path = fh4_running_ao.part("car", "wheelLF", "wheel", [rim, blur, decal], payloads, native_level=True)
        self.assertTrue(path)
        self.assertEqual(len(payloads), 1)
        self.assertGreater(np.ptp(draws[0].uv2, axis=0).max() + abs(draws[0].uv2[0, 0] - 0.5), 0.1)
        self.assertIs(draws[1], blur)
        self.assertIs(draws[2], decal)

    def test_a_real_unwrap_is_kept(self):
        rim = ring("rim", 0.01, 0.1)
        rim = replace(rim, uv2=rim.uv0)
        draws, path = fh4_running_ao.part("car", "wheelLF", "wheel", [rim], {})
        self.assertEqual((draws[0].uv2 is rim.uv2, path), (True, ""))


class ColouredRim(unittest.TestCase):
    def atlas(self, paint):
        y, x = np.mgrid[:256, :256]
        shade = (0.8 + 0.2 * np.sin(x / 40.0))[..., None]                       # soft baked shading
        rgb = np.clip(np.asarray(paint, float) * shade, 0, 255)
        disc = np.hypot(x - 128, y - 128) < 20
        rgb[disc] = (20, 40, 200)                                               # a blue cap badge
        return np.dstack([rgb, np.full((256, 256), 255.0)]).astype(np.uint8), disc

    def test_gold_paint_is_not_a_logo_and_the_badge_is(self):
        pixels, disc = self.atlas((165, 115, 60))
        used = np.full((256, 256), 1 / 65536)
        old, _ = fh4_source_atlas.rim_logo_blobs(pixels, 120)
        self.assertGreater(old.min(), 0.9)
        cover, colour = fh4_source_atlas.rim_logo_blobs(pixels, 120, used)
        self.assertGreater(cover[disc].mean(), 0.9)
        self.assertLess(cover[~disc].mean(), 0.02)
        np.testing.assert_allclose(colour[128, 128], (20, 40, 200), atol=12)

    def test_grey_rim_is_as_before(self):
        pixels, _ = self.atlas((150, 150, 150))
        used = np.full((256, 256), 1 / 65536)
        np.testing.assert_array_equal(fh4_source_atlas.rim_logo_blobs(pixels, 120)[0],
                                      fh4_source_atlas.rim_logo_blobs(pixels, 120, used)[0])


if __name__ == "__main__":
    unittest.main()
