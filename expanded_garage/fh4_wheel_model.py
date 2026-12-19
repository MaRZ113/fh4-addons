"""Native FH4 stock wheel model: one normalised LF rim found by naming convention.

Every native car ships scene/_library/Scene/Wheels/<MediaName>_WheelLF.modelbin.
The Carbin references it four times in part group 43 (one entry per corner on the
spindle bone, the right side turned 180 degrees about Y); the runtime scales it to
the rim size.
Measured on 13", 17", 18" and 22" native wheels the geometry is identical in
shape: rim only (the tyre is generated), lip radius 0.14, outer face at X=0
and inner barrel edge at X=1, with a `spindle` bone at the hub mounting plane.

X is metric over the face: spokes, nuts and the lip front lie within 0.1 m of the outer face
(ACU_RSXTypeS_02: spokes to 0.036 m, spindle at 0.092 m; FOR_FiestaST_14: spindle 0.074 m). Only
the barrel's inner edge sits at X=1, and the width morph pulls it back towards X=0.1. Stretching the
whole source width onto 0..1 deepened the dish about fivefold.
"""

from dataclasses import replace

import os

import numpy as np

from .fh4_model import WHEEL_FACE_DEPTH, WHEEL_RIM_RADIUS, Bone, wheel_barrel

RIM_RADIUS = 0.14
TYRE_MARGIN = 1.02


def wheel_path(media_name):
    return f"scene/_library/scene/wheels/{media_name.lower()}_wheellf.modelbin"


def radii(positions):
    return np.hypot(positions[:, 1], positions[:, 2])


def is_tyre(draw):
    return draw.source_material.casefold() in ("tire", "tyre")


def rim_radii(draws):
    """Lip radius per LOD: the outermost non-tyre vertex of that LOD.

    FM4 wheels are not one scale across LODs. LOD1-5 carry the rim at its true size with the tyre around
    it (a 17" sample: lip 0.236 m, tyre to 0.317 m); LOD0 has no tyre and its rim is stretched radially to
    the tyre's outer radius (lip and wheel_black at 0.317 m, emblem 0.037 m against 0.028 m on LOD1).
    One radius for every LOD therefore cut the LOD0 lip and barrel away and shrank its spokes.
    """
    if not any(is_tyre(d) for d in draws):
        everything = np.concatenate([radii(d.positions) for d in draws])
        raise ValueError(f"Cannot separate the rim from the tyre (max radius {everything.max():.3f} m)")
    result = {}
    for draw in draws:
        if not is_tyre(draw):
            result[draw.lod] = max(result.get(draw.lod, 0.0), float(radii(draw.positions).max()))
    if not result or min(result.values()) <= 1e-3:
        raise ValueError("No rim geometry left after removing the tyre")
    return result


# FM4 speed-blur meshes map to the native blur meshes the game shows in motion instead of wheel_*:
# blurRim (specificuse/wheel_blur) and blurLip (specificuse/wheel_blurlip), both translucent.
# Chrome wheels name them chrome_blur_* (SAL_S281_06: drawn as solid chrome discs, owner visual-61).
BLUR_NAMES = {"blur_rim": "blurRim", "blur_lip": "blurLip", "chrome_blur_rim": "blurRim", "chrome_blur_lip": "blurLip"}


def mesh_name(draw):
    stem = BLUR_NAMES.get(draw.source_material.casefold(), "wheel")
    return f"{stem}_LODS0" if draw.lod == 0 else f"{stem}_LOD{draw.lod}"


# FH4 draws both blur meshes from one picture of the spinning wheel seen from outside (specificuse/wheel_blur and
# wheel_blurlip sample the same `wheelblur` array at TEXCOORD0); no car archive carries it. Every native blur mesh
# maps it flat: U = 0.5 - s*Z, V = 0.5 - s*Y with s = 3.0-3.6, mostly 0.5/0.14: the lip on the picture's edge
# (61 stock wheels, residual under 0.001, the same on every LOD).
BLUR_SCALE = 0.5 / RIM_RADIUS
BLUR_SCALE_SPREAD = 0.05      # how far the source's own flat blur UV may put the lip off the picture's edge


def source_blur_scale(draws):
    """UV per normalised metre of the source's flat blur_rim mapping, or None. The FM picture sits in the wheel
    atlas: blur_rim is flat there, blur_lip is not. Half of the vertices around a robust fit decide; a mapping that
    is not isotropic or not centred is refused."""
    best = None
    for draw in draws:
        if BLUR_NAMES.get(draw.source_material.casefold()) != "blurRim" or len(draw.positions) < 12:
            continue
        a = np.c_[draw.positions[:, 1:3].astype(np.float64), np.ones(len(draw.positions))]
        uv = draw.uv0.astype(np.float64)
        keep = np.ones(len(a), bool)
        for _ in range(8):
            fit = np.linalg.lstsq(a[keep], uv[keep], rcond=None)[0]
            error = np.linalg.norm(a @ fit - uv, axis=1)
            now = error <= max(3 * np.median(error), 1e-4)
            if np.array_equal(now, keep):
                break
            keep = now
        if np.linalg.matrix_rank(a[keep], tol=1e-4) < 3 or keep.mean() < 0.5 or error[keep].max() > 0.005:
            continue
        values = np.linalg.svd(fit[:2])[1]
        if values[1] < 0.98 * values[0] or np.abs(fit[2] - 0.5).max() > 0.02:
            continue
        score = (draw.lod, -int(keep.sum()))
        if best is None or score < best[0]:
            best = score, float(values.mean())
    return best and best[1]


def blur_uv(positions, scale):
    return np.column_stack([0.5 - scale * positions[:, 2].astype(np.float64),
                            0.5 - scale * positions[:, 1].astype(np.float64)]).astype(np.float32)


def rim_only(draw, limit):
    if is_tyre(draw):
        return None
    inside = radii(draw.positions) <= limit
    keep = draw.indices[np.all(inside[draw.indices], axis=1)]
    if not len(keep):
        return None
    used, remap = np.unique(keep, return_inverse=True)
    return replace(draw, positions=draw.positions[used], normals=draw.normals[used], uv0=draw.uv0[used],
                   uv1=draw.uv1[used], indices=remap.reshape(-1, 3).astype(draw.indices.dtype))


def normalise(draws, mount_x=None):
    """Return (normalised LF draws, bones, receipt). Input draws are LF in the hub frame (outward = -X).

    mount_x: hub-frame X of the brake mounting plane (outer face of the LF rotor hat). Native wheels put the
    `spindle` bone there: ACU_RSXTypeS_02 spindle 0.092 and rotor face 0.092 behind the rim face, Fiesta
    0.074/0.084, 911 GT2 0.087. The FM4 hub origin is the wheel centre, not that plane; on a wide rim
    (RUF CTR2, 0.25 m) the centre lies past the metric face zone and stretched to 0.263, and the discs showed
    that deep inside the wheel (owner, visual-53). Without rotors the hub centre is kept.
    """
    radius = rim_radii(draws)
    kept = [d for d in (rim_only(d, radius[d.lod] * TYRE_MARGIN) for d in draws if d.lod in radius) if d is not None]
    if not kept:
        raise ValueError("No rim geometry left after removing the tyre")
    xs = np.concatenate([d.positions[:, 0] for d in kept])
    outer, inner = float(xs.min()), float(xs.max())
    width = inner - outer
    if width <= 1e-3:
        raise ValueError("Degenerate rim width")
    # Face zone (within WHEEL_FACE_DEPTH of the outer face) keeps metres; the barrel beyond it is
    # stretched linearly so the inner edge lands on X=1 (barrel_scale > 1 when the rim is narrower than 1 m).
    barrel_scale = (1 - WHEEL_FACE_DEPTH) / max(width - WHEEL_FACE_DEPTH, 1e-6)
    result = []
    for draw in kept:
        depth = draw.positions[:, 0].astype(np.float64) - outer
        radial = RIM_RADIUS / radius[draw.lod]
        # Only the barrel stretches; spokes and hub behind the face zone keep metres (fh4_model.wheel_barrel).
        stretch = 1.0 + (barrel_scale - 1.0) * wheel_barrel(draw.positions.astype(np.float64) * radial)
        barrel = depth > WHEEL_FACE_DEPTH
        x = np.where(barrel, WHEEL_FACE_DEPTH + (depth - WHEEL_FACE_DEPTH) * stretch, depth)
        positions = np.column_stack([x, draw.positions[:, 1:3] * radial]).astype(np.float32)
        scale = np.column_stack([np.where(barrel, stretch, 1.0), np.full((len(x), 2), radial)])
        normals = draw.normals / scale
        normals /= np.linalg.norm(normals, axis=1, keepdims=True)
        # The width morph must undo this vertex's own stretch (fh4_model.wheel_morph).
        result.append(replace(draw, name=mesh_name(draw), positions=positions, normals=normals.astype(np.float32),
                              origin={**(draw.origin or {}), "barrel_scale": barrel_scale}))
    # The blur meshes' UV0 is the native flat projection about the axis, one scale for lip, rim and every LOD; from
    # the source atlas the lip sampled a spoke sector and the rim an off-centre disc (owner: teeth and jumps at
    # speed). UV2 and every other mesh stay. EXPANDED_GARAGE_WHEEL_BLUR_UV=source: as before.
    measured = source_blur_scale(result)
    scale = measured if measured and abs(measured * RIM_RADIUS / 0.5 - 1) <= BLUR_SCALE_SPREAD else BLUR_SCALE
    if os.environ.get("EXPANDED_GARAGE_WHEEL_BLUR_UV") != "source":
        result = [replace(d, uv0=blur_uv(d.positions, scale)) if d.source_material.casefold() in BLUR_NAMES else d
                  for d in result]
    spindle = float(-outer)
    if mount_x is not None and outer < mount_x < inner:
        spindle = float(mount_x - outer)
    # The bone stays in metres: the barrel stretch only shapes the mesh. Stretched with it, a rotor face past the
    # metric zone put the brakes that far again inside the wheel (owner, 2026-12-08: PRO_Spirra_06 face 0.131 m,
    # bone 0.263; ACU_66_ARX02a_09 0.169/0.328; BER_Mantide_10 0.144/0.290). EXPANDED_GARAGE_SPINDLE=stretched.
    if spindle > WHEEL_FACE_DEPTH and os.environ.get("EXPANDED_GARAGE_SPINDLE") == "stretched":
        spindle = WHEEL_FACE_DEPTH + (spindle - WHEEL_FACE_DEPTH) * barrel_scale
    bones = [Bone("<root>", -1), Bone("spindle", 0, (spindle, 0.0, 0.0)), Bone("root", 0)]
    receipt = {"rim_radius_m": min(radius.values()), "lod_rim_radius_m": {str(k): v for k, v in sorted(radius.items())},
               "rim_width_m": width, "spindle_x": spindle, "outer_face_m": outer,
               "removed_tyre_triangles": int(sum(len(d.indices) for d in draws) - sum(len(d.indices) for d in kept)),
               "barrel_scale": barrel_scale, "blur_uv_scale": scale, "source_blur_uv_scale": measured,
               "frame": "native normalised wheel: rim lip radius 0.14 on every LOD, outer face X=0 (metric to 0.1 m), inner edge X=1"}
    return result, bones, receipt


def check_bounds(low, high):
    if not (low[0] >= -0.02 and high[0] <= 1.02 and max(abs(v) for v in (*low[1:], *high[1:])) <= RIM_RADIUS + 1e-3):
        raise ValueError(f"Wheel model is not in the native normalised frame: {low} {high}")
