"""Extract a native analog-gauge animation graph (GSF) that converted cars reuse byte for byte.

Every native FH4 car graph has the same frame: CharacterRoot holds `blend graph` plus the parameter
nodes GameInputs (AnimationLOD), dynamics and gauges; `blend graph` holds the LODSelect state machine
whose states InRace_NonFocus / InRace_Focus / Autovista are chosen by scalar compares on AnimationLOD,
and the gauges subtree sits under InRace_Focus and Autovista. A minimal graph with the gauges directly
under the root never moved its needles in game, so the converter now ships a native graph and only
rewrites its numbers.

The donor (LOT_2Eleven_09) animates exactly the tachometer and speedometer: Linear Eqn. nodes map the
`tach` (thousand RPM) and `speed` (mph) parameters to unit-relative clip time with time = AValue*input.
A converted car bakes its dial's non-linear calibration into its own clip and sets AValue = 1/max and
the gauges parameter MaxValue = max. Writes expanded_garage/fh4-gauge-graph-v1.json with the donor GSF
and the file offsets of those floats.

    python -m expanded_garage.research.extract_gauge_graph <FH4 media/cars> [--donor LOT_2Eleven_09]
"""

import argparse
import base64
import json
from pathlib import Path
from zipfile import ZipFile

from .granny_reader import G

# Blend Graph input edge name -> gauges parameter name. Other equations (MAZ_Miata_94 headLights, door Range)
# keep their native values.
EDGE_PARAMETERS = {"tachometer": "tach", "speed": "speed", "speedometer": "speed", "fuel": "fuel", "boost": "boost"}
# Parameters whose input starts below zero: FH4 feeds boost in psi with vacuum (native range -15..15, DefaultValue
# -15, time = input/30 + 0.5). The template records MinValue, DefaultValue and BValue so fh4_granny_animation
# can write the source dial's own range.
SIGNED_PARAMETERS = {"boost"}

# --kind popup: MAZ_Miata_94, gauges (tach, speed, fuel) plus pop-up headlights driven by GameInputs:headLights
# (headLightL/R_open/close, ClampedLooping), doors and the front wiper (fh4-accessory-motion-research). Written to
# fh4-popup-graph-v1.json; converted pop-up cars fill its headlight slots and leave doors and wiper motionless.
# --kind boost: FOR_ShelbyGT350R_16, gauges (tach, speed, fuel, boost; all Linear Eqn.), doors, hood, trunk and the
# front wiper. Written to fh4-boost-graph-v1.json for cars with a calibrated source boost needle.


def role(g, ref):
    obj = g.deref(ref)
    kind = next(k for k in obj if k.startswith("ContextUID_"))[len("ContextUID_"):]
    return obj, kind, g.deref(obj["nodeToken"])


def children(g, obj):
    container = g.deref(obj.get("containerToken")) if "containerToken" in obj else None
    return [g.deref(c)["Variant"] for c in container["ChildTokens"]] if container else []


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("cars", type=Path)
    parser.add_argument("--kind", default="gauge", choices=("gauge", "popup", "boost"))
    parser.add_argument("--donor")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    args.donor = args.donor or {"gauge": "LOT_2Eleven_09", "popup": "MAZ_Miata_94",
                                "boost": "FOR_ShelbyGT350R_16"}[args.kind]
    args.out = args.out or Path(__file__).resolve().parents[1] / f"fh4-{args.kind}-graph-v1.json"
    archive = ZipFile(args.cars / f"{args.donor}.zip")
    member = next(n for n in archive.namelist() if n.lower().endswith(".gsf"))
    data = archive.read(member)
    g = G(data)
    root = g.read(g.root_obj, g.root_type)
    equations, maxima, offsets, minima = {}, {}, {}, {}

    def walk(ref, parent=None):
        obj, kind, node = role(g, ref)
        if kind == "linear_equation":
            edge, = (g.deref(e) for e in node["InputEdges"])
            container = g.deref(parent[0]["nodeToken"])
            name = g.deref(container["InputEdges"][edge["OtherNodeEdge"]])["EdgeName"]
            if name not in EDGE_PARAMETERS:
                return
            token = obj["linear_equationToken"]
            parameter = EDGE_PARAMETERS[name]
            equations.setdefault(parameter, []).append(g.field_offset(token[1], token[2], "AValue"))
            if parameter in SIGNED_PARAMETERS:
                offsets.setdefault(parameter, []).append(g.field_offset(token[1], token[2], "BValue"))
            elif g.deref(token)["BValue"] != 0:
                raise SystemExit("Donor gauge equation has an offset")
        if kind == "parameters" and node["Name"] == "gauges":
            extra = g.deref(obj["parametersToken"])
            for edge, parameter in zip(node["OutputEdges"], extra["Parameters"], strict=True):
                name = g.deref(edge)["EdgeName"]
                if name in EDGE_PARAMETERS.values():
                    maxima[name] = g.field_offset(parameter[1], parameter[2], "MaxValue")
                if name in SIGNED_PARAMETERS:
                    minima[name] = {key: g.field_offset(parameter[1], parameter[2], value) for key, value in
                                    (("min_value", "MinValue"), ("default_value", "DefaultValue"))}
        for child in children(g, obj):
            walk(child, (obj, kind))

    walk(root["StateMachine"])
    slots = [g.deref(s)["Name"] for s in root["AnimationSlots"]]
    sources = [g.deref(s)["SourceFilename"] for s in g.deref(root["AnimationSets"][0])["SourceFileReferences"]]
    if set(equations) != set(maxima) or any(len(v) != 2 for v in equations.values()):
        raise SystemExit(f"Unexpected donor gauge layout: {equations} {maxima}")
    record = {"format": f"fh4-{args.kind}-graph-v1", "donor": {"car": args.donor, "member": member},
              "gsf": base64.b64encode(data).decode("ascii"), "slots": slots, "sources": sources,
              "parameters": {p: {"max_value": maxima[p], "a_value": equations[p],
                                 **({"b_value": offsets[p], **minima[p]} if p in SIGNED_PARAMETERS else {})}
                             for p in sorted(maxima)}}
    args.out.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
    print(f"{args.out}: {args.donor} slots={slots} parameters={record['parameters']}")


if __name__ == "__main__":
    main()
