"""Which windscreen the exterior view draws up close (Xbox 360 sources).

FM3/FM4 often give the exterior windscreen (glassF) no LOD0: the near exterior view drew its LOD1 raised to near
(fh4.view_split "fill") next to the cockpit LOD0 cabin. On FM3 POR_CaymanS_06 the two do not fit: the cabin plastic
stands 10.4 mm over the LOD1 frit and 4.8 mm over its pane, the headliner 0.8 mm over the top band, while the
cockpit's own LOD0 windscreen (window 270 + black_glass 146 triangles) clears them from three directions
(.scratch/cayman-pane-check). The cockpit set holds the near windscreen the source drew with that cabin.

choose_windscreen compares the two near candidates by geometry, before any pass reads the exterior windscreen
(lift_coplanar_frit, the wiper plan, shell_reference): the exterior's finest LOD as raised now (A) and the cockpit
LOD0 pane with its outward frit (B). Measured along the pane normal and two oblique directions on a 2.5 mm grid:
  - how far the near cabin (cockpit LOD0 surfaces bound to cabin materials) stands out over each,
  - the area each covers (pane and pane with frit): losing coverage is no improvement,
  - the gap from its outline to what closes it in the near view (the body, pillars, roof, cowl and the cabin's
    trim: the cockpit LOD0 and the exterior parts it has no near copy of).
B is taken only when A has the cabin standing out, B clears it or clearly less, covers as much, faces out and seams
no worse. Otherwise A stays and the reason is reported. B goes into the exterior part as LOD0 copies bound to the
exterior materials (normals, UVs and winding of the source, which faces out); the exterior LOD1+ stay, and the
cockpit pane stays the inward cabin copy rain drops land on. No geometry moves: the cabin is never shifted.

EXPANDED_GARAGE_PANE_SOURCE: auto (default), exterior (A always), cockpit (B whenever there is one, unchecked).
"""
import os
from dataclasses import replace

import numpy as np

X360_GAMES = ("fm2", "fm3", "fm4", "fh1")
WINDSCREEN = "glassf"
STEP_M = 0.0025              # depth-map cell
EXCEED_MM = 0.1              # a cabin sample this far over the windscreen stands out
BETTER_MM = 0.5              # B must clear at least this much more than A when it does not clear everything
COVERAGE = 0.99              # B covers at least this share of A's footprint (pane with frit)
PANE_COVERAGE = 0.97         # and of A's transparent pane
SEAM_MM = 1.0                # B's outline may sit at most this much further from the body (p90)
REACH_M = 0.15               # cabin geometry this far in front of or behind the pane is measured
SEAM_REACH_M = 0.05         # body this close to the windscreen's box is measured for seams
OBLIQUE_DEG = 37.0           # the other two view directions: the pane normal turned this far to either side


def _key(parts):
    return next((k for k in parts if k.casefold() == WINDSCREEN), None)


def _tris(draws):
    if not draws:
        return np.zeros((0, 3, 3))
    return np.concatenate([d.positions.astype(np.float64)[d.indices] for d in draws if len(d.indices)])


def _facing(tris, normal):
    """Signed share of the area facing along `normal`: 1 all out, -1 all in, about 0 double-sided."""
    n = np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])
    total = np.linalg.norm(n, axis=1).sum()
    return float((n @ normal).sum() / total) if total > 1e-12 else 0.0


def _plane(tris):
    """The pane's plane normal, out of the car: the side its triangles face, else up."""
    points = tris.reshape(-1, 3)
    n = np.linalg.svd(points - points.mean(0), full_matrices=False)[2][2]
    facing = _facing(tris, n)
    if facing < -0.2 or (abs(facing) <= 0.2 and n[1] < 0):
        n = -n
    return n


def _outward(draws, normal):
    """Opaque draws facing out along `normal` (the frit, not its authored back side)."""
    return [d for d in draws if len(d.indices) and _facing(_tris([d]), normal) > 0.5]


def candidate(draws, normal):
    """(pane draws, frit draws) of one LOD's windscreen: transparent draws, and opaque outward ones not bound
    to cabin materials."""
    pane = [d for d in draws if d.transparent and len(d.indices)]
    frit = _outward([d for d in draws if not d.transparent and not d.target_material.casefold().startswith("interior")],
                    normal)
    return pane, frit


class Depth:
    """Orthographic depth maps toward a viewer along `direction`: per STEP_M cell the nearest surface."""

    def __init__(self, direction, points):
        n = np.asarray(direction, np.float64)
        n /= np.linalg.norm(n)
        up = np.array([0.0, 1.0, 0.0]) - n * n[1]
        if np.linalg.norm(up) < 1e-6:
            up = np.array([0.0, 0.0, 1.0]) - n * n[2]
        up /= np.linalg.norm(up)
        self.frame = np.array([np.cross(up, n), up, n]).T
        q = points @ self.frame
        self.origin = q[:, :2].min(0) - 4 * STEP_M
        self.shape = tuple((np.ceil((q[:, :2].max(0) + 4 * STEP_M - self.origin) / STEP_M)).astype(int)[::-1] + 1)

    def raster(self, tris):
        """Nearest depth per cell centre (exact on each triangle's plane)."""
        z = np.full(self.shape, -np.inf)
        if not len(tris):
            return z
        q = tris @ self.frame
        q[..., :2] = (q[..., :2] - self.origin) / STEP_M - 0.5        # cell centres at integers
        for a, b, c in q:
            x0, y0 = a[:2]
            u0, v0 = (b - a)[:2]
            u1, v1 = (c - a)[:2]
            det = u0 * v1 - v0 * u1
            if abs(det) < 1e-9:
                continue
            left = max(0, int(np.ceil(min(x0, x0 + u0, x0 + u1))))
            right = min(self.shape[1], int(np.floor(max(x0, x0 + u0, x0 + u1))) + 1)
            top = max(0, int(np.ceil(min(y0, y0 + v0, y0 + v1))))
            bottom = min(self.shape[0], int(np.floor(max(y0, y0 + v0, y0 + v1))) + 1)
            if left >= right or top >= bottom:
                continue
            X = np.arange(left, right) - x0
            Y = np.arange(top, bottom)[:, None] - y0
            s = (X * v1 - Y * u1) / det
            t = (Y * u0 - X * v0) / det
            inside = (s >= -1e-9) & (t >= -1e-9) & (s + t <= 1 + 1e-9)
            window = z[top:bottom, left:right]
            np.maximum(window, np.where(inside, a[2] + s * (b[2] - a[2]) + t * (c[2] - a[2]), -np.inf), out=window)
        return z

    def points(self, mask, depth):
        y, x = np.nonzero(mask)
        local = np.c_[self.origin[0] + (x + 0.5) * STEP_M, self.origin[1] + (y + 0.5) * STEP_M, depth[y, x]]
        return local @ self.frame.T


def _near(tris, centre, normal, reach):
    if not len(tris):
        return tris
    side = (tris.mean(1) - centre) @ normal
    return tris[np.abs(side) <= reach]


def _samples(tris, step=0.004):
    out = [tris.reshape(-1, 3)]
    for a, b, c in tris:
        n = int(max(np.linalg.norm(b - a), np.linalg.norm(c - a), np.linalg.norm(c - b)) / step) + 1
        if n > 1:
            u, v = np.meshgrid(np.linspace(0, 1, n + 1), np.linspace(0, 1, n + 1))
            keep = u + v <= 1
            out.append(a + np.outer(u[keep], b - a) + np.outer(v[keep], c - a))
    return np.concatenate(out)


def measure(candidates, cabin, surround, normal):
    """{name: metrics} for candidate windscreens {name: (pane tris, frit tris)} against the near `cabin`
    triangles (standing out over them is the defect) and the `surround` body (their outline should meet it)."""
    from scipy.spatial import cKDTree
    every = np.concatenate([np.concatenate([p, f]) for p, f in candidates.values() if len(p)])
    centre = every.reshape(-1, 3).mean(0)
    span = np.ptp(every.reshape(-1, 3), 0).max()
    cabin = _near(cabin, centre, normal, REACH_M)
    cabin = cabin[np.linalg.norm(cabin.mean(1) - centre, axis=1) <= span] if len(cabin) else cabin
    # The body around the outline: triangles reaching within SEAM_REACH_M of the candidates' box.
    low, high = every.reshape(-1, 3).min(0) - SEAM_REACH_M, every.reshape(-1, 3).max(0) + SEAM_REACH_M
    if len(surround):
        surround = surround[np.all((surround.max(1) >= low) & (surround.min(1) <= high), axis=1)]
    tree = cKDTree(_samples(surround)) if len(surround) else None
    out = {name: {"exceed_mm": -np.inf, "exceed_cells": 0} for name in candidates}
    side = np.cross([0.0, 1.0, 0.0], normal)
    side /= max(np.linalg.norm(side), 1e-12)
    turn = np.radians(OBLIQUE_DEG)
    views = [normal] + [np.cos(turn) * normal + s * np.sin(turn) * side for s in (-1.0, 1.0)]
    for view, direction in enumerate(views):
        depth = Depth(direction, every.reshape(-1, 3))
        inside = depth.raster(cabin)
        for name, (pane, frit) in candidates.items():
            p, f = depth.raster(pane), depth.raster(frit)
            surface = np.maximum(p, f)
            covered = np.isfinite(surface)
            hit = covered & np.isfinite(inside)
            delta = (inside[hit] - surface[hit]) * 1000
            m = out[name]
            if len(delta):
                m["exceed_mm"] = max(m["exceed_mm"], float(delta.max()))
                m["exceed_cells"] += int((delta > EXCEED_MM).sum())
            if view:
                continue
            m["pane_cells"], m["cells"] = int(np.isfinite(p).sum()), int(covered.sum())
            m["pane_m2"] = round(m["pane_cells"] * STEP_M ** 2, 4)
            m["m2"] = round(m["cells"] * STEP_M ** 2, 4)
            # The outline: covered cells beside an uncovered one, at their surface depth.
            edge = covered & ~(np.pad(covered, 1)[2:, 1:-1] & np.pad(covered, 1)[:-2, 1:-1]
                               & np.pad(covered, 1)[1:-1, 2:] & np.pad(covered, 1)[1:-1, :-2])
            if tree is not None and edge.any():
                gap = tree.query(depth.points(edge, surface))[0] * 1000
                m["seam_p90_mm"], m["seam_max_mm"] = float(np.percentile(gap, 90)), float(gap.max())
                m["seam_over_4mm"] = round(float((gap > 4).mean()), 3)
            else:
                m["seam_p90_mm"] = m["seam_max_mm"] = float("inf")
    for m in out.values():
        m["exceed_mm"] = round(m["exceed_mm"], 3) if np.isfinite(m["exceed_mm"]) else None
        for k in ("seam_p90_mm", "seam_max_mm"):
            m[k] = round(m[k], 2) if np.isfinite(m.get(k, np.inf)) else None
    return out


def decide(a, b, facing):
    """(take B, reason) from the metrics of A (exterior finest LOD) and B (cockpit LOD0)."""
    a_exceed = a["exceed_mm"] if a["exceed_mm"] is not None else -np.inf
    b_exceed = b["exceed_mm"] if b["exceed_mm"] is not None else -np.inf
    if a_exceed <= EXCEED_MM:
        return False, "exterior-clear"
    if facing <= 0.5:
        return False, f"cockpit-pane-faces-in: {facing:.2f}"
    if b["cells"] < COVERAGE * a["cells"] or b["pane_cells"] < PANE_COVERAGE * a["pane_cells"]:
        return False, (f"cockpit-covers-less: {b['m2']:.3f}/{a['m2']:.3f} m2, "
                       f"pane {b['pane_m2']:.3f}/{a['pane_m2']:.3f} m2")
    if b["seam_p90_mm"] is None or (a["seam_p90_mm"] is not None and b["seam_p90_mm"] > a["seam_p90_mm"] + SEAM_MM):
        return False, f"cockpit-seams-wider: p90 {b['seam_p90_mm']} vs {a['seam_p90_mm']} mm"
    if b_exceed <= EXCEED_MM:
        return True, "cockpit-clears-cabin"
    if b_exceed <= a_exceed - BETTER_MM and b["exceed_cells"] * 2 <= a["exceed_cells"]:
        return True, "cockpit-clears-more"
    return False, f"ambiguous: cabin over exterior {a_exceed:.2f} mm, over cockpit {b_exceed:.2f} mm"


def choose_windscreen(grouped, source_game=None):
    """Report of the choice; with B taken, its LOD0 copies join the exterior windscreen in `grouped`. Any failure
    leaves the exterior as it was (copies join only once the choice is made) and says so in the report."""
    try:
        return _choose(grouped, source_game)
    except Exception as error:          # measuring only reads: the raised exterior LOD stays
        if os.environ.get("EXPANDED_GARAGE_TRACEBACK"):
            import traceback
            traceback.print_exc()
        return {"mode": os.environ.get("EXPANDED_GARAGE_PANE_SOURCE", "auto"), "choice": "exterior",
                "reason": f"pane-error: {error!r}"}


def _choose(grouped, source_game):
    from .fh4_material_contract import surface_binding
    mode = os.environ.get("EXPANDED_GARAGE_PANE_SOURCE", "auto")
    report = {"mode": mode}
    if source_game is not None and str(source_game).casefold() not in X360_GAMES:
        return {**report, "choice": "exterior", "reason": "not-x360"}
    ext_key, cab_key = _key(grouped["exterior"]), _key(grouped["cockpit"])
    if ext_key is None or not grouped["exterior"][ext_key]:
        return {**report, "choice": "none", "reason": "no-exterior-windscreen"}
    exterior = grouped["exterior"][ext_key]
    finest = min(d.lod for d in exterior)
    if finest == 0:
        return {**report, "choice": "exterior", "reason": "exterior-lod0"}
    cockpit = [d for d in grouped["cockpit"].get(cab_key, ()) if d.lod == 0] if cab_key else []
    if not any(d.transparent for d in cockpit):
        return {**report, "choice": "exterior", "reason": "no-cockpit-pane"}
    if mode == "exterior":
        return {**report, "choice": "exterior", "reason": "forced"}
    a_pane = [d for d in exterior if d.lod == finest and d.transparent and len(d.indices)]
    if not a_pane:
        return {**report, "choice": "exterior", "reason": "no-exterior-pane"}
    normal = _plane(_tris(a_pane))
    a = candidate([d for d in exterior if d.lod == finest], normal)
    b = candidate(cockpit, normal)
    facing = _facing(_tris(b[0]), normal)
    if mode != "cockpit":
        cabin = _tris([d for key, draws in grouped["cockpit"].items() if key != cab_key for d in draws
                       if d.lod == 0 and not d.transparent and d.target_material.casefold().startswith("interior")])
        # What closes the outline in the near view: the cockpit LOD0 (cabin and its exterior-bound trim) and the
        # exterior parts the cockpit set has no near copy of, at their finest LOD (not the far cabin's LOD1).
        near_cabin = {k.casefold() for k, draws in grouped["cockpit"].items() if any(d.lod == 0 for d in draws)}
        surround = _tris([d for key, draws in grouped["exterior"].items()
                          if key != ext_key and key.casefold() not in near_cabin for d in draws
                          if d.lod == min(x.lod for x in draws) and not d.transparent]
                         + [d for key, draws in grouped["cockpit"].items() if key != cab_key for d in draws
                            if d.lod == 0 and not d.transparent])
        metrics = measure({"exterior": (_tris(a[0]), _tris(a[1])), "cockpit": (_tris(b[0]), _tris(b[1]))},
                          cabin, surround, normal)
        take, reason = decide(metrics["exterior"], metrics["cockpit"], facing)
        report.update(metrics=metrics, facing=round(facing, 3))
    else:
        take, reason = True, "forced"
    report["reason"] = reason
    if not take:
        return {**report, "choice": "exterior"}
    copies = []
    for d in b[0] + b[1]:
        binding = surface_binding(d.source_material, "exterior", ext_key)
        copies.append(replace(d, name=d.name + "_near", lod=0, target_material=binding.member,
                              transparent=binding.transparent))
    exterior.extend(copies)
    report.update(choice="cockpit", copied={d.source_material: sum(len(x.indices) for x in copies
                                                                    if x.source_material == d.source_material)
                                            for d in copies})
    return report
