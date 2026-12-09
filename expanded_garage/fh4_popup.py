"""Pop-up headlights: FM2/FM3/FM4 carry each lamp twice, closed (`headlightLdown`) and raised (`headlightLup`),
as separate sections with different meshes. Native FH4 pop-ups (HON_NSXR_92, MAZ_Miata_94, LAM_Countach_88) are
one lamp model whose meshes sit on `boneHeadlightL/R` (child of root), raised by `headLightL_open` /
`headLightL_close` clips that the car graph plays on GameInputs:headLights (fh4-accessory-motion-research).

The raised mesh is the whole lamp (ACU_NSX_97: the closed section is the lid alone, 420 vertices; the raised one
adds reflector, bulb and glass), so it is the one kept. The hinge is the rigid motion taking the closed lid onto
the raised mesh: an ICP fit started from turns about the car's lateral axis. The raised mesh is brought back into
the closed pose and bound to the hinge bone; the clip turns it up again. A pair that does not fit (CHE_CamaroZ28_69:
its raised LOD0 is empty, the covers swing out of sight) keeps the closed lamps as before."""

import math
import os
from dataclasses import replace

import numpy as np

POPUP_SIDES = ("L", "R")
FIT_P50_M = 0.0045         # closed lid onto the raised mesh: median distance of the chosen LOD fit
FIT_P90_M = 0.007          # and its 90th percentile (lid pieces one pose lacks: FER_355GTS_94 4.8 mm)
AGREE_DEG = 2.0            # LOD fits agreeing with the median turn (TOY_SupraForzaSE_92: 50 deg on LOD0-1,
AGREE_AXIS_DEG = 5.0       # 6 deg on LOD2-4, rejected; ACU_42_NSX_02 18.4-18.7 deg on LOD1-4, kept)
MIN_ANGLE_DEG = 5.0
MAX_SCREW_M = 0.01         # translation along the hinge axis (a pure hinge has none)
CLIP_SAMPLES = 16


def _points(draws, lod):
    return np.concatenate([d.positions for d in draws if d.lod == lod]).astype(np.float64)


def _kabsch(a, b):
    ca, cb = a.mean(0), b.mean(0)
    u, _, vt = np.linalg.svd((a - ca).T @ (b - cb))
    d = np.sign(np.linalg.det(vt.T @ u.T))
    r = vt.T @ np.diag((1.0, 1.0, d)) @ u.T
    return r, cb - r @ ca


def fit_hinge(closed, raised, iterations=40):
    """(R, t, p90, p50) with raised ~ R @ closed + t."""
    from scipy.spatial import cKDTree
    tree = cKDTree(raised)
    best = None
    centre = closed.mean(0)
    for start in range(-90, 91, 15):
        a = math.radians(start)
        r = np.array(((1, 0, 0), (0, math.cos(a), -math.sin(a)), (0, math.sin(a), math.cos(a))))
        t = raised.mean(0) - r @ centre
        for _ in range(iterations):
            moved = closed @ r.T + t
            distance, index = tree.query(moved)
            keep = distance <= np.percentile(distance, 90)
            r, t = _kabsch(closed[keep], raised[index[keep]])
        distance, _ = tree.query(closed @ r.T + t)
        p90, p50 = (float(np.percentile(distance, q)) for q in (90, 50))
        if best is None or p90 < best[2]:
            best = (r, t, p90, p50)
    return best


def hinge(r, t):
    """(pivot on the axis nearest the origin, unit axis, angle rad, screw along the axis)."""
    from scipy.spatial.transform import Rotation
    rotvec = Rotation.from_matrix(r).as_rotvec()
    angle = float(np.linalg.norm(rotvec))
    axis = rotvec / angle if angle > 0 else np.array((1.0, 0.0, 0.0))
    screw = float(t @ axis)
    pivot, *_ = np.linalg.lstsq(np.eye(3) - r, t - screw * axis, rcond=None)
    return pivot, axis, angle, screw


def popup_pairs(grouped):
    """{side: (closed key, raised key)} of the exterior pop-up sections."""
    keys = {k.casefold(): k for k in grouped["exterior"]}
    out = {}
    for side in POPUP_SIDES:
        down, up = keys.get(f"headlight{side.lower()}down"), keys.get(f"headlight{side.lower()}up")
        if down and up:
            out[side] = (down, up)
    return out


def rig_popups(grouped):
    """Fit each side's hinge, move the raised lamp into the closed pose and drop the closed section.

    Returns {side: {"key", "pivot", "axis", "angle_deg", "rotation", "fit_p90_mm", ...}} for the animated sides and
    drops the raised sections of the rest (the closed lamps stay, as before fix10). EXPANDED_GARAGE_POPUP=down:
    closed lamps only (fix09)."""
    pairs = popup_pairs(grouped)
    animated, report = {}, {}
    if os.environ.get("EXPANDED_GARAGE_POPUP", "animate") != "animate":
        for side, (down, up) in pairs.items():
            grouped["exterior"].pop(up)
        return animated, {"mode": os.environ.get("EXPANDED_GARAGE_POPUP")}
    for side, (down, up) in pairs.items():
        closed, raised = grouped["exterior"][down], grouped["exterior"][up]
        lods = sorted({d.lod for d in closed} & {d.lod for d in raised})
        reason, fits = None, []
        for lod in lods:
            if len(_points(closed, lod)) < 12 or len(_points(raised, lod)) < 12:
                continue
            r, t, p90, p50 = fit_hinge(_points(closed, lod), _points(raised, lod))
            fits.append((lod, r, t, p90, p50, *hinge(r, t)))
        if not fits:
            reason = "no LOD with both poses"
        else:
            median = float(np.median([f[7] for f in fits]))
            reference = min(fits, key=lambda f: abs(f[7] - median))[6]
            agree = [f for f in fits if abs(math.degrees(f[7] - median)) <= AGREE_DEG
                     and abs(float(f[6] @ reference)) >= math.cos(math.radians(AGREE_AXIS_DEG))]
            if len(agree) < min(2, len(fits)):
                reason = "LOD fits disagree: " + ", ".join(f"{math.degrees(f[7]):.1f}" for f in fits) + " deg"
            else:
                lod, r, t, p90, p50, pivot, axis, angle, screw = min(agree, key=lambda f: f[3])
                if p50 > FIT_P50_M or p90 > FIT_P90_M:
                    reason = f"lid fit p50 {p50 * 1000:.1f} / p90 {p90 * 1000:.1f} mm"
                elif math.degrees(angle) < MIN_ANGLE_DEG:
                    reason = f"hinge turn {math.degrees(angle):.1f} deg"
                elif abs(screw) > MAX_SCREW_M:
                    reason = f"screw {screw * 1000:.1f} mm along the hinge"
                elif not {d.lod for d in raised} >= {d.lod for d in closed}:
                    reason = "raised lamp lacks LODs of the closed one"
        if reason:
            report[side] = {"animated": False, "reason": reason}
            continue
        report[side] = {"animated": True, "fit_lod": lod, "fit_p90_mm": round(p90 * 1000, 2),
                        "fit_p50_mm": round(p50 * 1000, 2), "agreeing_lods": [f[0] for f in agree],
                        "angle_deg": round(math.degrees(angle), 2), "screw_mm": round(screw * 1000, 2),
                        "pivot_m": [round(v, 4) for v in pivot], "axis": [round(v, 4) for v in axis],
                        "_hinge": (pivot, axis, angle)}
    # Both lamps or neither: one lamp rising alone would be worse than two fixed ones.
    if not pairs or not all(r["animated"] for r in report.values()):
        for side, (down, up) in pairs.items():
            grouped["exterior"].pop(up)
            if report.get(side, {}).pop("_hinge", None) is not None:
                report[side] = {"animated": False, "reason": "the other lamp does not fit"}
        return {}, report
    from scipy.spatial.transform import Rotation
    for side, (down, up) in pairs.items():
        raised = grouped["exterior"][up]
        pivot, axis, angle = report[side].pop("_hinge")
        # Pure hinge: rotation about `pivot`; the raised mesh back in the closed pose.
        r = Rotation.from_rotvec(axis * angle).as_matrix()
        back = r.T
        grouped["exterior"][up] = [
            replace(d, positions=np.asarray((d.positions.astype(np.float64) - pivot) @ back.T + pivot, dtype=np.float32),
                    normals=np.asarray(d.normals.astype(np.float64) @ back.T, dtype=np.float32))
            for d in raised]
        grouped["exterior"].pop(down)
        quat = Rotation.from_rotvec(axis * angle).as_quat()
        animated[side] = {"key": up, "pivot": tuple(map(float, pivot)), "axis": axis.tolist(),
                          "angle_deg": math.degrees(angle), "rotation": tuple(map(float, quat))}
    return animated, report


def clip_keys(rotation, opening=True):
    """Unit-time keys from closed (identity) to `rotation` (x, y, z, w), or back."""
    from scipy.spatial.transform import Rotation, Slerp
    ends = Rotation.from_quat([(0.0, 0.0, 0.0, 1.0), rotation])
    slerp = Slerp([0.0, 1.0], ends)
    times = np.linspace(0.0, 1.0, CLIP_SAMPLES + 1)
    turns = slerp(times if opening else 1.0 - times).as_quat()
    return [(float(t), tuple(map(float, q))) for t, q in zip(times, turns)]
