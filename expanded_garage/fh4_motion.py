"""Recover source-owned rigid motion and separate rendered parts from pose samples."""

from dataclasses import dataclass, replace
import math
import os

import numpy as np

from .fh4_dynamics import car_attributes
from .fh4_granny_animation import animation_clip, gauge_graph, template_slots
from .fh4_model import Bone


GAUGES = (
    ("fuel", "Fuel", "fuel", "boneFuel", "fuel"),
    ("speed", "Speed", "speedometer", "boneSpeed", "speed"),
    ("tach", "Tach", "tachometer", "boneTach", "tach"),
    # FH4 feeds boost in psi, vacuum below zero (native FOR_ShelbyGT350R_16 -15..15); FM2-FM4/FH1 Boost ticks are
    # psi too (CHE_CobaltSS_10 -14.7..20). Native bone name boneBoost (FOR_FocusRS_17 boost.gr2).
    ("boost", "Boost", "boost", "boneBoost", "boost"),
)


# Input range of a motionless placeholder gauge (mph, thousands of rpm): any positive maximum works.
STATIC_GAUGE_MAX = {"speed": 200.0, "tach": 10.0, "fuel": 1.0, "boost": 15.0}
STATIC_GAUGE_TURN = math.radians(0.05)


@dataclass(frozen=True)
class Attachment:
    index: int
    point: tuple
    rotation: tuple = (0., 0., 0., 1.)


RIGID_SHARE = 0.035   # pose fit and pivot readback tolerance, share of the needle length
AXIS_SPREAD = 0.04    # third singular value of the stacked (I - R): ACU_NSX_97 tach 0.035


def fit_rotation(first, after):
    centers = first.mean(0), after.mean(0)
    a, singular, b = np.linalg.svd((after-centers[1]).T @ (first-centers[0]))
    if singular[1] < 1e-10:
        raise ValueError("Needle source has fewer than two independent dimensions")
    reflection = np.diag([1, 1, np.linalg.det(a @ b)])
    matrix = a @ reflection @ b
    offset = centers[1] - matrix @ centers[0]
    worst = np.linalg.norm(first @ matrix.T + offset - after, axis=1).max()
    # 0.2 mm on a ~10 cm needle: FM4 stores the poses in half floats/quantised positions (GUM_ApolloS_10 30-80 um).
    # Coarser stores reach 3% of the needle (ACU_NSX_97: 0.8 mm on 2.7 cm, 1.6 mm on 5.5 cm) and the needles stayed
    # static (owner, 2026-12-08); a different mesh misses by its own length.
    if worst > max(2e-4, RIGID_SHARE * float(np.ptp(first, axis=0).max())):
        raise ValueError(f"Needle samples are not a matched rigid mesh ({worst:.6f} m)")
    return matrix, offset, float(worst)


def shape_rotation(first, after, normal=None):
    """(matrix, offset, error) turning the point set `first` onto `after` about the normal of the dial plane, without
    vertex correspondence; the error is the largest nearest-point distance after the move.

    The plane (`normal`, else from both poses together: a straight needle spans it only with its turned copies)
    is shared by every pose of the needle; pair planes of a thin needle differed by 5 degrees (MIN_CooperS_03) and
    broke the common-axis check. The angle comes from a search over the nearest-point distance: aiming by the point
    farthest from the centre (as before) picked another corner or the tail of symmetric needles (MIN_CooperS_03,
    CIT_DS4_11, FOR_FocusST_06: 1-35 mm misses, static needles). EXPANDED_GARAGE_NEEDLE_ANGLE=tip: the previous aim."""
    centres = first.mean(0), after.mean(0)
    a, b = first - centres[0], after - centres[1]
    if os.environ.get("EXPANDED_GARAGE_NEEDLE_ANGLE") == "tip":
        _, _, vt = np.linalg.svd(a, full_matrices=False)
        normal = vt[2]

        def direction(points):
            tip = points[np.argmax(np.linalg.norm(points, axis=1))]
            tip = tip - normal * (tip @ normal)
            return tip / (np.linalg.norm(tip) + 1e-12)
        u, v = direction(a), direction(b)
        angle = math.atan2(normal @ np.cross(u, v), u @ v)
    else:
        if normal is None:
            _, _, vt = np.linalg.svd(np.vstack([a, b]), full_matrices=False)
            normal = vt[2]
        normal = np.asarray(normal, dtype=np.float64)
        angle = None
    k = np.array([[0, -normal[2], normal[1]], [normal[2], 0, -normal[0]], [-normal[1], normal[0], 0]])

    def turn(theta):
        return np.eye(3) + math.sin(theta) * k + (1 - math.cos(theta)) * (k @ k)

    def miss(theta):
        moved = a @ turn(theta).T
        return float(np.sqrt(((moved[:, None] - b[None]) ** 2).sum(-1)).min(axis=1).max())

    if angle is None:
        grid = np.radians(np.arange(-180.0, 180.0, 1.0))
        angle = float(grid[int(np.argmin([miss(t) for t in grid]))])
        for step in (np.radians(0.1), np.radians(0.01)):
            local = angle + step * np.arange(-10, 11)
            angle = float(local[int(np.argmin([miss(t) for t in local]))])
    matrix = turn(angle)
    offset = centres[1] - matrix @ centres[0]
    worst = miss(angle)
    if worst > max(2e-4, RIGID_SHARE * float(np.ptp(first, axis=0).max())):
        raise ValueError(f"Needle shapes do not match by rotation ({worst:.6f} m)")
    return matrix, offset, worst


MATCH_POINTS = 512    # largest deduplicated needle matched point to point (Hungarian assignment is cubic)


def matched_rotation(first, after, iterations=6):
    """(matrix, offset, error) of the rigid move turning point set `first` onto `after` when their vertex orders
    differ: CHE_CorvetteGS_10 speed/tach needles share topology across the poses but not the point order, the
    index-wise fit missed by 41.5 mm and both needles shipped static (owner, review A). Each distinct point is used
    once; the start rotations are the principal axes of both sets under every sign choice with det +1; each is
    refined by a one-to-one assignment (linear_sum_assignment) and Kabsch; the error is the symmetric largest
    nearest-point distance. Raises like fit_rotation when nothing fits within its tolerance."""
    from itertools import product
    from scipy.optimize import linear_sum_assignment
    from scipy.spatial.distance import cdist
    a, b = (np.unique(np.round(np.asarray(x, np.float64), 5), axis=0) for x in (first, after))
    if max(len(a), len(b)) > MATCH_POINTS:
        raise ValueError(f"Needle too dense to match point to point ({len(a)}/{len(b)} points)")
    if len(a) < 3 or len(b) < 3:
        raise ValueError("Needle source has fewer than two independent dimensions")
    ca, cb = a.mean(0), b.mean(0)
    va = np.linalg.svd(a - ca, full_matrices=False)[2]
    vb = np.linalg.svd(b - cb, full_matrices=False)[2]
    best = None
    for signs in product((1, -1), repeat=3):
        matrix = vb.T @ np.diag(signs) @ va
        if np.linalg.det(matrix) < 0:
            continue
        offset = cb - matrix @ ca
        for _ in range(iterations):
            x, y = linear_sum_assignment(cdist(a @ matrix.T + offset, b))
            pa, pb = a[x] - a[x].mean(0), b[y] - b[y].mean(0)
            u, _, vt = np.linalg.svd(pa.T @ pb)
            matrix = vt.T @ np.diag([1, 1, np.linalg.det(vt.T @ u.T)]) @ u.T
            offset = b[y].mean(0) - matrix @ a[x].mean(0)
        d = cdist(a @ matrix.T + offset, b)
        worst = float(max(d.min(0).max(), d.min(1).max()))
        if best is None or worst < best[2]:
            best = (matrix, offset, worst)
    if best[2] > max(2e-4, RIGID_SHARE * float(np.ptp(a, axis=0).max())):
        raise ValueError(f"Needle shapes do not match point to point ({best[2]:.6f} m)")
    return best


def robust_rotation(primary, first, after):
    """`primary` (the index-wise or the shape fit), else matched_rotation; the first error is kept when both fail.
    EXPANDED_GARAGE_NEEDLE_MATCH=off: the primary fit only."""
    try:
        return primary()
    except ValueError as error:
        if os.environ.get("EXPANDED_GARAGE_NEEDLE_MATCH") == "off":
            raise
        try:
            return matched_rotation(first, after)
        except ValueError:
            raise error from None


PARTIAL_MATCH_M = 0.00065    # mutual nearest points of two poses taken as the same needle point
PARTIAL_MIN_POINTS = 8
PARTIAL_SHARE = 0.9          # of the sparser pose's points that must find their counterpart
PARTIAL_SPAN = 0.8           # of the shorter pose's length the matched points must cover
PARTIAL_ERROR_M = 3e-4


def partial_rotation(first, after, normal):
    """(matrix, offset, error) turning needle `first` onto `after` when one pose lacks points of the other.

    FM3 saves the speed needle with other points per pose (POR_997GT2_08 16/12/16 distinct points): no one-to-one
    assignment exists and the nearest-point fits missed by 7.3 mm, so the needle shipped on the root bone. Each end
    of `after` is tried as the end of `first` (the needle's long axis in the dial plane), refined on mutual nearest
    points within PARTIAL_MATCH_M (Kabsch, no reflection). The matched points must cover PARTIAL_SHARE of the sparser
    pose and PARTIAL_SPAN of the shorter one. Two directions that both fit are refused: a needle symmetric end to end has
    no readable direction."""
    from scipy.spatial.distance import cdist
    a, b = (np.unique(np.round(np.asarray(x, np.float64), 5), axis=0) for x in (first, after))
    if min(len(a), len(b)) < PARTIAL_MIN_POINTS or max(len(a), len(b)) > MATCH_POINTS:
        raise ValueError(f"Too few or too many needle points for a partial match ({len(a)}/{len(b)})")
    normal = np.asarray(normal, np.float64) / np.linalg.norm(normal)

    def ends(p):
        v = np.linalg.svd(p - p.mean(0), full_matrices=False)[2][0]
        v = v - normal * (v @ normal)
        v /= max(np.linalg.norm(v), 1e-12)
        order = np.argsort(p @ v)
        return [(v, p[order[:4]].mean(0)), (-v, p[order[-4:]].mean(0))]
    along = ends(a)[0][0]
    # A pose may lack a whole end of the needle (POR_997GT2_08 mid: no tail), so the shorter one sets the length.
    length = min(float(np.ptp(a @ along)), float(np.ptp(b @ ends(b)[0][0])))
    found = []
    va, ta = ends(a)[0]
    vb_tb = ends(a)[1]
    for (vs, ts) in ((va, ta), vb_tb):
        for vt_, tt in ends(b):
            angle = math.atan2(np.cross(vs, vt_) @ normal, vs @ vt_)
            k = np.array([[0, -normal[2], normal[1]], [normal[2], 0, -normal[0]], [-normal[1], normal[0], 0]])
            matrix = np.eye(3) + math.sin(angle) * k + (1 - math.cos(angle)) * (k @ k)
            offset = tt - matrix @ ts
            pairs = None
            for _ in range(12):
                d = cdist(a @ matrix.T + offset, b)
                i = np.arange(len(a))
                j = d.argmin(1)
                mutual = (d.argmin(0)[j] == i) & (d[i, j] < (0.003 if pairs is None else PARTIAL_MATCH_M))
                if mutual.sum() < 4:
                    pairs = None
                    break
                x, y = i[mutual], j[mutual]
                if np.linalg.matrix_rank(a[x] - a[x].mean(0), tol=1e-5) < 2:
                    pairs = None
                    break
                u, _, vt = np.linalg.svd((a[x] - a[x].mean(0)).T @ (b[y] - b[y].mean(0)))
                matrix = vt.T @ np.diag([1, 1, np.linalg.det(vt.T @ u.T)]) @ u.T
                offset = b[y].mean(0) - matrix @ a[x].mean(0)
                if pairs is not None and np.array_equal(pairs[0], x) and np.array_equal(pairs[1], y):
                    break
                pairs = x, y
            if pairs is None:
                continue
            x, y = pairs
            error = float(np.linalg.norm(a[x] @ matrix.T + offset - b[y], axis=1).max())
            if (len(x) >= max(PARTIAL_MIN_POINTS, PARTIAL_SHARE * min(len(a), len(b)))
                    and np.ptp(a[x] @ along) >= PARTIAL_SPAN * length and error <= PARTIAL_ERROR_M):
                found.append((matrix, offset, error))
    if not found:
        raise ValueError("Needle poses share too few points")
    best = min(found, key=lambda f: f[2])
    for matrix, _, _ in found:
        if np.trace(matrix.T @ best[0]) < 1 + 2 * math.cos(math.radians(5)):
            raise ValueError("Needle direction is ambiguous: both ends fit")
    return best


def needle_draws(cockpit, label):
    poses = []
    for state in ("min", "mid", "max"):
        options = [d for d in cockpit.get(f"{label}_{state}", ()) if d.source_material.casefold() == "gauge_needle"]
        if not options:
            raise ValueError(f"Missing FM4 {label}_{state} needle geometry")
        lod = min(d.lod for d in options)
        poses.append([d for d in options if d.lod == lod])
    return poses


def body_draws(cockpit, label):
    """Per pose, the finest non-needle draws whose topology matches across min/mid/max and that move: the needle
    body (LAM_Gallardo_05 `plastic`, 83 vertices), whose 2-triangle glow line has 5/6/4 vertices in the three
    poses and failed the topology check (owner, 2026-12-08: tachometer static)."""
    states = [[d for d in cockpit.get(f"{label}_{s}", ()) if d.source_material.casefold() != "gauge_needle"]
              for s in ("min", "mid", "max")]
    if not all(states):
        return None
    lod = min(d.lod for d in states[0])
    picked = [[], [], []]
    for d in (d for d in states[0] if d.lod == lod):
        twins = [next((e for e in other if e.lod == lod and e.source_material == d.source_material
                       and e.positions.shape == d.positions.shape and np.array_equal(e.indices, d.indices)), None)
                 for other in states[1:]]
        if all(t is not None for t in twins) and float(np.abs(twins[1].positions - d.positions).max()) > 1e-3:
            for i, x in enumerate((d, *twins)):
                picked[i].append(x)
    return picked if picked[0] else None


def needle_pose(cockpit, label):
    """The needle's pivot, sweep keys and fit from its min/mid/max poses; the poses matched on the points they share
    (partial_rotation) when the fits over whole poses refuse them. EXPANDED_GARAGE_NEEDLE_PARTIAL=off: never."""
    try:
        return whole_needle_pose(cockpit, label)
    except ValueError as error:
        if os.environ.get("EXPANDED_GARAGE_NEEDLE_PARTIAL") == "off" or str(error).startswith("Missing"):
            raise
        try:
            return partial_needle_pose(cockpit, label)
        except ValueError as partial:
            raise ValueError(f"{error}; partial: {partial}") from None


def partial_needle_pose(cockpit, label):
    poses = needle_draws(cockpit, label)
    a, b, c = (np.unique(np.round(np.concatenate([d.positions for d in ds]).astype(np.float64), 5), axis=0)
               for ds in poses)
    plane = np.linalg.svd(np.vstack([x - x.mean(0) for x in (a, b, c)]), full_matrices=False)[2][2]
    fits = [partial_rotation(a, x, plane) for x in (b, c)]
    pivot, keys, report = needle_motion(a, fits, poses)
    # One axis and pivot for both poses: what the clip will play, read back on the points both poses have.
    from scipy.spatial import cKDTree
    axis, centre, worst = np.asarray(report["axis"]), np.asarray(pivot), 0.0
    for x, degrees in ((b, report["mid_degrees"]), (c, report["sweep_degrees"])):
        t = math.radians(degrees)
        r = a - centre
        turned = (r * math.cos(t) + np.cross(axis, r) * math.sin(t) + np.outer(r @ axis, axis) * (1 - math.cos(t))
                  + centre)
        sparse, dense = (x, turned) if len(x) <= len(turned) else (turned, x)
        distance = np.sort(cKDTree(dense).query(sparse)[0])
        worst = max(worst, float(distance[max(0, math.ceil(PARTIAL_SHARE * len(distance)) - 1)]))
    if worst > max(5e-4, RIGID_SHARE * float(np.ptp(a, axis=0).max()) / 2):
        raise ValueError(f"Partial needle fit fails its common axis ({worst:.6f} m)")
    return pivot, keys, dict(report, pose_match="partial", common_axis_error_m=worst,
                             pose_points=[len(a), len(b), len(c)])


def whole_needle_pose(cockpit, label):
    poses = needle_draws(cockpit, label)
    a, b, c = poses
    mismatch = not (len(a) == len(b) == len(c)) or any(
        not np.array_equal(d.indices, e.indices) or d.positions.shape != e.positions.shape
        for sampled in (b, c) for d, e in zip(a, sampled))
    if mismatch and (body := body_draws(cockpit, label)):
        poses = body
        a, b, c = poses
    if not (len(a) == len(b) == len(c)):
        raise ValueError("Needle sample draw counts differ")
    same = all(np.array_equal(d.indices, e.indices) and d.positions.shape == e.positions.shape
               for sampled in (b, c) for d, e in zip(a, sampled, strict=True))
    if same:
        a, b, c = (np.concatenate([d.positions for d in ds], axis=0).astype(np.float64) for ds in poses)
    elif os.environ.get("EXPANDED_GARAGE_NEEDLE_SHAPE_FIT") != "off":
        # The same needle saved with another vertex count and triangle order (ALF_ZagatoTZ3Stradale_12 tach_min 98
        # vertices, mid/max 96): no vertex correspondence; fitted by shape (owner: tach needle static). Each pose
        # repeats its points a different number of times (CHE_CobaltSS_10: the same 16 points as 49/47/50 vertices),
        # which moved the centroid the fit aims from by up to 4 mm and left every needle static (owner, 2026-12-13):
        # the fit uses each distinct point once. EXPANDED_GARAGE_NEEDLE_DEDUP=off: every vertex as before.
        a, b, c = (np.concatenate([d.positions for d in ds], axis=0).astype(np.float64) for ds in poses)
        if os.environ.get("EXPANDED_GARAGE_NEEDLE_DEDUP") != "off":
            a, b, c = (np.unique(np.round(x, 5), axis=0) for x in (a, b, c))
    else:
        raise ValueError("Needle poses have incompatible topology")
    if same:
        fs = [robust_rotation(lambda: fit_rotation(a, x), a, x) for x in (b, c)]
    else:
        plane = np.linalg.svd(np.vstack([x - x.mean(0) for x in (a, b, c)]), full_matrices=False)[2][2]
        fs = [robust_rotation(lambda: shape_rotation(a, x, plane), a, x) for x in (b, c)]
    try:
        return needle_motion(a, fs, poses)
    except ValueError:
        # One pose fitted by shape and the other point to point can disagree on the axis (CHE_CorvetteGS_10 fuel):
        # both point to point, once.
        if os.environ.get("EXPANDED_GARAGE_NEEDLE_MATCH") == "off":
            raise
        try:
            matched = [matched_rotation(a, x) for x in (b, c)]
        except ValueError:
            matched = None
        if matched is None:
            raise
        return needle_motion(a, matched, poses)


# Where the mid pose may sit in the sweep and still be read as the dial's half (fleet: 0.42-0.61, CHE_CorvetteGS_10
# speed 0.706). Beyond it the needle angle runs linearly in the input fraction, the mid pose only fixing the
# direction (EXPANDED_GARAGE_NEEDLE_MID=pose: always through the mid pose; =linear: always linear).
MID_POSE_SPREAD = 0.15


def needle_motion(a, fs, poses):
    matrix = np.vstack([np.eye(3)-r for r, _, _ in fs])
    shifts = np.concatenate([t for _,t,_ in fs])
    _, singular, vt = np.linalg.svd(matrix,full_matrices=False)
    if singular[1] < .05 or singular[2] > AXIS_SPREAD:
        raise ValueError("Needle transforms do not share a stable rotation axis")
    axis = vt[-1]
    pivot = np.linalg.lstsq(np.vstack([matrix,axis]),np.append(shifts,axis @ a.mean(0)),rcond=None)[0]
    length = float(np.ptp(a, axis=0).max())
    if np.max(np.abs(matrix @ pivot - shifts)) > max(8e-5, RIGID_SHARE * length) or np.linalg.norm(a.mean(0)-pivot) > .15:
        raise ValueError("Needle pivot fails original motion readback")

    def signed_angle(r):
        sine = .5 * axis @ np.array([r[2,1]-r[1,2],r[0,2]-r[2,0],r[1,0]-r[0,1]])
        return math.atan2(sine, .5*(np.trace(r)-1))

    if signed_angle(fs[0][0]) < 0:
        axis = -axis
    mid, end = (signed_angle(r) % math.tau for r,_,_ in fs)
    if not .01 < mid < end < math.tau-.01:
        raise ValueError("Needle sweep is ambiguous")
    mode = os.environ.get("EXPANDED_GARAGE_NEEDLE_MID", "auto")
    linear = mode == "linear" or (mode != "pose" and abs(mid / end - .5) > MID_POSE_SPREAD)
    keys = []
    for step in range(17):
        t = step/16
        if linear:
            angle = t * end * .5
        else:
            angle = (2*t*mid if t <= .5 else mid + (2*t-1)*(end-mid)) * .5
        keys.append((t, (*tuple(map(float,axis*math.sin(angle))),math.cos(angle))))
    return tuple(map(float,pivot)), keys, {"axis": axis.tolist(), "sweep_degrees": math.degrees(end),
            "mid_degrees": math.degrees(mid), "mid_fraction": mid / end,
            "sweep_interpolation": "linear" if linear else "through-mid-pose",
            "max_source_fit_error_m": max(e for _,_,e in fs),
            "source": [d.origin for ds in poses for d in ds]}


def calibration_ticks(attrs):
    if not attrs:
        return {}
    gauges = next((n for n in attrs["xml"]["children"] if n["tag"] == "Gauges"),None)
    if not gauges:
        return {}
    return {n["tag"]: [(float(q["attributes"]["Value"]), float(q["attributes"]["Param"]))
                       for q in n["children"] if q["tag"] == "TickMark"] for n in gauges["children"]}


def gauge_ranges(ir):
    return calibration_ticks(car_attributes(ir))


def add_gauge_reference(root, ir, reference_root, reference):
    """Admit calibration from an earlier IR of the same car if all three poses match its needle."""
    from collections import defaultdict
    from .fh4 import load_draws
    from .vehicle_ir import Assets, read_asset, sha256

    target, donor = ir["vehicle"], reference["vehicle"]
    if (target["source_game"], donor["source_game"]) != ("fm4", "fm3") or (
            target["media_name"].casefold() != donor["media_name"].casefold()):
        raise ValueError("Expected the FM3 IR of the same FM4 car for gauge calibration")
    attrs = car_attributes(reference)
    source_ticks, local_ticks = calibration_ticks(attrs), gauge_ranges(ir)
    if not any(source_ticks.values()):
        return {}

    cockpits = []
    for path, bundle in ((root, ir), (reference_root, reference)):
        cockpit = defaultdict(list)
        for model in bundle["sections"]["geometry"]["data"]["models"]:
            if model["role"] == "cockpit":
                for component, draw in load_draws(path, model, source_game=bundle["vehicle"]["source_game"]):
                    cockpit[component].append(draw)
        cockpits.append(cockpit)

    accepted = {}
    for key, label, _, _, parameter in GAUGES:
        if local_ticks.get(label) or not source_ticks.get(label):
            continue
        try:
            a, b = (needle_draws(cockpit, key) for cockpit in cockpits)
            parameter_remap(source_ticks[label], parameter)
        except ValueError:
            continue
        if any(len(x) != len(y) for x, y in zip(a, b, strict=True)):
            continue
        pairs = [(x, y) for first, second in zip(a, b, strict=True) for x, y in zip(first, second, strict=True)]
        if any(x.positions.shape != y.positions.shape or not np.array_equal(x.indices, y.indices) for x, y in pairs):
            continue
        error = max(float(np.linalg.norm(x.positions - y.positions, axis=1).max()) for x, y in pairs)
        if error <= 0.00005:
            accepted[label] = {"ticks": source_ticks[label], "max_pose_delta_m": error}
    if accepted:
        provenance = attrs["provenance"]
        original = reference["assets"][provenance["asset"]]["sources"][0]
        store = Assets(root)
        store.records = ir["assets"]
        digest = store.add(read_asset(reference_root, reference, provenance["asset"]),
                           original["container"], original["entry"], "gauge-calibration-reference")
        ir["sections"]["structure"]["data"]["gauge_reference"] = {
            "source_game": donor["source_game"], "provenance": {**provenance, "asset": digest},
            "reference_ir_sha256": sha256(reference_root / "vehicle.json"), "gauges": accepted}
    return accepted


def merged_ticks(ticks):
    """Source dial ticks made usable; each quirk failed the monotonic check and left the needle static (owner,
    2026-12-08: 8C Spider). The list repeated whole for every dial of a cluster (DEV_GTX_10, FJ Cruiser): the
    first run only. Sweep outside 0..1 (POR_CaymanR_12 (0, -1), PEU_206RC_04 -0.005): dropped below -0.01, else
    clamped. A value repeated one tick apart (ALF_8CSpider_10 Speed 53.6 at 0.565 and 0.57): merged at the mean
    sweep. A tick whose value falls back (BMW_30CSL_71 98.3 before 67.1): dropped."""
    first = []
    for value, param in ticks:
        if first and value < first[-1][0] and param < first[-1][1]:
            break
        first.append((value, param))
    cleaned = []
    for value, param in first:
        if -0.01 <= param <= 1.01 and not (cleaned and value < cleaned[-1][0] - 1e-6):
            cleaned.append((value, min(max(param, 0.0), 1.0)))
    out = []
    for value, param in cleaned:
        if out and abs(value - out[-1][0]) <= 1e-6 * max(1.0, abs(value)):
            out[-1] = (out[-1][0], (out[-1][1] * out[-1][2] + param) / (out[-1][2] + 1), out[-1][2] + 1)
        else:
            out.append((value, param, 1))
    return [(v, p) for v, p, _ in out]


def physics_value(ir, table, field):
    rows = ir["sections"].get("physics", {}).get("data", {}).get("tables", {}).get(table) or []
    value = rows[0].get("record", {}).get(field) if rows else None
    return float(value) if isinstance(value, (int, float)) and math.isfinite(value) and value > 0 else None


def estimated_ticks(ir, ranges):
    """Linear dials for needles without source calibration: FM3 carries none (ACU_ForzaNSX_05: needles drawn in
    their min/mid/max poses, but no Gauges ticks), so they stayed static (owner, 2026-12-08). Tach to the redline
    plus 12% rounded up to 1000 RPM, speed to the sim top speed rounded up to 20 mph, fuel 0..1. The dial print
    may differ; EXPANDED_GARAGE_GAUGE_ESTIMATE=off keeps such needles static."""
    if os.environ.get("EXPANDED_GARAGE_GAUGE_ESTIMATE") == "off":
        return {}
    out = {}
    redline = physics_value(ir, "List_UpgradeEngineCamshaft", "RedlineRPM")
    if redline and not ranges.get("Tach"):
        out["Tach"] = [(0.0, 0.0), (math.ceil(redline * 1.12 / 1000) * 1000, 1.0)]
    top = physics_value(ir, "Data_Car", "SimTopSpeed")
    if top and not ranges.get("Speed"):
        out["Speed"] = [(0.0, 0.0), (math.ceil(top / 0.44704 / 20) * 20 * 0.44704, 1.0)]
    if not ranges.get("Fuel"):
        out["Fuel"] = [(0.0, 0.0), (1.0, 1.0)]
    return out


def parameter_remap(ticks, label):
    ticks = merged_ticks(ticks)
    if len(ticks) < 2 or ticks[-1][0] <= 0 or not all(math.isfinite(v) and 0 <= p <= 1 for v,p in ticks):
        raise ValueError("A source gauge needs ordered, finite calibration ticks")
    if any(v1 <= v0 or p1 < p0 for (v0,p0),(v1,p1) in zip(ticks,ticks[1:])):
        raise ValueError("Source gauge ticks are not monotonic")
    # FM4 Speed is m/s and Tach is RPM. FH4 samples expose speed in mph and tach in thousands of RPM.
    factor = {"fuel": 1/ticks[-1][0], "speed": 1/0.44704, "tach": .001}[label]
    max_input = ticks[-1][0]*factor
    values = [(round(v*factor/max_input*65535),round(p*65535)) for v,p in ticks]
    if values[0][0] > 0:
        # A sparse dial may omit its rest mark: CHE_CobaltSS_10 reads 40 mph at 25 % of the sweep and 90 mph at 56 %,
        # 1000 RPM at 12.5 % and 4000 RPM at 49.5 %. Holding the first measured pose below it froze the needles at
        # 40 mph and 1000 RPM (owner, fixes16). Speed and tach run on along the dial's first interval to zero
        # (0.2 % on both Cobalt dials), clamped to the sweep; fuel and the others hold as before.
        # EXPANDED_GARAGE_GAUGE_ZERO=hold: as before.
        first = values[0][1]
        if label in ("speed", "tach") and os.environ.get("EXPANDED_GARAGE_GAUGE_ZERO") != "hold":
            (x0, y0), (x1, y1) = values[0], values[1]
            first = round(min(max(y0 - (y1 - y0) / (x1 - x0) * x0, 0), y0)) if x1 > x0 else y0
        values.insert(0, (0, first))
    return max_input, values


def parameter_range(ticks, label):
    """(min_input, max_input, packed ticks) in FH4 input units. Boost dials start in vacuum (CHE_CobaltSS_10
    -14.7 psi at sweep 0): the range runs from min(0, first tick) to the last tick and the packed input fraction is
    (value - min) / (max - min); every other gauge starts at 0 (parameter_remap)."""
    if label != "boost":
        return (0.0, *parameter_remap(ticks, label))
    ticks = merged_ticks(ticks)
    if len(ticks) < 2 or ticks[-1][0] <= 0 or not all(math.isfinite(v) and 0 <= p <= 1 for v, p in ticks):
        raise ValueError("A source gauge needs ordered, finite calibration ticks")
    if any(v1 <= v0 or p1 < p0 for (v0, p0), (v1, p1) in zip(ticks, ticks[1:])):
        raise ValueError("Source gauge ticks are not monotonic")
    low, high = min(0.0, ticks[0][0]), ticks[-1][0]
    values = [(round((v - low) / (high - low) * 65535), round(p * 65535)) for v, p in ticks]
    if values[0][0] > 0:
        values.insert(0, (0, values[0][1]))
    return low, high, values


def calibrated(keys, ticks, samples=64):
    """Clip keys over the input fraction: the FM4 needle sweep `keys` (clip time -> rotation about one
    axis) sampled through the dial's tick calibration `ticks` ((input, sweep) pairs packed to 0..65535).
    The native graph then only maps input to time linearly (time = input / max)."""
    times = np.array([t for t,_ in keys])
    quats = np.array([q for _,q in keys], dtype=np.float64)
    axis = quats[np.argmax(np.linalg.norm(quats[:,:3],axis=1)),:3]
    axis = axis/np.linalg.norm(axis)
    angles = np.unwrap(2*np.arctan2(quats[:,:3] @ axis, quats[:,3]))
    tx, ty = (np.array(v, dtype=np.float64)/65535 for v in zip(*ticks))
    xs = np.unique(np.concatenate([np.linspace(0,1,samples+1), tx[(tx>0)&(tx<1)]]))
    out = []
    for x in xs:
        half = .5*float(np.interp(np.interp(x,tx,ty),times,angles))
        out.append((float(x),(*map(float,axis*math.sin(half)),math.cos(half))))
    return out


def full_tank(keys):
    """Fuel clip keys holding the needle at the full-tank end of its calibrated sweep `keys` (calibrated()):
    FH4 has no fuel use and feeds the native `fuel` input nothing, so every fuel needle read empty (owner,
    2026-12-13). The needle turns STATIC_GAUGE_TURN over the clip so verify_clip still sees motion."""
    (_, start), (_, end) = keys[0], keys[-1]
    axis = np.asarray(end[:3], dtype=np.float64)
    if np.linalg.norm(axis) < 1e-9:
        axis = np.asarray(start[:3], dtype=np.float64)
    axis = axis / max(np.linalg.norm(axis), 1e-12)
    full = 2 * math.atan2(float(np.dot(end[:3], axis)), end[3])
    step = math.copysign(STATIC_GAUGE_TURN, full if full else 1.0)
    out = []
    for i in range(17):
        half = .5 * (full - step * (1 - i / 16))
        out.append((i / 16, (*map(float, axis * math.sin(half)), math.cos(half))))
    return out


def steering_pivot(draws, authored):
    """The authored steering hardpoint when it lies inside the wheel's bounds; otherwise (FH1 trucks
    and buses leave hardpoint 9 at the origin) the wheel's vertex centroid, which rim_center then
    moves onto the rim axis."""
    best = min(d.lod for d in draws)
    vertices = np.concatenate([d.positions for d in draws if d.lod == best]).astype(np.float64)
    if authored is not None and np.all(vertices.min(0) <= authored) and np.all(vertices.max(0) >= authored):
        return tuple(map(float, authored)), "hardpoint"
    return tuple(map(float, vertices.mean(0))), "geometry"


# Median steering axis over 400 dry-run cars whose wheel has a plane (10-90 %: Y -0.43..-0.21, Z 0.90..0.98).
MEDIAN_COLUMN_AXIS = (0.0, -0.326654, 0.945141)


def steering_rotation(draws, pivot):
    best = min(d.lod for d in draws)
    vertices = np.concatenate([d.positions for d in draws if d.lod == best]).astype(np.float64)
    if not (np.all(vertices.min(0) <= pivot) and np.all(vertices.max(0) >= pivot)):
        raise ValueError("Authored steering hardpoint is outside source steering geometry")
    center = vertices.mean(0)
    _, singular, vh = np.linalg.svd(vertices-center,full_matrices=False)
    if singular[-1] < .65 * singular[1]:
        z = vh[-1] * (1 if vh[-1,2] > 0 else -1)
    elif os.environ.get("EXPANDED_GARAGE_STEERING_AXIS") == "strict":
        raise ValueError("Source steering wheel does not have a stable rotation plane")
    else:
        # Race wheels (FM4 AUD_8_TTR_04, 911 GT3 Cup/RSR, FM3 Falcons) are boxy with a deep hub or display:
        # no plane, and the least-variance direction is their height. Column axis of the converted cars instead.
        z = np.array(MEDIAN_COLUMN_AXIS)
    q = np.array((-z[1],z[0],0.,1.+z[2]))
    return tuple(map(float,q/np.linalg.norm(q))), z.tolist()


def rim_center(draws, pivot, axis):
    """Steering pivot on the rim's axis. Native steering wheels have the rim centred on the spindle
    (within 3 mm over sampled cars); FM4's authored hardpoint sat ~5 cm off it, so the wheel swung
    around off-centre. Keeps the hardpoint's depth along the axis and moves it in the rim plane to the
    centre of a circle fitted to the outermost vertices."""
    best = min(d.lod for d in draws)
    vertices = np.concatenate([d.positions for d in draws if d.lod == best]).astype(np.float64)
    pivot, axis = np.asarray(pivot, float), np.asarray(axis, float)
    u = np.cross(axis, (1.0, 0.0, 0.0) if abs(axis[0]) < .9 else (0.0, 1.0, 0.0))
    u /= np.linalg.norm(u)
    v = np.cross(axis, u)
    plane = np.stack([(vertices - pivot) @ u, (vertices - pivot) @ v], 1)
    center = np.zeros(2)
    for _ in range(4):
        radius = np.linalg.norm(plane - center, axis=1)
        rim = plane[radius >= np.percentile(radius, 85)]
        a = np.c_[2 * rim, np.ones(len(rim))]
        (cx, cy, _), *_ = np.linalg.lstsq(a, (rim ** 2).sum(1), rcond=None)
        center = np.array((cx, cy))
    if np.linalg.norm(center) > 0.15:
        raise ValueError("Steering rim centre is implausibly far from the authored hardpoint")
    return tuple(map(float, pivot + center[0] * u + center[1] * v))


def resolve_gauges(cockpit, ranges, estimated, reference, report):
    """[(key, label, clip, bone, parameter, pivot, keys, fit, inherited, min_input, max_input, ticks)] of the
    source needles with a pose and a calibration; the rest go to report["unresolved"]. Each entry keeps its own
    input range: carried over from the last needle (Boost, vacuum -11 psi on SAA_99Turbo_78) the fuel range
    started below zero and the gauge graph rejected it (fleet05 stage 3: wave-fm4 "Invalid fuel gauge range")."""
    resolved = []
    for key, label, clip, bone, parameter in GAUGES:
        try:
            pivot, keys, fit = needle_pose(cockpit,key)
            inherited = reference.get("gauges", {}).get(label) if not ranges.get(label) else None
            source = inherited["ticks"] if inherited else ranges.get(label) or estimated.get(label, [])
            min_input, max_input, ticks = parameter_range(source, parameter)
        except ValueError as error:
            report["unresolved"].append({"role":clip,"reason":str(error)})
            continue
        resolved.append((key, label, clip, bone, parameter, pivot, keys, fit, inherited, min_input, max_input, ticks))
    return resolved


def diagnostic_gauges(resolved, report):
    """Diagnostic gauge variants (review A, CHE_CobaltSS_10: speed near zero and boost dead at 92 km/h while the
    decoded curves turn 76 and 0-274 degrees). Off unless set:
    EXPANDED_GARAGE_GAUGE_HOLD="speed:90,boost:120": the needle held at that angle on its own pivot and axis, so the
    visible needle shows whether it is the one bound to the bone;
    EXPANDED_GARAGE_GAUGE_SWAP="speed,tach": two needles trade their input channels (clip slot, input, range and
    ticks) and keep their bones, pivots and sweeps: a fault that follows the channel is in the graph, one that stays
    with the needle is in its binding or LOD."""
    hold = dict(item.split(":") for item in os.environ.get("EXPANDED_GARAGE_GAUGE_HOLD", "").split(",") if item)
    swap = [x for x in os.environ.get("EXPANDED_GARAGE_GAUGE_SWAP", "").split(",") if x]
    out = [list(r) for r in resolved]
    if hold:
        for r in out:
            if r[0] in hold:
                (_, start), (_, end) = r[6][0], r[6][-1]
                axis = np.asarray(end[:3], np.float64)
                axis /= max(np.linalg.norm(axis), 1e-12)
                half = math.radians(float(hold[r[0]])) / 2
                r[6] = [(step / 16, (*map(float, axis * math.sin(half + step / 16 * STATIC_GAUGE_TURN / 2)),
                                     math.cos(half + step / 16 * STATIC_GAUGE_TURN / 2))) for step in range(17)]
                r[7] = dict(r[7], diagnostic=f"held at {hold[r[0]]} degrees")
    if len(swap) == 2:
        rows = [next((r for r in out if r[0] == key), None) for key in swap]
        if all(rows):
            first, second = rows
            # clip (2), parameter (4), inherited (8), min/max input (9, 10), ticks (11) trade places.
            for i in (2, 4, 8, 9, 10, 11):
                first[i], second[i] = second[i], first[i]
            for r in rows:
                r[7] = dict(r[7], diagnostic=f"input channels swapped {swap}")
    if hold or swap:
        report["diagnostic_gauges"] = {"hold": hold, "swap": swap}
    return [tuple(r) for r in out]


GAUGE_MARKER_M = 0.012


def marker_cube(draw, centre, size=GAUGE_MARKER_M):
    """A bright chrome cube beside `draw` (same LOD), so a photo shows which build and which needle it is."""
    corners = np.array([[x, y, z] for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)], np.float64) * size / 2
    faces = [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)]
    positions, normals, indices = [], [], []
    for face in faces:
        quad = corners[list(face)]
        normal = np.cross(quad[1] - quad[0], quad[2] - quad[0])
        if normal @ quad.mean(axis=0) < 0:
            quad, normal = quad[::-1], -normal
        n = len(positions)
        positions += list(quad + centre)
        normals += [normal / np.linalg.norm(normal)] * 4
        indices += [(n, n + 1, n + 2), (n, n + 2, n + 3)]
    flat = np.zeros((len(positions), 2), np.float32)
    from .fh4_material_contract import surface_binding
    return replace(draw, name=draw.name + "|marker", source_material="chrome",
                   target_material=surface_binding("chrome", "cockpit", "speed_min").member, transparent=False,
                   positions=np.asarray(positions, np.float32), normals=np.asarray(normals, np.float32), uv0=flat,
                   uv1=flat.copy(), uv2=None, color=None, indices=np.asarray(indices, draw.indices.dtype))


def bake_gauges(cockpit, resolved, report):
    """Diagnostic EXPANDED_GARAGE_GAUGE_BAKE="speed:90,boost:120": the needle's own vertices and normals turned about
    its pivot and axis, a still clip, a chrome cube on its tip and another on the pivot's dial 5 cm above it (the
    build marker, in the needle's model). A needle that does not show the angle is not the one the game draws."""
    bake = dict(item.split(":") for item in os.environ.get("EXPANDED_GARAGE_GAUGE_BAKE", "").split(",") if item)
    out = [list(r) for r in resolved]
    for r in out:
        if r[0] not in bake:
            continue
        axis, pivot, t = np.asarray(r[7]["axis"]), np.asarray(r[5]), math.radians(float(bake[r[0]]))
        draws = cockpit[r[0] + "_min"]

        def turn(v):
            return v * math.cos(t) + np.cross(axis, v) * math.sin(t) + np.outer(v @ axis, axis) * (1 - math.cos(t))
        needle = [i for i, d in enumerate(draws) if "needle" in d.source_material.casefold()]
        markers = []
        for i in needle:
            d = draws[i]
            p = turn(d.positions.astype(np.float64) - pivot) + pivot
            draws[i] = replace(d, positions=p.astype(np.float32),
                               normals=turn(d.normals.astype(np.float64)).astype(np.float32))
            tip = p[np.linalg.norm(p - pivot, axis=1).argmax()]
            markers += [marker_cube(d, tip), marker_cube(d, pivot + (0.0, 0.05, 0.0))]
        draws.extend(markers)
        r[6] = [(k / 16, (*map(float, axis * math.sin(k / 16 * STATIC_GAUGE_TURN / 2)),
                          math.cos(k / 16 * STATIC_GAUGE_TURN / 2))) for k in range(17)]
        r[7] = dict(r[7], diagnostic=f"baked at {bake[r[0]]} degrees")
    if bake:
        report["baked_gauges"] = bake
    return [tuple(r) for r in out]


def compile_motion(alias, ir, bones, points, grouped, popups=None, wipers=None, aero=None):
    cockpit, exterior = grouped["cockpit"], grouped["exterior"]
    attachments, report, payloads = {}, {"gauges": [], "unresolved": []}, {}
    # Animated pop-up headlights (fh4_popup.rig_popups) or front wipers (fh4_wiper.rig_wipers) take the
    # MAZ_Miata_94 graph: headlight and wiperFront slots, the gauges (with fuel), motionless slots for the rest;
    # other cars keep the gauges-only graph. An FM4 active rear wing (fh4_aero.rig_wing: (rigs, conditions)) takes
    # the POR_911TurboS_14 graph (wing, wiperFront, gauges); no source car has both a wing and pop-ups.
    aero_rigs, aero_conditions = aero if aero and aero[0] and not popups else ({}, None)
    # The graph is chosen below by every channel the car drives (fh4-fleet05-review: a working fuel needle went
    # with the wipers: 115 Xbox 360 cars lost it whenever their wipers stayed parked). A calibrated source boost
    # needle takes the FOR_ShelbyGT350R_16 graph (tach, speed, fuel, boost, front wiper) unless pop-ups or an
    # active wing need theirs. EXPANDED_GARAGE_BOOST_GAUGE=off: boost needles stay at rest.
    boost_needle = False
    if os.environ.get("EXPANDED_GARAGE_BOOST_GAUGE") != "off":
        reference_ticks = ir["sections"]["structure"]["data"].get("gauge_reference", {}).get("gauges", {})
        try:
            needle_pose(cockpit, "boost")
            parameter_range(gauge_ranges(ir).get("Boost") or reference_ticks.get("Boost", {}).get("ticks", []),
                            "boost")
            boost_needle = True
        except (ValueError, KeyError):
            pass
    steering = cockpit.get("steering_wheel") or exterior.get("steering_wheel")
    if steering:
        try:
            authored, pivot_source = steering_pivot(steering, points[9].meters if 9 in points else None)
            rotation, axis = steering_rotation(steering, authored)
            try:
                pivot = rim_center(steering, authored, axis)
            except ValueError:
                # No round rim to fit (FM2 PEU_908_DLC2's yoke): the authored or geometric pivot stays.
                pivot = tuple(map(float, authored))
                pivot_source += "+no-rim-fit"
            i = len(bones)
            bones += [Bone("boneSteeringWheel",1,pivot,rotation),Bone("boneSteeringWheelSpindle",i)]
            attachments["steering_wheel"] = Attachment(i+1,pivot,rotation)
            report["steering"] = {"bone":"boneSteeringWheelSpindle", "pivot_m":pivot,
                                  "authored_pivot_m":authored, "pivot_source":pivot_source,
                                  "axis_vehicle":axis, "runtime":"unverified",
                                  "source":points[9].source_asset if 9 in points else None}
        except ValueError as error:
            report["unresolved"].append({"role":"steering","reason":str(error)})
    elif 9 in points:
        # Steering wheel drawn only with a filtered material (FH1 FOR_TaurusSHO_10: `blur_lip` on every LOD):
        # the bone at the authored hardpoint on the median column axis, with no mesh of its own.
        pivot = tuple(map(float, points[9].meters))
        z = np.array(MEDIAN_COLUMN_AXIS)
        q = np.array((-z[1], z[0], 0., 1. + z[2]))
        rotation = tuple(map(float, q / np.linalg.norm(q)))
        i = len(bones)
        bones += [Bone("boneSteeringWheel",1,pivot,rotation),Bone("boneSteeringWheelSpindle",i)]
        report["steering"] = {"bone":"boneSteeringWheelSpindle", "pivot_m":pivot, "authored_pivot_m":pivot,
                              "pivot_source":"hardpoint-without-geometry", "axis_vehicle":z.tolist(),
                              "runtime":"unverified", "source":points[9].source_asset}
    else:
        report["unresolved"].append({"role":"steering","reason":"Missing source steering geometry or hardpoint"})
    ranges = gauge_ranges(ir)
    estimated = estimated_ticks(ir, ranges)
    reference = ir["sections"]["structure"]["data"].get("gauge_reference", {})
    resolved = resolve_gauges(cockpit, ranges, estimated, reference, report)
    resolved = bake_gauges(cockpit, diagnostic_gauges(resolved, report), report)
    graph = motion_graph({r[2] for r in resolved}, bool(popups), bool(wipers), bool(aero_rigs),
                         ir.get("vehicle", {}).get("source_game"), boost_needle)
    if os.environ.get("EXPANDED_GARAGE_GAUGE_GRAPH"):
        # Diagnostic: the same needles and clips on another native graph (popup: its speed needle works in game).
        graph = report["graph_forced"] = os.environ["EXPANDED_GARAGE_GAUGE_GRAPH"]
    report["graph"] = graph
    bound = {r[0] for r in resolved}
    # A needle in the source that takes no bone stays on the root: said per needle, never an empty slot counted as one.
    report["unbound_needles"] = [
        {"needle": key, "reason": next((u["reason"] for u in report["unresolved"] if u["role"] == clip), "")}
        for key, _, clip, _, _ in GAUGES if key not in bound and any(
            "needle" in d.source_material.casefold() for d in cockpit.get(key + "_min", ()))]
    for key, label, clip, bone, parameter, pivot, keys, fit, inherited, min_input, max_input, ticks in resolved:
        attachments[key+"_min"] = Attachment(len(bones),pivot)
        bones.append(Bone(bone,1,pivot))
        if clip not in template_slots(graph):
            # The needle stays bound to its bone at rest; the native gauge graph has no slot for it.
            report["unresolved"].append({"role":clip,"reason":"Native gauge graph template has no slot"})
            continue
        member = f"animations/{clip}.gr2"
        sweep = calibrated(keys, ticks)
        held = clip == "fuel" and os.environ.get("EXPANDED_GARAGE_FUEL_GAUGE") != "input"
        payloads[member] = animation_clip(clip, bone, pivot, full_tank(sweep) if held else sweep)
        report["gauges"].append({"clip":clip,"bone":bone,"input":parameter,"input_max":max_input,
                                 "packed_remap":ticks, "pivot_m":pivot, "member":member, **fit})
        if min_input:
            report["gauges"][-1]["input_min"] = min_input
        if held:
            report["gauges"][-1]["held"] = "full"
        if not inherited and not ranges.get(label):
            report["gauges"][-1]["calibration"] = "estimated"
        if inherited:
            report["gauges"][-1]["calibration_reference"] = {"source_game": reference["source_game"],
                "provenance": reference["provenance"], **inherited}
    gauge_slots = {clip for _, _, clip, _, _ in GAUGES}
    missing_slots = (set(template_slots(graph)) & gauge_slots) - {g["clip"] for g in report["gauges"]}
    if missing_slots and os.environ.get("EXPANDED_GARAGE_STATIC_GAUGES") != "off":
        # Every native car ships a GSF; BMW_6_M3GTR_01 / SAL_S281_06 / TOY_Prius_11 without one hung on the
        # autoshow loading screen (owner, visual-59). Slots without a usable needle (digital dash, no FM4 dial
        # calibration) get a bone at the cabin origin with a motionless clip; resolved needles keep working.
        for key, label, clip, bone, parameter in GAUGES:
            if clip not in missing_slots:
                continue
            pivot = (0.0, 0.0, 0.0)
            bones.append(Bone(bone, 1, pivot))
            member = f"animations/{clip}.gr2"
            # A clip whose end equals its start fails verify_clip (it catches dead needles); the empty bone turns
            # 0.05 degrees over the sweep instead.
            payloads[member] = animation_clip(clip, bone, pivot, [
                (step / 16, (0.0, 0.0, math.sin(step / 16 * STATIC_GAUGE_TURN / 2), math.cos(step / 16 * STATIC_GAUGE_TURN / 2)))
                for step in range(17)])
            report["gauges"].append({"clip": clip, "bone": bone, "input": parameter,
                                     "input_max": STATIC_GAUGE_MAX[parameter], "packed_remap": [(0, 0), (65535, 65535)],
                                     "pivot_m": pivot, "member": member, "static": True})
    report["popups"], report["wipers"] = {}, {}
    if wipers:
        from .fh4_wiper import WIPER_CLIP_SECONDS, clip as wiper_clip
        for key, rig in sorted(wipers.items()):
            attachments[key] = Attachment(len(bones), rig["pivot"])
            arm = len(bones)
            bones.append(Bone(rig["bone"], 1, rig["pivot"]))
            # The blade and its end locators, as MAZ_Miata_94: boneWiperBladeL under the arm, locator_WiperL_inner
            # and _outer under the blade (the same locator names on HON_NSXR_92 and POR_CaymanGTS_15).
            side = rig["side"]
            # A blade that pitches on its own (fh4_wiper: it keeps its edge on the curved glass) hangs at the joint
            # and carries its own model; otherwise the bone marks the blade's centre.
            centre = np.asarray(rig["joint"] if rig.get("blade_model") else rig["blade_centre"])
            blade = len(bones)
            bones.append(Bone(rig["blade_bone"], arm, tuple(map(float, centre - np.asarray(rig["pivot"])))))
            if rig.get("blade_model"):
                attachments[rig["blade_model"]] = Attachment(blade, tuple(map(float, centre)))
            for end, point in zip(("inner", "outer"), rig["blade_ends"]):
                bones.append(Bone(f"locator_Wiper{side}_{end}", blade, tuple(map(float, np.asarray(point) - centre))))
            report["wipers"][key] = {"bone": rig["bone"], "pivot_m": rig["pivot"],
                                     "sweep_deg": math.degrees(rig["sweep"]),
                                     "blade_bone": rig["blade_bone"] if rig.get("blade_model") else None}
        tracks, scalars = wiper_clip(wipers)
        (bone, pivot, keys), *rest = tracks
        payloads["animations/wiperFront.gr2"] = animation_clip("wiperFront", bone, pivot, keys, tracks=rest,
                                                               scalars=scalars, duration=WIPER_CLIP_SECONDS)
    if popups:
        from .fh4_popup import clip_keys
        for side, lamp in sorted(popups.items()):
            bone = f"boneHeadlight{side}"
            attachments[lamp["key"]] = Attachment(len(bones), lamp["pivot"])
            bones.append(Bone(bone, 1, lamp["pivot"]))
            for state, opening in (("open", True), ("close", False)):
                clip = f"headLight{side}_{state}"
                payloads[f"animations/{clip}.gr2"] = animation_clip(clip, bone, lamp["pivot"],
                                                                     clip_keys(lamp["rotation"], opening))
            report["popups"][side] = {"bone": bone, "pivot_m": lamp["pivot"], "angle_deg": lamp["angle_deg"],
                                      "component": lamp["key"]}
    report["aero"] = {}
    if aero_rigs:
        # One bone per moving part at its rest centre; wing_open / wing_close carry every part's track.
        for key, rig in sorted(aero_rigs.items()):
            attachments[key] = Attachment(len(bones), rig["pivot"])
            bones.append(Bone(rig["bone"], 1, rig["pivot"]))
            report["aero"][key] = {"bone": rig["bone"], "pivot_m": rig["pivot"], "travel_m": rig["travel_m"]}
        seconds = aero_conditions[2]
        for state in ("open", "close"):
            (first, *rest) = [(r["bone"], r["pivot"], r["clips"][state]) for _, r in sorted(aero_rigs.items())]
            payloads[f"animations/wing_{state}.gr2"] = animation_clip(f"wing_{state}", *first, tracks=rest,
                                                                      duration=seconds)
    if graph in ("popup", "aero", "boost"):
        # Slots nothing drives (doors; pop-ups or wiper the car lacks) play a motionless clip on an unbound bone
        # at the origin, as the placeholder gauges do (every slot needs its clip).
        stub_bone = "boneExpandedGarageStub"
        bones.append(Bone(stub_bone, 1, (0.0, 0.0, 0.0)))
        for clip in template_slots(graph):
            if (clip in gauge_slots or (popups and clip.casefold().startswith("headlight"))
                    or (wipers and clip == "wiperFront") or (aero_rigs and clip.startswith("wing_"))):
                continue
            payloads[f"animations/{clip}.gr2"] = animation_clip(clip, stub_bone, (0.0, 0.0, 0.0), [
                (step / 16, (0.0, 0.0, math.sin(step / 16 * STATIC_GAUGE_TURN / 2),
                             math.cos(step / 16 * STATIC_GAUGE_TURN / 2))) for step in range(17)])
    driven = {g["clip"] for g in report["gauges"]}
    if driven == set(template_slots(graph)) & gauge_slots:
        if graph == "aero":
            from .fh4_granny_animation import aero_graph
            payloads[f"animations/{alias}.gsf"] = aero_graph(report["gauges"], *aero_conditions[:2])
        else:
            payloads[f"animations/{alias}.gsf"] = gauge_graph(
                report["gauges"], graph, [x for x in os.environ.get("EXPANDED_GARAGE_GAUGE_INPUT_SWAP", "").split(",") if x])
    elif report["gauges"]:
        # The native graph template needs every one of its clips; partial clusters stay at rest.
        for gauge in report["gauges"]:
            payloads.pop(gauge["member"])
            report["unresolved"].append({"role":gauge["clip"],"reason":"Gauge cluster lacks a template clip"})
        report["gauges"] = []
    # Driven wipers are no unresolved role; parked ones say why in fh4.py (fh4_wiper.status).
    for role in ("doors","hood","trunk") + (() if wipers else ("wipers",)) + ("driver_ik",):
        report["unresolved"].append({"role":role,"reason":"Source pivot or runtime controller remains unqualified"})
    return attachments, payloads, report


X360_GAMES = ("fm2", "fm3", "fm4", "fh1")


def motion_graph(needles, popups, wipers, aero, source_game=None, boost=False):
    """The native graph template for the channels a car drives: `needles` (gauge clips with a working needle),
    pop-ups, wipers, an active wing, a calibrated boost needle. The gauge-only graph (tach, speed) lacks fuel; a
    working fuel needle of an Xbox 360 source takes the MAZ_Miata_94 graph whatever its wipers do (stub wiperFront
    and headlight clips), so parking the wipers never stills it. A boost needle takes the FOR_ShelbyGT350R_16 graph
    (tach, speed, fuel, boost, wiperFront) below pop-ups and an active wing. EXPANDED_GARAGE_FUEL_GRAPH=wipers (or
    EXPANDED_GARAGE_FUEL_GAUGE=input): the fleet05 rule (pop-ups or wipers only)."""
    if aero:
        return "aero"
    if popups:
        return "popup"
    if boost:
        return "boost"
    if wipers:
        return "popup"
    fuel = (set(needles) - set(template_slots("gauge"))) & set(template_slots("popup"))
    if (fuel and str(source_game or "").casefold() in X360_GAMES
            and os.environ.get("EXPANDED_GARAGE_FUEL_GRAPH") != "wipers"
            and os.environ.get("EXPANDED_GARAGE_FUEL_GAUGE") != "input"):
        return "popup"
    return "gauge"
