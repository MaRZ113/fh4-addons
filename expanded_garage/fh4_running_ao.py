"""Fallback wheel-well AO profile for generated wheels and brake assemblies."""

from dataclasses import replace

import numpy as np

from . import fh4, fh4_part_ao


SIZE = 128
LOW, HIGH = 4, SIZE-5
LABELS = {'wheel':{'rim','outer_rim','inner_rim'}, 'rotor':{'misc','rotor','brake','hub','metal'},
          'caliper':{'misc','caliper','front','metal'}}


def smooth(values, low, high):
    t = np.clip((values-low)/(high-low),0,1)
    return t*t*(3-2*t)


def image_for(kind):
    pixel = np.arange(SIZE)+.5
    axis = np.clip((pixel-LOW)/(HIGH-LOW),0,1)
    u,v = np.meshgrid(axis,axis)
    if kind=='wheel':
        inner = pixel[:,None]>=SIZE/2
        v = np.clip((pixel[:,None]-np.where(inner,68,4))/56,0,1)
        face = 54+71*(1-smooth(u,.20,.75))
        value = (26+v*(face-26))*(1-.45*smooth(u,.68,1))
        value = np.where(inner,13+20*(1-smooth(u,.05,.6))*v,value)
    elif kind=='rotor':
        value = 31+v*(66-17*smooth(u,.35,.8))
    elif kind=='caliper':
        value = 30+52*v
    else:
        raise ValueError(kind)
    image = np.rint(value).astype('u1')
    image[:2,:2] = 255
    return image


def coordinates(kind, material, positions, normals):
    outward = np.clip((1-normals[:,0])/2,0,1)
    if kind=='wheel':
        u = np.clip(positions[:,0]/.11,0,1)
        v = ((68 if material=='inner_rim' else 4)+56*outward)/SIZE
    else:
        u = np.clip(np.hypot(positions[:,1],positions[:,2])/.17,0,1)
        v = (LOW+(HIGH-LOW)*outward)/SIZE
    return np.column_stack(((LOW+(HIGH-LOW)*u)/SIZE,v))


def part(alias, key, kind, draws, payloads):
    """Fill only unbound generated geometry; exclude blur meshes, tyres, and decals."""
    if any(d.uv2 is not None for d in draws):
        return draws,''
    selected = [d.source_material.casefold() in LABELS[kind] and not d.transparent
                and not d.name.casefold().startswith('blur') for d in draws]
    if not any(selected):
        return draws,''
    mapped = [replace(d,uv2=coordinates(kind,d.source_material.casefold(),d.positions,d.normals)) if use else d
              for d,use in zip(draws,selected,strict=True)]
    leaf = f'running_{key.casefold()}_ao'
    member = fh4.AO_FOLDER+leaf+'.swatchbin'
    payloads[member] = fh4_part_ao.texture(leaf,image_for(kind))
    return mapped,fh4.virtual(alias,member)
