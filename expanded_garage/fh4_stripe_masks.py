"""Factory stripe masks of the Xbox 360 body atlases (FM2/FM3/FM4 manufacturer colours).

FM4 bakes a factory stripe into every manufacturer colour's body atlas (Combo_Colors.BaseTexture
nodamage*.tga): the stripe fill changes with the colour, its outline and the logos stay. FH4 draws the two parts as
two layers over the body (fh4.atlas_stripe_overlays): the paint-coloured stripe with the mask `opac_vary` and the
atlas-coloured art with `opac_fixed`; both materials alpha-test their mask (ATST 0100).

fix15 split the parts with a threshold on the RGB spread between the atlases, blurred twice over 3x3. On the
CHE_CorvetteGS_10 fender hash marks the 4-texel silver outline lost half its mask to the blur, the edges carried
the DXT blocks of the source and the outline came out ragged and of uneven width in game (owner, 2026-12-14).

The model here: every atlas texel is c_k = v * P_k + (1 - v) * F over the K colour atlases, with the paint
fill P_k and the fixed art F. The deviation of a texel from its mean over the atlases is v times the deviation of
the pure fill, so `v` is a least-squares projection on the nearest pure fill texels: the antialiased coverage of
the fill, without a threshold or a blur. Step edges of `v` are then fitted (lines, gentle curves) from unbiased
row/column edge samples and re-rasterised with the exact box-filter coverage where the fit is confident; corners,
ends, thin lines and art keep the source values. The masks share one coverage model:
    opac_vary = alpha * v,    opac_fixed = alpha * (1 - v),
so the two layers add up to the atlas alpha everywhere and part at v = 0.5 under the alpha test.

The art layer's colour is the atlas with the fill taken out (fixed_colour): a partly fill texel of the base atlas
carries its fill colour (white on the Corvette), a light rim along the outline over any paint. The overlay
triangles of each layer are every body triangle whose whole atlas footprint reaches its mask (fh4.footprint_max):
28 samples per triangle missed the 4-texel outline on large triangles.

The LOD1-5 atlas (nodamage.xds) has its own layout. Where it is the LOD0 atlas at half size (alpha and colours
agree) the LOD0 masks are area-averaged into it; elsewhere it is reconstructed on its own.

The masks are written like the native FH4 opacity masks (Textures.zip mfr/swatches *_opac: 1581 of 1585 are
TXCH format 3, BC4, with a full mip chain): linear BC4 with box-filtered mips. Our BC7 sRGB (format 9, the
format of the native diff/lite colour textures) was read through the sRGB curve: a 0.5 edge texel sampled 0.21.

EXPANDED_GARAGE_STRIPE_MASKS=legacy: the fix15 masks (spread ramp, blur, BC7)."""

import os
import uuid

import numpy as np

VERSION = 1                 # bump with any change of the reconstruction (cache step name)
PAINT_VARY_LEVELS = 24      # fix15's spread ramp, kept for texels with no pure fill near them
PURE_MIN = 24.0             # RMS deviation (stored levels) of a clearly paint-dependent texel
PURE_UNIFORM = 0.12         # 3x3 neighbours of a pure fill texel deviate alike within this share (+6 levels)
REACH = 8                   # texels: farther from a pure fill texel the spread ramp decides
MODEL_RESIDUAL = 0.5        # share of a texel's deviation the fill model may leave unexplained
FIXED_PURE = 0.02           # v up to this is pure fixed art (its colour is the art's own)
UNEXPLAINED_MIN = 48.0      # RMS deviation the fill model must leave unexplained before the spread ramp decides
NOISE_FLOOR = 0.5           # a texel on one side of 0.5 whose 8 neighbours all lie farther on that side (no
EDGE_NEIGHBOUR = 0.3        # neighbour across an edge) is DXT noise: it takes that side's value
EDGE_WINDOW = 2             # an edge sample integrates the profile over 2 + 1 + 1 + 2 texels
SATURATED = 0.03
EDGE_RADIUS = 4.5           # texels of edge samples a local fit uses
EDGE_MIN_SAMPLES = 6
EDGE_RMS = 0.22             # texels: a confident fit leaves no more (source jitter 0.13 on the Corvette)
EDGE_MAX = 0.6
EDGE_MIN_SPAN = 4.0
EDGE_MAX_CURVATURE = 0.25   # 1 / texels: tighter curves keep the source
EDGE_MAX_CHANGE = 0.35      # a refit texel moves no more than this from the source coverage
LOD_AGREE_ALPHA = 0.06      # mean |alpha| difference of a 7x7 window for the half-size LOD0 to stand in
LOD_AGREE_RGB = 12.0        # median |RGB| difference (stored levels) on opaque texels of that window
LOD_BLEND = 9               # texels over which the trust in the LOD0 coverage is smoothed
BC4_FORMAT = 3
BC4_SEARCH = 8              # levels around the partial range tried for antialiased edge blocks


def legacy():
    return os.environ.get("EXPANDED_GARAGE_STRIPE_MASKS") == "legacy"


# ---------------------------------------------------------------------------------------------- the fill model

def _neighbours(array):
    padded = np.pad(array, ((1, 1), (1, 1)) + ((0, 0),) * (array.ndim - 2), mode="edge")
    h, w = array.shape[:2]
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            yield padded[1 + dy:1 + dy + h, 1 + dx:1 + dx + w]


def spread_ramp(atlases):
    """fix15's per-texel soft threshold on the max-channel spread between the atlases (no blur)."""
    rgb = np.stack([a[..., :3].astype(np.int16) for a in atlases])
    spread = (rgb.max(axis=0) - rgb.min(axis=0)).max(axis=-1).astype(np.float32)
    return np.clip((spread - PAINT_VARY_LEVELS / 2) / PAINT_VARY_LEVELS, 0, 1)


def unmix(alpha, atlases):
    """0..1 share `v` of each texel's colour that changes with the paint (see the module notes)."""
    from scipy import ndimage

    stack = np.stack([a[..., :3].astype(np.float32) for a in atlases])
    dev = np.moveaxis(stack - stack.mean(axis=0, keepdims=True), 0, -2)
    dev = dev.reshape(*stack.shape[1:3], -1)                       # H, W, 3K
    size = np.sqrt((dev * dev).sum(axis=-1))
    solid = ndimage.minimum_filter(alpha, 3) >= 0.99
    worst = np.zeros_like(size)
    for shifted in _neighbours(dev):
        worst = np.maximum(worst, np.sqrt(((shifted - dev) ** 2).sum(axis=-1)))
    pure = solid & (size >= PURE_MIN) & (worst <= PURE_UNIFORM * size + 6)
    ramp = spread_ramp(atlases)
    if not pure.any():
        return np.where(alpha > 0, ramp, 0.0).astype(np.float32)
    weight = pure.astype(np.float32)
    count = ndimage.uniform_filter(weight, 3)
    reference = np.stack([ndimage.uniform_filter(dev[..., c] * weight, 3) for c in range(dev.shape[-1])], -1)
    reference /= np.maximum(count, 1e-6)[..., None]
    distance, (iy, ix) = ndimage.distance_transform_edt(~pure, return_indices=True)
    fill = reference[iy, ix]
    norm = (fill * fill).sum(axis=-1)
    v = (dev * fill).sum(axis=-1) / np.maximum(norm, 1e-6)
    residual = np.sqrt(((dev - v[..., None] * fill) ** 2).sum(axis=-1)) / np.maximum(size, 1e-6)
    v = np.clip(v, 0, 1)
    # Paint-dependent texels the nearest fill does not explain (another stripe colour, a thin pinstripe with no
    # pure interior) and texels far from any fill: the spread ramp.
    # (A single atlas's DXT block error is smaller: the CHE_CorvetteGS_10 red atlas leaked 24-32 levels into
    # whole silver outline blocks, which the ramp made 0.83 paint.)
    other = (distance > REACH) | ((size >= UNEXPLAINED_MIN) & (residual > MODEL_RESIDUAL))
    v = np.where(other, ramp, v)
    # DXT block noise leaves a few percent of paint in fixed texels (and the converse) away from any edge; an
    # antialiased edge texel always has a neighbour across the edge.
    ring = np.ones((3, 3), bool)
    ring[1, 1] = False
    high = ndimage.maximum_filter(v, footprint=ring, mode="nearest")
    low = ndimage.minimum_filter(v, footprint=ring, mode="nearest")
    v = np.where((v < NOISE_FLOOR) & (high < EDGE_NEIGHBOUR), 0.0, v)
    v = np.where((v > 1 - NOISE_FLOOR) & (low > 1 - EDGE_NEIGHBOUR), 1.0, v)
    # The colour of a mostly transparent texel is unreliable (DXT5 spends its colour block on the opaque part;
    # under the Corvette outline's outer edge it read 0.2 paint): such texels take their nearest opaque texel's v.
    opaque = alpha >= 0.5
    if opaque.any():
        _, (oy, ox) = ndimage.distance_transform_edt(~opaque, return_indices=True)
        v = np.where(opaque, v, v[oy, ox])
    return np.where(alpha > 0, v, 0.0).astype(np.float32)


def fixed_colour(pixels, v):
    """Atlas RGB of the fixed art with the paint fill taken out: a texel that is partly fill (v > FIXED_PURE)
    takes the colour of its nearest pure fixed opaque texel; pure fixed texels keep theirs."""
    from scipy import ndimage

    pure = (v <= FIXED_PURE) & (pixels[..., 3] >= 128)
    rgb = pixels[..., :3].copy()
    if pure.any() and not pure.all():
        _, (iy, ix) = ndimage.distance_transform_edt(~pure, return_indices=True)
        rgb = np.where(pure[..., None], rgb, rgb[iy, ix])
    return rgb


# ------------------------------------------------------------------------------------- subpixel edge refinement

def edge_samples(v):
    """(points (n, 2) as x, y in texel-centre coordinates) where `v` steps through 0.5 along a row or column with
    saturated ends: the edge position is the integral of the profile over the window, exact for a box-filtered
    straight edge at any angle."""
    points = []
    for axis in (1, 0):
        image = v if axis == 1 else v.T
        h, w = image.shape
        a, b = image[:, :-1], image[:, 1:]
        ys, xs = np.nonzero((a - 0.5) * (b - 0.5) < 0)
        lo, hi = xs - EDGE_WINDOW, xs + 1 + EDGE_WINDOW
        keep = (lo >= 0) & (hi < w)
        ys, xs, lo, hi = ys[keep], xs[keep], lo[keep], hi[keep]
        if not len(ys):
            continue
        span = np.arange(2 * EDGE_WINDOW + 2)
        window = image[ys[:, None], lo[:, None] + span[None, :]]
        falling = window[:, 0] > window[:, -1]
        ends = np.where(falling, (window[:, 0] >= 1 - SATURATED) & (window[:, -1] <= SATURATED),
                        (window[:, 0] <= SATURATED) & (window[:, -1] >= 1 - SATURATED))
        monotone = np.where(falling[:, None], np.diff(window, axis=1) <= SATURATED,
                            np.diff(window, axis=1) >= -SATURATED).all(axis=1)
        ok = ends & monotone
        total = np.where(falling, window.sum(axis=1), (1 - window).sum(axis=1))
        position = lo - 0.5 + total
        x, y = position[ok], ys[ok].astype(np.float64)
        points.append(np.stack([x, y], 1) if axis == 1 else np.stack([y, x], 1))
    return np.concatenate(points) if points else np.zeros((0, 2))


def box_coverage(s, nx, ny):
    """Share of a unit texel on the inside of a straight edge at signed distance `s` from its centre (unit
    normal (nx, ny)): the CDF of a U(-.5,.5)*|nx| + U(-.5,.5)*|ny| trapezoid."""
    p, q = np.maximum(np.abs(nx), np.abs(ny)), np.minimum(np.abs(nx), np.abs(ny))
    q = np.maximum(q, 1e-6)
    lo, mid = (p + q) / 2, (p - q) / 2
    rising = (s + lo) ** 2 / (2 * p * q)
    middle = 0.5 + s / p
    falling = 1 - (lo - s) ** 2 / (2 * p * q)
    out = np.where(s <= -mid, rising, np.where(s >= mid, falling, middle))
    return np.clip(np.where(s <= -lo, 0.0, np.where(s >= lo, 1.0, out)), 0, 1)


def refine(v):
    """`v` with its confidently straight or gently curved step edges re-rasterised from local fits."""
    from scipy import ndimage
    from scipy.spatial import cKDTree

    samples = edge_samples(v)
    out = v.astype(np.float64).copy()
    if len(samples) < EDGE_MIN_SAMPLES:
        return out.astype(np.float32), np.zeros(v.shape, bool)
    band = ndimage.binary_dilation((v > SATURATED) & (v < 1 - SATURATED), iterations=1)
    band |= ndimage.binary_dilation(np.abs(np.diff(np.pad(v >= 0.5, ((0, 1), (0, 0)), mode="edge"), axis=0))
                                    | np.abs(np.diff(np.pad(v >= 0.5, ((0, 0), (0, 1)), mode="edge"), axis=1)))
    ys, xs = np.nonzero(band)
    tree = cKDTree(samples)
    gy, gx = np.gradient(ndimage.uniform_filter(v.astype(np.float64), 3))
    refit = np.zeros(v.shape, bool)
    for y, x, near in zip(ys, xs, tree.query_ball_point(np.stack([xs, ys], 1), EDGE_RADIUS)):
        if len(near) < EDGE_MIN_SAMPLES:
            continue
        p = samples[near]
        m = p.mean(axis=0)
        q = p - m
        eigen, vectors = np.linalg.eigh(q.T @ q)
        t, n = vectors[:, 1], vectors[:, 0]
        u, w = q @ t, q @ n
        if u.max() - u.min() < EDGE_MIN_SPAN:
            continue
        coefficients = None
        if np.sqrt((w * w).mean()) <= EDGE_RMS and np.abs(w).max() <= EDGE_MAX:
            coefficients = (0.0, 0.0, 0.0)
        else:
            basis = np.stack([np.ones_like(u), u, u * u], 1)
            fit, *_ = np.linalg.lstsq(basis, w, rcond=None)
            r = w - basis @ fit
            if (np.sqrt((r * r).mean()) <= EDGE_RMS and np.abs(r).max() <= EDGE_MAX
                    and abs(2 * fit[2]) <= EDGE_MAX_CURVATURE):
                coefficients = tuple(fit)
        if coefficients is None:
            continue
        a0, a1, a2 = coefficients
        c = np.array([x, y], np.float64) - m
        uc, wc = c @ t, c @ n
        slope = a1 + 2 * a2 * uc
        scale = np.sqrt(1 + slope * slope)
        s = (wc - (a0 + a1 * uc + a2 * uc * uc)) / scale
        normal = (n - slope * t) / scale                        # image-space normal of the curve at uc
        if normal @ np.array([gx[y, x], gy[y, x]]) < 0:          # point it to the v = 1 side
            s, normal = -s, -normal
        if abs(gx[y, x]) + abs(gy[y, x]) < 1e-3:
            continue
        coverage = float(box_coverage(np.array(s), normal[0], normal[1]))
        if abs(coverage - out[y, x]) <= EDGE_MAX_CHANGE:
            out[y, x] = coverage
            refit[y, x] = True
    return out.astype(np.float32), refit


def reconstruct(alpha, atlases):
    """v of one atlas: the fill model, then the edge refinement of its step edges."""
    v = unmix(alpha, atlases)
    refined, _ = refine(v)
    return np.where(alpha > 0, refined, 0.0).astype(np.float32)


# ------------------------------------------------------------------------------------------------ LOD transfer

def half(image):
    h, w = image.shape[:2]
    return image[:h - h % 2, :w - w % 2].reshape(h // 2, 2, w // 2, 2, *image.shape[2:]).mean(axis=(1, 3))


def lod_agreement(near_alpha, near_atlases, far_alpha, far_atlases):
    """0..1 trust per far (LOD1-5) texel that the far atlas is the near (LOD0) atlas at half size there.

    Alpha must agree over a 7x7 window. Colours are compared after a 3x3 blur of both atlases (window mean in
    every colour atlas): on a sharp colour edge DXT puts the two atlases' edge texels tens of levels apart, and
    unblurred they flagged exactly the contour as foreign; the per-texel switch then cut the CHE_CorvetteGS_10 LOD1 fill edge
    (318, 378) from the LOD0 coverage (22) to its own (255). The trust is then smoothed over LOD_BLEND texels
    so the source changes gradually along a contour, and stays exactly 0 wherever the alpha differs (another
    island layout never takes LOD0 coverage)."""
    from scipy import ndimage

    if near_alpha.shape != tuple(2 * s for s in far_alpha.shape):
        return np.zeros(far_alpha.shape, np.float32)
    alpha_ok = ndimage.uniform_filter(np.abs(half(near_alpha) - far_alpha), 7) <= LOD_AGREE_ALPHA
    opaque = far_alpha >= 0.5
    weight = ndimage.uniform_filter(opaque.astype(np.float32), 7)
    agree = alpha_ok.copy()

    def blur(rgb):
        return np.stack([ndimage.uniform_filter(rgb[..., c], 3) for c in range(3)], -1)
    for near, far in zip(near_atlases, far_atlases):
        error = np.abs(blur(half(near[..., :3].astype(np.float32))) - blur(far[..., :3].astype(np.float32)))
        mean = ndimage.uniform_filter(error.mean(axis=-1) * opaque, 7) / np.maximum(weight, 1e-6)
        agree &= (mean <= LOD_AGREE_RGB) | (weight == 0)
    # 0 on the boundary of the agreeing region and outside it, 1 LOD_BLEND / 2 texels inside: the change of
    # source happens where both sources describe the same art.
    trust = np.clip(2 * ndimage.uniform_filter(agree.astype(np.float32), LOD_BLEND) - 1, 0, 1)
    return np.where(agree, trust, 0.0).astype(np.float32)


def far_from_near(near_alpha, near_v, far_alpha, trust, far_v):
    """The far atlas's v: the LOD0 fill coverage area-averaged (as coverage of the alpha, so the outline keeps its
    share) blended with its own reconstruction by `trust` (lod_agreement)."""
    covered = half(near_alpha * near_v)
    total = half(near_alpha)
    moved = np.clip(np.where(total > 1e-6, covered / np.maximum(total, 1e-6), far_v), 0, 1)
    trust = np.where(far_alpha > 0, trust, 0.0)
    return (trust * moved + (1 - trust) * far_v).astype(np.float32)


# ------------------------------------------------------------------------------------------------- the swatch

def mips(mask):
    """Box-filtered mip chain of a 0..1 mask (area means keep the integral coverage of every level)."""
    levels = [mask.astype(np.float64)]
    while levels[-1].shape != (1, 1):
        image = levels[-1]
        h, w = image.shape
        if h % 2 or w % 2:
            image = np.pad(image, ((0, h % 2), (0, w % 2)), mode="edge")
        hh, ww = max(1, image.shape[0] // 2), max(1, image.shape[1] // 2)
        if image.shape[0] == 1:
            levels.append(image.reshape(1, ww, 2).mean(axis=2))
        elif image.shape[1] == 1:
            levels.append(image.reshape(hh, 2, 1).mean(axis=1))
        else:
            levels.append(image.reshape(hh, 2, ww, 2).mean(axis=(1, 3)))
    return levels


def _bc4_palette(r0, r1):
    r0, r1 = r0.astype(np.float64), r1.astype(np.float64)
    eight = np.stack([r0, r1] + [((7 - k) * r0 + k * r1) / 7 for k in range(1, 7)], 1)
    six = np.stack([r0, r1] + [((5 - k) * r0 + k * r1) / 5 for k in range(1, 5)]
                   + [np.zeros_like(r0), np.full_like(r0, 255.0)], 1)
    return np.where((r0 > r1)[:, None], eight, six)


def bc4_encode(gray):
    """BC4 UNORM blocks of an (H, W) uint8 image (any size: edge-padded to whole blocks). Per block the better
    of the 8-value palette over the block's range and the 6-value palette over its partial values with exact
    0 and 255 (antialiased mask edges), each endpoint pair refined once by least squares."""
    h, w = gray.shape
    padded = np.pad(gray, ((0, -h % 4), (0, -w % 4)), mode="edge")
    bh, bw = padded.shape[0] // 4, padded.shape[1] // 4
    blocks = padded.reshape(bh, 4, bw, 4).transpose(0, 2, 1, 3).reshape(-1, 16).astype(np.float64)

    def encode(r0, r1):
        r0, r1 = np.clip(np.rint(r0), 0, 255).astype(np.int32), np.clip(np.rint(r1), 0, 255).astype(np.int32)
        palette = _bc4_palette(r0, r1)
        index = np.abs(blocks[:, :, None] - palette[:, None, :]).argmin(axis=2)
        decoded = np.take_along_axis(palette, index, 1)
        error = ((decoded - blocks) ** 2).sum(axis=1)
        # Fully transparent and fully opaque texels stay exact (no faint film off the stripe, no hole in it);
        # the plain 8-value candidate always qualifies.
        error += 1e9 * (((blocks == 0) | (blocks == 255)) & (decoded != blocks)).sum(axis=1)
        return r0, r1, index, error

    hi, lo = blocks.max(axis=1), blocks.min(axis=1)
    # 8 values: r0 > r1 (a flat block still needs r0 != r1 for the 8-value mode; either index decodes exactly).
    a0 = np.where(hi == lo, np.minimum(hi + 1, 255), hi)
    a1 = np.where((hi == lo) & (hi == 255), 254, lo)
    candidates = [encode(a0, a1)]
    # 6 values with exact 0 and 255: r0 <= r1 spanning the partial values.
    partial = (blocks > 0) & (blocks < 255)
    plo = np.where(partial.any(axis=1), np.where(partial, blocks, 255).min(axis=1), 0)
    phi = np.where(partial.any(axis=1), np.where(partial, blocks, 0).max(axis=1), 0)
    candidates.append(encode(np.minimum(plo, phi), np.maximum(plo, phi)))
    refined = []
    for r0, r1, index, _ in candidates:
        # Least-squares endpoints for the chosen indices (interpolated entries only).
        eight = r0 > r1
        weights = np.where(eight[:, None], np.array([0, 7, 1, 2, 3, 4, 5, 6])[index] / 7.0,
                           np.array([0, 5, 1, 2, 3, 4, -1, -1])[index] / 5.0)
        use = weights >= 0
        f = np.where(use, weights, 0.0)
        g = np.where(use, 1 - f, 0.0)
        x = np.where(use, blocks, 0.0)
        s_gg, s_ff, s_gf = (g * g).sum(1), (f * f).sum(1), (g * f).sum(1)
        s_gx, s_fx = (g * x).sum(1), (f * x).sum(1)
        det = s_gg * s_ff - s_gf * s_gf
        ok = np.abs(det) > 1e-9
        n0 = np.where(ok, (s_ff * s_gx - s_gf * s_fx) / np.where(ok, det, 1), r0)
        n1 = np.where(ok, (s_gg * s_fx - s_gf * s_gx) / np.where(ok, det, 1), r1)
        n0, n1 = np.clip(np.rint(n0), 0, 255), np.clip(np.rint(n1), 0, 255)
        # Keep the palette mode: the 8-value pair strictly descending, the 6-value pair ascending.
        n0, n1 = np.where(eight, np.maximum(n0, n1), np.minimum(n0, n1)), np.where(eight, np.minimum(n0, n1),
                                                                                    np.maximum(n0, n1))
        n0 = np.where(eight & (n0 == n1), np.minimum(n0 + 1, 255), n0)
        n1 = np.where(eight & (n0 == n1), n1 - 1, n1)
        refined.append(encode(n0, n1))
    candidates += refined
    # Antialiased edge blocks (0, 255 and a few partial values): search the 6-value endpoints around the partial
    # range; the edge position of a mask row is the sum of its partial texels, so their error is what shows.
    edge = np.nonzero(partial.any(axis=1) & (lo == 0) & (hi == 255))[0]
    if len(edge):
        best_error = np.full(len(blocks), np.inf)
        best_pair = np.zeros((len(blocks), 2), np.int32)
        steps = np.arange(-BC4_SEARCH, BC4_SEARCH + 1)
        sub = blocks[edge]
        for d0 in steps:
            for d1 in steps:
                r0 = np.clip(np.minimum(plo, phi)[edge] + d0, 0, 255)
                r1 = np.clip(np.maximum(plo, phi)[edge] + d1, 0, 255)
                r0, r1 = np.minimum(r0, r1), np.maximum(r0, r1)
                palette = _bc4_palette(r0, r1)
                error = (np.abs(sub[:, :, None] - palette[:, None, :]).min(axis=2) ** 2).sum(axis=1)
                better = error < best_error[edge]
                best_error[edge] = np.where(better, error, best_error[edge])
                best_pair[edge] = np.where(better[:, None], np.stack([r0, r1], 1), best_pair[edge])
        r0 = np.where(np.isfinite(best_error), best_pair[:, 0], 0)
        r1 = np.where(np.isfinite(best_error), best_pair[:, 1], 0)
        searched = encode(r0, r1)
        searched = searched[:3] + (np.where(np.isfinite(best_error), searched[3], np.inf),)
        candidates.append(searched)
    errors = np.stack([c[3] for c in candidates])
    best = errors.argmin(axis=0)
    r0 = np.choose(best, [c[0] for c in candidates])
    r1 = np.choose(best, [c[1] for c in candidates])
    index = np.choose(best[:, None], [c[2] for c in candidates]).astype(np.uint64)
    bits = np.zeros(len(blocks), dtype=np.uint64)
    for k in range(16):
        bits |= index[:, k] << np.uint64(3 * k)
    out = np.empty((len(blocks), 8), dtype=np.uint8)
    out[:, 0], out[:, 1] = r0, r1
    for i in range(6):
        out[:, 2 + i] = (bits >> np.uint64(8 * i)) & np.uint64(0xFF)
    return out.tobytes()


def bc4_decode(payload, width, height):
    """(H, W) uint8 of BC4 blocks (the image padded to whole blocks is cropped)."""
    bw, bh = (width + 3) // 4, (height + 3) // 4
    b = np.frombuffer(payload, np.uint8)[:bw * bh * 8].reshape(-1, 8)
    bits = np.zeros(len(b), np.uint64)
    for i in range(6):
        bits |= b[:, 2 + i].astype(np.uint64) << np.uint64(8 * i)
    index = np.stack([(bits >> np.uint64(3 * k)) & np.uint64(7) for k in range(16)], 1).astype(int)
    values = np.take_along_axis(_bc4_palette(b[:, 0], b[:, 1]), index, 1)
    image = values.reshape(bh, bw, 4, 4).transpose(0, 2, 1, 3).reshape(bh * 4, bw * 4)
    return np.rint(image[:height, :width]).astype(np.uint8)


def mask_payload(mask):
    """BC4 payload (all mips) of a 0..1 mask."""
    return b"".join(bc4_encode(np.clip(np.rint(level * 255), 0, 255).astype(np.uint8)) for level in mips(mask))


def swatch(name, mask):
    """Native-format mask swatch: BC4 (TXCH format 3), full box-filtered mip chain, name-derived identifier."""
    from . import fh4_cache, fh4_model
    from .fh4_presentation import mip_header

    height, width = mask.shape
    quantised = np.clip(np.rint(mask.astype(np.float64) * 65535), 0, 65535).astype(np.uint16)
    payload = fh4_cache.cached_bytes(f"stripe-mask-bc4-v{VERSION}", (__name__,), (quantised,),
                                     lambda: mask_payload(quantised.astype(np.float64) / 65535))
    sizes, w, h = [], width, height
    while True:
        sizes.append(((w + 3) // 4) * ((h + 3) // 4) * 8)
        if w == 1 and h == 1:
            break
        w, h = max(1, w // 2), max(1, h // 2)
    if sum(sizes) != len(payload):
        raise ValueError("BC4 mip chain size mismatch")
    identifier = uuid.uuid5(uuid.NAMESPACE_URL, "urn:fh4-expanded-garage:swatch:" + name.casefold())
    header = mip_header(identifier.bytes_le, width, height, BC4_FORMAT, sizes)
    return fh4_model.bundle([fh4_model.Chunk("TXCB", (0, 0), payload, (fh4_model.metadata("TXCH", header, 0),))])


def read_swatch(data):
    """(width, height, TXCH format, [mip images as uint8]) of a BC4 mask swatch written by `swatch`."""
    import struct
    from . import fh4_model

    tag, _, _, _, meta_offset, offset, size, _ = fh4_model.BLOB.unpack_from(data, fh4_model.HEADER.size)
    _, _, relative = struct.unpack_from("<IHH", data, meta_offset)
    fields = struct.unpack_from("<II16sIIII4I2II", data, meta_offset + relative)
    width, height, fmt, count = fields[3], fields[4], fields[13], fields[6] >> 16
    payload = data[offset:offset + size]
    images, w, h, at = [], width, height, 0
    for _ in range(count):
        length = ((w + 3) // 4) * ((h + 3) // 4) * 8
        images.append(bc4_decode(payload[at:at + length], w, h))
        at += length
        w, h = max(1, w // 2), max(1, h // 2)
    return width, height, fmt, images
