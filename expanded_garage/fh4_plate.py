"""Native licence plate and plate lamp in the FM4 car's plate recess.

FM4 cars carry no plate (the game draws none on player cars). FH4 cars draw theirs from native models
scene/Exterior/Plate/Plate{EU,US}_a.modelbin and PlateLight{EU,US}_a.modelbin: car-space geometry on library
materials only (plates/plateUK_*, plateUS_*, plate_light; the game prints the registration on the atlas MatI),
bound in the Carbin with an identity transform (FOR_FiestaST_14: body group, draw 1, LOD mask 127, category
Plate). The owner's ACU_IntegraR_01 port (car 3477) shows one with a lit plate lamp; ours had none.

The recess is found on the rear of the stock exterior: the rearmost rear-facing surface is rasterised into a
5 mm depth map and plate-sized rectangles centred on the car's axis are fitted with a plane. A matching source
lamp guides the choice of recess (EU 520x110 mm or US 305x152 mm). The donor models are moved there by shifting
each mesh's quantisation centre and the boxes (vertex data and normals stay byte for byte), so the light rig
role `plate` (fh4-light-rig-v1.json, `^platelight`) places the plate lamp light inside the moved lamp model.
"""

import os
import struct
from pathlib import Path
from zipfile import ZipFile

import numpy as np

STEP = 0.005
GRID_X, GRID_Y = (-0.6, 0.6), (0.0, 1.5)
SIZES = {"EU": (0.52, 0.11), "US": (0.305, 0.152)}
# Share of its plate's height a rank-1 recess must have. EU plates are thin (0.11 m): at 0.8 a bumper strip of EU
# width passed, and the HON_CivicSi_99 strip (0.095 m, 4 mm step) beat the boot niche above it (0.19 m, 30 mm) on
# rms (owner, 2026-12-13). US niches stay at 0.8: most hold their 0.152 m plate in 0.13-0.14 m (LAM_Gallardo_05,
# FER_F430_04). EXPANDED_GARAGE_PLATE_RECESS_HEIGHT=0.8: 0.8 for both.
# A pocket this deep holds its plate at 0.8 of the height (AST_V12Vantage_10 bumper: 0.10 m, 29 mm deep).
DEEP_RECESS_M = 0.02
RECESS_HEIGHT_SHARE = {"EU": float(os.environ.get("EXPANDED_GARAGE_PLATE_RECESS_HEIGHT", "0.9")), "US": 0.8}
DONORS = {"EU": ("FOR_FiestaST_14", "PlateEU_a", "PlateLightEU_a"),
          "US": ("ACU_IntegraR_01", "PlateUS_a", "PlatelightUS_a")}
FOLDER = "scene/Exterior/Plate/"
MAX_RMS_M = 0.006      # flatness of an accepted recess
REAR_DEPTH_M = 0.6     # the tail section searched, from the rearmost point
RING = 6               # cells (3 cm) of surrounding body compared with the recess
MIN_RECESS_M = 0.004   # a recessed candidate beats any flat one
PROBE = (0.20, 0.07)   # smaller than any plate
PLANE_TOLERANCE_M = 0.003
PLANE_TOLERANCES_M = (0.003, 0.002, 0.0015, 0.001)
# 0.27: the square-plate pad of BMW_Z4sDrive28i_12 (0.275 x 0.17 m, 10 mm deep, in the dark bumper cavity) is the
# niche of the native sDrive35is; at 0.28 the plate went on the boot lid at the badge (owner, 2026-12-08).
PLATE_WIDTH, PLATE_HEIGHT = (0.27, 0.70), (0.09, 0.24)
HOLDS_PLATE = (0.33, 0.13)
# A recess as wide as the 520 mm EU plate (1 cm play) takes it, narrower ones the 305 mm US plate. At 0.48 the
# FER_512TR_HZN_91 0.50 m niche took the EU plate and it overhung (owner, 2026-12-10).
EU_MIN_WIDTH = 0.505
MAX_RECESS_M = 0.08    # deeper "recesses" are the rear deck seen past the bumper (BEN_Continental_04: 0.40 m)
EDGE_CELLS = 2         # the step at a recess is measured this many cells (1 cm) outside its own outline
MAX_SLOPE = 0.6        # dz/dy of an accepted recess (about 31 degrees from vertical)
MAX_PLATE_LAMP_GAP = 0.12  # from the top edge of the recess to the lens
MIN_PLATE_Y = 0.18     # plate centre height (m); lower is the diffuser or the exhaust bay
FRAMED = 0.9           # a framed pad stays under this share of the size limits; a panel reaching it was cut by them
# A framed pad may stand at most this far proud of the body around it (FER_360_99 pad: 3.3 mm at its outline).
PROUD_M = 0.004
STANDOFF_M = 0.004     # plate centre in front of the recess plane
# dz/dy of the donor plate faces (plane fit of the LODS0 base mesh: Fiesta normal 0, 0.319, -0.948; ACU 0, 0.091, -0.996)
DONOR_SLOPE = {"EU": 0.336, "US": 0.091}
BBOX = 0x42426F78


def depth_map(triangles):
    """Rearmost z per 5 mm (x, y) cell of rear-facing triangles (n, 3, 3)."""
    xs = np.arange(*GRID_X, STEP)
    ys = np.arange(*GRID_Y, STEP)
    depth = np.full((len(ys), len(xs)), np.inf)
    for a, b, c in triangles:
        low, high = np.minimum(np.minimum(a, b), c), np.maximum(np.maximum(a, b), c)
        i0, i1 = np.searchsorted(xs, [low[0], high[0]])
        j0, j1 = np.searchsorted(ys, [low[1], high[1]])
        if i1 <= i0 or j1 <= j0:
            continue
        gx, gy = np.meshgrid(xs[i0:i1], ys[j0:j1])
        v0, v1 = b[:2] - a[:2], c[:2] - a[:2]
        den = v0[0] * v1[1] - v1[0] * v0[1]
        if abs(den) < 1e-12:
            continue
        px, py = gx - a[0], gy - a[1]
        u = (px * v1[1] - v1[0] * py) / den
        v = (v0[0] * py - px * v0[1]) / den
        inside = (u >= 0) & (v >= 0) & (u + v <= 1)
        z = a[2] + u * (b[2] - a[2]) + v * (c[2] - a[2])
        cell = depth[j0:j1, i0:i1]
        cell[inside] = np.minimum(cell[inside], z[inside])
    return xs, ys, depth


def grow_once(mask):
    """`mask` grown by one cell (4-connected)."""
    out = mask.copy()
    out[1:] |= mask[:-1]
    out[:-1] |= mask[1:]
    out[:, 1:] |= mask[:, :-1]
    out[:, :-1] |= mask[:, 1:]
    return out


def grow(mask, seed):
    """Cells of `mask` 4-connected to the `seed` cells."""
    region = seed & mask
    while True:
        grown = region.copy()
        grown[1:] |= region[:-1]
        grown[:-1] |= region[1:]
        grown[:, 1:] |= region[:, :-1]
        grown[:, :-1] |= region[:, 1:]
        grown &= mask
        if (grown == region).all():
            return region
        region = grown


def rear_plate_lamps(draws, rear_z):
    """Centred clear units aimed down, close to the tail and small enough to light a plate."""
    lamps = []
    for draw in draws:
        if draw.source_material.casefold() != "detail_glass_clear":
            continue
        points = draw.positions
        width, height, depth = np.ptp(points, axis=0)
        centre = (points.min(axis=0) + points.max(axis=0)) / 2
        if (0.02 <= width <= 0.24 and height <= 0.04 and depth <= 0.06
                and abs(centre[0]) <= 0.12 and centre[2] <= rear_z + 0.25
                and draw.normals[:, 1].mean() < -0.30):
            lamps.append(centre)
    return lamps


def boxed_recess(xs, ys, depth):
    """Check the side walls and upper lip explicitly when the bumper won on smoothness."""
    best = None
    for kind, (width, height) in SIZES.items():
        half = width / 2
        core = np.abs(xs) < half - .015
        # A short US pocket below a chrome bumper can have a rolled bottom edge.
        for y in ys[(ys >= MIN_PLATE_Y) & (ys < .85)]:
            middle = np.abs(ys - y - (.023 if kind == 'US' else 0)) <= height * (.23 if kind == 'US' else .30)
            panel = depth[middle][:, core]
            if not np.isfinite(panel).all():
                continue
            line = np.median(panel, axis=1)
            slope, z = np.polyfit(ys[middle] - y, line, 1)
            if abs(slope) > MAX_SLOPE or np.max(np.abs(line - z - slope * (ys[middle]-y))) > .006:
                continue
            # A smooth bumper is not a recess. Both shoulders must project beyond the inner surface.
            col = np.median(panel, axis=0)
            if np.ptp(col) > .022:
                continue
            steps = []
            for side in (1, -1):
                band = (side * xs >= half) & (side * xs < half + .07)
                wall = np.median(depth[middle][:, band], axis=0)
                steps.append(np.median(col) - np.min(wall) if len(wall) else 0)
            if min(steps) < .007 or max(steps) > .085:
                continue
            top = (ys - y >= height*.46) & (ys - y <= height*.84)
            if not top.any():
                continue
            lip = z + slope*(ys[top]-y) - np.median(depth[top][:, core], axis=1)
            if not .018 < lip.max() < .115:
                continue
            # Require the donor footprint to clear the lip and the lower bumper.
            full = np.abs(ys-y) < height*.5
            gap = z + slope*(ys[full]-y)[:,None] - depth[full][:,core]
            if gap.max() > .010:
                continue
            score = (kind == "US", abs(float(ys[top][np.argmax(lip)] - y - height*.63)), -min(steps))
            if best is None or score < best[0]:
                best = (score, dict(kind=kind, centre=(0.,float(y),float(z)), slope=float(slope),
                                    rms=float(np.std(line - slope*(ys[middle]-y))), size_m=(width,height),
                                    recess_depth_m=float(min(steps))))
    return best[1] if best else None


def search_recess(draws, curved):
    """{'kind', 'centre' (x, y, z), 'slope' dz/dy, 'rms', 'size_m', 'recess_depth_m'} of the plate recess, or None.

    A probe smaller than any plate slides up the car's axis; each flat probe position is grown into the
    connected surface within 3 mm of its plane, and that region (its box) is the candidate recess, compared
    with the body in a 3 cm ring around it. A fitted region under a source plate lamp wins, followed by a
    recessed candidate of plate size (flattest first), then the largest flat panel that holds a plate."""
    triangles = []
    for d in draws:
        # Grille meshes are see-through for the probe: opaque since fix03 (FM4 grille1/2 tile colour), the
        # LAM_Gallardo_05 centre mesh the plate sits on became a surface and the plate went up (owner, fix03).
        if d.transparent or d.source_material.casefold().startswith(("grille1", "grille2")):
            continue
        t = d.positions[d.indices].astype(np.float64)
        n = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
        n /= np.linalg.norm(n, axis=1, keepdims=True) + 1e-12
        triangles.append(t[n[:, 2] < -0.3])
    if not triangles:
        return None
    triangles = np.concatenate(triangles)
    if not len(triangles):
        return None
    rear_z = triangles[:, :, 2].min()
    lamps = rear_plate_lamps(draws, rear_z)
    # Only the tail of the car: rear-facing surfaces further forward (the inside of the front bumper) would
    # fill cells the rear leaves open.
    rear = triangles[:, :, 2].mean(axis=1) < rear_z + REAR_DEPTH_M
    xs, ys, depth = depth_map(triangles[rear])
    finite = np.isfinite(depth)
    gy, gx = np.mgrid[0:depth.shape[0], 0:depth.shape[1]]
    centre_column = int(np.searchsorted(xs, 0.0))
    half, rows = int(PROBE[0] / 2 / STEP), int(PROBE[1] / STEP)
    best, framed, seen = None, None, set()
    debug = [] if os.environ.get("EXPANDED_GARAGE_PLATE_DEBUG") else None
    for j in range(0, len(ys) - rows, 2):
        patch = depth[j:j + rows, centre_column - half:centre_column + half]
        if not np.isfinite(patch).all():
            continue
        # The surface of the probe: a plane, bent across the car (x^2). A plane split a curved bumper niche:
        # FIA_Coupe_00 measured 0.29 m and took the US plate, FER_612_05's niche lost to the boot (owner,
        # 2026-12-10). find_recess runs it only where the flat search finds no recess.
        bx = (gx - centre_column) * STEP
        by = gy * STEP
        bent = curved
        window = (slice(j, j + rows), slice(centre_column - half, centre_column + half))
        columns = [bx[window].ravel(), by[window].ravel(), np.ones(patch.size)]
        if bent:
            columns.insert(1, bx[window].ravel() ** 2)
        basis = np.column_stack(columns)
        coef, *_ = np.linalg.lstsq(basis, patch.ravel(), rcond=None)
        if np.sqrt(np.mean((patch.ravel() - basis @ coef) ** 2)) > PLANE_TOLERANCE_M / 2:
            continue
        if bent:
            plane = coef[0] * bx + coef[1] * bx ** 2 + coef[2] * by + coef[3]
            slope_m = float(coef[2])
        else:
            plane = coef[0] * bx + coef[1] * by + coef[2]
            slope_m = float(coef[1])
        seed = np.zeros_like(finite)
        seed[j:j + rows, centre_column - half:centre_column + half] = True
        # Tighten the tolerance until the region is plate-sized: a shallow recess pressed into a flat panel
        # (SX4 tailgate: the trapezoid under the chrome strip) runs into the panel at 3 mm.
        for tolerance in PLANE_TOLERANCES_M:
            region = grow(finite & (np.abs(depth - plane) < tolerance), seed)
            rr, cc = np.nonzero(region)
            box = (rr.min(), rr.max() + 1, cc.min(), cc.max() + 1)
            width, height = (box[3] - box[2]) * STEP, (box[1] - box[0]) * STEP
            if width <= PLATE_WIDTH[1] and height <= PLATE_HEIGHT[1]:
                break
        if box in seen:
            continue
        seen.add(box)
        flat = region
        ring = np.zeros_like(flat)
        ring[max(box[0] - RING, 0):box[1] + RING, max(box[2] - RING, 0):box[3] + RING] = True
        ring[box[0]:box[1], box[2]:box[3]] = False
        ring &= finite
        sunk = float(np.median(depth[region]) - np.median(depth[ring])) if ring.any() else 0.0
        if curved:
            # The step at the recess's own outline against its surface: on a curved bumper the ring's median lies
            # forward of a real niche (FER_612_05: -4.9 mm) and the boot panel won.
            edge = region.copy()
            for _ in range(EDGE_CELLS):
                edge = grow_once(edge)
            edge &= ~region & finite
            sunk = float(np.median(plane[edge] - depth[edge])) if edge.any() else 0.0
        residual = depth[region] - plane[region]
        rms = float(np.sqrt(np.mean(residual ** 2)))
        slope = slope_m
        plate_sized = PLATE_WIDTH[0] <= width <= PLATE_WIDTH[1] and PLATE_HEIGHT[0] <= height <= PLATE_HEIGHT[1]
        if abs(slope) > MAX_SLOPE:
            continue
        if os.environ.get("EXPANDED_GARAGE_PLATE_RANK") != "panel" and (
                GRID_Y[0] + (box[0] + box[1]) / 2 * STEP < MIN_PLATE_Y):
            # The exhaust bay between the tail pipes (LAM_Murcielago_05: 0.11 m up) or the diffuser is no plate
            # recess; the plate sat in the exhaust (owner, 2026-12-08). Deep recesses stay (ALF_8CSpider_10: 49 mm).
            continue
        centre_row, centre_col = (box[0] + box[1]) / 2, (box[2] + box[3]) / 2
        y = float(GRID_Y[0] + centre_row * STEP)
        z = float(plane[int(round(centre_row - 0.5)), int(round(centre_col - 0.5))])
        kind = "EU" if width >= EU_MIN_WIDTH else "US"
        candidate = {"kind": kind, "centre": (0.0, y, z), "slope": slope, "rms": rms,
                     "size_m": (width, height), "recess_depth_m": sunk}
        holds = width >= HOLDS_PLATE[0] and height >= HOLDS_PLATE[1]
        plate_width, plate_height = SIZES[kind]
        if (plate_sized and width >= plate_width and height / np.hypot(1.0, DONOR_SLOPE[kind]) >= plate_height
                and any(abs(lx) <= width / 2 and 0 <= ly - (y + height / 2) <= MAX_PLATE_LAMP_GAP
                        and -0.10 <= lz - z <= 0.015 for lx, ly, lz in lamps)):
            rank = (0, rms)
            candidate["source_plate_lamp"] = True
        elif (plate_sized and MIN_RECESS_M < sunk <= MAX_RECESS_M
              and height / np.hypot(1.0, DONOR_SLOPE[kind]) >= (RECESS_HEIGHT_SHARE[kind] if sunk < DEEP_RECESS_M else 0.8) * SIZES[kind][1]):
            # A recess holds the plate it gets: the BEN_Continental_04 deck strip under the rear window (0.09 m
            # tall, 7 mm step) took a US plate into the body (owner, 2026-12-10).
            rank = (1, rms)
        elif holds:
            # No recess (SX4: the plate panel between the tail lamps is one flat pressing): the largest flat
            # panel on the axis that holds a plate.
            rank = (3, -width * height)
            if (plate_sized and width < FRAMED * PLATE_WIDTH[1] and height < FRAMED * PLATE_HEIGHT[1]
                    and sunk > -(PROUD_M if curved else 0.002)
                    and (framed is None or ((round(y, 2), rms) if curved else (rms,)) < framed[0][1:])):
                # The lowest pad first (in 1 cm rows), then the flattest: the bumper pad, not a boot-lid panel
                # (FER_360_99 0.32 m against 0.54 m, BEN_Continental_04, BMW_M135i_13; owner, 2026-12-10).
                framed = ((2, round(y, 2), rms) if curved else (2, rms), candidate)
        else:
            if debug is not None:
                debug.append(((9, rms), box, candidate))
            continue
        if best is None or rank < best[0]:
            best = (rank, candidate)
        if debug is not None:
            debug.append((rank, box, candidate))
    if debug is not None:
        np.save(Path(os.environ["EXPANDED_GARAGE_PLATE_DEBUG"]) / f"plate_{os.getpid()}_{len(triangles)}.npy",
                np.array({"xs": xs, "ys": ys, "depth": depth, "lamps": lamps, "candidates": debug,
                          "best": best}, dtype=object), allow_pickle=True)
    if (best and best[0][0] == 3 and framed and os.environ.get("EXPANDED_GARAGE_PLATE_RANK") != "panel"
            and (best[1]["size_m"][0] >= FRAMED * PLATE_WIDTH[1] or best[1]["size_m"][1] >= FRAMED * PLATE_HEIGHT[1])):
        # The largest flat panel was cut by the size limits (BMW_M135i_13: the tailgate, 0.69 x 0.24 m): the
        # flattest plate-sized flat that ends on its own on every side and is not proud of the body wins, the
        # bumper plate pad (0.33 x 0.15 m; owner, 2026-12-08).
        best = framed
    if curved and (not best or best[0][0] >= 2):
        pocket = boxed_recess(xs, ys, depth)
        if pocket is not None:
            return ((1, pocket["rms"]), pocket)
    return best


def find_recess(draws):
    """{'kind', 'centre', 'slope', 'rms', 'size_m', 'recess_depth_m'} of the plate recess, or None (search_recess).

    The flat-plane search with the ring step first (fleet placements since fix04). Only where it finds no
    measured recess, a second search fits a surface bent across the car and measures the step at the recess's
    own outline: BUG_Veyron_09 (0.35 x 0.18 m, 50 mm deep) and FER_360_99 had no plate (owner, 2026-12-10).
    Run for every car, that search moved 232 of 473 plates (fix14 census). EXPANDED_GARAGE_PLATE_FALLBACK=off."""
    first = search_recess(draws, False)
    if os.environ.get("EXPANDED_GARAGE_PLATE_FALLBACK") != "off" and (first is None or first[0][0] >= 2):
        second = search_recess(draws, True)
        if second and (first is None or second[0][0] < first[0][0]):
            first = second
    return first[1] if first else None


def _blobs(data):
    _, _, _, _, header, total, count = struct.unpack_from("<IBBHIII", data)
    for index in range(count):
        tag, _, _, fields, metadata, offset, size, _ = struct.unpack_from("<IBBHIIII", data, 20 + index * 24)
        yield tag.to_bytes(4, "big").decode("ascii", "replace"), fields, metadata, offset, size


def _box_offset(data, fields, metadata):
    for meta in range(metadata, metadata + fields * 8, 8):
        kind, _, relative = struct.unpack_from("<IHH", data, meta)
        if kind == BBOX:
            return meta + relative
    return None


def translate(data, delta, *, model_box=True):
    """The Modelbin moved by `delta` (m): mesh quantisation centres and every BBox shift; streams untouched.
    `model_box=False` keeps the Modl box (a rebind into a bone frame, not a move)."""
    out = bytearray(data)
    delta = np.asarray(delta, dtype=np.float64)
    for tag, fields, metadata, offset, size in _blobs(data):
        box = _box_offset(data, fields, metadata)
        if box is not None and (tag == "Mesh" or tag == "Modl" and model_box):
            values = np.array(struct.unpack_from("<6f", data, box)) + np.tile(delta, 2)
            struct.pack_into("<6f", out, box, *values)
        if tag == "Mesh":
            at = offset + size - 112 + 24 * 4   # centre: floats 24-26 of the trailing 28 (scale, 1, centre, 0)
            centre = np.array(struct.unpack_from("<3f", data, at)) + delta
            struct.pack_into("<3f", out, at, *centre)
    return bytes(out)


def base_centre(data):
    """Centre of the plate itself: the box of the densest LODS0 mesh (the plate body), decoded from the shared
    position stream (int16 xyz / 32767 * mesh scale + mesh centre). The Modl box also holds the shadow card,
    which reaches above the plate (ACU: plate 0.195-0.347 m, box to 0.359) and put the plate low (owner)."""
    from .fh4 import previous_readers
    _, geometry = previous_readers()
    items = list(geometry.blobs(data))
    stream = next(b for b in items if b["tag"] == "VerB" and b["id"] in (None, 0xFFFFFFFF))
    start, _, _ = geometry.buffer_info(data, stream)
    best = None
    for b in items:
        if b["tag"] != "Mesh" or "LODS0" not in b["name"]:
            continue
        at = b["offset"]
        count, offset = struct.unpack_from("<I", data, at + 51)[0], struct.unpack_from("<I", data, at + 75)[0]
        trailer = struct.unpack_from("<28f", data, at + b["size"] - 112)
        raw = np.frombuffer(data, "<i2", count * 4, start + offset).reshape(-1, 4)[:, :3]
        points = raw / 32767 * np.array(trailer[20:23]) + np.array(trailer[24:27])
        if best is None or len(points) > len(best):
            best = points
    if best is None:
        raise ValueError("Plate model without an LODS0 mesh")
    return (best.min(axis=0) + best.max(axis=0)) / 2


def plate_models(cars_folder, draws, *, require_recess=False):
    """({archive member: bytes}, receipt); no members when no recess or donor is found."""
    if os.environ.get("EXPANDED_GARAGE_PLATE") == "off":
        return {}, {"generated": False, "reason": "EXPANDED_GARAGE_PLATE=off"}
    recess = find_recess(draws)
    if recess is None:
        return {}, {"generated": False, "reason": "no flat plate-sized recess on the rear"}
    if require_recess and not (recess["recess_depth_m"] > MIN_RECESS_M or recess.get("source_plate_lamp")):
        return {}, {"generated": False, "reason": "no measured recess or associated plate lamp"}
    car, plate, lamp = DONORS[recess["kind"]]
    archive = Path(cars_folder) / f"{car}.zip"
    if not archive.is_file():
        return {}, {"generated": False, "reason": f"donor archive {archive.name} missing"}
    with ZipFile(archive) as donor:
        names = {n.casefold(): n for n in donor.namelist()}
        sources = {stem: donor.read(names[(FOLDER + stem + ".modelbin").casefold()]) for stem in (plate, lamp)}
    slope = recess["slope"]
    normal = np.array([0.0, slope, -1.0]) / np.hypot(1.0, slope)
    # Only translated: a recess tilted unlike the donor plate would bury one edge, so stand off by half the
    # plate height times the tilt difference as well.
    tilt = abs(np.arctan(slope) - np.arctan(DONOR_SLOPE[recess["kind"]]))
    target = np.asarray(recess["centre"]) + normal * (STANDOFF_M + np.sin(tilt) * SIZES[recess["kind"]][1] / 2)
    # Diagnostic plate drop (review A, AST_DB9_05 sits high in its recess): EXPANDED_GARAGE_PLATE_DROP_M.
    target = target - np.array([0.0, float(os.environ.get("EXPANDED_GARAGE_PLATE_DROP_M", "0")), 0.0])
    delta = target - base_centre(sources[plate])
    payloads = {FOLDER + stem + ".modelbin": translate(data, delta) for stem, data in sources.items()}
    receipt = {"generated": True, "donor": car, "kind": recess["kind"], "recess_centre_m": recess["centre"],
               "recess_slope": slope, "flatness_rms_m": recess["rms"], "shift_m": delta.tolist(),
               "models": sorted(payloads)}
    # Opt-in (=on): measured along Z the donor lamp stands 5-45 mm off a panel on most cars (ACU_NSX_97 32 mm,
    # CHE_CorvetteGS_10 26 mm) that the owner did not report, so the seat is a per-car trial until checked in game.
    if os.environ.get("EXPANDED_GARAGE_PLATE_LAMP_SEAT") == "on":
        seat = lamp_seat(payloads[FOLDER + lamp + ".modelbin"], draws)
        receipt["lamp_seat"] = seat
        if seat.get("shift_z_m"):
            payloads[FOLDER + lamp + ".modelbin"] = translate(sources[lamp], delta + np.array([0, 0, seat["shift_z_m"]]))
    if recess.get("source_plate_lamp"):
        receipt["source_plate_lamp"] = True
    return payloads, receipt


LAMP_SEAT_MAX_M = 0.04     # the farthest a plate lamp moves onto the panel above the plate
LAMP_SEAT_CLEAR_M = 0.001


def lamp_seat(lamp_data, draws):
    """{"shift_z_m": dz, ...}: how far the donor plate lamp moves along the car (Z) so the top of its housing meets
    the panel it hangs from. The lamp moved with the plate by one delta and stood off its panel: AUD_TT_04
    PlateLightEU_a 25-29 mm behind the trunk lip (owner, review A). Measured from the housing's top band along Z to
    the stock surfaces; no move when they disagree or the panel is farther than LAMP_SEAT_MAX_M."""
    from .fh4_archive_guard import mesh_positions
    points = np.concatenate([p for _, lod, p in mesh_positions(lamp_data) if lod & 1 and len(p)])
    top = points[points[:, 1] > points[:, 1].max() - 0.001]
    triangles = np.concatenate([d.positions[d.indices].astype(np.float64) for d in draws if len(d.indices)])
    a, b, c = triangles[:, 0], triangles[:, 1], triangles[:, 2]
    e, f = b - a, c - a
    n = np.cross(e, f)
    good = np.abs(n[:, 2]) > 1e-11
    gaps = []
    for v in top:
        u = np.cross(v - a, f)[:, 2] / np.where(good, n[:, 2], 1)
        w = np.cross(e, v - a)[:, 2] / np.where(good, n[:, 2], 1)
        take = good & (u >= -1e-6) & (w >= -1e-6) & (u + w <= 1 + 1e-6)
        off = (a + e * u[:, None] + f * w[:, None] - v)[take, 2]
        if len(off):
            gaps.append(float(off[np.argmin(np.abs(off))]))
    if len(gaps) < max(3, len(top) // 2):
        return {"reason": "no panel along the car over the lamp top", "samples": len(gaps)}
    gaps = np.asarray(gaps)
    median = float(np.median(gaps))
    if np.ptp(gaps) > 0.02 or abs(median) > LAMP_SEAT_MAX_M or median <= LAMP_SEAT_CLEAR_M:
        return {"reason": "panel gap out of range or inconsistent", "gap_m": [float(gaps.min()), median, float(gaps.max())]}
    return {"shift_z_m": median - LAMP_SEAT_CLEAR_M, "gap_m": [float(gaps.min()), median, float(gaps.max())]}


def plate_draws(grouped_exterior, nonstock):
    """Finest-LOD stock body surfaces and clear detail lenses for the rear plate search."""
    out = []
    for component, draws in grouped_exterior.items():
        name = component.casefold()
        if name in nonstock or name.startswith(("wheel", "glass", "exhaust", "undercarriage")):
            continue
        finest = min(d.lod for d in draws)
        out += [d for d in draws if d.lod == finest and
                (not d.transparent or d.source_material.casefold() == "detail_glass_clear")]
    return out
