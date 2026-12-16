"""Native FH4 thermal channel for the swept annulus of legacy brake rotors."""
from dataclasses import replace
import numpy as np


DISC = {2: "solid_001", 3: "drilled_029", 4: "slotted_031", 5: "solidcarbonceramic_001"}
MEMBERS = {i: "brakes/rotor_" + suffix + ".materialbin" for i, suffix in DISC.items()}


def thermal_faces(draws, corner, rows, subset):
    """Split parallel ring faces only. Preserve source geometry, AO, hats, edges and solid fans."""
    stock = [x["record"] for x in rows.get("List_UpgradeBrakes", ()) if x["record"].get("IsStock")]
    if len(stock) != 1 or corner not in ("LF", "RF", "LR", "RR"):
        return draws
    axle = "Front" if corner.endswith("F") else "Rear"
    target = MEMBERS.get(stock[0].get(axle + "BrakeTypeID"))
    if not target:
        return draws
    output = []
    for draw in draws:
        if draw.transparent or draw.source_material.casefold() in ("hub", "drum", "badge", "emblem"):
            output.append(draw)
            continue
        p = draw.positions
        r = np.linalg.norm(p[:, 1:], axis=1)
        outer = float(r.max())
        tri = draw.indices.reshape(-1, 3)
        rt = r[tri]
        flat = np.ptp(p[tri, 0], axis=1) < .0015
        ring = flat & (rt.min(1) >= .38 * outer) & (rt.max(1) >= .95 * outer)
        band = ring & (np.ptp(rt, axis=1) > .08 * outer)
        if not .075 < outer < .30 or band.sum() < 8:
            output.append(draw)
            continue
        inner = float(np.median(rt[band].min(1)))
        keep = ring & (rt.min(1) >= inner - .002)
        if keep.sum() < 8 or inner >= .92 * outer:
            output.append(draw)
            continue
        # Require a complete circumference rather than an isolated bracket or insert.
        yz = p[tri[keep], 1:].mean(1)
        angles = np.arctan2(yz[:, 1], yz[:, 0])
        if len(set(np.floor((angles + np.pi) * (8 / np.pi)).astype(int) % 16)) < 12:
            output.append(draw)
            continue
        other = subset(draw, ~keep)
        if other is not None:
            output.append(other)
        face = subset(draw, keep)
        # Split the polar seam so interpolation never traverses the whole glow map.
        idx = face.indices.reshape(-1, 3)
        y, z = face.positions[:, 1:].T
        u = np.mod(np.arctan2(z, y) / (2 * np.pi), 1)[idx]
        wrap = (np.ptp(u, axis=1)[:, None] > .5) & (u < .5)
        keys, inv = np.unique(idx + wrap * len(y), return_inverse=True)
        ids = keys % len(y)
        uv = np.column_stack((np.arctan2(z[ids], y[ids]) / (2 * np.pi) % 1 + (keys >= len(y)),
                              np.clip((outer - np.hypot(y[ids], z[ids])) / (outer - inner), 0, 1)))
        def pick(a):
            return None if a is None else a[ids]
        output.append(replace(face, name=face.name + "_friction", source_material=target.split("/")[-1][:-12],
                              target_material=target, positions=pick(face.positions), normals=pick(face.normals),
                              indices=inv.reshape(-1, 3).astype(idx.dtype), uv0=uv.astype(np.float32),
                              uv1=uv.astype(np.float32), uv2=pick(face.uv2), color=pick(face.color)))
    return output
