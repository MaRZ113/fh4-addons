"""Read a packed car archive back and check its geometry against the body (fixes16 review A, P0).

The Saab 99 Turbo shipped glassLHL at Y -4015 m and a collision hull of X -353..174 m; the build had written it
without a check. This reads what the game reads: every Mesh of every modelbin in scene/ (all LODs, both sides),
decoded through its quantisation, and the physicsdefinition.bin point clouds, and compares them with the car's own
LOD0 core (check_archive).

usage: python -m expanded_garage.fh4_archive_guard <car.zip|directory> [...]   (exit 1 on a fault)
"""
from __future__ import annotations

import struct
import sys
from pathlib import Path
from zipfile import ZipFile

import numpy as np

from .fh4_geometry_guard import SCENE_MARGIN_M

# Over the LOD0 core a car-frame vertex may stand this far: roof aerials and tall race bodies reach 0.59 m over it
# (LEX_1_SC430_10, TOY_6_SC430_08, BMW_M1Design_81 in the fleet census); the Saab fault was 4 km.
ARCHIVE_MARGIN_M = max(SCENE_MARGIN_M, 0.75)

FORMATS = {10: "<f2", 34: "<f2", 13: "<i2", 37: "<i2", 35: "<u2"}
NORMS = {13: 32767, 37: 32767, 35: 65535}
SKIP = ("_skeleton.modelbin", "/_library/")


def mesh_positions(data):
    """[(mesh name, lod mask, (n, 3) positions of its indexed vertices)] of one modelbin."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    try:
        from fh4_modelbin_geometry import buffer_info, layout_elements, maps, mesh_info
    finally:
        sys.path.pop(0)
    items, materials, streams, indices, layouts = maps(data)
    out = []
    for blob in items:
        if blob["tag"] != "Mesh":
            continue
        m = mesh_info(data, blob, materials, indices)
        base = m["offset"]
        layout, count = struct.unpack_from("<ii", data, base + 55)
        bindings = [struct.unpack_from("<iIII", data, base + 63 + 16 * i) for i in range(count)]
        ix = np.frombuffer(data, f"<u{m['index_bytes']}", m["indices"], m["start"]).astype(np.int64) + m["base_vertex"]
        if not len(ix):
            continue
        for name, _sem, slot, fmt, element in layout_elements(data, layouts[layout]):
            if name != "POSITION":
                continue
            stream, _, stride, shift = next(b for b in bindings if b[1] == slot)
            start, _, _ = buffer_info(data, streams[stream & 0xffffffff])
            raw = np.ndarray((ix.max() + 1, 3), FORMATS[fmt], data, start + shift + element, (stride, 2))
            raw = raw[np.unique(ix)].astype(np.float64) / NORMS.get(fmt, 1)
            end = base + m["size"]
            scale, offset = np.frombuffer(data, "<f4", 3, end - 32), np.frombuffer(data, "<f4", 3, end - 16)
            out.append((m["name"], m["lod"], raw * scale + offset))
            break
    return out


def check_archive(path):
    """(faults, summary) for one car archive.

    The reference is the union of the central 90 % (5th-95th percentile box) of every car-frame LOD0 mesh: the
    body shell alone is far smaller than the bumpers and lids of prototypes (ACU_26_ARX01b_08 hooda), and a few
    runaway vertices (the Saab glass) cannot widen it. Every vertex of every LOD and the collision cloud must lie
    within ARCHIVE_MARGIN_M of it."""
    from .fh4_vehicle_systems import read_collision
    faults, extents, meshes = [], {}, []
    with ZipFile(path) as archive:
        names = archive.namelist()
        if not any(n.casefold().startswith("scene/") for n in names):
            return [], {"skipped": "no scene models"}
        for name in names:
            folded = name.casefold()
            if not folded.endswith(".modelbin") or not folded.startswith("scene/") or any(s in folded for s in SKIP):
                continue
            # Wheel and brake models sit in their hub frames: small, but not in the car frame.
            local = folded.startswith(("scene/brake/", "scene/wheel"))
            for mesh, lod, p in mesh_positions(archive.read(name)):
                meshes.append((name, mesh, lod, local, p))
        core = [np.percentile(p, [5, 95], axis=0) for _, _, lod, local, p in meshes
                if lod & 1 and not local and len(p) >= 3 and np.isfinite(p).all()]
        if not core:
            return [f"{Path(path).name}: no car-frame LOD0 vertices"], {}
        low, high = np.min([c[0] for c in core], axis=0), np.max([c[1] for c in core], axis=0)
        for name, mesh, lod, local, p in meshes:
            if not np.isfinite(p).all():
                faults.append(f"{name} {mesh} lod {lod}: nonfinite vertex")
                continue
            if local:
                if np.abs(p).max() > 1.5:
                    faults.append(f"{name} {mesh} lod {lod}: {np.abs(p).max():.3f} m from its hub")
                continue
            if (p < low - ARCHIVE_MARGIN_M).any() or (p > high + ARCHIVE_MARGIN_M).any():
                faults.append(f"{name} {mesh} lod {lod}: {np.round(p.min(0), 3).tolist()}.."
                              f"{np.round(p.max(0), 3).tolist()}")
            extents[name] = max(extents.get(name, 0.0), float(np.max(np.maximum(low - p, p - high))))
        collision = None
        if "physicsdefinition.bin" in names:
            clouds = read_collision(archive.read("physicsdefinition.bin"))[1]
            collision = np.concatenate([c for _, c in clouds]).astype(np.float64)
            if (collision < low - ARCHIVE_MARGIN_M).any() or (collision > high + ARCHIVE_MARGIN_M).any():
                faults.append(f"physicsdefinition.bin: {np.round(collision.min(0), 3).tolist()}.."
                              f"{np.round(collision.max(0), 3).tolist()} outside "
                              f"{np.round(low, 3).tolist()}..{np.round(high, 3).tolist()}")
    summary = {"reference_m": [low.tolist(), high.tolist()],
               "collision_m": None if collision is None else [collision.min(0).tolist(), collision.max(0).tolist()],
               "worst_overhang_m": max(extents.values(), default=0.0),
               "worst_member": max(extents, key=extents.get) if extents else None}
    return faults, summary


def main(argv=None):
    import json
    paths = []
    for arg in (argv if argv is not None else sys.argv[1:]):
        p = Path(arg)
        paths += sorted(p.rglob("*.zip")) if p.is_dir() else [p]
    bad = 0
    for path in paths:
        try:
            faults, summary = check_archive(path)
        except Exception as error:  # a reader failure is a fault too
            faults, summary = [f"unreadable: {error}"], {}
        bad += bool(faults)
        print(json.dumps({"archive": str(path), "faults": faults, **summary}))
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
