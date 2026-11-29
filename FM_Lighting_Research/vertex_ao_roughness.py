"""Spatial roughness of exterior paint AO: |dR8| per metre along LOD0 mesh edges, and mesh edge lengths.
Native: ACU_RSXTypeS_02 body_a/fenders_a/doors through its own maps. Ours: TEXCOORD2.U through the ramp.
usage (PYTHONPATH=.;FM_Lighting_Research;tools;<scratch with nsurf>): vertex_ao_roughness.py <our zip>"""

import struct
import sys
from zipfile import ZipFile

import numpy as np

import vertex_ao_probe as V
from audit_ao import ao_image
from audit_sky_artifacts import sample


def edge_stats(points, values, tri):
    e = np.unique(np.sort(np.concatenate([tri[:, [0, 1]], tri[:, [1, 2]], tri[:, [2, 0]]]), 1), axis=0)
    length = np.linalg.norm(points[e[:, 0]] - points[e[:, 1]], axis=1)
    keep = length > 1e-4
    grad = np.abs(values[e[keep, 0]] - values[e[keep, 1]]) / length[keep]
    return length[keep], grad


def report(label, lengths, grads):
    lengths, grads = np.concatenate(lengths), np.concatenate(grads)
    print(f"{label:34s} edge mm p50/p90 {np.percentile(lengths, [50, 90]).round(3) * 1000} "
          f"| dR8/m p50/p90/p99 {np.percentile(grads, [50, 90, 99]).round(0)}")


# native
z = ZipFile(r"C:\Forza_Research\game\ForzaHorizon4\media\cars\ACU_RSXTypeS_02.zip")
low = {n.lower(): n for n in z.namelist()}
from nsurf import surfaces
from fh4_carbin import Reader
refs = {}
for ref in Reader(z.read(next(n for n in z.namelist() if n.lower().endswith(".carbin")))).scene()["ao_references"]:
    if ref["path"]:
        refs.setdefault(ref["model"].lower().split("\\")[-1][:-9], ref["path"].lower().replace("\\", "/").split("acu_rsxtypes_02/", 1)[-1])
for stem in ("body_a", "fenders_a", "doorlf_a", "bumperr_a", "skirtl_a", "trunk_a"):
    member = next((n for n in low if n.endswith(f"/{stem}.modelbin") and "/exterior/" in n), None)
    if member is None or stem not in refs or refs[stem] not in low:
        print("native", stem, "missing", refs.get(stem))
        continue
    img = ao_image(z.read(low[refs[stem]]))
    L, G = [], []
    for s in surfaces(z.read(low[member])):
        if s.lod == 0 and s.uv2 is not None and "paint" in s.material:
            length, grad = edge_stats(s.positions, sample(img, s.uv2), s.indices)
            L.append(length)
            G.append(grad)
    if L:
        report(f"native ACU {stem}", L, G)

# ours
with ZipFile(sys.argv[1]) as z:
    bundle = {n.lower(): z.read(n) for n in z.namelist()}
for member in ("scene/exterior/body.modelbin", "scene/exterior/bumperra.modelbin", "scene/exterior/skirtla.modelbin",
               "scene/exterior/trunk.modelbin"):
    L, G = [], []
    for m in V.meshes(bundle[member], np.eye(4)):
        if m.lod != 0 or m.material != "body":
            continue
        _, start, stride = m.tc2
        u = np.array([struct.unpack_from("<H", bundle[member], start + int(v) * stride)[0] for v in m.vertices]) / 65535
        t = struct.unpack_from("<4f", bundle[member], m.transform_at)
        length, grad = edge_stats(m.positions, (u * t[1] + t[0]) * 256 - .5, m.indices)
        L.append(length)
        G.append(grad)
    if L:
        report(f"ours {member.split('/')[-1]}", L, G)
