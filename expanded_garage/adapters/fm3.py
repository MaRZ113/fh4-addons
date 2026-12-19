"""FM3 adapter (was FM3_Cayman_Pilot/compile_cayman.py): steering hardpoint and steering envelope from the source
cockpit, roof-bounded chase box, borrowed dash screens, the FM3 three-pose speed-needle fit, the shared FM3 dash
media, and wingUp left out of the scene (it stays in the IR: render.retained_in_ir_only).

Explicit inputs: `dash_media` (the shared FM3 dash fonts folder staged by stage_dash) and `audio_donor`. Only
`native` (the converter's own donor choice) is supported: the pilot's Cayman GTS override no longer matches
fh4_audio.donor's signature and no current build used it (every fleet05 FM3 build ran FM3_AUDIO_DONOR=native or
empty). Environment knobs kept from the pilot: FM3_CHASE, FM3_ROOF_BOX, FM3_BORROWED_DASH."""

import os
from pathlib import Path

import numpy as np

from .. import fh4_digital_dash
from .. import fh4_motion
from ..fh4 import load_draws
from ..fh4_db_compiler import Source
from ..fh4_dynamics import NativeDynamicsCompiler
from ..fh4_motion import rim_center, steering_rotation
from ..fh4_native_defaults import NativeDefaults
from ..fh4_scene_contract import NativeCarSceneContract
from ..vehicle_ir import provenance, write_json

def steering_row(source):
    model, = [m for m in source.ir['sections']['geometry']['data']['models'] if m['role'] == 'cockpit']
    draws = [d for label, d in load_draws(source.root, model, source_game='fm3') if label == 'steering_wheel']
    finest = min(d.lod for d in draws)
    points = np.concatenate([d.positions for d in draws if d.lod == finest])
    mid = (points.min(0) + points.max(0)) * 0.5
    _, axis = steering_rotation(draws, mid)
    pivot = rim_center(draws, mid, axis)
    record = {'Ordinal': source.id, 'PartId': 9, **dict(zip(('PartPosX', 'PartPosY', 'PartPosZ'), pivot, strict=True))}
    source_digest = model['source_carbin']['asset']
    write_json(source.root.parent / 'steering-evidence.json', {'row': record, 'axis': axis, 'original_carbin': source_digest,
        'method': 'Source cockpit steering rim plane and outer rim circle fit'})
    return {'record': record, 'provenance': provenance(source_digest, 'cockpit/steering_wheel', 'm',
                                                        'fit rim centre in FM3 steering wheel geometry')}


def supply_steering(native):
    cached = {}
    def records(source, table, key, value):
        result = native(source, table, key, value)
        if ((table, key) != ('CarPartPositions', 'Ordinal') or source.ir['vehicle']['source_game'] != 'fm3'
                or value != source.ir['vehicle']['source_id']):
            return result
        if any(r['record']['PartId'] == 9 for r in result):
            raise ValueError('FM3 source unexpectedly has a slot 9 steering hardpoint')
        if source.root not in cached:
            cached[source.root] = steering_row(source)
        return [*result, cached[source.root]]
    return records


def align_steering(native):
    def analyze(compiler, source):
        result = native(compiler, source)
        if source.ir['vehicle']['source_game'] != 'fm3':
            return result
        defaults = NativeDefaults(compiler.db)
        steering = result['steering_target_fields']
        car, changes = defaults.complete('Data_Car', 'Id', steering)
        reconciled = {field: car[field] for field in steering}
        spring, _ = defaults.complete('List_UpgradeSpringDamper', 'Id', reconciled)
        if any(spring.get(field) != value for field, value in reconciled.items()):
            raise ValueError('FH4 car and spring steering envelopes are incompatible')
        result['steering_target_fields'] = reconciled
        result['steering_conversions'].update({field: f'FH4 Data_Car {changes[field][0]}'
                                               for field in steering if field in changes})
        return result
    return analyze


ROOF_FOOTPRINT_M2 = 0.02   # horizontal area of the highest up-facing body faces that makes a roof (200 cm2)


def roof_height(source):
    """Height of the car's roof: the level where the highest up-facing stock exterior faces reach 200 cm2 of
    footprint. Thin protrusions (aerials, hood masts) never do."""
    tops = []
    for model in source.ir['sections']['geometry']['data']['models']:
        if model['role'] != 'exterior-near':
            continue
        for label, draw in load_draws(source.root, model, source_game='fm3'):
            if draw.lod or draw.transparent or not label.casefold().startswith(('body', 'hood', 'trunk', 'roof')):
                continue
            tri = draw.positions[draw.indices].astype(float)
            normal = np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]) / 2
            up = normal[:, 1] > 0
            tops.extend(zip(tri[up, :, 1].mean(axis=1), normal[up, 1]))
    if not tops:
        return None
    heights, areas = np.array(sorted(tops, reverse=True)).T
    reached = np.nonzero(np.cumsum(areas) >= ROOF_FOOTPRINT_M2)[0]
    return float(heights[reached[0]]) if len(reached) else None



def roof_bounded_layout(native):
    """FM3 pristine boxes count aerials and masts (Aveo 1.55 m top against a 1.5 m car, 550 GTS hood mast 1.51 m
    against a 1.07 m roof): FH4 frames the chase camera by the box, which rode high (owner). The box top stops
    at the roof plus 3 cm."""
    def record(self, table):
        row = native(self, table)
        if table == 'CameraOverrides' and self.ir['vehicle']['source_game'] == 'fm3' and os.environ.get('FM3_CHASE') != 'reference':
            # The transmission reference's chase radius belongs to its own body (Aveo took FOR_FiestaST_14's -0.15:
            # near chase pulled in and looking down on the roof, owner); FM3 cars keep the native default 0.
            return {**row, **{k: 0.0 for k in row if k.startswith('CamFollow')}}
        if table != 'Data_CarBody' or self.ir['vehicle']['source_game'] != 'fm3' or os.environ.get('FM3_ROOF_BOX') == 'off':
            return row
        roof = roof_height(self)
        if roof is None or roof + .03 >= row['PristineBoundingBoxMaxY']:
            return row
        return {**row, 'PristineBoundingBoxMaxY': roof + .03}
    return record


def borrowed_dash_screens(native):
    """FER_11_550Maranello_05 has no FM3 dash scene; stage_dash borrows FER_62_F430GT_06's. Its own screens are
    a 5.2 x 1.6 cm strip and a 1.6 cm square that address only a corner of the 1280 x 720 frame, where the donor
    scene is plain background: the display showed an empty yellow bar (owner). The widest screen's UV window is
    stretched over the donor scene's content box (dash-evidence content_bounds); the others sample one texel of
    its background. Static frame and live page both read these UVs. FM3_BORROWED_DASH=source keeps them."""
    import json
    from dataclasses import replace

    def load(root, model, *args, **kwargs):
        draws = list(native(root, model, *args, **kwargs))
        evidence = Path(root).parent / 'dash-evidence.json'
        if model.get('role') != 'cockpit' or os.environ.get('FM3_BORROWED_DASH') == 'source' or not evidence.exists():
            return draws
        record = json.loads(evidence.read_text(encoding='utf-8'))
        # The car by its IR media name: the Cayman's work folder is `work`, so its own scene read as borrowed
        # and every screen sampled the background (no text at all since cayman-13, owner).
        car = json.loads((Path(root) / 'vehicle.json').read_text(encoding='utf-8'))['vehicle']['media_name'].casefold()
        if Path(record['source_archive']).stem.casefold() == f'dash_{car}':
            return draws
        width, height = record['image_size']
        x0, y0, x1, y1 = record['content_bounds']
        out = []
        for label, draw in draws:
            if draw.source_material.casefold() != 'digital_gauge':
                out.append((label, draw))
                continue
            uv = np.asarray(draw.uv0, dtype=np.float64).copy()
            # Screens: connected triangle groups (shared vertices).
            parent = list(range(len(uv)))
            def find(i):
                while parent[i] != i:
                    parent[i] = parent[parent[i]]
                    i = parent[i]
                return i
            for a, b, c in draw.indices:
                parent[find(b)] = find(a)
                parent[find(c)] = find(a)
            groups = {}
            for i in np.unique(draw.indices):
                groups.setdefault(find(int(i)), []).append(int(i))
            windows = {key: (uv[idx].min(0), uv[idx].max(0)) for key, idx in groups.items()}
            widest = max(windows, key=lambda key: np.prod(windows[key][1] - windows[key][0]))
            background = ((x0 + x1) / 2 / width, (y1 - 20) / height)   # bottom centre of the scene panel
            for key, idx in groups.items():
                low, high = windows[key]
                if key == widest:
                    t = (uv[idx] - low) / np.maximum(high - low, 1e-9)
                    uv[idx, 0] = (x0 + t[:, 0] * (x1 - x0)) / width
                    uv[idx, 1] = (y0 + t[:, 1] * (y1 - y0)) / height
                else:
                    uv[idx] = background
            out.append((label, replace(draw, uv0=uv.astype(np.asarray(draw.uv0).dtype))))
        return out
    return load


def cayman_speed_pose(native_pose):
    """The FM3 common-axis speed fit (POR_CaymanS_06), with the shared solver for the poses it refuses: it needs the
    same vertices in all three, and every other FM3 speed needle (CHE_Cobalt_05, MIT_LancerEvoXGSRGameStation_08,
    AUD_ForzaR8V10_10, POR_997GT2_08) was left on the root bone beside an empty boneSpeed."""
    def solve(cockpit, label):
        if label != 'speed':
            return native_pose(cockpit, label)
        try:
            return common_axis(cockpit, label)
        except (ValueError, KeyError):
            return native_pose(cockpit, label)

    def common_axis(cockpit, label):
        draws = [[d for d in cockpit[f'speed_{phase}'] if d.source_material.lower() == 'gauge_needle' and d.lod == 0]
                 for phase in ('min', 'mid', 'max')]
        if not draws[0] or any(len(ds) != len(draws[0]) or any(
                not np.array_equal(a.indices, b.indices) or a.positions.shape != b.positions.shape
                for a, b in zip(draws[0], ds, strict=True)) for ds in draws[1:]):
            raise ValueError('FM3 speed needle poses have incompatible topology')
        first, middle, last = (np.concatenate([d.positions for d in ds]).astype(float) for ds in draws)
        center = first.mean(0)
        def rotation_vector(points):
            left, _, right = np.linalg.svd((points - points.mean(0)).T @ (first - center))
            r = left @ np.diag([1, 1, np.linalg.det(left @ right)]) @ right
            skew = np.array([r[2,1] - r[1,2], r[0,2] - r[2,0], r[1,0] - r[0,1]]) * .5
            length = np.linalg.norm(skew)
            return skew / length * np.arctan2(length, (np.trace(r) - 1) * .5)

        initial = [rotation_vector(points) for points in (middle, last)]
        axis = initial[0] / np.linalg.norm(initial[0])
        pole = np.eye(3)[np.argmin(abs(axis))]
        u = np.cross(axis, pole)
        u /= np.linalg.norm(u)
        v = np.cross(axis, u)

        def unpack(x):
            direction = axis + x[0] * u + x[1] * v
            direction /= np.linalg.norm(direction)
            pivot = center + x[2] * u + x[3] * v
            return direction, pivot

        def residual(x):
            direction, pivot = unpack(x)
            source = first - pivot
            axial = (source @ direction)[:, None] * direction
            normal = source - axial
            tangent = np.cross(direction, normal)
            return np.concatenate([(axial + np.cos(angle)*normal + np.sin(angle)*tangent + pivot - sample).ravel()
                                   for angle, sample in zip(x[4:], (middle, last), strict=True)])

        x = np.array([0, 0, 0, 0, initial[0] @ axis, (initial[1] @ axis) % (2 * np.pi)])
        for _ in range(20):
            current = residual(x)
            eps = 1e-6
            jacobian = np.column_stack([(residual(x + eps * e) - residual(x - eps * e)) / (2*eps) for e in np.eye(6)])
            delta = np.linalg.lstsq(jacobian, -current, rcond=None)[0]
            x += delta
            if np.linalg.norm(delta) < 1e-9:
                break
        direction, pivot = unpack(x)
        mid, end = x[4:]
        error = float(np.linalg.norm(residual(x).reshape(-1, 3), axis=1).max())
        if not (error <= 5e-4 and .01 < mid < end < 2 * np.pi - .01 and
                np.linalg.norm(pivot - center) < .15):
            raise ValueError(f'FM3 common-axis speed fit failed: {error} m, sweep {np.degrees([mid,end])}')
        keys = []
        for step in range(17):
            time = step / 16
            half = .5 * np.interp(time, [0, .5, 1], [0, mid, end])
            keys.append((time, (*map(float, direction * np.sin(half)), float(np.cos(half)))))
        return tuple(pivot), keys, {'axis': direction.tolist(), 'max_source_fit_error_m': error,
            'mid_degrees': float(np.degrees(mid)), 'sweep_degrees': float(np.degrees(end)),
            'source': [d.origin for ds in draws for d in ds]}
    return solve

def dash_media_digest(media: Path) -> str:
    """Content digest of a dash-media folder (relative paths and bytes), the identity the fleet registry pins."""
    from hashlib import sha256
    digest = sha256()
    for path in sorted(p for p in Path(media).rglob('*') if p.is_file()):
        digest.update(path.relative_to(media).as_posix().encode() + b'\0')
        digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def install(dash_media=None, audio_donor='native', dash_media_sha256=None):
    """Patch the FM3 hooks; returns the undo callable."""
    if audio_donor != 'native':
        raise ValueError(f'FM3 audio donor {audio_donor!r} is not supported (native only)')
    if dash_media is None:
        raise ValueError('FM3 adapter needs dash_media (the staged FM3 dash fonts folder)')
    media = Path(dash_media).resolve(strict=True)
    if not any(p.is_file() for p in media.rglob('*')):
        raise ValueError(f'FM3 dash media folder is empty: {media}')
    if dash_media_sha256 and dash_media_digest(media) != dash_media_sha256:
        raise ValueError(f'FM3 dash media {media} does not match the pinned digest {dash_media_sha256}')
    from .. import fh4 as _fh4
    saved = [(fh4_digital_dash, 'dash_media'), (Source, 'raw_records'), (Source, 'record'), (_fh4, 'load_draws'),
             (NativeDynamicsCompiler, 'analyze'), (fh4_motion, 'needle_pose'), (NativeCarSceneContract, 'use_component')]
    saved = [(owner, name, owner.__dict__[name] if isinstance(owner, type) else getattr(owner, name))
             for owner, name in saved]
    # Same order as the pilot entry point.
    fh4_digital_dash.dash_media = lambda: media
    Source.raw_records = supply_steering(Source.raw_records)
    Source.record = roof_bounded_layout(Source.record)
    _fh4.load_draws = borrowed_dash_screens(_fh4.load_draws)
    NativeDynamicsCompiler.analyze = align_steering(NativeDynamicsCompiler.analyze)
    fh4_motion.needle_pose = cayman_speed_pose(fh4_motion.needle_pose)
    use_component = NativeCarSceneContract.use_component
    NativeCarSceneContract.use_component = lambda self, role, name: (
        name.casefold() != 'wingup' and use_component(self, role, name))

    def undo():
        for owner, name, value in saved:
            setattr(owner, name, value)
    return undo
