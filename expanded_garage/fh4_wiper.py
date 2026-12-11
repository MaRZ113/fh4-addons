"""Front wipers: FM2/FM3/FM4 model the parked blades into the cowl geometry (POR_CaymanS_06: three islands per
wiper in cockpit/a_pillar and again in exterior-near/body, 0.7-0.8 mm apart), with no wiper animation in any
Xbox 360 game (no rain). Native FH4 wipers (POR_CaymanGTS_15) are one model drawn in every view (Carbin mask 39)
whose meshes sit on boneWiperL/R, swept by the `wiperFront` clip that the car graph plays from
dynamics:wiperFront; the clip also carries the scalar track wiperNormalizedPosition, and the windscreen's
Textures/Wiper/wiper_motion_gradient marks where each blade has cleared (fh4-accessory-motion-research).

The cockpit copy of each wiper becomes its own both-views model on an arm bone at the pivot; both copies leave
the cowl. The arm turns about the windscreen normal at the pivot, up to where the blade would leave the glass.
Their far-LOD copies (simplified arm and blade) move onto the same bones (far_copies)."""

import math
import os
from dataclasses import replace

import numpy as np

WIPER_TRACK_KEY = 67208842           # wiperNormalizedPosition (POR_CaymanGTS_15 wiperFront.gr2)
WIPER_CLIP_SECONDS = 2.0             # POR_CaymanGTS_15
GLASS_KEYS = ("glassf",)
ISLAND_SPAN_M = (0.15, 1.25)         # along the cowl
ISLAND_HEIGHT_M = 0.14
ISLAND_GLASS_M = (0.06, 0.15)        # island to windscreen surface: median, max (the pivot end dips into the cowl)
DUPLICATE_P90_M = 0.004              # exterior copy of a cockpit island (Cayman: 1,041 of 1,060; 6 mm takes cowl)
GLASS_CONTACT_M = 0.012              # blade points no further from the glass than parked, plus this
MAX_SWEEP_DEG = 90.0                 # POR_CaymanGTS_15 driver arm 89.25
PASSENGER_SHARE = 0.75               # POR_CaymanGTS_15 passenger arm 67.20 / 89.25
SWEEP_MARGIN_DEG = 3.0
RUBBER = ("rubber",)
# Blade frame segments, 60-140 mm along the cowl (POR_CaymanS_06: six per blade, 904 triangles in matte_colors, 8-11 mm
# from the rubber): too short for ISLAND_SPAN_M, they stayed parked while the rubber swept (owner, fix11;
# .scratch/fh4-wiper-pillar-audit). Kept only along a blade, so the fixed spindle housings stay in the cowl.
SHORT_SPAN_M = 0.03
SHORT_BLADE_M = 0.02                 # median distance of a frame segment to the blade's assembly
SHORT_ALONG_M = 0.015                # past the rubber's ends
FAR_WIPER_M = 0.03                   # far-LOD arm over its pivot, or blade median to the near assembly
FAR_SPAN_M, FAR_SPAN_MAX_M = 0.05, 0.7   # the windscreen seal runs longer
FAR_ROD_SHARE = 0.25
FAR_PIVOT_M = 0.03                   # pivot to a far arm's box (Cayman: arms 11/14 mm; blades 55+ mm off any pivot)
DUPLICATE_ISLAND_SHARE = 0.5         # exterior LOD0 copies leave as whole islands


def _soup(draws):
    """(triangles (n,3,3), owner draw index (n,), triangle index in its draw (n,), labels (n,))."""
    tris, owner, local, labels = [], [], [], []
    for i, d in enumerate(draws):
        t = d.positions.astype(np.float64)[d.indices]
        tris.append(t)
        owner.append(np.full(len(t), i))
        local.append(np.arange(len(t)))
        labels += [d.source_material.casefold()] * len(t)
    if not tris:
        return np.zeros((0, 3, 3)), np.zeros(0, int), np.zeros(0, int), np.array([])
    return np.concatenate(tris), np.concatenate(owner), np.concatenate(local), np.array(labels)


def _islands(tris):
    """Connected-component label per triangle (vertices welded at 0.1 mm)."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components
    if not len(tris):
        return np.zeros(0, int)
    vertices, ids = np.unique(np.round(tris.reshape(-1, 3), 4), axis=0, return_inverse=True)
    ids = ids.reshape(-1, 3)
    n = len(vertices)
    edges = coo_matrix((np.ones(ids.size), (ids.ravel(), np.roll(ids, 1, axis=1).ravel())), shape=(n, n))
    _, group = connected_components(edges, directed=False)
    return group[ids[:, 0]]


def _subset(draw, keep):
    """The draw with only the triangles where `keep`, or None."""
    if not keep.any():
        return None
    tri = draw.indices[keep]
    used, remap = np.unique(tri, return_inverse=True)
    # Per-vertex streams only when they match the vertices (a stale COLOR0 after the AO unwrap is dropped at
    # packing, fh4_model.pack_streams; here it stays as it was).
    extra = {}
    for name in ("uv2", "color"):
        value = getattr(draw, name, None)
        if value is not None and len(value) == len(draw.positions):
            extra[name] = value[used]
    return replace(draw, positions=draw.positions[used], normals=draw.normals[used], uv0=draw.uv0[used],
                   uv1=draw.uv1[used], indices=remap.reshape(-1, 3).astype(draw.indices.dtype), **extra)


def _glass(grouped):
    for kind in ("exterior", "cockpit"):
        for key, draws in grouped[kind].items():
            if key.casefold() in GLASS_KEYS:
                lod = min(d.lod for d in draws)
                tris = np.concatenate([d.positions.astype(np.float64)[d.indices] for d in draws if d.lod == lod])
                return tris
    return None


def _glass_samples(tris, step=0.01):
    """Points over the windscreen triangles about `step` apart."""
    out = [tris.reshape(-1, 3)]
    for a, b, c in tris:
        n = int(max(np.linalg.norm(b - a), np.linalg.norm(c - a), np.linalg.norm(c - b)) / step) + 1
        if n <= 1:
            continue
        u, v = np.meshgrid(np.linspace(0, 1, n + 1), np.linspace(0, 1, n + 1))
        inside = u + v <= 1
        out.append(a + np.outer(u[inside], b - a) + np.outer(v[inside], c - a))
    return np.concatenate(out)


def find_wipers(grouped):
    """[{"blade": island, "islands": [...]}] of the cockpit wiper islands at the windscreen base."""
    from scipy.spatial import cKDTree
    glass = _glass(grouped)
    if glass is None:
        return [], None, "no windscreen"
    surface = cKDTree(_glass_samples(glass))
    lo, hi = glass.reshape(-1, 3).min(0), glass.reshape(-1, 3).max(0)
    found = []
    for key, draws in grouped["cockpit"].items():
        if key.casefold().startswith(("glass", "steering", "seat", "speed", "tach", "fuel")):
            continue
        near = [d for d in draws if d.lod == 0]
        tris, owner, local, labels = _soup(near)
        if not len(tris):
            continue
        group = _islands(tris)
        for index in np.unique(group):
            mask = group == index
            points = tris[mask].reshape(-1, 3)
            low, high = points.min(0), points.max(0)
            span, height = high[0] - low[0], high[1] - low[1]
            short = SHORT_SPAN_M < span <= ISLAND_SPAN_M[0]
            if not ((short or ISLAND_SPAN_M[0] < span < ISLAND_SPAN_M[1]) and height < ISLAND_HEIGHT_M):
                continue
            if low[1] > lo[1] + 0.20 or low[0] < lo[0] - 0.05 or high[0] > hi[0] + 0.05:
                continue
            gap = surface.query(points)[0]
            if np.median(gap) > ISLAND_GLASS_M[0] or gap.max() > ISLAND_GLASS_M[1]:
                continue
            materials = set(labels[mask])
            if any("glass" in m for m in materials):
                continue
            found.append({"key": key, "draws": near, "owner": owner[mask], "local": local[mask],
                          "triangles": tris[mask], "materials": sorted(materials), "short": short,
                          "rubber": not short and any(any(r in m for r in RUBBER) for m in materials)})
    shorts = [i for i in found if i["short"]]
    found = [i for i in found if not i["short"]]
    blades = [i for i in found if i["rubber"]]
    if not blades:
        return [], glass, "no blade island (rubber) at the windscreen base"
    wipers = [{"blade": b, "islands": [b]} for b in blades]
    centres = [b["triangles"].reshape(-1, 3).mean(0) for b in blades]
    for island in found:
        if island["rubber"]:
            continue
        c = island["triangles"].reshape(-1, 3).mean(0)
        nearest = int(np.argmin([np.linalg.norm(c - b) for b in centres]))
        if np.linalg.norm(c - centres[nearest]) < 0.4:
            wipers[nearest]["islands"].append(island)
    from scipy.spatial import cKDTree
    frames = []
    for b, wiper in zip(blades, wipers):
        points = b["triangles"].reshape(-1, 3)
        centre = points.mean(0)
        along = np.linalg.svd(points - centre)[2][0]
        proj = (points - centre) @ along
        assembly = np.concatenate([i["triangles"].reshape(-1, 3) for i in wiper["islands"]])
        frames.append((cKDTree(assembly), centre, along, proj.min() - SHORT_ALONG_M, proj.max() + SHORT_ALONG_M))
    for island in shorts:
        points = island["triangles"].reshape(-1, 3)
        best = None
        for index, (tree, centre, along, lo, hi) in enumerate(frames):
            t = (points.mean(0) - centre) @ along
            gap = float(np.median(tree.query(points)[0]))
            if lo <= t <= hi and gap <= SHORT_BLADE_M and (best is None or gap < best[0]):
                best = (gap, index)
        if best is not None:
            wipers[best[1]]["islands"].append(island)
    return wipers, glass, None


def _plane_normal(points):
    centre = points.mean(0)
    _, _, vt = np.linalg.svd(points - centre)
    return vt[2]


def rig_wiper(wiper, glass_points, glass_tree):
    """(pivot, axis, sweep rad, blade reach (min, max)) of one wiper, or a reason string."""
    blade = wiper["blade"]["triangles"].reshape(-1, 3)
    assembly = np.concatenate([i["triangles"].reshape(-1, 3) for i in wiper["islands"]])
    # Long direction of the blade; the pivot is the assembly end beyond the blade.
    centre = blade.mean(0)
    _, _, vt = np.linalg.svd(blade - centre)
    along = vt[0]
    proj = (assembly - centre) @ along
    blade_proj = (blade - centre) @ along
    beyond_lo, beyond_hi = blade_proj.min() - proj.min(), proj.max() - blade_proj.max()
    end = proj.min() if beyond_lo >= beyond_hi else proj.max()
    pivot = assembly[np.abs(proj - end) < 0.02].mean(0)
    # Turn axis: the windscreen normal around the swept area, pointing out of the car (up).
    region = glass_points[np.linalg.norm(glass_points - pivot, axis=1) < 0.6]
    if len(region) < 20:
        return "no windscreen around the pivot"
    axis = _plane_normal(region)
    if axis[1] < 0:
        axis = -axis
    # Sense: the blade moves up the glass.
    from scipy.spatial.transform import Rotation
    spoke = centre - pivot
    up = Rotation.from_rotvec(axis * math.radians(10)).apply(spoke)
    if up[1] < spoke[1]:
        axis = -axis
    rubber = blade - pivot
    parked = glass_tree.query(blade)[0]
    sweep = 0.0
    for degrees in np.arange(1.0, MAX_SWEEP_DEG + 0.5, 1.0):
        moved = Rotation.from_rotvec(axis * math.radians(degrees)).apply(rubber) + pivot
        gap = glass_tree.query(moved)[0]
        if gap.max() > parked.max() + GLASS_CONTACT_M or np.median(gap) > np.median(parked) + GLASS_CONTACT_M:
            break
        sweep = degrees
    sweep -= SWEEP_MARGIN_DEG
    if sweep < 30.0:
        return f"blade leaves the glass after {sweep + SWEEP_MARGIN_DEG:.0f} deg"
    radius = np.linalg.norm(np.cross(rubber, axis), axis=1)
    return pivot, axis, math.radians(sweep), (float(radius.min()), float(radius.max()))


def blade_ends(blade, pivot):
    """(inner, outer) ends of the blade's centre line, inner the one nearer the pivot (MAZ_Miata_94
    locator_WiperL_inner/outer under boneWiperBladeL)."""
    centre = blade.mean(0)
    _, _, vt = np.linalg.svd(blade - centre)
    along = vt[0]
    proj = (blade - centre) @ along
    ends = [centre + along * proj.min(), centre + along * proj.max()]
    ends.sort(key=lambda e: np.linalg.norm(e - pivot))
    return tuple(tuple(map(float, e)) for e in ends)


# The fix10 pilot car. Every car whose wipers are found is animated by default since the owner asked for working
# wipers fleet-wide (2026-12-10); EXPANDED_GARAGE_WIPERS=pilot: WIPER_PILOTS only, =off: none.
WIPER_PILOTS = {"por_caymans_06"}


def rig_wipers(grouped, driver_side, media_name=""):
    """Cut the wipers out of the cowl into `wiper<side>` cockpit parts; their rigs, and a report.

    Returns ({key: {"pivot", "axis", "sweep", "reach", "bone", "channel"}}, report). EXPANDED_GARAGE_WIPERS=off:
    static wipers as before fix10."""
    mode = os.environ.get("EXPANDED_GARAGE_WIPERS", "animate")
    if mode == "off" or (mode == "pilot" and media_name.casefold().removeprefix("eg_") not in WIPER_PILOTS):
        return {}, {"mode": mode}
    from scipy.spatial import cKDTree
    wipers, glass, reason = find_wipers(grouped)
    if reason or not wipers:
        return {}, {"reason": reason or "no wipers"}
    glass_points = _glass_samples(glass)
    tree = cKDTree(glass_points)
    rigs = []
    for wiper in wipers:
        rig = rig_wiper(wiper, glass_points, tree)
        if isinstance(rig, str):
            return {}, {"reason": rig, "wipers": len(wipers)}
        rigs.append((wiper, rig))
    # Channel 0 of the sweep texture is the wiper nearest the driver's side.
    rigs.sort(key=lambda item: item[1][0][0] if driver_side == "L" else -item[1][0][0])
    # Tandem blades: the passenger arm stops short of the driver arm's end (native 67 of 89 degrees); the glass
    # alone does not stop them (the Cayman blades follow it to 97 degrees).
    if len(rigs) == 2:
        (w0, (p0, a0, s0, r0)), (w1, (p1, a1, s1, r1)) = rigs
        s0 = min(s0, math.radians(MAX_SWEEP_DEG))
        rigs = [(w0, (p0, a0, s0, r0)), (w1, (p1, a1, min(s1, s0 * PASSENGER_SHARE), r1))]
    out, report = {}, {"wipers": []}
    cut = {}
    for channel, (wiper, (pivot, axis, sweep, reach)) in enumerate(rigs):
        side = "L" if pivot[0] < 0 else "R"
        if any(r["side"] == side for r in report["wipers"]):
            side = "R" if side == "L" else "L"
        key = f"wiper{side.lower()}"
        parts = []
        for island in wiper["islands"]:
            for i in np.unique(island["owner"]):
                d = island["draws"][i]
                keep = np.zeros(len(d.indices), bool)
                keep[island["local"][island["owner"] == i]] = True
                parts.append(_subset(d, keep))
                cut.setdefault((island["key"], id(d)), (d, np.zeros(len(d.indices), bool)))[1][keep] = True
        blade = wiper["blade"]["triangles"].reshape(-1, 3)
        out[key] = {"pivot": tuple(map(float, pivot)), "axis": axis.tolist(), "sweep": sweep, "reach": reach,
                    "blade_centre": tuple(map(float, blade.mean(0))), "blade_ends": blade_ends(blade, pivot),
                    "side": side,
                    "bone": f"boneWiper{side}", "channel": channel, "draws": [p for p in parts if p is not None],
                    "view_key": wiper["blade"]["key"]}
        report["wipers"].append({"side": side, "key": key, "pivot_m": [round(v, 4) for v in pivot],
                                 "axis": [round(v, 4) for v in axis], "sweep_deg": round(math.degrees(sweep), 1),
                                 "reach_m": [round(v, 3) for v in reach],
                                 "islands": [len(i["triangles"]) for i in wiper["islands"]]})
    # Cockpit copies leave their parts; exterior LOD0 copies (same triangles within 2 mm) leave the body.
    from scipy.spatial import cKDTree as Tree
    moved = np.concatenate([d.positions.astype(np.float64)[d.indices].reshape(-1, 3)
                            for rig in out.values() for d in rig["draws"]])
    moved_tree = Tree(moved)
    for (key, _), (d, drop) in cut.items():
        draws = grouped["cockpit"][key]
        draws[:] = [x for x in (_subset(d, ~drop) if x is d else x for x in draws) if x is not None]
    removed = 0
    for key, draws in list(grouped["exterior"].items()):
        new = []
        for d in draws:
            if d.lod != 0:
                new.append(d)
                continue
            tris = d.positions.astype(np.float64)[d.indices]
            distance, _ = moved_tree.query(tris.mean(1))
            corners = moved_tree.query(tris.reshape(-1, 3))[0].reshape(-1, 3)
            drop = (distance < DUPLICATE_P90_M * 4) & (corners.max(1) < DUPLICATE_P90_M)
            if drop.any() and os.environ.get("EXPANDED_GARAGE_WIPER_ISLAND_CUT") != "off":
                # A copy leaves whole: matching triangle by triangle left slivers of it, or took a bit of the cowl.
                group = _islands(tris)
                share = np.bincount(group, weights=drop) / np.bincount(group)
                drop = share[group] >= DUPLICATE_ISLAND_SHARE
            removed += int(drop.sum())
            kept = _subset(d, ~drop) if drop.any() else d
            if kept is not None:
                new.append(kept)
        grouped["exterior"][key] = new
    report["exterior_duplicates_removed"] = removed
    report["far_lod_triangles"] = far_copies(grouped, out)
    from .fh4_material_contract import surface_binding
    for key, rig in out.items():
        # The wiper part binds its own materials: an arm cut out of an interior draw (`plastic` on the cabin
        # atlas, fleet-ao pilot, fix13) kept the interior target and failed the scene emission check.
        rig["draws"] = [replace(d, target_material=b.member, transparent=b.transparent)
                        for d in rig["draws"] for b in (surface_binding(d.source_material, "cockpit", rig["view_key"]),)]
        grouped["cockpit"][key] = rig["draws"]
    return out, report


def far_copies(grouped, rigs):
    """Move the far-LOD wipers (simplified parked arm and blade, POR_CaymanS_06 LOD1-3) into the wiper models, so
    they sweep on the same bone; they stayed parked at a distance. An island whose box is within FAR_PIVOT_M of a pivot is
    that wiper's arm; otherwise one whose median distance to a near assembly is within FAR_WIPER_M is its blade.
    Their material takes the cockpit binding of the wiper's view part.
    Returns {wiper key: [moved islands]}. EXPANDED_GARAGE_WIPER_FAR=static: far LODs keep their wipers."""
    from scipy.spatial import cKDTree
    from .fh4_material_contract import surface_binding
    moved = {}
    if os.environ.get("EXPANDED_GARAGE_WIPER_FAR") == "static":
        return moved
    trees = {key: cKDTree(np.concatenate([d.positions.astype(np.float64)[d.indices].reshape(-1, 3)
                                          for d in rig["draws"]])) for key, rig in rigs.items()}
    for kind in ("exterior", "cockpit"):
        for part, draws in list(grouped[kind].items()):
            if part in rigs:
                continue
            new = []
            for d in draws:
                if d.lod == 0:
                    new.append(d)
                    continue
                tris = d.positions.astype(np.float64)[d.indices]
                group = _islands(tris)
                take = np.zeros(len(tris), bool)
                for index in np.unique(group):
                    mask = group == index
                    points = tris[mask].reshape(-1, 3)
                    if not FAR_SPAN_M <= np.ptp(points[:, 0]) <= FAR_SPAN_MAX_M:
                        continue
                    # Arms and blades are rods (Cayman far copies: second extent <= 0.18 of the first); a cowl panel
                    # over a pivot is not (POR_CaymanS_06 `black`, 0.48 m).
                    centred = points - points.mean(0)
                    extents = np.ptp(centred @ np.linalg.svd(centred, full_matrices=False)[2].T, axis=0)
                    if extents[1] > FAR_ROD_SHARE * extents[0]:
                        continue
                    # The simplified copies sit up to 0.2 m off the near pose (POR_CaymanS_06 LOD1 right arm), so
                    # an arm is the island over its wiper's pivot; a blade, the island hugging one assembly.
                    owner = next((key for key, rig in rigs.items()
                                  if np.linalg.norm(np.maximum(0, np.maximum(points.min(0) - rig["pivot"],
                                                                          np.asarray(rig["pivot"]) - points.max(0))))
                                  <= FAR_PIVOT_M),
                                 None)
                    if owner is None:
                        gaps = {key: float(np.median(tree.query(points)[0])) for key, tree in trees.items()}
                        key = min(gaps, key=gaps.get)
                        owner = key if gaps[key] <= FAR_WIPER_M else None
                    if owner is None:
                        continue
                    piece = _subset(d, mask)
                    member = surface_binding(piece.source_material, "cockpit", rigs[owner]["view_key"]).member
                    rigs[owner]["draws"].append(replace(piece, target_material=member))
                    moved.setdefault(owner, []).append({"part": part, "lod": d.lod, "label": d.source_material,
                                                        "triangles": int(mask.sum()),
                                                        "span_m": round(float(np.ptp(points[:, 0])), 3)})
                    take |= mask
                kept = _subset(d, ~take) if take.any() else d
                if kept is not None:
                    new.append(kept)
            grouped[kind][part] = new
    return moved


def clip(rigs):
    """(tracks [(bone, pivot, keys)], scalars) of the wiperFront cycle: out and back over the clip, the
    normalised position 0 -> 1 -> 0 (POR_CaymanGTS_15 peaks at 0.97 of the 2 s clip's half)."""
    from scipy.spatial.transform import Rotation
    steps = 48
    times = np.linspace(0.0, 1.0, steps + 1)
    position = 0.5 - 0.5 * np.cos(2 * np.pi * times)        # eased out and back
    tracks = []
    for key, rig in sorted(rigs.items()):
        axis = np.asarray(rig["axis"])
        keys = [(float(t), tuple(map(float, Rotation.from_rotvec(axis * rig["sweep"] * p).as_quat())))
                for t, p in zip(times, position)]
        tracks.append((rig["bone"], rig["pivot"], keys))
    scalars = [("wiperNormalizedPosition", WIPER_TRACK_KEY, [(float(t), float(p)) for t, p in zip(times, position)])]
    return tracks, scalars


def sweep_ramps(grid, covered, rigs):
    """(H, W, 2) float ramps for wiper_motion_gradient: per wiper channel, the normalised position at which
    its blade passes each windscreen texel (0 outside its sweep), from the same pivots and sweeps as the clip."""
    out = np.zeros(grid.shape[:2] + (2,), np.float32)
    for rig in rigs.values():
        channel = rig["channel"]
        if channel > 1:
            continue
        pivot, axis = np.asarray(rig["pivot"]), np.asarray(rig["axis"])
        blade = np.concatenate([d.positions.astype(np.float64) for d in rig["draws"]])
        rest = blade.mean(0) - pivot
        rest -= axis * (rest @ axis)
        rest /= np.linalg.norm(rest)
        side = np.cross(axis, rest)
        v = grid - pivot
        v = v - np.multiply.outer(v @ axis, axis)
        radius = np.linalg.norm(v, axis=-1)
        angle = np.arctan2(v @ side, v @ rest)
        low, high = rig["reach"]
        swept = covered & (radius >= low) & (radius <= high) & (angle >= 0) & (angle <= rig["sweep"])
        out[..., channel] = np.where(swept, angle / rig["sweep"], out[..., channel])
    return out
