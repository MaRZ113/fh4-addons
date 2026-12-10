"""Convert source GTX1 surface data for the FH4 pilot."""

import numpy as np

from . import fh4_cache, fh4_dirt, fh4_source_atlas




def factory_stripes(root, ir, alias, exterior, rows, strict=True):
    """Estimate a factory stripe swatch from the opaque texels of each original paint combination. `strict`
    (FH1): every row names its own nodamage*.tga atlas. Otherwise (FM4/FM3) a row without an atlas of its own
    takes the car's base body atlas: FM4 POR_997GT3RS_07 paints the orange car with nodamage.tga (black stripe),
    the green one with nodamagegreen.tga and the black and white ones with nodamageorange.tga."""
    if not strict:
        images = fh4_source_atlas.Textures(root, ir, alias)
        base = next((s for s in ("/nodamage_lod0.xds", "/nodamage.xds") if images.pixels(s) is not None), None)
        if base is None:
            return {}
        fixed = []
        for row in rows:
            texture = str(row.get("BaseTexture") or "").casefold()
            stem, _, extension = texture.rpartition(".")
            own = (extension == "tga" and stem.startswith("nodamage")
                   and any(images.pixels(f"/{stem}{s}.xds") is not None for s in ("_lod0", "")))
            fixed.append({**row, "BaseTexture": texture if own else base.strip("/").replace("_lod0", "")
                          .replace(".xds", ".tga")})
        rows = fixed
    samples, areas = [], []
    for draws in exterior.values():
        for draw in draws:
            if draw.lod != 0 or draw.source_material.casefold() != "stripe_badge":
                continue
            p = draw.positions[draw.indices]
            area = np.linalg.norm(np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]), axis=1)
            uv = draw.uv0[draw.indices]
            if strict:
                areas.append(area)
                samples.append(uv.mean(axis=1))
            else:   # corners too: a stripe triangle's centre can sit on the fixed art next to the stripe
                areas.append(np.repeat(area / 4, 4))
                samples.append(np.concatenate([uv, uv.mean(axis=1, keepdims=True)], axis=1).reshape(-1, 2))
    if not samples:
        return {}
    uv = np.concatenate(samples) % 1
    weight = np.concatenate(areas)
    images = fh4_source_atlas.Textures(root, ir, alias)
    if not strict:
        # Only the texels that change with the paint (fh4_source_atlas.Textures.varying): the black wing and trim
        # art under the same overlays is fixed and turned the POR_997GT3RS_07 orange stripe half black (owner).
        base = next((s for s in ("/nodamage_lod0.xds", "/nodamage.xds") if images.pixels(s) is not None), None)
        vary = images.varying(base) if base else None
        if vary is None or not vary.any():
            return {}
        h, w = vary.shape
        on = vary[np.clip((uv[:, 1] * h).astype(int), 0, h - 1), np.clip((uv[:, 0] * w).astype(int), 0, w - 1)]
        uv, weight = uv[on], weight[on]
        if not len(uv):
            return {}
    stripes = {}
    for row in rows:
        stem, extension = row["BaseTexture"].casefold().rsplit(".", 1)
        if extension != "tga" or not stem.startswith("nodamage"):
            raise ValueError(f"Unexpected manufacturer colour atlas {row['BaseTexture']}")
        pixels = images.pixels(f"/{stem}_lod0.xds")
        if pixels is None:
            # FM2, and FH1 cars without a LOD0 model (FOR_F350SuperDuty_08, TOY_CorollaDX_95, VOL_XC70_12): no LOD0
            # atlas; their near parts are the LOD1 models (EXPANDED_GARAGE_NEAR_FROM_FAR), drawn on nodamage.xds.
            pixels = images.pixels(f"/{stem}.xds")
        if pixels is None:
            raise ValueError(f"Missing GTX1 paint combination atlas {stem}")
        height, width, _ = pixels.shape
        rgba = pixels[np.clip((uv[:, 1] * height).astype(int), 0, height - 1),
                      np.clip((uv[:, 0] * width).astype(int), 0, width - 1)]
        covered = rgba[:, 3] >= 128
        if not weight[covered].sum() > 0:
            # This combination paints no stripe on the badge faces (FH1 AUD_A4Avant_04, CHR_PTCruiser_04).
            continue
        colour = np.average(rgba[covered, :3], weights=weight[covered], axis=0)
        stripes[row["Sequence"]] = tuple(np.rint(colour).astype(int).tolist())
    return stripes


def impact_mask(root, ir, alias):
    """Estimate a TEXCOORD3 impact mask from FH1's matching diffuse and damage atlases."""
    images = fh4_source_atlas.Textures(root, ir, alias)
    pristine = images.pixels("/nodamage_lod0.xds")
    damaged = images.pixels("/damage_lod0.xds")
    if pristine is None or damaged is None:
        # FH1 FOR_F350SuperDuty_08 ships only the LOD1+ atlases (nodamage.xds, damage.xds).
        pristine, damaged = images.pixels("/nodamage.xds"), images.pixels("/damage.xds")
    if pristine is None or damaged is None or pristine.shape != damaged.shape:
        raise ValueError("The GTX1 pilot needs paired pristine and damaged LOD0 textures")

    def encode():
        difference = np.abs(pristine.astype(np.int16) - damaged.astype(np.int16))
        intensity = np.clip((difference.max(axis=2) - 8) * 3, 0, 255).astype(np.uint8)
        rgba = np.empty_like(pristine)
        rgba[..., :3] = intensity[..., None]
        rgba[..., 3] = 255
        # Stock Ford GT uses a 2048-square BC1 chain (TXCH format 0), including the final 1x1 mip.
        return fh4_dirt.swatch(rgba, "BC1_UNORM", fh4_dirt.BC1_FORMAT, 8)

    payload = fh4_cache.cached_bytes("fh1-impact-mask", (__name__, fh4_dirt.__name__),
                                     (pristine, damaged), encode)
    return {"Textures/Damage/impactMask.swatchbin": payload}
