"""Front wipers for the Xbox 360 sources (FM2/FM3/FM4/FH1).

The sources model the parked wipers into the cowl geometry with no wiper animation (no rain in any Xbox 360
game): POR_CaymanS_06 draws each wiper as about a dozen islands in cockpit/a_pillar and again in exterior-near/body
(0.7-0.8 mm apart), FM2 as one island per wiper in exterior/body only (ACU_RLAspec_06). Native FH4 wipers
(POR_CaymanGTS_15) are one model drawn in every view (Carbin mask 39) whose meshes sit on boneWiperL/R, swept by
the `wiperFront` clip that the car graph plays from dynamics:wiperFront; the clip also carries the scalar track
wiperNormalizedPosition, and the windscreen's Textures/Wiper/wiper_motion_gradient marks where each blade has
cleared (fh4-accessory-motion-research).

The work is split in two (.scratch/wiper-fit-review): `plan_wipers` reads the grouped draws and changes nothing;
`apply_plan` cuts every planned triangle at once. A plan is only applied after its sweep is validated; otherwise
every wiper stays where the source put it and `wiper_fit["reason"]` says why.

Plan: the islands near the windscreen's lower edge on its outer side (interior trim lies behind the glass:
ACU_TSX_10 -16 mm, AST_Virage_12 -27 mm) form a contact graph (parts of one mechanism touch within
CONTACT_M). Blades are long thin rods lying on the glass, the lowest of their group; a material named rubber is
only a hint among them. Each blade seeds one mechanism, the parts reach it through the tightest contacts (pivot
base, arm, joint, frame, rubber). One blade, two in tandem (pivots on one side) or two opposed (pivots on either
side) are layouts; anything else, or an unresolved part, is refused whole. The cockpit and exterior-near copies
must match island for island, the far LOD pieces each belong to one wiper, and no copy may stay behind.

Fit: the arm keeps its parked pose and pivot and turns about the glass normal there. Per phase it tilts about
the pivot (across the arm) so that the working edge of the blade (its lowest line, EDGE_BINS points along it)
touches the outer surface of `glassf`: a signed clearance to the triangles, not to sampled points. Each arm sweeps
as far as its edge stays on the glass (no lift beyond LIFT_MM along the whole edge, no penetration beyond
PEN_MM, nothing past the side or top of the pane; below the lower edge is the parking zone) and the two blades do
not cross. The tilt is smoothed, keyed into the clip and checked again as the game interpolates the keys, out
and back."""

import math
import os
from dataclasses import dataclass, field, replace

import numpy as np

X360_GAMES = ("fm2", "fm3", "fm4", "fh1")
WIPER_TRACK_KEY = 67208842           # wiperNormalizedPosition (POR_CaymanGTS_15 wiperFront.gr2)
WIPER_CLIP_SECONDS = 2.0             # POR_CaymanGTS_15
CLIP_STEPS = 48
GLASS_KEYS = ("glassf",)
SKIP_PARTS = ("glass", "steering", "seat", "speed", "tach", "fuel")
RUBBER = ("rubber",)

# Candidate islands
NEAR_GLASS_M = 0.20          # median distance to the pane (TSX pivots 115-190 mm off it, blades 54-62 mm)
OUTSIDE_M = -0.008           # median side of the glass plane: interior parts lie behind (TSX -16, Virage -27 mm)
MAX_PART_M = 1.3             # longest extent (cowl seals and panels run the width)
MAX_WIDTH_M = 0.15           # second extent (Virage arm with its bend: 0.10)
BASE_BAND_M = 0.30           # island median up the pane above its lower edge
# Contacts
CONTACT_M = 0.0025           # parts of one mechanism (TSX 0.0-0.8, Gallardo up to 1.6 mm)
TOUCH_M = 0.0005             # two mechanisms closer than this cannot be told apart
# Blades
BLADE_M = (0.2, 1.05)
BLADE_RATIO = 0.12           # second / first extent (Virage 0.071, TSX 0.047)
BLADE_ALONG_GLASS = 0.35     # |long axis . glass normal|
SEED_LOW_M = 0.008           # a blade is within this of its group's lowest point
SEED_OVERLAP = 0.5           # two seeds sharing this much of the shorter span are one blade
SINGLE_SHARE = 0.4           # a single blade spans at least this share of the pane's lower edge
# Copies and far LODs
COPY_M = 0.004               # P90 vertex distance of a copy (Cayman cockpit/exterior: 0.7-0.8 mm)
COPY_COUNT = 0.1             # relative triangle count difference of a copy
FAR_P90_M, FAR_MAX_M = 0.10, 0.10
FAR_ROD = 0.25               # second / first extent of a far arm or blade (a cowl panel over a pivot is not)
FAR_MARGIN = 2.0             # the other wiper is at least this many times further
# Pivot
PIVOT_BEYOND_M = 0.03        # the mechanism runs past the blade's end at the pivot
PIVOT_END_M = 0.02
PIVOT_THICK = 1.5            # a one-island wiper: its pivot end is this much thicker than the blade tip
PIVOT_COMPACT_M = 0.06
PIVOT_BAND_M = 0.15          # pivot up the pane above its lower edge
# Sweep
MAX_SWEEP_DEG = 95.0         # POR_CaymanGTS_15 driver arm 89.25
MIN_SWEEP_DEG = 30.0
STEP_DEG = 1.0
EDGE_BINS = 24
TARGET_MM = 1.0              # edge clearance aimed at by the tilt
PEN_MM = 1.0                 # deepest allowed penetration of the glass
LIFT_MM = 12.0               # highest allowed edge clearance over the glass (a rigid blade on a curved pane)
SETTLE_DEG = 12.0            # the blade settles from its parked pose onto the glass
TILT_RATE = 0.35             # degrees of downward tilt per degree of sweep while settling
MAX_TILT_DEG = 8.0
MAX_PITCH_DEG = 10.0
PITCH_RATE = 0.5             # degrees of blade pitch per degree of sweep while settling
JOINT_BLADE_M = 0.06         # the joint lies on the blade
LINK_ROD_M = 0.2             # an arm rod of a parallel linkage
LINK_ROOT_M = 0.2            # its root lies by the pivot
PIVOT_ZONE_M = 0.08          # around the pivot nothing sweeps far enough to leave the pane
CORNER_M = 0.05              # while settling, a blade tip parked past the pane's corner may pass within this of
                             # its side or above its lower edge (SUZ_SX4_11, ACU_42_NSX_02)
MAX_TILT_STEP_DEG = 3.0      # between clip keys (a sanity bound: the keyed poses are checked as interpolated)
VALIDATE_SUBSTEPS = 4
VERTEX_SAMPLE = 600
CROSS_HEIGHT_M = 0.004       # crossing blades must pass at least this far apart


# --------------------------------------------------------------------------------------------- geometry helpers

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


def _glass(grouped, zone=False):
    """The windscreen at its finest LOD: every draw (the outer surface), or with `zone` its transparent draws only
    (the working zone the blades may sweep; the opaque frit around them is no part of it). None without glass."""
    for kind in ("exterior", "cockpit"):
        for key, draws in grouped[kind].items():
            if key.casefold() in GLASS_KEYS and draws:
                lod = min(d.lod for d in draws)
                finest = [d for d in draws if d.lod == lod and len(d.indices)]
                if zone:
                    finest = [d for d in finest if d.transparent]
                    if not finest or os.environ.get("EXPANDED_GARAGE_WIPER_ZONE") == "surface":
                        return None
                return np.concatenate([d.positions.astype(np.float64)[d.indices] for d in finest]) if finest else None
    return None


def _glass_samples(tris, step=0.01):
    """Points over the triangles about `step` apart."""
    out = [tris.reshape(-1, 3)]
    for a, b, c in tris:
        n = int(max(np.linalg.norm(b - a), np.linalg.norm(c - a), np.linalg.norm(c - b)) / step) + 1
        if n <= 1:
            continue
        u, v = np.meshgrid(np.linspace(0, 1, n + 1), np.linspace(0, 1, n + 1))
        inside = u + v <= 1
        out.append(a + np.outer(u[inside], b - a) + np.outer(v[inside], c - a))
    return np.concatenate(out)


def _plane_normal(points):
    centre = points.mean(0)
    return np.linalg.svd(points - centre, full_matrices=False)[2][2]


class Glass:
    """The windscreen's outer surface: signed clearance along its normal, and where a point lies beside it."""

    CELL = 0.04

    def __init__(self, tris, zone=None, frame=None):
        """`tris`: the outer surface (pane and frit) the clearance is measured to; `zone`: the transparent pane
        alone, the working zone whose sides, top and lower edge bound the sweep (None: the whole surface)."""
        self.tris = tris
        points = tris.reshape(-1, 3)
        if frame is None:
            n = _plane_normal(points)
            if n[1] < 0:
                n = -n
            up = np.array([0.0, 1.0, 0.0]) - n * n[1]
            up /= np.linalg.norm(up)
            side = np.cross(up, n)
        else:
            side, up, n = frame.T
        self.normal, self.up, self.side = n, up, side
        self.frame = np.array([side, up, n]).T            # car -> (u across, v up the pane, h out of it)
        q = tris @ self.frame
        ab, ac = q[:, 1, :2] - q[:, 0, :2], q[:, 2, :2] - q[:, 0, :2]
        det = ab[:, 0] * ac[:, 1] - ab[:, 1] * ac[:, 0]
        ok = np.abs(det) > 1e-10
        q, ab, ac, det = q[ok], ab[ok], ac[ok], det[ok]
        self.origin2, self.h0 = q[:, 0, :2], q[:, 0, 2]
        self.dh = np.stack([q[:, 1, 2] - q[:, 0, 2], q[:, 2, 2] - q[:, 0, 2]], axis=1)
        # Barycentric (s, t) = inverse([ab ac]) (p - a)
        self.inverse = np.stack([np.stack([ac[:, 1], -ac[:, 0]], 1),
                                 np.stack([-ab[:, 1], ab[:, 0]], 1)], 1) / det[:, None, None]
        lo2, hi2 = q[..., :2].min(1), q[..., :2].max(1)
        self.grid_lo = lo2.min(0) - self.CELL
        self.grid_n = np.ceil((hi2.max(0) + self.CELL - self.grid_lo) / self.CELL).astype(int) + 1
        cells = [[] for _ in range(int(self.grid_n.prod()))]
        a = np.floor((lo2 - self.grid_lo) / self.CELL).astype(int)
        b = np.floor((hi2 - self.grid_lo) / self.CELL).astype(int)
        for i in range(len(q)):
            for cx in range(a[i, 0], b[i, 0] + 1):
                for cy in range(a[i, 1], b[i, 1] + 1):
                    cells[cx * self.grid_n[1] + cy].append(i)
        self.counts = np.array([len(c) for c in cells])
        self.offsets = np.concatenate([[0], np.cumsum(self.counts)])
        self.members = np.array([i for c in cells for i in c], int)
        # The lower edge v(u): the parking zone lies below it. With a zone, its pane's.
        self.zone = Glass(zone, frame=self.frame) if zone is not None and len(zone) else None
        uv = (zone.reshape(-1, 3) if self.zone is not None else points) @ self.frame[:, :2]
        self.u_range = (uv[:, 0].min(), uv[:, 0].max())
        bins = np.arange(self.u_range[0], self.u_range[1] + 0.01, 0.01)
        index = np.clip(np.searchsorted(bins, uv[:, 0]) - 1, 0, len(bins) - 1)
        low = np.full(len(bins), np.inf)
        np.minimum.at(low, index, uv[:, 1])
        good = np.isfinite(low)
        self.low_u, self.low_v = bins[good], low[good]
        self.samples = _glass_samples(tris)
        from scipy.spatial import cKDTree
        self.tree = cKDTree(self.samples)

    def in_zone(self, points):
        """On the working zone (the transparent pane) across its plane."""
        return np.isfinite((self.zone or self).clearance(points))

    def lower_edge(self, u):
        return np.interp(u, self.low_u, self.low_v)

    def local(self, points):
        return np.asarray(points, np.float64) @ self.frame

    def clearance(self, points):
        """Signed distance (m) along the glass normal above the outer surface; NaN off the pane."""
        shape = np.shape(points)[:-1]
        q = self.local(points).reshape(-1, 3)
        out = np.full(len(q), -np.inf)
        cell = np.floor((q[:, :2] - self.grid_lo) / self.CELL).astype(int)
        valid = np.all((cell >= 0) & (cell < self.grid_n), axis=1)
        ids = np.where(valid, cell[:, 0] * self.grid_n[1] + cell[:, 1], 0)
        counts = np.where(valid, self.counts[ids], 0)
        point = np.repeat(np.arange(len(q)), counts)
        if len(point):
            start = np.repeat(self.offsets[ids] - np.concatenate([[0], np.cumsum(counts)[:-1]]), counts)
            tri = self.members[np.arange(len(point)) + start]
            rel = q[point, :2] - self.origin2[tri]
            st = np.einsum("nij,nj->ni", self.inverse[tri], rel)
            inside = (st[:, 0] >= -1e-6) & (st[:, 1] >= -1e-6) & (st.sum(1) <= 1 + 1e-6)
            h = self.h0[tri] + np.einsum("ni,ni->n", st, self.dh[tri])
            np.maximum.at(out, point[inside], h[inside])
        out = np.where(np.isfinite(out), q[:, 2] - out, np.nan)
        return out.reshape(shape)

    def below_edge(self, points, tolerance=0.006):
        """Points below the pane's lower edge (the parking zone)."""
        q = self.local(points)
        u = np.clip(q[..., 0], *self.u_range)
        return q[..., 1] < self.lower_edge(u) + tolerance

    def height_above_edge(self, points):
        q = self.local(points)
        return q[..., 1] - self.lower_edge(np.clip(q[..., 0], *self.u_range))

    def beside(self, points):
        """How far (m) points lie past the pane's sides across it (0 within its width)."""
        u = self.local(points)[..., 0]
        return np.maximum(0.0, np.maximum(self.u_range[0] - u, u - self.u_range[1]))

    def plane_side(self, points):
        """Signed distance to the glass plane at the nearest sample (m): negative behind the pane."""
        _, index = self.tree.query(points)
        return (points - self.samples[index]) @ self.normal


# --------------------------------------------------------------------------------------------- islands

@dataclass
class Island:
    kind: str
    key: str
    lod: int
    draws: list                      # the part's draw list
    owner: np.ndarray                # index into `draws`
    local: np.ndarray                # triangle index in its draw
    triangles: np.ndarray
    labels: np.ndarray
    points: np.ndarray = None        # surface samples
    vertices: np.ndarray = None
    centre: np.ndarray = None
    axis: np.ndarray = None
    extents: np.ndarray = None
    side: float = 0.0                # median signed distance to the glass plane
    low: float = 0.0                 # 5th percentile of it
    rubber: bool = False

    @property
    def materials(self):
        return sorted(set(self.labels))

    def triangle_ids(self):
        return {(self.kind, self.key, int(o), int(t)) for o, t in zip(self.owner, self.local)}


def _describe(island, glass):
    points = island.triangles.reshape(-1, 3)
    island.vertices = np.unique(np.round(points, 5), axis=0)
    island.points = np.concatenate([_glass_samples(island.triangles, 0.004), island.vertices])
    island.centre = points.mean(0)
    axes = np.linalg.svd(points - island.centre, full_matrices=False)[2]
    island.axis = axes[0] if axes[0][0] >= 0 else -axes[0]
    island.extents = np.ptp((points - island.centre) @ axes.T, axis=0)
    if glass is not None:
        side = glass.plane_side(island.points)
        island.side, island.low = float(np.median(side)), float(np.percentile(side, 5))
    island.rubber = any(any(r in m for r in RUBBER) for m in island.labels)
    return island


def view_islands(grouped, kind, lod, near=None):
    """Islands of every part's draws at `lod` (not the panes, the wheel, seats or gauges). `near`: (low, high) box
    an island must overlap."""
    out = []
    for key, draws in grouped[kind].items():
        if key.casefold().startswith(SKIP_PARTS):
            continue
        chosen = [i for i, d in enumerate(draws) if d.lod == lod]
        if not chosen:
            continue
        tris, owner, local, labels = _soup([draws[i] for i in chosen])
        if not len(tris):
            continue
        group = _islands(tris)
        if near is not None:
            lo, hi = tris.min(1), tris.max(1)
            hit = np.all((hi >= near[0]) & (lo <= near[1]), axis=1)
            if not hit.any():
                continue
            indices = np.unique(group[hit])
        else:
            indices = np.unique(group)
        for index in indices:
            mask = group == index
            out.append(Island(kind, key, lod, draws, np.asarray(chosen)[owner[mask]], local[mask], tris[mask],
                              labels[mask]))
    return out


def _candidate(island, glass):
    """An island that may belong to a wiper: on the outer side of the pane, at its lower edge, rod-sized."""
    points = island.triangles.reshape(-1, 3)
    if not glass.u_range[0] - 0.1 <= np.median(points @ glass.side) <= glass.u_range[1] + 0.1:
        return False
    if np.ptp(points, axis=0).max() > MAX_PART_M + 0.1:
        return False
    if any("glass" in m for m in island.labels):
        return False
    distance = glass.tree.query(points)[0]
    if np.median(distance) > NEAR_GLASS_M:
        return False
    if np.median(glass.height_above_edge(points)) > BASE_BAND_M:
        return False
    _describe(island, glass)
    return island.extents[0] <= MAX_PART_M and island.extents[1] <= MAX_WIDTH_M and island.side >= OUTSIDE_M


def _blade_like(island, glass):
    length = island.extents[0]
    return (BLADE_M[0] <= length <= BLADE_M[1] and island.extents[1] <= BLADE_RATIO * length
            and abs(island.axis @ glass.normal) <= BLADE_ALONG_GLASS)


def _contacts(islands, gap=CONTACT_M):
    """[(distance, i, j)] of islands closer than `gap`, closest first."""
    from scipy.spatial import cKDTree
    trees = [cKDTree(i.points) for i in islands]
    boxes = [(i.points.min(0) - gap, i.points.max(0) + gap) for i in islands]
    out = []
    for a in range(len(islands)):
        for b in range(a + 1, len(islands)):
            if np.any(boxes[a][0] > boxes[b][1]) or np.any(boxes[b][0] > boxes[a][1]):
                continue
            d = trees[a].query(islands[b].points, distance_upper_bound=gap)[0].min()
            if np.isfinite(d):
                out.append((float(d), a, b))
    return sorted(out)


def _span(island, axis):
    t = island.vertices @ axis
    return t.min(), t.max()


def _overlap(a, b, axis):
    (a0, a1), (b0, b1) = _span(a, axis), _span(b, axis)
    return max(0.0, min(a1, b1) - max(a0, b0)) / max(1e-6, min(a1 - a0, b1 - b0))


class Refusal(Exception):
    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


@dataclass
class Mechanism:
    blade: Island
    islands: list
    pivot: np.ndarray = None
    axis: np.ndarray = None          # sense: positive turns move the blade up the pane
    edge: np.ndarray = None          # working edge, parked, ordered along the blade
    reach: tuple = None
    roles: dict = field(default_factory=dict)
    copies: list = field(default_factory=list)   # the other view's copies (removed)
    far: list = field(default_factory=list)      # far LOD islands (moved with it)
    fit: dict = None
    key: str = ""
    side: str = ""
    channel: int = 0
    joint: np.ndarray = None         # where the blade hangs on the arm (None: one rigid piece)
    arm_group: list = field(default_factory=list)
    blade_group: list = field(default_factory=list)

    @property
    def vertices(self):
        return np.concatenate([i.vertices for i in self.islands])

    def in_blade(self, island):
        return self.joint is not None and any(island is i for i in self.blade_group)


def view_mechanisms(islands, glass):
    """Mechanisms of one view's LOD0 candidate islands; Refusal when the layout is not resolved."""
    if not islands:
        return []
    contacts = _contacts(islands)
    blades = [i for i, island in enumerate(islands) if _blade_like(island, glass)]
    if not blades:
        return []
    parent = list(range(len(islands)))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a
    # Groups at contact distance.
    for _, a, b in contacts:
        parent[find(a)] = find(b)
    # Lowest among the parts it touches: a frame or an arm rides above its blade (a group may hold both
    # wipers: ACU_42_NSX_02's right arm crosses the left frame 1.4 mm off).
    touching = {i: {i} for i in range(len(islands))}
    for _, a, b in contacts:
        touching[a].add(b)
        touching[b].add(a)
    near = [i for i in blades if islands[i].low <= min(islands[j].low for j in touching[i]) + SEED_LOW_M]
    seeds = []
    for root in sorted({find(i) for i in near}):
        group = [i for i in near if find(i) == root]
        if any(islands[i].rubber for i in group):
            group = [i for i in group if islands[i].rubber]
        group.sort(key=lambda i: islands[i].low)
        chosen = []
        for i in group:
            if all(_overlap(islands[i], islands[j], islands[j].axis) < SEED_OVERLAP for j in chosen):
                chosen.append(i)
        seeds += chosen
    if len(seeds) > 2:
        raise Refusal("too-many-blades", f"{len(seeds)} blade candidates")
    # Seeded single linkage: every part joins the blade it reaches through the tightest contacts.
    parent = list(range(len(islands)))
    label = {s: s for s in seeds}
    crossing = []
    for distance, a, b in contacts:
        ra, rb = find(a), find(b)
        if ra == rb:
            continue
        la, lb = label.get(ra), label.get(rb)
        if la is not None and lb is not None and la != lb:
            crossing.append(distance)
            continue
        parent[ra] = rb
        label[rb] = la if la is not None else lb
    if crossing and min(crossing) < TOUCH_M:
        raise Refusal("mechanisms-touch", f"{min(crossing) * 1000:.1f} mm between two wipers")
    if not seeds:
        return []
    mechanisms = [Mechanism(islands[seed], [island for i, island in enumerate(islands) if label.get(find(i)) == seed])
                  for seed in seeds]
    assigned = {id(i) for m in mechanisms for i in m.islands}
    # A blade-like part left over at the glass is a wiper the plan lost (never report it as a single blade).
    floor = min(m.blade.low for m in mechanisms)
    for i in blades:
        island = islands[i]
        if id(island) not in assigned and island.low <= floor + SEED_LOW_M + 0.002 and (
                island.rubber or island.extents[0] >= 0.3):
            raise Refusal("unassigned-blade", f"{island.kind}/{island.key} {island.extents[0]:.2f} m")
    return mechanisms


def _pivot(mechanism, glass):
    """The arm's turning point: where the mechanism runs on past the blade's end, else the thicker end of a
    one-island wiper (FM2: the pivot head is a box, the blade tip a point)."""
    blade = mechanism.blade
    along = blade.axis
    points = mechanism.vertices
    t, tb = points @ along, blade.vertices @ along
    beyond = (tb.min() - t.min(), t.max() - tb.max())
    if max(beyond) >= PIVOT_BEYOND_M and abs(beyond[0] - beyond[1]) >= PIVOT_BEYOND_M:
        low_end = beyond[0] > beyond[1]
    else:
        def thickness(mask):
            chosen = points[mask]
            centred = chosen - chosen.mean(0)
            off = centred - np.outer(centred @ along, along)
            return np.linalg.norm(off, axis=1).max() if len(off) else 0.0
        lo, hi = thickness(t <= t.min() + 0.03), thickness(t >= t.max() - 0.03)
        if max(lo, hi) < PIVOT_THICK * max(1e-4, min(lo, hi)):
            raise Refusal("pivot-ambiguous", f"{blade.key}: ends {lo * 1000:.0f}/{hi * 1000:.0f} mm thick")
        low_end = lo > hi
    end = t.min() if low_end else t.max()
    holder = next((i for i in mechanism.islands if np.any(np.abs(i.vertices @ along - end) < 1e-6)), None)
    if holder is not None and holder.extents[0] <= PIVOT_COMPACT_M and holder is not blade:
        pivot = (holder.vertices.min(0) + holder.vertices.max(0)) / 2
    else:
        pivot = points[np.abs(t - end) < PIVOT_END_M].mean(0)
    height = float(glass.height_above_edge(pivot[None])[0])
    if height > PIVOT_BAND_M:
        raise Refusal("pivot-off-base", f"{blade.key}: pivot {height:.2f} m up the pane")
    return pivot


def _edge(mechanism, glass, pivot):
    """The blade's working edge: the lowest point (along the glass normal) of the blade and the frame it carries
    in each of EDGE_BINS bins along the blade (the rubber's span when it has one)."""
    blade = mechanism.blade
    rubber = np.array([any(r in m for r in RUBBER) for m in blade.labels])
    tris = blade.triangles
    if rubber.any() and np.ptp(tris[rubber].reshape(-1, 3) @ blade.axis) >= 0.6 * blade.extents[0]:
        tris = tris[rubber]
    span = tris.reshape(-1, 3) @ blade.axis
    parts = [tris] + [i.triangles for i in mechanism.blade_group if i is not blade]
    points = np.concatenate([np.concatenate([_glass_samples(t, 0.003), t.reshape(-1, 3)]) for t in parts])
    t = points @ blade.axis
    keep = (t >= span.min()) & (t <= span.max())
    points, t = points[keep], t[keep]
    if len(mechanism.islands) == 1:
        # One-island wiper (FM2): the blade is the part away from the pivot.
        radius = np.linalg.norm(points - pivot, axis=1)
        points, t = points[radius >= 0.3 * radius.max()], t[radius >= 0.3 * radius.max()]
    height = points @ glass.normal
    bins = np.linspace(t.min(), t.max(), EDGE_BINS + 1)
    index = np.clip(np.searchsorted(bins, t) - 1, 0, EDGE_BINS - 1)
    edge = []
    for b in range(EDGE_BINS):
        chosen = np.where(index == b)[0]
        if len(chosen):
            edge.append(points[chosen[np.argmin(height[chosen])]])
    return np.array(edge)


def _split(mechanism, pivot):
    """(arm group, blade group, joint) by the contact graph: the islands at the pivot (base) and those no further
    from it than from the blade in contact hops form the arm, the rest the blade with its frame; the joint is where the two
    touch, on the blade. (None, None, None) for a one-piece wiper or when the joint is not on the blade."""
    islands = mechanism.islands
    blade = mechanism.blade
    if len(islands) < 2:
        return None, None, None
    base = [i for i, island in enumerate(islands)
            if island is not blade and np.linalg.norm(island.vertices - pivot, axis=1).min() <= 0.025]
    if not base:
        return None, None, None
    links = {i: set() for i in range(len(islands))}
    for _, a, b in _contacts(islands):
        links[a].add(b)
        links[b].add(a)

    def hops(start):
        depth = {i: 0 for i in start}
        frontier = list(start)
        while frontier:
            nxt = []
            for i in frontier:
                for j in links[i]:
                    if j not in depth:
                        depth[j] = depth[i] + 1
                        nxt.append(j)
            frontier = nxt
        return depth
    from_base = hops(base)
    from_blade = hops([next(i for i, island in enumerate(islands) if island is blade)])
    # A part as near the base as the blade goes with the arm (AST_Virage_12: the arm touches both).
    arm = [i for i in range(len(islands)) if islands[i] is not blade
           and (i in base or from_base.get(i, 99) <= from_blade.get(i, 99))]
    rest = [i for i in range(len(islands)) if i not in arm]
    if not arm or not rest:
        return None, None, None
    from scipy.spatial import cKDTree
    tree = cKDTree(np.concatenate([islands[i].points for i in rest]))
    arm_points = np.concatenate([islands[i].points for i in arm])
    near = arm_points[tree.query(arm_points)[0] <= CONTACT_M + 0.001]
    if not len(near):
        return None, None, None
    joint = near.mean(0)
    if np.linalg.norm(blade.points - joint, axis=1).min() > JOINT_BLADE_M:
        return None, None, None
    return [islands[i] for i in arm], [islands[i] for i in rest], joint


def _linkage(mechanism):
    """Two separate parallel rods side by side among the arm's parts: a parallel (pantograph) linkage on two
    pivots (LAM_Gallardo_05: 0.30 m rods 6 cm apart at their roots), which no single turn reproduces."""
    rods = [i for i in mechanism.islands if i is not mechanism.blade and i.extents[0] >= LINK_ROD_M
            and i.extents[1] <= FAR_ROD * i.extents[0]
            and np.linalg.norm(i.vertices - mechanism.pivot, axis=1).min() <= LINK_ROOT_M]
    touching = {(a, b) for _, a, b in _contacts(rods)}
    for a in range(len(rods)):
        for b in range(a + 1, len(rods)):
            ra, rb = rods[a], rods[b]
            if (a, b) in touching or abs(ra.axis @ rb.axis) < 0.95:
                continue
            offset = rb.centre - ra.centre
            apart = np.linalg.norm(offset - ra.axis * (offset @ ra.axis))
            if _overlap(ra, rb, ra.axis) >= 0.5 and apart >= 0.008:
                return f"{len(ra.triangles)}- and {len(rb.triangles)}-triangle rods {apart * 1000:.0f} mm apart"
    return None


def _roles(mechanism, pivot):
    """Island counts per role (report only): blade, base (at the pivot), frame (along the blade), arm."""
    blade = mechanism.blade
    roles = {}
    lo, hi = _span(blade, blade.axis)
    for island in mechanism.islands:
        if island is blade:
            role = "blade"
        elif np.linalg.norm(island.centre - pivot) <= 0.05:
            role = "base"
        else:
            offset = island.centre - blade.centre
            t = island.centre @ blade.axis
            off = np.linalg.norm(offset - blade.axis * (offset @ blade.axis))
            role = "frame" if lo - 0.015 <= t <= hi + 0.015 and off <= 0.03 else "arm"
        roles[role] = roles.get(role, 0) + 1
    return roles


def _uncovered(islands, others):
    """The islands not lying on the surface of `others` (P90 vertex distance over COPY_M)."""
    from scipy.spatial import cKDTree
    tree = cKDTree(np.concatenate([o.points if o.points is not None else o.vertices for o in others]))
    return [i for i in islands if np.percentile(tree.query(i.vertices)[0], 90) > COPY_M]


def _match_copies(source, target):
    """{source index: target island} for islands of `target` that copy one of `source` (same triangle count
    within COPY_COUNT, P90 vertex distance within COPY_M both ways), one to one."""
    from scipy.spatial import cKDTree
    out, used = {}, set()
    for i, island in enumerate(source):
        best = None
        mine = None
        for j, other in enumerate(target):
            if j in used or abs(len(other.triangles) - len(island.triangles)) > COPY_COUNT * len(island.triangles) + 1:
                continue
            if np.linalg.norm(other.centre - island.centre) > 0.05:
                continue
            mine = mine or cKDTree(island.vertices)
            p90 = max(np.percentile(cKDTree(other.vertices).query(island.vertices)[0], 90),
                      np.percentile(mine.query(other.vertices)[0], 90))
            if p90 <= COPY_M and (best is None or p90 < best[0]):
                best = (p90, j)
        if best is not None:
            out[i] = target[best[1]]
            used.add(best[1])
    return out


# --------------------------------------------------------------------------------------------- sweep fit

def _rotations(axes, angles):
    from scipy.spatial.transform import Rotation
    angles = np.atleast_1d(np.asarray(angles, np.float64))
    axes = np.broadcast_to(np.asarray(axes, np.float64), (len(angles), 3))
    return Rotation.from_rotvec(axes * angles[:, None])


class Sweep:
    """One wiper's motion. The arm turns about `axis` through the pivot by theta and tilts across itself by phi
    (positive lowers it towards the glass); with a joint, the blade pitches about the parked tilt axis through the
    joint by psi (its own track under the arm, positive lowers the outer end)."""

    def __init__(self, mechanism, glass):
        self.m, self.glass = mechanism, glass
        self.pivot, self.axis = mechanism.pivot, mechanism.axis
        self.edge = mechanism.edge
        self.joint = mechanism.joint
        self.arm = self.edge.mean(0) - self.pivot
        tilt = np.cross(glass.normal, self.arm)
        self.pitch_axis = tilt / np.linalg.norm(tilt)

        def sample(islands):
            if not islands:
                return np.zeros((0, 3))
            points = np.concatenate([i.vertices for i in islands])
            if len(points) > VERTEX_SAMPLE // 2:
                points = points[np.linspace(0, len(points) - 1, VERTEX_SAMPLE // 2).astype(int)]
            return points
        if self.joint is None:
            self.parts = [(sample(mechanism.islands), False)]
        else:
            self.parts = [(sample(mechanism.arm_group), False), (sample(mechanism.blade_group), True)]
        self.parked = glass.clearance(self.edge) * 1000
        self.edge_floor = np.where(np.isfinite(self.parked), np.minimum(self.parked, 0) - PEN_MM, -PEN_MM)
        self.edge_outside = self.outside(self.edge)
        self.floors, self.outside_parked = [], []
        for points, _ in self.parts:
            parked = glass.clearance(points) * 1000
            self.floors.append(np.where(np.isfinite(parked), np.minimum(parked, 0) - PEN_MM, -PEN_MM))
            self.outside_parked.append(self.outside(points))

    def outside(self, points):
        """Off the pane and not below its lower edge (past the side or the top)."""
        return ~self.glass.in_zone(points) & ~self.glass.below_edge(points)

    def tilt_axes(self, thetas):
        arm = _rotations(self.axis, thetas).apply(np.broadcast_to(self.arm, (len(np.atleast_1d(thetas)), 3)))
        tilt = np.cross(self.glass.normal, arm)
        return tilt / np.maximum(np.linalg.norm(tilt, axis=1, keepdims=True), 1e-9)

    def arm_rotation(self, thetas, phis):
        from scipy.spatial.transform import Rotation
        thetas, phis = np.atleast_1d(thetas), np.atleast_1d(phis)
        return Rotation.from_rotvec(self.tilt_axes(thetas) * phis[:, None]) * _rotations(self.axis, thetas)

    def pitch_rotation(self, psis):
        return _rotations(self.pitch_axis, psis)

    def place(self, arm, pitch, points, pitched):
        """(poses, n, 3) of `points` under each pose (the blade's points pitched about the joint first)."""
        points = np.broadcast_to(points, (len(arm),) + np.shape(points))
        if pitched and self.joint is not None and pitch is not None:
            points = np.einsum("pij,pnj->pni", pitch.as_matrix(), points - self.joint) + self.joint
        return np.einsum("pij,pnj->pni", arm.as_matrix(), points - self.pivot) + self.pivot

    def _sensitivity(self, arm, edge, thetas):
        """Clearance lost per radian (mm/rad) of arm tilt and of blade pitch at each placed edge point."""
        n = self.glass.normal
        k = -np.einsum("pni,i->pn", np.cross(self.tilt_axes(thetas)[:, None, :], edge - self.pivot), n) * 1000
        if self.joint is None:
            return k, None
        axis = arm.apply(np.broadcast_to(self.pitch_axis, (len(thetas), 3)))
        joint = arm.apply(np.broadcast_to(self.joint - self.pivot, (len(thetas), 3))) + self.pivot
        kp = -np.einsum("pni,i->pn", np.cross(axis[:, None, :], edge - joint[:, None, :]), n) * 1000
        return k, kp

    @staticmethod
    def _support(k, c):
        """(a, b): the line a + b k under every (k, c) whose largest gap to them is smallest (an edge of their
        lower convex hull)."""
        order = np.argsort(k)
        k, c = k[order], c[order]
        hull = []
        for point in zip(k, c):
            while len(hull) >= 2 and ((hull[-1][0] - hull[-2][0]) * (point[1] - hull[-2][1])
                                      - (hull[-1][1] - hull[-2][1]) * (point[0] - hull[-2][0])) <= 0:
                hull.pop()
            hull.append(point)
        best = (np.inf, float(c.min()), 0.0)
        for (k0, c0), (k1, c1) in zip(hull, hull[1:]):
            if k1 - k0 < 1e-9:
                continue
            b = (c1 - c0) / (k1 - k0)
            a = c0 - b * k0
            gap = float((c - a - b * k).max())
            if gap < best[0]:
                best = (gap, a, b)
        if not np.isfinite(best[0]):
            return float(c.min()), 0.0
        return best[1], best[2]

    def poses(self, thetas):
        """(phi, psi) per angle: the arm tilt and blade pitch that lay the edge on the glass (its lowest point at
        TARGET_MM, the rest as close as a straight blade allows); smoothed, from 0 at the parked pose."""
        tilt_limit, pitch_limit = math.radians(MAX_TILT_DEG), math.radians(MAX_PITCH_DEG)
        phi, psi = np.zeros(len(thetas)), np.zeros(len(thetas))
        on_glass = np.zeros(len(thetas), bool)
        for _ in range(5):
            arm = self.arm_rotation(thetas, phi)
            edge = self.place(arm, self.pitch_rotation(psi), self.edge, True)
            c = self.glass.clearance(edge) * 1000
            k, kp = self._sensitivity(arm, edge, thetas)
            on_glass = np.isfinite(c).sum(1) >= 2
            for j in np.where(on_glass)[0]:
                on = np.isfinite(c[j]) & (k[j] > 1.0)
                if on.sum() < 2:
                    continue
                if kp is None:
                    phi[j] += ((c[j][on] - TARGET_MM) / k[j][on]).min()
                else:
                    a, b = self._support(k[j][on], c[j][on])
                    want = a + b * k[j][on] - TARGET_MM
                    (dphi, dpsi), *_ = np.linalg.lstsq(np.c_[k[j][on], kp[j][on]], want, rcond=None)
                    phi[j] += dphi
                    psi[j] += dpsi
            phi = np.clip(phi, -tilt_limit, tilt_limit)
            psi = np.clip(psi, -pitch_limit, pitch_limit)
        # Off the pane the last fitted pose holds.
        for values in (phi, psi):
            seen = 0.0
            for j in range(len(values)):
                if on_glass[j]:
                    seen = values[j]
                else:
                    values[j] = seen

        def smooth(values, rate):
            padded = np.concatenate([np.full(2, values[0]), values, np.full(2, values[-1])])
            out = np.convolve(padded, np.ones(5) / 5, mode="valid")
            out[0] = 0.0
            # Settle: from the parked pose the blade comes onto the glass at most `rate` per degree of sweep.
            step = math.radians(rate) * np.degrees(np.diff(thetas))
            for j in range(1, len(out)):
                out[j] = np.clip(out[j], out[j - 1] - step[j - 1], out[j - 1] + step[j - 1])
            return out
        phi, psi = smooth(phi, TILT_RATE), smooth(psi, PITCH_RATE)
        # Smoothing must not press the edge into the glass: the arm lifts where it would.
        for _ in range(2):
            arm = self.arm_rotation(thetas, phi)
            edge = self.place(arm, self.pitch_rotation(psi), self.edge, True)
            c = self.glass.clearance(edge) * 1000
            k, _ = self._sensitivity(arm, edge, thetas)
            usable = np.isfinite(c) & (k > 1.0)
            step = np.where(usable, (np.nan_to_num(c) - TARGET_MM) / np.where(k > 1.0, k, 1.0), np.inf).min(1)
            phi = phi + np.where(np.isfinite(step), np.minimum(step, 0.0), 0.0)
        phi[0] = psi[0] = 0.0
        return phi, psi

    def failures(self, arm, pitch, thetas):
        """Per pose: None or the first failed check."""
        edge = self.place(arm, pitch, self.edge, True)
        c = self.glass.clearance(edge) * 1000
        edge_outside = self.outside(edge)
        corner = np.where(self.glass.beside(edge) <= CORNER_M, 0.0, self.glass.height_above_edge(edge))
        parts = []
        for (points, pitched), floor, before in zip(self.parts, self.floors, self.outside_parked):
            placed = self.place(arm, pitch, points, pitched)
            # The pivot head turns in place: its points may sit beside the pane (SUZ_SX4_11).
            gone = self.outside(placed) & ~before & (np.linalg.norm(points - self.pivot, axis=1) > PIVOT_ZONE_M)
            high = np.where(self.glass.beside(placed) <= CORNER_M, 0.0, self.glass.height_above_edge(placed))
            parts.append((self.glass.clearance(placed) * 1000, gone, floor, high))
        out = []
        for j, theta in enumerate(thetas):
            degrees = math.degrees(theta)
            settled = degrees >= SETTLE_DEG
            row = c[j]
            on = np.isfinite(row)
            floor = -PEN_MM if settled else self.edge_floor
            failure = None
            if np.any(on & (row < floor)):
                failure = f"edge presses {-np.nanmin(row):.1f} mm into the glass at {degrees:.0f} deg"
            elif (edge_outside[j] & (settled | (corner[j] > CORNER_M))).any():
                # A tip parked past the pane's lower corner may pass beside it while the blade settles.
                failure = f"edge leaves the pane at {degrees:.0f} deg"
            elif settled and on.any() and np.nanmax(row) > LIFT_MM:
                failure = f"edge lifts {np.nanmax(row):.1f} mm at {degrees:.0f} deg"
            else:
                for vc, gone, vfloor, high in parts:
                    if np.any(np.isfinite(vc[j]) & (vc[j] < vfloor)):
                        failure = f"arm or frame presses {-np.nanmin(vc[j]):.1f} mm into the glass at {degrees:.0f} deg"
                        break
                    if (gone[j] & (settled | (high[j] > CORNER_M))).any():
                        failure = f"arm or frame leaves the pane at {degrees:.0f} deg"
                        break
            out.append(failure)
        return out, c

    def fit(self):
        thetas = np.radians(np.arange(0.0, MAX_SWEEP_DEG + STEP_DEG / 2, STEP_DEG))
        phis, psis = self.poses(thetas)
        failures, c = self.failures(self.arm_rotation(thetas, phis), self.pitch_rotation(psis), thetas)
        bad = next((j for j, f in enumerate(failures) if f is not None), len(thetas))
        last = max(bad - 1, 0)
        self.table = (thetas, phis, psis)
        self.limit = float(thetas[last])
        self.failure = failures[bad] if bad < len(thetas) else f"the {MAX_SWEEP_DEG:.0f} deg limit"
        working = c[: last + 1][np.degrees(thetas[: last + 1]) >= SETTLE_DEG]
        working = working[np.isfinite(working)]
        self.stats = {"glass_limit_deg": round(math.degrees(self.limit), 1), "stopped_by": self.failure,
                      "tilt_deg": [round(math.degrees(phis[: last + 1].min()), 2),
                                   round(math.degrees(phis[: last + 1].max()), 2)],
                      "blade_pitch_deg": ([round(math.degrees(psis[: last + 1].min()), 2),
                                           round(math.degrees(psis[: last + 1].max()), 2)]
                                          if self.joint is not None else None),
                      "edge_mm": ([round(float(working.min()), 2), round(float(np.median(working)), 2),
                                   round(float(working.max()), 2)] if len(working) else None),
                      "parked_edge_mm": ([round(float(np.nanmin(self.parked)), 1),
                                          round(float(np.nanmax(self.parked)), 1)]
                                         if np.isfinite(self.parked).any() else None),
                      "parked_edge_on_glass": round(float(np.isfinite(self.parked).mean()), 2)}
        return self.limit

    def at(self, theta):
        thetas, phis, psis = self.table
        return np.interp(theta, thetas, phis), np.interp(theta, thetas, psis)


def _clip_positions():
    times = np.linspace(0.0, 1.0, CLIP_STEPS + 1)
    return times, 0.5 - 0.5 * np.cos(2 * np.pi * times)        # eased out and back


def _continuous(quats):
    quats = np.array(quats)
    for i in range(1, len(quats)):
        if quats[i] @ quats[i - 1] < 0:
            quats[i] = -quats[i]
    return quats


def _keys(sweep, limit):
    """(times, arm angles, arm quaternions, blade quaternions or None) of the clip's keys."""
    times, position = _clip_positions()
    thetas = position * limit
    phis, psis = sweep.at(thetas)
    arm = _continuous(sweep.arm_rotation(thetas, phis).as_quat())
    blade = _continuous(sweep.pitch_rotation(psis).as_quat()) if sweep.joint is not None else None
    return times, thetas, arm, blade


def _interpolated(thetas, quats, substeps=VALIDATE_SUBSTEPS):
    """The game's view of keys: per key interval `substeps` linear blends of the quaternions, normalised."""
    from scipy.spatial.transform import Rotation
    q, th = [], []
    for i in range(len(quats) - 1):
        for s in range(substeps):
            f = s / substeps
            blend = (1 - f) * quats[i] + f * quats[i + 1]
            q.append(blend / np.linalg.norm(blend))
            th.append((1 - f) * thetas[i] + f * thetas[i + 1])
    q.append(quats[-1])
    th.append(thetas[-1])
    return Rotation.from_quat(np.array(q)), np.array(th)


def _validate(sweep, limit):
    """None if the keyed clip (out and back, as interpolated) passes every check, else the failure."""
    _, thetas, arm, blade = _keys(sweep, limit)
    phis, psis = sweep.at(thetas)
    steps = np.degrees(np.abs(np.diff(phis)) + np.abs(np.diff(psis)))
    if steps.max(initial=0) > MAX_TILT_STEP_DEG:
        return f"tilt jumps {steps.max():.1f} deg between keys"
    arm_rotation, th = _interpolated(thetas, arm)
    pitch = _interpolated(thetas, blade)[0] if blade is not None else None
    failures, _ = sweep.failures(arm_rotation, pitch, th)
    return next((f"keyed: {f}" for f in failures if f is not None), None)


def _edges(sweep, limit, phases):
    thetas = phases * limit
    phis, psis = sweep.at(thetas)
    return sweep.place(sweep.arm_rotation(thetas, phis), sweep.pitch_rotation(psis), sweep.edge, True)


def _crossing(sweeps, limits, phases):
    """First phase at which the two blades' edges, not crossed when parked, cross on the pane less than
    CROSS_HEIGHT_M apart; None if they never do."""
    a, b = sweeps
    qa, qb = a.glass.local(_edges(a, limits[0], phases)), a.glass.local(_edges(b, limits[1], phases))

    def crossings(j):
        p, q = qa[j], qb[j]
        a0, a1 = p[:-1, None, :], p[1:, None, :]
        b0, b1 = q[None, :-1, :], q[None, 1:, :]
        da, db, w = a1 - a0, b1 - b0, b0 - a0
        d = da[..., 0] * db[..., 1] - da[..., 1] * db[..., 0]
        safe = np.where(np.abs(d) < 1e-12, 1.0, d)
        s = (w[..., 0] * db[..., 1] - w[..., 1] * db[..., 0]) / safe
        t = (w[..., 0] * da[..., 1] - w[..., 1] * da[..., 0]) / safe
        hit = (np.abs(d) >= 1e-12) & (s >= 0) & (s <= 1) & (t >= 0) & (t <= 1)
        gap = np.abs((a0[..., 2] + s * da[..., 2]) - (b0[..., 2] + t * db[..., 2]))
        return gap[hit]
    if len(crossings(0)):
        return None
    for j in range(1, len(phases)):
        gaps = crossings(j)
        if len(gaps) and gaps.min() < CROSS_HEIGHT_M:
            return float(phases[j])
    return None


# --------------------------------------------------------------------------------------------- plan

@dataclass
class Plan:
    mechanisms: list
    primary: str                     # the view whose LOD0 copy becomes the wiper model
    layout: str
    report: dict


def _refused(code, detail="", **extra):
    return {"reason": code + (f": {detail}" if detail else ""), "refusal": code, **extra}


def plan_wipers(grouped, driver_side, source_game=None):
    """(Plan or None, report). Reads `grouped`, changes nothing."""
    if source_game is not None and str(source_game).casefold() not in X360_GAMES:
        return None, _refused("not-x360", str(source_game))
    tris = _glass(grouped)
    if tris is None:
        return None, _refused("no-windscreen")
    glass = Glass(tris, _glass(grouped, zone=True))
    try:
        return _plan(grouped, glass, driver_side)
    except Refusal as refusal:
        return None, _refused(refusal.code, refusal.detail)
    except Exception as error:          # the plan only reads: the wipers stay parked, the build goes on
        if os.environ.get("EXPANDED_GARAGE_TRACEBACK"):
            import traceback
            traceback.print_exc()
        return None, _refused("plan-error", repr(error))


def _plan(grouped, glass, driver_side):
    views = {}
    for kind in ("cockpit", "exterior"):
        islands = [i for i in view_islands(grouped, kind, 0) if _candidate(i, glass)]
        views[kind] = view_mechanisms(islands, glass)
    counts = {k: len(v) for k, v in views.items()}
    if not any(counts.values()):
        return None, _refused("no-blade", "no blade at the windscreen base")
    primary = "cockpit" if views["cockpit"] else "exterior"
    other = "exterior" if primary == "cockpit" else "cockpit"
    mechanisms = views[primary]
    if views[other]:
        if len(views[other]) != len(mechanisms):
            raise Refusal("views-disagree", f"{primary} {len(mechanisms)} wipers, {other} {len(views[other])}")
        pool = list(views[other])
        for m in mechanisms:
            # The other view draws the same surface, though not always cut into the same islands (FM3/FM4 NSX:
            # 10 cockpit and 11 exterior islands): every island of either copy lies on the other's surface.
            twin = min(pool, key=lambda o: np.linalg.norm(o.blade.centre - m.blade.centre))
            missing = _uncovered(m.islands, twin.islands) + _uncovered(twin.islands, m.islands)
            if missing:
                raise Refusal("copy-mismatch", f"{m.blade.key}: {len(missing)} islands drawn in one view only "
                                               f"({', '.join(f'{i.kind}/{i.key} {len(i.triangles)}' for i in missing[:3])})")
            m.copies = list(twin.islands)
            pool = [o for o in pool if o is not twin]
    for m in mechanisms:
        keys = {(i.kind, i.key) for i in m.islands}
        if len(keys) > 1:
            raise Refusal("mixed-parts", ", ".join(sorted("/".join(k) for k in keys)))
        m.pivot = _pivot(m, glass)
        arm, blade, joint = _split(m, m.pivot)
        if joint is not None:
            m.arm_group, m.blade_group, m.joint = arm, blade, joint
        linkage = _linkage(m)
        if linkage:
            raise Refusal("linkage", f"{m.blade.key}: {linkage}")
        m.edge = _edge(m, glass, m.pivot)
        if len(m.edge) < EDGE_BINS // 2:
            raise Refusal("no-edge", m.blade.key)
        m.roles = _roles(m, m.pivot)
    width = float(np.ptp(glass.low_u))
    if len(mechanisms) == 1:
        layout = "single"
        if mechanisms[0].blade.extents[0] < SINGLE_SHARE * width:
            raise Refusal("single-short-blade", f"{mechanisms[0].blade.extents[0]:.2f} m of {width:.2f} m: "
                                                "a second blade is likely lost")
    else:
        a, b = sorted(mechanisms, key=lambda m: m.pivot @ glass.side)
        a_out = (a.blade.centre - a.pivot) @ glass.side > 0
        b_out = (b.blade.centre - b.pivot) @ glass.side > 0
        layout = "tandem" if a_out == b_out else "opposed" if a_out else None
        if layout is None:
            raise Refusal("layout", "the blades point away from each other")
    # No other LOD0 island may stay behind as a copy of a moving one.
    moving = [i for m in mechanisms for i in m.islands + m.copies]
    taken = set().union(*(i.triangle_ids() for i in moving))
    allpoints = np.concatenate([i.vertices for i in moving])
    box = (allpoints.min(0) - 0.01, allpoints.max(0) + 0.01)
    for kind in ("cockpit", "exterior"):
        rest = [_describe(i, None) for i in view_islands(grouped, kind, 0, near=box) if not (i.triangle_ids() & taken)]
        left = [i for i in rest if len(i.triangles) and not _uncovered([i], moving)]
        if left:
            raise Refusal("static-duplicate", f"{left[0].kind}/{left[0].key} keeps a {len(left[0].triangles)}-triangle "
                                              "copy of a wiper part")
    # Far LODs: the simplified arms and blades (rods no longer than the wiper, within its reach) go with the wiper
    # they lie nearest; FM3 places them up to 9 cm off the near pose (POR_CaymanS_06 LOD1-3 right arm).
    from scipy.spatial import cKDTree
    trees = [cKDTree(m.vertices) for m in mechanisms]
    sizes = [np.ptp(m.vertices @ np.linalg.svd(m.vertices - m.vertices.mean(0), full_matrices=False)[2][0])
             for m in mechanisms]
    reaches = [np.linalg.norm(m.vertices - m.pivot, axis=1).max() for m in mechanisms]
    box = (allpoints.min(0) - FAR_MAX_M, allpoints.max(0) + FAR_MAX_M)
    for kind in ("exterior", "cockpit"):
        for lod in sorted({d.lod for draws in grouped[kind].values() for d in draws if d.lod > 0}):
            for island in view_islands(grouped, kind, lod, near=box):
                points = island.triangles.reshape(-1, 3)
                if np.ptp(points, axis=0).max() > max(sizes) + 0.1:
                    continue
                scores = [float(np.percentile(t.query(points)[0], 90)) for t in trees]
                best = int(np.argmin(scores))
                m = mechanisms[best]
                if scores[best] > FAR_P90_M or np.linalg.norm(points - m.pivot, axis=1).max() > reaches[best] + 0.08:
                    continue
                _describe(island, glass)
                # A small piece must lie closer than half its length (a 9 cm cowl clip 9 cm off: AST_Virage_12).
                if (island.extents[1] > FAR_ROD * island.extents[0] or island.extents[0] > sizes[best] + 0.05
                        or island.side < OUTSIDE_M or scores[best] > max(0.03, 0.5 * island.extents[0])):
                    continue
                others = [scores[i] for i in range(len(scores)) if i != best]
                if others and min(others) < FAR_MARGIN * max(scores[best], 0.002):
                    raise Refusal("far-lod-ambiguous", f"{kind}/{island.key} LOD{lod} ({len(island.triangles)} triangles, {scores[best] * 1000:.0f}/{min(others) * 1000:.0f} mm)")
                m.far.append(island)
    return _fit(mechanisms, glass, driver_side, primary, layout)


def _fit(mechanisms, glass, driver_side, primary, layout):
    sweeps = []
    for m in mechanisms:
        # Turn axis: the glass normal over the swept area; sense: the blade moves up the pane.
        reach = np.linalg.norm(m.edge - m.pivot, axis=1)
        region = glass.samples[np.linalg.norm(glass.samples - m.pivot, axis=1) < reach.max() + 0.05]
        if len(region) < 20:
            raise Refusal("no-glass-around-pivot", m.blade.key)
        axis = _plane_normal(region)
        if axis @ glass.normal < 0:
            axis = -axis
        centre = m.edge.mean(0)
        moved = _rotations(axis, [math.radians(10)]).apply((centre - m.pivot)[None])[0] + m.pivot
        if glass.local(moved)[1] < glass.local(centre)[1]:
            axis = -axis
        m.axis = axis
        radius = np.linalg.norm(np.cross(m.edge - m.pivot, axis), axis=1)
        m.reach = (float(radius.min()), float(radius.max()))
        sweep = Sweep(m, glass)
        sweep.fit()
        if math.degrees(sweep.limit) < MIN_SWEEP_DEG:
            raise Refusal("sweep-too-short", f"{m.blade.key}: {math.degrees(sweep.limit):.0f} deg, {sweep.failure}")
        sweeps.append(sweep)
    # Channel 0 of the sweep texture is the wiper nearest the driver's side; its arm keeps its sweep.
    order = sorted(range(len(mechanisms)), key=lambda i: mechanisms[i].pivot[0] * (1 if driver_side == "L" else -1))
    mechanisms = [mechanisms[i] for i in order]
    sweeps = [sweeps[i] for i in order]
    limits = [s.limit for s in sweeps]
    for i, s in enumerate(sweeps):
        while (failure := _validate(s, limits[i])) is not None:
            limits[i] -= math.radians(2.0)
            if math.degrees(limits[i]) < MIN_SWEEP_DEG:
                raise Refusal("validation-failed", f"{mechanisms[i].blade.key}: {failure}")
    if len(sweeps) == 2:
        phases = np.linspace(0, 1, 49)
        while (hit := _crossing(sweeps, limits, phases)) is not None:
            limits[1] -= math.radians(2.0)
            if math.degrees(limits[1]) < MIN_SWEEP_DEG:
                raise Refusal("blades-cross", f"at {hit:.2f} of the sweep")
    by_x = sorted(range(len(mechanisms)), key=lambda i: mechanisms[i].pivot[0])
    sides = ["L", "R"] if len(mechanisms) == 2 else ["L" if mechanisms[0].pivot[0] < 0 else "R"]
    report = {"layout": layout, "primary": primary}
    for channel, m in enumerate(mechanisms):
        m.side = sides[by_x.index(channel)]
        m.key = f"wiper{m.side.lower()}"
        m.channel = channel
        s = sweeps[channel]
        times, thetas, arm, blade = _keys(s, limits[channel])
        phis, psis = s.at(thetas)
        pitched = blade is not None and np.degrees(np.abs(psis)).max() >= 0.05
        m.fit = {"sweep": float(limits[channel]),
                 "keys": [(float(t), tuple(map(float, q))) for t, q in zip(times, arm)],
                 "blade_keys": ([(float(t), tuple(map(float, q))) for t, q in zip(times, blade)] if pitched else None),
                 "tilt": [float(x) for x in phis], "pitch": [float(x) for x in psis], "stats": dict(s.stats)}
        m.fit["stats"]["sweep_deg"] = round(math.degrees(limits[channel]), 1)
        if not pitched:
            # A blade that never pitches stays on the arm's bone (no track the clip check would call dead).
            m.joint, m.arm_group, m.blade_group = None, [], []
    return Plan(mechanisms, primary, layout, report), report


# --------------------------------------------------------------------------------------------- apply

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


def apply_plan(grouped, plan):
    """Cut every planned triangle at once (all LODs, both views): the primary view's LOD0 islands and the far
    LOD islands become `wiper<side>` cockpit parts, the other view's copies leave. Returns {key: rig}."""
    from .fh4_material_contract import surface_binding
    cut = {}                                         # (kind, key, draw index) -> [draw, taken mask]
    moved = {}

    def take(island, destination):
        for i in np.unique(island.owner):
            draw = island.draws[i]
            slot = cut.setdefault((island.kind, island.key, int(i)), [draw, np.zeros(len(draw.indices), bool)])
            if slot[0] is not draw or grouped[island.kind][island.key][i] is not draw:
                raise ValueError("Wiper plan is stale: its draws changed")
            local = island.local[island.owner == i]
            if slot[1][local].any():
                raise ValueError(f"Wiper plan takes a triangle twice ({island.kind}/{island.key})")
            slot[1][local] = True
            if destination is not None:
                moved.setdefault(destination, []).append((draw, local))
    for m in plan.mechanisms:
        for island in m.islands + m.far:
            take(island, m.key)
        for island in m.copies:
            take(island, None)
    rigs = {}
    for m in plan.mechanisms:
        view_key = m.blade.key
        blade_model = f"{m.key}_blade" if m.fit.get("blade_keys") else None
        models = {m.key: []} | ({blade_model: []} if blade_model else {})
        on_blade = {id(d): set() for d, _ in moved.get(m.key, [])}
        if blade_model:
            for island in m.blade_group:
                for i in np.unique(island.owner):
                    on_blade[id(island.draws[i])] |= set(island.local[island.owner == i].tolist())
        for draw, local in moved.get(m.key, []):
            blade_part = np.isin(local, list(on_blade.get(id(draw), ()))) if blade_model else np.zeros(len(local), bool)
            for model, chosen in ((m.key, local[~blade_part]), (blade_model, local[blade_part])):
                if not len(chosen):
                    continue
                keep = np.zeros(len(draw.indices), bool)
                keep[chosen] = True
                piece = _subset(draw, keep)
                # The wiper part binds its own materials in its source view: an arm cut out of an interior draw
                # (`plastic` on the cabin atlas, fleet-ao pilot, fix13) kept the interior target and failed the
                # scene emission check; FM2 wipers come from the exterior and keep its atlas.
                binding = surface_binding(piece.source_material, plan.primary, view_key)
                models[model].append(replace(piece, target_material=binding.member, transparent=binding.transparent))
        blade = m.blade.triangles.reshape(-1, 3)
        rigs[m.key] = {"pivot": tuple(map(float, m.pivot)), "axis": [float(x) for x in m.axis],
                       "sweep": m.fit["sweep"], "keys": m.fit["keys"], "blade_keys": m.fit.get("blade_keys"),
                       "tilt": m.fit["tilt"], "pitch": m.fit["pitch"], "reach": m.reach,
                       "edge": [tuple(map(float, p)) for p in m.edge],
                       "joint": tuple(map(float, m.joint)) if m.joint is not None else None,
                       "blade_centre": tuple(map(float, blade.mean(0))), "blade_ends": blade_ends(blade, m.pivot),
                       "side": m.side, "bone": f"boneWiper{m.side}", "blade_bone": f"boneWiperBlade{m.side}",
                       "channel": m.channel, "models": models, "draws": [d for ds in models.values() for d in ds],
                       "blade_model": blade_model, "view_key": view_key, "source_kind": plan.primary}
    planned = sum(len(i.triangles) for m in plan.mechanisms for i in m.islands + m.far)
    if sum(len(d.indices) for r in rigs.values() for d in r["draws"]) != planned:
        raise ValueError("Wiper cut lost triangles")
    for (kind, key, index), (draw, taken) in cut.items():
        grouped[kind][key][index] = _subset(draw, ~taken)
    for kind, key in {(kind, key) for kind, key, _ in cut}:
        grouped[kind][key] = [d for d in grouped[kind][key] if d is not None]
    for rig in rigs.values():
        for model, draws in rig["models"].items():
            grouped["cockpit"][model] = draws
    return rigs


# The fix10 pilot car. Every car whose wipers are found is animated by default since the owner asked for working
# wipers fleet-wide (2026-12-10); EXPANDED_GARAGE_WIPERS=pilot: WIPER_PILOTS only, =off: none.
WIPER_PILOTS = {"por_caymans_06"}


def rig_wipers(grouped, driver_side, media_name="", source_game=None):
    """Plan, fit and (only when everything validated) cut the wipers into `wiper<side>` cockpit parts.

    Returns ({key: rig}, report); without rigs `grouped` is untouched and report["reason"] says why.
    EXPANDED_GARAGE_WIPERS=off: static wipers as before fix10."""
    mode = os.environ.get("EXPANDED_GARAGE_WIPERS", "animate")
    if mode == "off" or (mode == "pilot" and media_name.casefold().removeprefix("eg_") not in WIPER_PILOTS):
        return {}, {"mode": mode, "reason": f"mode {mode}", "refusal": "mode"}
    plan, report = plan_wipers(grouped, driver_side, source_game)
    if plan is None:
        return {}, report
    rigs = apply_plan(grouped, plan)
    report["wipers"] = []
    for m in plan.mechanisms:
        report["wipers"].append({
            "side": m.side, "key": m.key, "channel": m.channel, "pivot_m": [round(float(v), 4) for v in m.pivot],
            "axis": [round(float(v), 4) for v in m.axis], "sweep_deg": round(math.degrees(m.fit["sweep"]), 1),
            "reach_m": [round(v, 3) for v in m.reach], "roles": m.roles,
            "islands": [len(i.triangles) for i in m.islands], "copies_removed": len(m.copies),
            "far_lod_islands": len(m.far), "far_lod_triangles": sum(len(i.triangles) for i in m.far),
            "fit": m.fit["stats"]})
    return rigs, report


MISSING_SOURCE = ("no-windscreen", "no-blade")


def status(rigs, report):
    """What became of the car's wipers, for the motion report: `driven` (a wiperFront clip moves them), `static`
    (switched off: EXPANDED_GARAGE_WIPERS), `unsupported` (not an Xbox 360 source), `missing_source` (no
    windscreen or no blade in the source) or `rejected` (found, but the plan or fit refused: parked as authored)."""
    if rigs:
        return {"status": "driven", "wipers": sorted(rigs)}
    code = (report or {}).get("refusal")
    kind = ("static" if code == "mode" else "unsupported" if code == "not-x360"
            else "missing_source" if code in MISSING_SOURCE else "rejected")
    return {"status": kind, "reason": (report or {}).get("reason", "")}


def clip(rigs):
    """(tracks [(bone, pivot, keys)], scalars) of the wiperFront cycle: out and back over the clip, the
    normalised position 0 -> 1 -> 0 (POR_CaymanGTS_15 peaks at 0.97 of the 2 s clip's half). Each arm's keys
    come from its fit (its own sweep and per-phase tilt), a pitching blade's from its pitch under the arm."""
    times, position = _clip_positions()
    tracks = []
    for _, rig in sorted(rigs.items()):
        tracks.append((rig["bone"], rig["pivot"], [(float(t), tuple(q)) for t, q in rig["keys"]]))
        if rig.get("blade_model"):
            # The blade's pitch under the arm, about its joint (the bone's local position).
            local = tuple(float(j - p) for j, p in zip(rig["joint"], rig["pivot"]))
            tracks.append((rig["blade_bone"], local, [(float(t), tuple(q)) for t, q in rig["blade_keys"]]))
    scalars = [("wiperNormalizedPosition", WIPER_TRACK_KEY, [(float(t), float(p)) for t, p in zip(times, position)])]
    # Every native wiperFront.gr2 (737 of 737) lists its transform tracks in ordinal name order (AUD_RS3_11
    # boneWiperBladeL, boneWiperBladeR, boneWiperL, boneWiperR; AMC_JavelinAMX_71 boneWiperR before
    # bone_wiperBlade_001), independently of the skeleton; ours went arm, blade, arm, blade and one wiper moved
    # (owner, fixes16: 7 driven cars). Sorted case-sensitively, as the native files are.
    tracks.sort(key=lambda track: track[0])
    return tracks, scalars


def sweep_ramps(grid, covered, rigs):
    """(H, W, 2) float ramps for wiper_motion_gradient: per wiper channel, the normalised position at which its
    working edge first passes each windscreen texel (0 outside its sweep), the phase of wiperNormalizedPosition.
    Each edge point turns about the arm's axis with the clip (position x sweep; the fitted tilt moves it a
    millimetre or two along the normal, not across the pane), so a blade set off the arm's radial line clears a
    texel when the edge point at that texel's radius reaches it."""
    out = np.zeros(grid.shape[:2] + (2,), np.float32)
    for rig in rigs.values():
        channel = rig["channel"]
        if channel > 1:
            continue
        pivot, axis = np.asarray(rig["pivot"]), np.asarray(rig["axis"])
        edge = np.asarray(rig["edge"], np.float64)
        sweep = rig["sweep"]
        reference = edge.mean(0) - pivot
        reference -= axis * (reference @ axis)
        reference /= np.linalg.norm(reference)
        across = np.cross(axis, reference)

        def polar(points):
            v = points - pivot
            v = v - np.multiply.outer(v @ axis, axis)
            return np.linalg.norm(v, axis=-1), np.arctan2(v @ across, v @ reference)
        radius, angle = polar(grid)
        r_edge, a_edge = polar(edge)
        best = np.full(radius.shape, np.inf)
        for i in range(len(edge) - 1):
            r0, r1 = r_edge[i], r_edge[i + 1]
            inside = covered & (radius >= min(r0, r1)) & (radius <= max(r0, r1))
            if not inside.any():
                continue
            f = np.clip((radius - r0) / (r1 - r0), 0, 1) if abs(r1 - r0) > 1e-9 else np.zeros_like(radius)
            beta = a_edge[i] + f * np.angle(np.exp(1j * (a_edge[i + 1] - a_edge[i])))
            theta = np.angle(np.exp(1j * (angle - beta)))
            hit = inside & (theta >= 0) & (theta <= sweep)
            best = np.where(hit, np.minimum(best, theta), best)
        out[..., channel] = np.where(np.isfinite(best), best / sweep, out[..., channel])
    return out
