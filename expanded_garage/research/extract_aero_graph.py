"""Extract a native active-aero animation graph (GSF) that converted cars with a source rear wing reuse.

The donor (POR_911TurboS_14) has the frame every native graph has (LODSelect: InRace_NonFocus / InRace_Focus /
Autovista) with an `ActiveAero` state machine in both race states and a `wing_StateMachine` (event toggle) in
Autovista. ActiveAero raises the wing on engageActiveAero (dynamics speedmphlongitudinal >= 60 AND brakeinput
< 0.5) and lowers it on disengageActiveAero (speed <= 40). Its gauges are Linear Eqn nodes (time = AValue *
input) like the gauge and pop-up templates, and its slots are doors, hood, trunk, wing, the three gauges and
wiperFront. Writes expanded_garage/fh4-aero-graph-v1.json with the donor GSF and the file offsets of the gauge
numbers and of each scalar compare (Operation, ReferenceValue) of the two conditions.

    python -m expanded_garage.research.extract_aero_graph <FH4 media/cars> [--donor POR_911TurboS_14]
"""

import argparse
import base64
import json
from pathlib import Path
from zipfile import ZipFile

from .granny_reader import G

EQUATIONS = {"tachometer_Remap": "tach", "speedometer_Remap": "speed", "fuel_Remap": "fuel"}
CONDITIONS = ("engageActiveAero", "disengageActiveAero")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("cars", type=Path)
    parser.add_argument("--donor", default="POR_911TurboS_14")
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parents[1] / "fh4-aero-graph-v1.json")
    args = parser.parse_args()
    archive = ZipFile(args.cars / f"{args.donor}.zip")
    member = next(n for n in archive.namelist() if n.lower().endswith(".gsf"))
    data = archive.read(member)
    g = G(data)
    root = g.read(g.root_obj, g.root_type)
    equations, maxima, conditions = {}, {}, {name: [] for name in CONDITIONS}

    def walk(ref, path=""):
        obj = g.deref(ref)
        kind = next(k for k in obj if k.startswith("ContextUID_"))[len("ContextUID_"):]
        node = g.deref(obj["nodeToken"])
        path = f"{path}/{node['Name']}"
        if kind == "linear_equation" and node["Name"] in EQUATIONS:
            token = obj["linear_equationToken"]
            if g.deref(token)["BValue"] != 0:
                raise SystemExit("Donor gauge equation has an offset")
            equations.setdefault(EQUATIONS[node["Name"]], []).append(g.field_offset(token[1], token[2], "AValue"))
        if kind == "parameters" and node["Name"] == "gauges":
            extra = g.deref(obj["parametersToken"])
            for edge, parameter in zip(node["OutputEdges"], extra["Parameters"], strict=True):
                maxima[g.deref(edge)["EdgeName"]] = g.field_offset(parameter[1], parameter[2], "MaxValue")
        if kind == "state_machine" and node["Name"] == "ActiveAero":
            inputs = [g.deref(e)["EdgeName"] for e in node["InputEdges"]]
            for conditional in g.deref(obj["state_machineToken"])["Conditionals"]:
                variant = g.deref(g.deref(conditional)["Variant"])
                name = g.deref(variant["conditionalToken"])["Name"]
                if name not in conditions:
                    raise SystemExit(f"Unexpected donor aero condition {name}")
                compares = []
                for compare in g.deref(variant["scalar_compareToken"])["Compares"]:
                    value = g.deref(compare)
                    compares.append({"input": inputs[value["OutputIdx"]],
                                     "operation": g.field_offset(compare[1], compare[2], "Operation"),
                                     "reference": g.field_offset(compare[1], compare[2], "ReferenceValue"),
                                     "donor": [value["Operation"], value["ReferenceValue"]], "state": path})
                conditions[name].append(compares)
        container = g.deref(obj["containerToken"]) if "containerToken" in obj else None
        for child in (container["ChildTokens"] if container else []):
            walk(g.deref(child)["Variant"], path)

    walk(root["StateMachine"])
    slots = [g.deref(s)["Name"] for s in root["AnimationSlots"]]
    sources = [g.deref(s)["SourceFilename"] for s in g.deref(root["AnimationSets"][0])["SourceFileReferences"]]
    if set(equations) != set(maxima) or any(len(v) != 2 for v in equations.values()):
        raise SystemExit(f"Unexpected donor gauge layout: {equations} {maxima}")
    if any(len(v) != 2 for v in conditions.values()):
        raise SystemExit(f"Unexpected donor aero layout: {conditions}")
    record = {"format": "fh4-aero-graph-v1", "donor": {"car": args.donor, "member": member},
              "gsf": base64.b64encode(data).decode("ascii"), "slots": slots, "sources": sources,
              "parameters": {p: {"max_value": maxima[p], "a_value": equations[p]} for p in sorted(maxima)},
              "conditions": conditions}
    args.out.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
    print(f"{args.out}: {args.donor} slots={slots}")
    print(json.dumps(conditions, indent=1))


if __name__ == "__main__":
    main()
