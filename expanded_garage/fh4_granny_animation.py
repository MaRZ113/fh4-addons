"""Write FH4 Granny clips and parameter-driven GSF accessory graphs."""

import base64
from dataclasses import dataclass
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import struct
import zlib

from .fh4_runtime_rig import (
    ARRAY, ART, FLOAT, INT, PTR_ARRAY, REF, ROOT, SKELETON_TAG, STRING, TRANSFORM, TYPE, VARIANT,
    HEADER_SIZE, SectionBuilder, granny_container, read_raw_sections,
)


GSF_TAG = 0x806574E2
INLINE, U8, U16, U32, EMPTY_REF = 1, 12, 16, 20, 22
FORMATS = {FLOAT: "f", INT: "i", U8: "B", U16: "H", U32: "I", TRANSFORM: "I16f"}
IDENTITY_XFORM = (0, 0, 0, 0, 0, 0, 0, 1, 1, 0, 0, 0, 1, 0, 0, 0, 1)


@dataclass(eq=False)
class Record:
    type: str
    values: dict


def record(kind, **values):
    return Record(kind, values)


def declaration_size(fields, schemas):
    return sum(field_size(f, schemas) for f in fields)


def field_size(field, schemas):
    kind, _, *args = field
    width = (args[0] or 1) if args else 1
    if kind in FORMATS:
        return struct.calcsize("<" + FORMATS[kind]) * width
    if kind == INLINE:
        return declaration_size(schemas[args[1]], schemas) * width
    return {REF: 8, STRING: 8, EMPTY_REF: 8, ARRAY: 12, PTR_ARRAY: 12, VARIANT: 16}[kind]


class ObjectCompiler:
    """Serialize typed objects, including cyclic GSF links, to Granny fixups."""

    def __init__(self, schemas):
        self.schemas = schemas
        self.types, self.main = SectionBuilder(), SectionBuilder()
        self.offsets = {name: self.types.reserve((len(fields) + 1) * TYPE.size)
                        for name, fields in schemas.items()}
        for name, fields in schemas.items():
            for i, (kind, label, *args) in enumerate(fields):
                pos = self.offsets[name] + i * TYPE.size
                TYPE.pack_into(self.types.raw, pos, kind, 0, 0, args[0] if args else 0, 0, 0, 0, 0)
                self.types.pointer(pos + 4, 6, self.types.string(label))
                if len(args) > 1:
                    self.types.pointer(pos + 12, 6, self.offsets[args[1]])
        self.objects = {}

    def add(self, obj, offset=None):
        if obj in self.objects:
            if offset is not None and offset != self.objects[obj]:
                raise ValueError("Granny inline object would have two different addresses")
            return self.objects[obj]
        fields = self.schemas[obj.type]
        if obj.values.keys() - {field[1] for field in fields}:
            raise ValueError(f"Unknown fields in Granny type {obj.type}")
        if offset is None:
            offset = self.main.reserve(declaration_size(fields, self.schemas))
        self.objects[obj] = pos = offset
        for f in fields:
            kind, label, *args = f
            size = field_size(f, self.schemas)
            if label in obj.values:
                self.put(kind, pos, args, obj.values[label])
            pos += size
        return offset

    def put(self, kind, pos, args, value):
        if kind in FORMATS:
            values = value if isinstance(value, (tuple, list)) else (value,)
            width = (args[0] or 1) if args else 1
            struct.pack_into("<" + FORMATS[kind]*width, self.main.raw, pos, *values)
        elif kind == STRING:
            self.main.pointer(pos, 0, self.main.string(value))
        elif kind == VARIANT:
            self.main.pointer(pos, 6, self.offsets[value.type])
            self.main.pointer(pos + 8, 0, self.add(value))
        elif kind == REF:
            if value.type != args[1]:
                raise ValueError("Unexpected Granny reference type")
            self.main.pointer(pos, 0, self.add(value))
        elif kind == INLINE:
            if value.type != args[1]:
                raise ValueError("Unexpected Granny inline type")
            self.add(value, pos)
        elif kind in (ARRAY, PTR_ARRAY):
            if not value:
                return
            if any(item.type != args[1] for item in value):
                raise ValueError("Unexpected Granny array item type")
            stride = 8 if kind == PTR_ARRAY else declaration_size(self.schemas[args[1]], self.schemas)
            first = self.main.reserve(len(value) * stride)
            struct.pack_into("<I", self.main.raw, pos, len(value))
            self.main.pointer(pos + 4, 0, first)
            if kind == ARRAY:
                # Reserve every inline address before a child can reference a later array element.
                for i, item in enumerate(value):
                    self.add(item, first + stride*i)
            else:
                for i, item in enumerate(value):
                    self.main.pointer(first + 8*i, 0, self.add(item))
        else:
            raise ValueError(f"Cannot write Granny member kind {kind}")

    def finish(self, root, tag):
        if self.add(root) or self.offsets[root.type]:
            raise ValueError("Granny root object and type must start their sections")
        return granny_container(self.main, self.types, 0, tag)


def f(kind, names):
    return tuple((kind, name) for name in names.split())


CLIP_SCHEMA = {
    "File": tuple((kind, label, 0, ref) if label in ("ArtToolInfo", "TrackGroups", "Animations") else (kind, label)
                  for kind, label, ref in ((k, n, {"ArtToolInfo":"Art", "TrackGroups":"TrackGroup",
                                                   "Animations":"Clip"}.get(n)) for k,n,*_ in ROOT)),
    "Art": ART,
    "TrackGroup": ((STRING, "Name"), (ARRAY, "VectorTracks", 0, "VectorTrack"), (ARRAY, "TransformTracks", 0, "TransformTrack"),
                   (ARRAY, "TransformLODErrors"), (ARRAY, "TextTracks"), (TRANSFORM, "InitialPlacement"),
                   (INT, "AccumulationFlags"), (FLOAT, "LoopTranslation", 3), (REF, "PeriodicLoop"),
                   (VARIANT, "ExtendedData")),
    # Scalar curves read by the game (POR_CaymanGTS_15 wiperFront: wiperNormalizedPosition, key 67208842).
    "VectorTrack": ((STRING, "Name"), (U32, "TrackKey"), (INT, "Dimension"), (INLINE, "ValueCurve", 0, "Curve")),
    "TransformTrack": ((STRING, "Name"), (INT, "Flags"), (INLINE, "OrientationCurve", 0, "Curve"),
                       (INLINE, "PositionCurve", 0, "Curve"), (INLINE, "ScaleShearCurve", 0, "Curve")),
    "Curve": ((VARIANT, "CurveData"),),
    "CurveHeader": f(U8, "Format Degree"),
    "DaK32fC32f": ((INLINE, "CurveDataHeader_DaK32fC32f", 0, "CurveHeader"), (U16, "Padding"),
                  (ARRAY, "Knots", 0, "Float"), (ARRAY, "Controls", 0, "Float")),
    "D3Constant32f": ((INLINE, "CurveDataHeader_D3Constant32f", 0, "CurveHeader"),
                      (U16, "Padding"), (FLOAT, "Controls", 3)),
    "DaIdentity": ((INLINE, "CurveDataHeader_DaIdentity", 0, "CurveHeader"), (U16, "Dimension")),
    "Float": ((FLOAT, "Real32"),),
    "Clip": ((STRING, "Name"), *f(FLOAT, "Duration TimeStep Oversampling"),
             (PTR_ARRAY, "TrackGroups", 0, "TrackGroup"), *f(INT, "DefaultLoopCount Flags"),
             (VARIANT, "ExtendedData")),
}


def animation_clip(name, bone, pivot, keys, tracks=(), scalars=(), duration=1.0):
    """Write parent-local motion with source rotations at normalized sample times. `tracks`: further
    (bone, pivot, keys) in the same clip; `scalars`: (name, track key, [(time, value)]) vector tracks."""
    def curve(kind, format_number, degree=0, **values):
        data = record(kind, **{"CurveDataHeader_" + kind: record("CurveHeader", Format=format_number, Degree=degree)},
                      **values)
        return record("Curve", CurveData=data)

    def floats(values):
        return [record("Float", Real32=x) for x in values]

    art = record("Art", FromArtToolName="Expanded Garage", ArtToolMajorRevision=1, ArtToolMinorRevision=3,
                 ArtToolPointerSize=64, UnitsPerMeter=1.0, Origin=(0., 0., 0.),
                 RightVector=(1.,0.,0.), UpVector=(0.,1.,0.), BackVector=(0.,0.,-1.))
    def transform_track(bone, pivot, keys):
        # keys: (time, rotation) about the fixed pivot, or (time, rotation, position) for parts that also move
        # (fh4_aero: the FM4 wing rises on its arms).
        moving = any(len(k) > 2 for k in keys)
        position = (curve("DaK32fC32f", 1, 1, Knots=floats([k[0] * duration for k in keys]),
                          Controls=floats([x for k in keys for x in (k[2] if len(k) > 2 else pivot)]))
                    if moving else curve("D3Constant32f", 4, Controls=pivot))
        return record("TransformTrack", Name=bone, Flags=0,
                      OrientationCurve=curve("DaK32fC32f", 1, 1, Knots=floats([k[0] * duration for k in keys]),
                                             Controls=floats([x for k in keys for x in k[1]])),
                      PositionCurve=position,
                      ScaleShearCurve=curve("DaIdentity", 2, Dimension=9))

    transforms = [transform_track(bone, pivot, keys)] + [transform_track(*t) for t in tracks]
    vectors = [record("VectorTrack", Name=label, TrackKey=key, Dimension=1,
                      ValueCurve=curve("DaK32fC32f", 1, 1, Knots=floats([t * duration for t, _ in values]),
                                       Controls=floats([v for _, v in values])))
               for label, key, values in scalars]
    group = record("TrackGroup", Name="GrannyRootBone", TransformTracks=transforms, VectorTracks=vectors,
                   InitialPlacement=IDENTITY_XFORM, AccumulationFlags=6)
    clip = record("Clip", Name=name, Duration=float(duration), TimeStep=1.0/60.0, Oversampling=1.,
                  TrackGroups=[group], DefaultLoopCount=1, Flags=1)
    return ObjectCompiler(CLIP_SCHEMA).finish(
        record("File", ArtToolInfo=art, FromFileName=name + ".gr2", TrackGroups=[group], Animations=[clip]),
        SKELETON_TAG)


GAUGE_GRAPH = Path(__file__).with_name("fh4-gauge-graph-v1.json")
# Native graph templates (research/extract_gauge_graph.py --kind): `gauge` LOT_2Eleven_09 (tach, speed); `popup`
# MAZ_Miata_94 (tach, speed, fuel, pop-up headlights on GameInputs:headLights, doors and front wiper slots).
GRAPHS = {"gauge": GAUGE_GRAPH, "popup": Path(__file__).with_name("fh4-popup-graph-v1.json"),
          # POR_911TurboS_14 (research/extract_aero_graph.py): doors, hood, trunk, wing, gauges, wiper; ActiveAero on
          # dynamics speedmphlongitudinal / brakeinput.
          "aero": Path(__file__).with_name("fh4-aero-graph-v1.json"),
          # FOR_ShelbyGT350R_16 (extract_gauge_graph --kind boost): tach, speed, fuel and boost (psi, vacuum below
          # zero), doors, hood, trunk, front wiper.
          "boost": Path(__file__).with_name("fh4-boost-graph-v1.json")}
# FM4 CarAnimationEvents Condition Operator -> Granny scalar compare Operation (donor graphs: RS5 wingDown
# speed < 55 is 0, wingUp > 60 is 1, its 149 upper bound 2; 911 Turbo S engage >= 60 is 3, disengage <= 40 2).
COMPARE_OPERATIONS = {"StrictlyLess": 0, "StrictlyGreater": 1, "LessOrEqual": 2, "GreaterOrEqual": 3}
ALWAYS_BRAKE = (0, 2.0)   # brakeinput < 2: the pedal never reaches it, the compare always holds


@lru_cache(maxsize=None)
def gauge_template(kind="gauge"):
    """Native GSF template (see research/extract_gauge_graph.py) and the offsets of its numbers."""
    record = json.loads(GRAPHS[kind].read_text(encoding="utf-8"))
    return base64.b64decode(record["gsf"]), record


def swap_inputs(data, first, second):
    """Exchange the names of two graph parameters in the string table (8-byte slots): the nodes that read one now
    read the other, with every clip, track and bone as it was."""
    slots = []
    for name in (first, second):
        key = name.encode() + b"\0"
        found = [m for m in range(0, len(data) - 7, 4) if data[m:m + len(key)] == key and data[m - 1:m] == b"\0"]
        if len(found) != 1 or len(name) > 7 or any(data[found[0] + len(key):found[0] + 8]):
            raise ValueError(f"Gauge graph parameter name {name} is not a single 8-byte string")
        slots.append(found[0])
    for slot, name in zip(slots, (second, first)):
        data[slot:slot + 8] = name.encode().ljust(8, b"\0")


def gauge_graph(gauges, kind="gauge", swap=()):
    """Native analog-gauge graph with the car's input ranges.

    Native graphs drive gauges only inside LODSelect (InRace_Focus / Autovista states chosen from the
    GameInputs AnimationLOD parameter); a minimal graph with the gauges under the root never moved its
    needles. The template's Linear Eqn. nodes give clip time = input / max, and the dial's own
    calibration is baked into each clip, so only AValue and the parameter MaxValue change."""
    data, record = gauge_template(kind)
    out = bytearray(data)
    ranges = {g["input"]: (float(g.get("input_min", 0.0)), float(g["input_max"]))
              for g in gauges if g["input"] in record["parameters"]}
    if swap:
        # Diagnostic: the node of one needle fed by the other input, at that input's own range.
        swap_inputs(out, *swap)
        ranges[swap[0]], ranges[swap[1]] = ranges[swap[1]], ranges[swap[0]]
    if set(ranges) != set(record["parameters"]):
        raise ValueError(f"Gauge graph template animates {sorted(record['parameters'])}, not {sorted(ranges)}")
    for name, offsets in record["parameters"].items():
        minimum, maximum = ranges[name]
        if not (math.isfinite(maximum) and maximum > 0 and math.isfinite(minimum) and minimum < maximum
                and (minimum == 0 or "min_value" in offsets)):
            raise ValueError(f"Invalid {name} gauge range")
        struct.pack_into("<f", out, offsets["max_value"], maximum)
        for offset in offsets["a_value"]:
            struct.pack_into("<f", out, offset, 1.0 / (maximum - minimum))
        if "min_value" in offsets:
            # Signed input (boost psi): time = (input - min) / (max - min); at rest the needle reads the minimum.
            for key in ("min_value", "default_value"):
                struct.pack_into("<f", out, offsets[key], minimum)
            for offset in offsets["b_value"]:
                struct.pack_into("<f", out, offset, -minimum / (maximum - minimum))
    struct.pack_into("<I", out, 40, zlib.crc32(out[HEADER_SIZE:]))
    return bytes(out)


def aero_graph(gauges, engage, disengage):
    """The native active-aero graph with the car's gauge ranges and the source wing's speed thresholds.

    `engage` / `disengage`: (operation, mph) of the FM4 RearWing Off->DownforceOne and DownforceOne->Off triggers.
    The donor's brake condition on engage (brakeinput < 0.5) has no FM4 counterpart and always holds."""
    data, record = gauge_template("aero")
    out = bytearray(gauge_graph(gauges, "aero"))
    for name, (operation, value) in (("engageActiveAero", engage), ("disengageActiveAero", disengage)):
        if operation not in COMPARE_OPERATIONS.values() or not (math.isfinite(value) and 0 <= value < 999):
            raise ValueError(f"Invalid {name} condition {operation} {value}")
        for compares in record["conditions"][name]:
            for compare in compares:
                op, reference = (operation, value) if compare["input"] == "speed" else ALWAYS_BRAKE
                struct.pack_into("<i", out, compare["operation"], op)
                struct.pack_into("<f", out, compare["reference"], float(reference))
    struct.pack_into("<I", out, 40, zlib.crc32(out[HEADER_SIZE:]))
    return bytes(out)


def template_slots(kind="gauge"):
    """Animated clip names of the graph template, in slot order."""
    return list(gauge_template(kind)[1]["slots"])


class RawObjects:
    """Read the authored graph by its wire declarations and resolved relocations."""

    def __init__(self, blob, tag, schema):
        self.sections, self.pointers = read_raw_sections(blob, tag)
        self.schema = schema
        self.type_offsets = {}
        pos = 0
        for name, declaration in schema.items():
            self.type_offsets[name] = pos
            for kind, label, *args in declaration:
                actual, _, _, width, *_ = TYPE.unpack_from(self.sections[6],pos)
                string = self.pointer(6,pos+4,6)
                if (actual,width,self.string(6,string)) != (kind,args[0] if args else 0,label):
                    raise ValueError("Unexpected Granny type declaration")
                pos += TYPE.size
            if TYPE.unpack_from(self.sections[6],pos)[0]:
                raise ValueError("Unterminated Granny type declaration")
            pos += TYPE.size
        self.type_names = {offset:name for name,offset in self.type_offsets.items()}
        for name,declaration in schema.items():
            for i,field in enumerate(declaration):
                loc = self.type_offsets[name] + i*TYPE.size + 12
                if len(field) == 4 and self.pointer(6,loc,6) != self.type_offsets[field[3]]:
                    raise ValueError("Wrong Granny declaration reference")

    def pointer(self, section, pos, target, optional=False):
        value = self.pointers.get((section,pos))
        if value is None and optional:
            return None
        if value is None or value[0] != target:
            raise ValueError("Granny relocation is missing or targets the wrong section")
        return value[1]

    def string(self, section, pos):
        data = self.sections[section]
        return data[pos:data.index(0,pos)].decode("ascii")

    def fields(self, name, pos):
        out = {}
        data = self.sections[0]
        for f in self.schema[name]:
            kind,label,*args = f
            try:
                if kind in FORMATS:
                    width = (args[0] or 1) if args else 1
                    values = struct.unpack_from("<"+FORMATS[kind]*width,data,pos)
                    out[label] = values[0] if len(values)==1 else values
                elif kind == STRING:
                    at = self.pointer(0,pos,0,True)
                    out[label] = self.string(0,at) if at is not None else None
                elif kind == VARIANT:
                    schema = self.pointer(0,pos,6,True)
                    target = self.pointer(0,pos+8,0,True)
                    if (schema is None) != (target is None):
                        raise ValueError("Incomplete Granny variant")
                    if schema is not None:
                        out[label] = (self.type_names[schema],target)
                elif kind == REF:
                    target = self.pointer(0,pos,0,True)
                    if target is not None:
                        out[label] = (args[1],target)
                elif kind == INLINE:
                    out[label] = (args[1],pos)
                elif kind in (ARRAY,PTR_ARRAY):
                    count, = struct.unpack_from("<I",data,pos)
                    at = self.pointer(0,pos+4,0,not count)
                    if not count:
                        out[label] = []
                    else:
                        stride = 8 if kind == PTR_ARRAY else declaration_size(self.schema[args[1]],self.schema)
                        if count > (len(data)-at)//stride:
                            raise ValueError("Granny array exceeds its section")
                        out[label] = [(args[1],self.pointer(0,at+i*stride,0) if kind==PTR_ARRAY else at+i*stride)
                                      for i in range(count)]
            except (IndexError,KeyError,struct.error) as error:
                raise ValueError(f"Invalid Granny object {name}.{label}") from error
            pos += field_size(f,self.schema)
        return out


def verify_clip_tracks(blob, clip_name, cycle=False):
    """[(bone, pivot)] of a clip written by animation_clip. A `cycle` clip (wiper sweep) ends where it starts
    and must move between; others must end away from their start (a dead needle fails)."""
    reader = RawObjects(blob,SKELETON_TAG,CLIP_SCHEMA)
    root = reader.fields("File",0)
    track_group, = root["TrackGroups"]
    clip = reader.fields(*root["Animations"][0])
    duration = clip["Duration"]
    if (clip["Name"],clip["TrackGroups"],root["FromFileName"]) != (clip_name,[track_group],clip_name+".gr2") or (
            len(root["Animations"]) != 1 or not (math.isfinite(duration) and duration > 0)):
        raise ValueError("Granny clip identity did not resolve")
    group = reader.fields(*track_group)
    if group["Name"] != "GrannyRootBone" or not group["TransformTracks"]:
        raise ValueError("Wrong Granny animation target")
    out = []
    for ref in group["TransformTracks"]:
        track = reader.fields(*ref)
        curve = reader.fields(*reader.fields(*track["OrientationCurve"])["CurveData"])
        knots, controls = [[reader.fields(*r)["Real32"] for r in curve[key]] for key in ("Knots","Controls")]
        if len(knots) < 3 or len(controls) != 4*len(knots) or knots[0] != 0 or (
                not math.isclose(knots[-1], duration)) or any(a>=b for a,b in zip(knots,knots[1:])):
            raise ValueError("Invalid Granny orientation curve dimensions")
        rotations = [controls[i:i+4] for i in range(0,len(controls),4)]
        position = reader.fields(*reader.fields(*track["PositionCurve"])["CurveData"])
        # Keyed positions (fh4_aero) are part of the pose: a spoiler may only rise.
        poses = rotations if "Knots" not in position else [
            (*q, *(reader.fields(*r)["Real32"] for r in position["Controls"][3 * i:3 * i + 3]))
            for i, q in enumerate(rotations)]
        still = (all(q == poses[0] for q in poses) if cycle else poses[-1] == poses[0])
        # The dial calibration is baked into the clip: zero input may already sit off the rest pose.
        if still or any(not math.isclose(sum(a*a for a in q),1.,abs_tol=1e-5) for q in rotations):
            raise ValueError("Granny motion has invalid rotation controls")
        pivot = position["Controls"]
        if "Knots" in position:
            # A part that also moves (fh4_aero wing): its bind is the key at rest, where the rotation is identity
            # (the first key of wing_open, the last of wing_close).
            values = [reader.fields(*r)["Real32"] for r in pivot]
            if len(values) != 3 * len(rotations) or not all(map(math.isfinite, values)):
                raise ValueError("Invalid Granny clip position curve")
            # A spoiler that only rises (POR_997Turbo_07, POR_BoxsterS_10) has identity rotation at both ends: the
            # close clip ends at rest, every other clip starts there.
            ends = (len(rotations) - 1, 0) if clip_name.endswith("_close") else (0, len(rotations) - 1)
            rest = [i for i in ends if math.isclose(abs(rotations[i][3]), 1.0, abs_tol=1e-6)]
            if not rest:
                raise ValueError("Moving Granny track has no rest key at either end")
            pivot = tuple(values[3 * rest[0]:3 * rest[0] + 3])
        if not all(map(math.isfinite,pivot)):
            raise ValueError("Invalid Granny clip bind position")
        out.append((track["Name"], pivot))
    return out


def verify_clip(blob, clip_name):
    """(bone, pivot) of a single-track clip whose end differs from its start (gauges, pop-ups)."""
    tracks = verify_clip_tracks(blob, clip_name)
    if len(tracks) != 1:
        raise ValueError("Wrong Granny animation target")
    return tracks[0]


CYCLE_SLOTS = {"wiperFront"}


def verify_gauge_graph(blob, assets, rig, bound_names):
    """A template graph with only its gauge numbers changed, and a clip per slot on a bound bone."""
    kind = next((k for k in GRAPHS if len(gauge_template(k)[0]) == len(blob)), "gauge")
    data, record = gauge_template(kind)
    if len(blob) != len(data) or zlib.crc32(blob[HEADER_SIZE:]) != struct.unpack_from("<I", blob, 40)[0]:
        raise ValueError("GSF is not a native graph template")
    variable = {40, 41, 42, 43}
    for name, offsets in record["parameters"].items():
        maximum, = struct.unpack_from("<f", blob, offsets["max_value"])
        minimum = struct.unpack_from("<f", blob, offsets["min_value"])[0] if "min_value" in offsets else 0.0
        if not (math.isfinite(maximum) and maximum > 0 and math.isfinite(minimum) and minimum < maximum):
            raise ValueError(f"Invalid {name} gauge range")
        if "default_value" in offsets and struct.unpack_from("<f", blob, offsets["default_value"])[0] != minimum:
            raise ValueError(f"GSF {name} rest value disagrees with its range")
        for offset in offsets["a_value"]:
            if not math.isclose(struct.unpack_from("<f", blob, offset)[0], 1.0 / (maximum - minimum), rel_tol=1e-6):
                raise ValueError(f"GSF {name} equation disagrees with its range")
            variable.update(range(offset, offset + 4))
        for offset in offsets.get("b_value", ()):
            if not math.isclose(struct.unpack_from("<f", blob, offset)[0], -minimum / (maximum - minimum),
                                rel_tol=1e-6, abs_tol=1e-7):
                raise ValueError(f"GSF {name} equation offset disagrees with its range")
            variable.update(range(offset, offset + 4))
        for key in ("max_value", "min_value", "default_value"):
            if key in offsets:
                variable.update(range(offsets[key], offsets[key] + 4))
    speeds = set()
    for compares in (c for name in record.get("conditions", {}) for c in record["conditions"][name]):
        # aero_graph: the source wing's thresholds on speed, the brake compare always true.
        for compare in compares:
            operation, = struct.unpack_from("<i", blob, compare["operation"])
            value, = struct.unpack_from("<f", blob, compare["reference"])
            if compare["input"] == "speed":
                if operation not in COMPARE_OPERATIONS.values() or not (math.isfinite(value) and 0 <= value < 999):
                    raise ValueError("Invalid GSF aero threshold")
                speeds.add((compare["state"], operation, value))
            elif (operation, value) != ALWAYS_BRAKE:
                raise ValueError("GSF aero brake condition is not the neutral one")
            variable.update(range(compare["operation"], compare["operation"] + 4))
            variable.update(range(compare["reference"], compare["reference"] + 4))
    swap = [x for x in os.environ.get("EXPANDED_GARAGE_GAUGE_INPUT_SWAP", "").split(",") if x]
    if swap and not record.get("conditions"):
        data = bytearray(data)
        swap_inputs(data, *swap)
    if any(x != y for i, (x, y) in enumerate(zip(blob, data)) if i not in variable):
        raise ValueError("GSF differs from the native gauge graph template outside its gauge numbers")
    used = set()
    for name in record["slots"]:
        path = f"animations/{name}.gr2"
        for bone, pivot in verify_clip_tracks(assets(path), name, cycle=name in CYCLE_SLOTS):
            # Placeholder slots (fh4_motion static gauges, doors, an unrigged wiper) sit on an unbound bone at
            # the origin.
            placeholder = bone not in bound_names and tuple(pivot) == (0.0, 0.0, 0.0)
            if (bone not in bound_names and not placeholder) or bone not in rig or tuple(rig[bone]["local_m"]) != pivot:
                raise ValueError(f"GSF clip {name} does not target its CarScene bone and bind ({bone}: "
                                 f"bound {bone in bound_names}, rig {rig[bone]['local_m'] if bone in rig else None}, "
                                 f"clip {tuple(pivot)})")
        used.add(path)
    return used
