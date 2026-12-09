"""GPU (Direct3D 11 compute, fh4_gpu) versions of the three ray marches behind our ambient occlusion:

- visibility(): fh4_part_ao.Occluders.visibility - cabin and exterior AO maps (per texel or surface cell, 96
  fixed hemisphere rays through the fine / coarse voxel shells and glass, then the far enclosure march);
- occlusion(): fh4_ao_volume.occlusion - the AO volume (48 rays over 6 m through the solid proxy);
- ground(): the ray loop of fh4_ao_volume.ground_occlusion - ground_AO under the car;
- field(): fh4_vertex_ao.field_at - the Gaussian surface average of AO cells at the vertices, and (receiver)
  fh4_part_ao._smooth_cells - the same average of the cells among themselves.

Each kernel walks the same rays, step distances and voxel grids as the NumPy code, in the same order, so the
results agree but for float32 rounding: a sample within ~1e-7 m of a voxel face can fall in the neighbour.
Every function returns None when no GPU device is available (fh4_gpu.device); callers then take the CPU path.
"""

import numpy as np

from . import fh4_gpu

COMMON = r"""
#define LOOKUP(grid, shape, cell, q, out) { \
    int3 _i = (int3)floor((q) / (cell)); \
    out = false; \
    if (all(_i >= 0) && all(_i < (int3)(shape))) { \
        uint _f = ((uint)_i.x * (shape).y + (uint)_i.y) * (shape).z + (uint)_i.z; \
        out = ((grid[_f >> 5] >> (_f & 31)) & 1) != 0; } }
"""

VISIBILITY = COMMON + r"""
StructuredBuffer<uint> fine : register(t0);
StructuredBuffer<uint> coarse : register(t1);
StructuredBuffer<uint> glassFine : register(t2);
StructuredBuffer<uint> glassCoarse : register(t3);
StructuredBuffer<float> points : register(t4);   // (p + n * 1.5 fine cell - low), 3 per point
StructuredBuffer<float> normals : register(t5);  // 3 per point
StructuredBuffer<float> table : register(t6);    // ray directions (3 each), then fine, coarse, far step distances
StructuredBuffer<uint> prm : register(t7);
RWStructuredBuffer<float> result : register(u0);

[numthreads(64, 1, 1)]
void visibility(uint3 thread : SV_DispatchThreadID)
{
    uint id = thread.x + prm[0];
    if (id >= prm[1]) return;
    uint rays = prm[2], nFine = prm[3], nCoarse = prm[4], nFar = prm[5];
    uint3 fineShape = uint3(prm[6], prm[7], prm[8]);
    uint3 coarseShape = uint3(prm[9], prm[10], prm[11]);
    bool glass = prm[12] != 0;
    float fineCell = asfloat(prm[13]), coarseCell = asfloat(prm[14]);
    float minCosine = asfloat(prm[15]), transmission = asfloat(prm[16]), floorShare = asfloat(prm[17]);
    float3 p = float3(points[id * 3], points[id * 3 + 1], points[id * 3 + 2]);
    float3 n = float3(normals[id * 3], normals[id * 3 + 1], normals[id * 3 + 2]);
    uint steps = rays * 3;
    float total = 0, local = 0, far = 0;
    for (uint r = 0; r < rays; r++) {
        float3 dir = float3(table[r * 3], table[r * 3 + 1], table[r * 3 + 2]);
        float w = dot(n, dir);
        if (!(w > minCosine)) continue;
        total += w;
        bool hit = false, through = false, found;
        for (uint a = 0; a < nFine && !hit; a++) {
            float3 q = p + dir * table[steps + a];
            LOOKUP(fine, fineShape, fineCell, q, found); hit = found;
            if (glass && !hit) { LOOKUP(glassFine, fineShape, fineCell, q, found); through = through || found; }
        }
        for (uint b = 0; b < nCoarse && !hit; b++) {
            float3 q = p + dir * table[steps + nFine + b];
            LOOKUP(coarse, coarseShape, coarseCell, q, found); hit = found;
            if (glass && !hit) { LOOKUP(glassCoarse, coarseShape, coarseCell, q, found); through = through || found; }
        }
        if (hit) continue;              // open 0, far open 0
        local += w * (through ? transmission : 1.0);
        bool farHit = false, farThrough = through;
        for (uint c = 0; c < nFar && !farHit; c++) {
            float3 q = p + dir * table[steps + nFine + nCoarse + c];
            LOOKUP(coarse, coarseShape, coarseCell, q, found); farHit = found;
            if (glass && !farHit) { LOOKUP(glassCoarse, coarseShape, coarseCell, q, found); farThrough = farThrough || found; }
        }
        if (!farHit) far += w * (farThrough ? transmission : 1.0);
    }
    float l = total > 0 ? local / max(total, 1e-9) : 1.0;
    float f = total > 0 ? far / max(total, 1e-9) : 1.0;
    result[thread.x] = l * (floorShare + (1 - floorShare) * f);
}
"""

MARCH = COMMON + r"""
StructuredBuffer<uint> grid : register(t0);
StructuredBuffer<float> points : register(t1);   // (p - low), 3 per point
StructuredBuffer<float> table : register(t2);    // ray directions (3 each), then step distances
StructuredBuffer<uint> prm : register(t3);
RWStructuredBuffer<float> result : register(u0);

// AO volume: hit count, bent (unoccluded) direction sum, inside.
[numthreads(64, 1, 1)]
void volume(uint3 thread : SV_DispatchThreadID)
{
    uint id = thread.x + prm[0];
    if (id >= prm[1]) return;
    uint rays = prm[2], nSteps = prm[3];
    uint3 shape = uint3(prm[4], prm[5], prm[6]);
    float cell = asfloat(prm[7]);
    float3 p = float3(points[id * 3], points[id * 3 + 1], points[id * 3 + 2]);
    bool found;
    LOOKUP(grid, shape, cell, p, found);
    float hits = 0;
    float3 bent = 0;
    for (uint r = 0; r < rays; r++) {
        float3 dir = float3(table[r * 3], table[r * 3 + 1], table[r * 3 + 2]);
        bool hit = false;
        for (uint s = 0; s < nSteps && !hit; s++) {
            LOOKUP(grid, shape, cell, p + dir * table[rays * 3 + s], hit);
        }
        if (hit) hits += 1; else bent += dir;
    }
    result[thread.x * 5] = hits;
    result[thread.x * 5 + 1] = bent.x;
    result[thread.x * 5 + 2] = bent.y;
    result[thread.x * 5 + 3] = bent.z;
    result[thread.x * 5 + 4] = found ? 1 : 0;
}

// Ground: sum over rays of hit * ray.y.
[numthreads(64, 1, 1)]
void ground(uint3 thread : SV_DispatchThreadID)
{
    uint id = thread.x + prm[0];
    if (id >= prm[1]) return;
    uint rays = prm[2], nSteps = prm[3];
    uint3 shape = uint3(prm[4], prm[5], prm[6]);
    float cell = asfloat(prm[7]);
    float3 p = float3(points[id * 3], points[id * 3 + 1], points[id * 3 + 2]);
    float sum = 0;
    for (uint r = 0; r < rays; r++) {
        float3 dir = float3(table[r * 3], table[r * 3 + 1], table[r * 3 + 2]);
        bool hit = false;
        for (uint s = 0; s < nSteps && !hit; s++) {
            LOOKUP(grid, shape, cell, p + dir * table[rays * 3 + s], hit);
        }
        if (hit) sum += dir.y;
    }
    result[thread.x] = sum;
}
"""


def _f32(array):
    return np.ascontiguousarray(np.asarray(array, np.float64).ravel(), np.float32)


def visibility(occluders, points, normals):
    """Occluders.visibility(points, normals) on the GPU, or None."""
    gpu = fh4_gpu.device()
    if gpu is None:
        return None
    from . import fh4_part_ao as ao
    i = np.arange(ao.RAYS * 2) + 0.5
    phi = np.arccos(1 - 2 * i / (ao.RAYS * 2))
    theta = np.pi * (1 + 5 ** 0.5) * i
    dirs = np.c_[np.cos(theta) * np.sin(phi), np.cos(phi), np.sin(theta) * np.sin(phi)]
    fine_steps = np.arange(2 * ao.FINE_CELL, ao.FINE_REACH, ao.FINE_CELL)
    coarse_steps = np.arange(ao.FINE_REACH, ao.REACH, ao.COARSE_CELL)
    far_steps = np.arange(ao.REACH, ao.FAR_REACH, 2 * ao.COARSE_CELL)
    points = np.asarray(points, np.float64)
    normals = np.asarray(normals, np.float64)
    if not len(points):
        return np.ones(0)
    start = points + normals * (1.5 * ao.FINE_CELL) - occluders.low
    glass = occluders.glass_fine is not None
    empty = np.zeros(1, np.uint32)
    inputs = [fh4_gpu.bits(occluders.fine), fh4_gpu.bits(occluders.coarse),
              fh4_gpu.bits(occluders.glass_fine) if glass else empty,
              fh4_gpu.bits(occluders.glass_coarse) if glass else empty,
              _f32(start), _f32(normals), _f32(np.concatenate([dirs.ravel(), fine_steps, coarse_steps, far_steps]))]
    params = [0, len(points), len(dirs), len(fine_steps), len(coarse_steps), len(far_steps),
              *map(int, occluders.fine_shape), *map(int, occluders.coarse_shape), int(glass),
              fh4_gpu.f32bits(ao.FINE_CELL), fh4_gpu.f32bits(ao.COARSE_CELL), fh4_gpu.f32bits(ao.MIN_COSINE),
              fh4_gpu.f32bits(ao.GLASS_TRANSMISSION), fh4_gpu.f32bits(ao.ENCLOSURE_FLOOR)]
    out = gpu.run(VISIBILITY, "visibility", inputs, params, len(points), 1, chunk=32768)
    return out[:, 0].astype(np.float64)


def occlusion(points, occupancy, low, cell, rays, distances):
    """fh4_ao_volume.occlusion's march on the GPU: (hit fraction, bent direction, inside), or None."""
    gpu = fh4_gpu.device()
    if gpu is None:
        return None
    points = np.asarray(points, np.float64)
    if not len(points):
        return np.zeros(0), np.zeros((0, 3)), np.zeros(0, bool)
    inputs = [fh4_gpu.bits(occupancy), _f32(points - low), _f32(np.concatenate([np.ravel(rays), distances]))]
    params = [0, len(points), len(rays), len(distances), *map(int, occupancy.shape), fh4_gpu.f32bits(cell)]
    out = gpu.run(MARCH, "volume", inputs, params, len(points), 5, chunk=65536).astype(np.float64)
    hit_fraction = out[:, 0] / len(rays)
    bent = out[:, 1:4]
    norm = np.linalg.norm(bent, axis=1, keepdims=True)
    return hit_fraction, np.where(norm > 1e-6, bent / np.maximum(norm, 1e-9), 0.0), out[:, 4] > 0.5


def ground(points, occupancy, low, cell, rays, distances):
    """sum over rays of hit * ray.y per point (fh4_ao_volume.ground_occlusion's loop), or None."""
    gpu = fh4_gpu.device()
    if gpu is None:
        return None
    points = np.asarray(points, np.float64)
    inputs = [fh4_gpu.bits(occupancy), _f32(points - low), _f32(np.concatenate([np.ravel(rays), distances]))]
    params = [0, len(points), len(rays), len(distances), *map(int, occupancy.shape), fh4_gpu.f32bits(cell)]
    return gpu.run(MARCH, "ground", inputs, params, len(points), 1, chunk=4096)[:, 0].astype(np.float64)


FIELD = r"""
StructuredBuffer<float> cellP : register(t0);    // 3 per cell, relative to the origin
StructuredBuffer<float> cellN : register(t1);
StructuredBuffer<float> cellV : register(t2);
StructuredBuffer<uint> starts : register(t3);    // first sorted cell of each bucket, one past the end last
StructuredBuffer<float> points : register(t4);
StructuredBuffer<float> pointN : register(t5);
StructuredBuffer<int> pointBucket : register(t6); // 3 per point, relative to the lowest cell bucket
StructuredBuffer<uint> prm : register(t7);
RWStructuredBuffer<float> result : register(u0);

[numthreads(64, 1, 1)]
void field(uint3 thread : SV_DispatchThreadID)
{
    uint id = thread.x + prm[0];
    if (id >= prm[1]) return;
    int3 dims = int3(prm[2], prm[3], prm[4]);
    float inv2s2 = asfloat(prm[5]), inv2d2 = asfloat(prm[6]), power = asfloat(prm[7]);
    bool receiver = prm[8] != 0;    // off-plane distance along the receiving point's normal (_smooth_cells)
    float3 p = float3(points[id * 3], points[id * 3 + 1], points[id * 3 + 2]);
    float3 pn = float3(pointN[id * 3], pointN[id * 3 + 1], pointN[id * 3 + 2]);
    int3 pb = int3(pointBucket[id * 3], pointBucket[id * 3 + 1], pointBucket[id * 3 + 2]);
    float total = 0, value = 0;
    float3 normal = 0;
    for (int dx = -1; dx <= 1; dx++)
    for (int dy = -1; dy <= 1; dy++)
    for (int dz = -1; dz <= 1; dz++) {
        int3 b = pb + int3(dx, dy, dz);
        if (any(b < 0) || any(b >= dims)) continue;
        uint bucket = ((uint)b.x * dims.y + (uint)b.y) * dims.z + (uint)b.z;
        for (uint c = starts[bucket]; c < starts[bucket + 1]; c++) {
            float3 cn = float3(cellN[c * 3], cellN[c * 3 + 1], cellN[c * 3 + 2]);
            float3 d = float3(cellP[c * 3], cellP[c * 3 + 1], cellP[c * 3 + 2]) - p;
            float dn = dot(d, receiver ? pn : cn);
            float dt2 = max(dot(d, d) - dn * dn, 0);
            float agree = power == 0 ? 1.0 : pow(saturate(dot(pn, cn)), power);
            float w = agree * exp(-dt2 * inv2s2 - dn * dn * inv2d2);
            total += w;
            value += w * cellV[c];
            normal += w * cn;
        }
    }
    bool ok = total > 1e-6;
    result[thread.x * 5] = ok ? value / total : 1.0;
    result[thread.x * 5 + 1] = ok ? normal.x : 0;
    result[thread.x * 5 + 2] = ok ? normal.y : 0;
    result[thread.x * 5 + 3] = ok ? normal.z : 0;
    result[thread.x * 5 + 4] = ok ? 1 : 0;
}
"""


def field(cells_p, cells_n, cells_v, points, point_n, sigma, depth, agree_power, receiver=False):
    """fh4_vertex_ao.field_at on the GPU: (value, unit normal, has normal), or None. Buckets are the CPU's
    floor(p / 2 sigma) in float64, so every point averages the same cells."""
    gpu = fh4_gpu.device()
    if gpu is None:
        return None
    cells_p, cells_n = np.asarray(cells_p, np.float64), np.asarray(cells_n, np.float64)
    points, point_n = np.asarray(points, np.float64), np.asarray(point_n, np.float64)
    if not len(points):
        return np.ones(0), np.zeros((0, 3)), np.zeros(0, bool)
    if not len(cells_p):
        return np.ones(len(points)), np.zeros((len(points), 3)), np.zeros(len(points), bool)
    reach = 2 * sigma
    cell_bucket = np.floor(cells_p / reach).astype(np.int64)
    low = cell_bucket.min(0)
    dims = cell_bucket.max(0) - low + 1
    flat = ((cell_bucket[:, 0] - low[0]) * dims[1] + (cell_bucket[:, 1] - low[1])) * dims[2] + (cell_bucket[:, 2] - low[2])
    order = np.argsort(flat, kind="stable")
    starts = np.searchsorted(flat[order], np.arange(int(np.prod(dims)) + 1)).astype(np.uint32)
    origin = cells_p.min(0)
    point_bucket = np.floor(points / reach).astype(np.int64) - low
    point_bucket = np.clip(point_bucket, -2, dims + 1).astype(np.int32)
    inputs = [_f32(cells_p[order] - origin), _f32(cells_n[order]), _f32(np.asarray(cells_v, np.float64)[order]), starts,
              _f32(points - origin), _f32(point_n), np.ascontiguousarray(point_bucket.ravel()).view(np.uint32)]
    params = [0, len(points), *map(int, dims), fh4_gpu.f32bits(1 / (2 * sigma * sigma)),
              fh4_gpu.f32bits(1 / (2 * depth * depth)), fh4_gpu.f32bits(agree_power), int(receiver)]
    out = gpu.run(FIELD, "field", inputs, params, len(points), 5, chunk=16384).astype(np.float64)
    normal = out[:, 1:4]
    length = np.linalg.norm(normal, axis=1, keepdims=True)
    return out[:, 0], normal / np.maximum(length, 1e-9), length[:, 0] > 1e-6
