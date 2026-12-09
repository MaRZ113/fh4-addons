"""GPU (Direct3D 11 compute, fh4_gpu) versions of the three ray marches behind our ambient occlusion:

- visibility(): fh4_part_ao.Occluders.visibility - cabin and exterior AO maps (per texel or surface cell, 96
  fixed hemisphere rays through the fine / coarse voxel shells and glass, then the far enclosure march);
- occlusion(): fh4_ao_volume.occlusion - the AO volume (48 rays over 6 m through the solid proxy);
- ground(): the ray loop of fh4_ao_volume.ground_occlusion - ground_AO under the car.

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
