"""Bake a continuous upper-hemisphere visibility estimate into exterior part maps."""

from collections import defaultdict
from dataclasses import replace
from itertools import product
import os
import re

import numpy as np

from . import fh4_model, fh4_part_ao


SIGMA = .055
REACH = 4*SIGMA
OFFSETS = tuple(product((-1,0,1),repeat=3))
MIN_SIDE = 512
NEUTRAL_SHELL_STRENGTH = .22
LATTICE = .02
CORNERS = np.asarray(tuple(product((0,1),repeat=3)))


def accepts(draw):
    return (not draw.transparent and not fh4_model.glass_family(draw.target_material)
            and (draw.target_material.casefold()==fh4_model.PAINT or
                 draw.source_material.casefold() in {'body','body_2','body_3','paint','carbon_fiber'}))


def finest(draws):
    level = min(d.lod for d in draws)
    return [d for d in draws if d.lod==level]


class SkyField:
    """Area-weighted facing field shared by all panels, sampled in car coordinates."""

    def __init__(self, draws):
        points, normals, areas = [], [], []
        for d in draws:
            tri = d.positions[d.indices]
            face = np.cross(tri[:,1]-tri[:,0],tri[:,2]-tri[:,0])
            size = np.linalg.norm(face,axis=1)
            keep = size>1e-9
            n = face[keep]/size[keep,None]
            n *= np.where(np.sum(n*d.normals[d.indices[keep]].mean(1),axis=1)<0,-1,1)[:,None]
            points.append(tri[keep].mean(1))
            normals.append(n)
            areas.append(size[keep])
        p,n,a = (np.concatenate(x).astype(float) for x in (points,normals,areas))
        if not len(p):
            raise ValueError('No valid exterior faces for smooth AO')
        axes = np.argmax(np.abs(n),axis=1)
        side = axes*2+(n[np.arange(len(n)),axes]<0)
        _,ids = np.unique(np.column_stack((np.floor(p/.0125).astype(int),side)),axis=0,return_inverse=True)
        self.area = np.bincount(ids,weights=a)
        self.points = np.column_stack([np.bincount(ids,weights=a*v) for v in p.T])/self.area[:,None]
        self.normals = np.column_stack([np.bincount(ids,weights=a*v) for v in n.T])/self.area[:,None]
        low,high = p.min(0),p.max(0)
        self.centre = (high+low)/2
        self.height = low[1]+.30*(high[1]-low[1])
        self.scale = np.maximum((high-low)*.5,.1)
        self.cells = defaultdict(list)
        self.samples = {}
        for i,key in enumerate(np.floor(self.points/REACH).astype(int)):
            self.cells[tuple(key)].append(i)

    def at(self, points):
        grid = points/LATTICE
        cell = np.floor(grid).astype(int)
        fraction = grid-cell
        keys, inverse = np.unique((cell[:,None,:]+CORNERS).reshape(-1,3),axis=0,return_inverse=True)
        nodes = list(map(tuple,keys))
        missing = [node for node in nodes if node not in self.samples]
        if missing:
            self.samples.update(zip(missing,self._evaluate(np.asarray(missing)*LATTICE),strict=True))
        values = np.array([self.samples[node] for node in nodes])[inverse].reshape(-1,8)
        blend = np.where(CORNERS,fraction[:,None,:],1-fraction[:,None,:]).prod(2)
        return (values*blend).sum(1)

    def _evaluate(self, points):
        groups = defaultdict(list)
        for i,key in enumerate(np.floor(points/REACH).astype(int)):
            groups[tuple(key)].append(i)
        output = np.full(len(points),255.)
        for key,ids in groups.items():
            hits = [i for dx,dy,dz in OFFSETS for i in self.cells.get((key[0]+dx,key[1]+dy,key[2]+dz),())]
            if not hits:
                continue
            p,n,a = self.points[hits],self.normals[hits],self.area[hits]
            for rows in np.array_split(ids,(len(ids)+127)//128):
                pos = points[rows]
                local = (pos-self.centre)/self.scale
                up = np.clip((pos[:,1]-self.height)/self.scale[1],0,1)
                normal = np.column_stack((local[:,0]**5,up**3,local[:,2]**7))
                normal /= np.maximum(np.linalg.norm(normal,axis=1,keepdims=True),.005)
                delta = pos[:,None,:]-p[None,:,:]
                depth = np.einsum('nki,ni->nk',delta,normal)
                distance = np.einsum('nki,nki->nk',delta,delta)+2.5*depth**2
                # A compact, smoothly vanishing kernel avoids a discontinuity where hash cells change.
                taper = np.clip(1-distance/REACH**2,0,1)**2
                weights = taper*np.exp(-distance/(2*SIGMA**2))*a*(.05+.95*np.clip(normal@n.T,0,1))
                total = weights.sum(1)
                facing = (weights@n[:,1])/np.maximum(total,1e-12)
                value = 255*(.20+.80*np.clip((1+facing)/2,0,1))
                confidence = np.clip(total/1e-5,0,1)
                output[rows] = 255+confidence*(value-255)
        return output


def bake(field, draws, side):
    """Rasterize each part once, then pad chart edges before writing the mip chain."""
    covered,points,_,_ = fh4_part_ao.rasterise(draws,side)
    image = np.full((side,side),255.)
    if covered.any():
        image[covered] = field.at(points)
        image, _ = fh4_part_ao.dilate(image,covered,12)
    return np.rint(image).clip(0,255).astype(np.uint8)


def fill_background(image, covered):
    """Push-pull fill of every texel outside the charts from the nearest chart values, chart texels unchanged.
    With 12 texels of padding and a white background, the lower mips mixed white into small charts: light
    polygonal patches along chart borders in the showroom (owner, Cayman front fender, phase 16). The corner
    square stays white: parts left without a bake (uv2=None) sample texel (0, 0) and must read as unoccluded.
    EXPANDED_GARAGE_SMOOTH_AO_FILL=off: the padded white background."""
    if os.environ.get("EXPANDED_GARAGE_SMOOTH_AO_FILL") == "off" or not covered.any():
        return image
    levels = [(image.astype(float) * covered, covered.astype(float))]
    while levels[-1][0].shape[0] > 1:
        value, weight = levels[-1]
        h, w = value.shape
        value = value[:h // 2 * 2, :w // 2 * 2].reshape(h // 2, 2, w // 2, 2).sum((1, 3))
        weight = weight[:h // 2 * 2, :w // 2 * 2].reshape(h // 2, 2, w // 2, 2).sum((1, 3))
        levels.append((value, weight))
    value, weight = levels[-1]
    filled = value / np.maximum(weight, 1e-12)
    for value, weight in reversed(levels[:-1]):
        up = np.repeat(np.repeat(filled, 2, 0), 2, 1)
        up = np.pad(up, ((0, value.shape[0] - up.shape[0]), (0, value.shape[1] - up.shape[1])), mode="edge")
        filled = np.where(weight > 0, value / np.maximum(weight, 1e-12), up)
    out = np.where(covered, image, np.rint(filled).clip(0, 255)).astype(np.uint8)
    corner = max(1, image.shape[0] // 20)
    out[:corner, :corner] = 255
    return out


def attenuate(image, strength):
    """Reduce AO contrast without introducing a new transition on the surface."""
    return np.rint(255-strength*(255-image.astype(float))).astype(np.uint8)


def mixed_glass_shell(draws):
    return any(d.source_material.casefold()=='black_glass' for d in draws)


def borders_body_shell(component):
    return component.casefold().startswith(('bumperf','bumperr','skirt','trunk','hood'))


def parts(alias, grouped, nonstock):
    """Apply a guarded paint chart bake to fresh exterior meshes and their upgrades."""
    from . import fh4_cache, fh4

    parts = {key:[d for d in draws if accepts(d)] for key,draws in grouped.items()}
    parts = {key:draws for key,draws in parts.items() if draws and not key.casefold().startswith('glass')}
    stock = [d for key,draws in parts.items() if key.casefold() not in nonstock for d in finest(draws)]
    if not stock:
        return {},{}
    fields = []
    stock_inputs = [(d.positions,d.normals,d.indices) for d in stock]
    # The body shell stays unbaked (white) on every car: its many small charts showed light polygons in the
    # showroom close-ups (FM4 ports, owner-accepted `sky-smooth-white-body`; Cayman front fender, phase 16).
    # Panels meeting the shell (bumpers, skirts, trunk, hood) stay unbaked too, so no seam against it; the rest
    # are weakened (NEUTRAL_SHELL_STRENGTH). EXPANDED_GARAGE_SMOOTH_AO_BODY=bake: shell baked unless
    # it carries a black glass frit (the previous rule).
    neutral_shell = (os.environ.get("EXPANDED_GARAGE_SMOOTH_AO_BODY") != "bake"
                     or any(mixed_glass_shell(grouped[key]) for key in parts
                            if key.casefold().startswith('body') and key.casefold() not in nonstock))

    def shared_field():
        if not fields:
            fields.append(SkyField(stock))
        return fields[0]

    paths, payloads = {},{}
    for key in sorted(parts):
        original = grouped[key]
        # Some old body meshes combine the painted shell with glass frit that has independent UV conventions.
        # Preserve the owner-verified neutral shell treatment for such a model.
        if mixed_glass_shell(original) or (neutral_shell and (key.casefold().startswith('body')
                                                               or borders_body_shell(key))):
            continue
        draws, side = fh4_part_ao.unwrap(parts[key])
        if not side:
            continue
        draws = [replace(d,uv2=d.uv2*.80+.10) for d in draws]
        size = max(MIN_SIDE,side)
        inputs = (stock_inputs,size,[(d.lod,d.positions,d.normals,d.indices,d.uv2) for d in draws])
        image = fh4_cache.cached_array('smooth-exterior-ao',(__name__,fh4_part_ao.__name__),inputs,
                                       lambda: bake(shared_field(),draws,size))
        if not np.ptp(image):
            continue
        image = fill_background(image, fh4_part_ao.rasterise(draws, size)[0])
        if neutral_shell:
            image = attenuate(image,NEUTRAL_SHELL_STRENGTH)
        # Replace by input order; reserve the padded outer area for parts outside the paint bake.
        converted = iter(draws)
        selected = {id(d) for d in parts[key]}
        grouped[key] = [next(converted) if id(d) in selected else replace(d,uv2=None) for d in original]
        stem = re.sub(r'[^a-z0-9_]+','_',key.casefold()).strip('_')
        leaf = f'ext_{stem}_smooth_ao'
        member = fh4.AO_FOLDER+leaf+'.swatchbin'
        paths['exterior',key] = fh4.virtual(alias,member)
        payloads[member] = fh4_part_ao.texture(leaf,image)
    return paths,payloads
