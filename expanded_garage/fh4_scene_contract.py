"""Shared FM4 upgrade identification and FH4 v5 scene membership."""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Family:
    table: str
    part_type: int
    prefixes: tuple
    first_label: int | None
    race_label: int | None = None


FAMILIES = (
    Family("List_UpgradeCarBodyFrontBumper", 34, ("bumperf",), 1, 27),
    Family("List_UpgradeCarBodyRearBumper", 35, ("bumperr",), 28),
    Family("List_UpgradeCarBodyHood", 36, ("hood",), 108),
    Family("List_UpgradeCarBodySideSkirt", 37, ("skirtl", "skirtr"), 82),
    Family("List_UpgradeRearWing", 9, ("wing",), 55, 81),
    # Roll cage: FM4 `cagerace` (cockpit LOD0, exterior LOD1-5) is the race ChassisStiffness row, PartsStringID
    # 136 as in FH4 (716 native rows Level 3 / 136, RequiresGraphics 1); the stock and street rows have no model.
    # Native carbins bind rollCage_a to group 41 (AUD_TTRS_10, AUD_TTS_15, FOR_FiestaST_14;
    # fh4-swap-cage-audit). EXPANDED_GARAGE_ROLL_CAGE=off: no cage, as before.
    *((Family("List_UpgradeCarBodyChassisStiffness", 41, ("cage",), None, 136),)
      if os.environ.get("EXPANDED_GARAGE_ROLL_CAGE") != "off" else ()),
)
CAGE = "List_UpgradeCarBodyChassisStiffness"
REAR_BUMPER = "List_UpgradeCarBodyRearBumper"
EXHAUST_PREFIXES = ("exhaust", "exhaustl", "exhaustr")
VIEW_ONLY = {"speed_min", "speed_max", "speed_mid", "tach_min", "tach_max", "tach_mid",
             "fuel_min", "fuel_max", "fuel_mid", "boost_min", "boost_max", "boost_mid",
             *(("cagerace",) if os.environ.get("EXPANDED_GARAGE_ROLL_CAGE") == "off" else ())}


@dataclass(frozen=True)
class Part:
    family: Family
    source_key: int
    native_key: int
    level: int
    stock: bool
    components: tuple
    label: int


def exhaust_pipes(draws):
    """Islands of chrome LOD0 `draws` shaped as a tail pipe: a tube along the car's length (X and Y extents within
    0.2 m, Z extent at least 2 cm) whose normals turn all round it (6 of 8 directions among those at least 0.4
    across Z; the M20b race tips, flared and cut at an angle, have 37 and 59 % within 53 degrees of across).
    Chrome mouldings are strips facing one or two ways and fail."""
    import numpy as np
    from .fh4 import welded_sections
    found = []
    for d in draws:
        if d.lod != 0 or d.source_material.casefold() != "chrome" or not len(d.indices):
            continue
        island = welded_sections(d)
        tri = d.indices.reshape(-1, 3)
        for label in np.unique(island):
            vertices = np.unique(tri[island == label])
            p = d.positions[vertices].astype(np.float64)
            n = d.normals[vertices].astype(np.float64)
            n /= np.maximum(np.linalg.norm(n, axis=1, keepdims=True), 1e-9)
            extent = np.ptp(p, axis=0)
            across = np.hypot(n[:, 0], n[:, 1]) >= 0.4
            directions = np.unique(np.floor((np.arctan2(n[across, 1], n[across, 0]) + np.pi) / (np.pi / 4)).astype(int) % 8)
            if max(extent[0], extent[1]) <= 0.2 and extent[2] >= 0.02 and len(directions) >= 6:
                # The outlet: the centre of the pipe's rearmost 2 cm (its open cut), at its rearmost point.
                rear = p[p[:, 2] < p[:, 2].min() + 0.02]
                outlet = [float((rear[:, 0].min() + rear[:, 0].max()) / 2),
                          float((rear[:, 1].min() + rear[:, 1].max()) / 2), float(p[:, 2].min())]
                found.append((d.name, int((island == label).sum()), p.mean(axis=0).round(3).tolist(), outlet))
    return found


def race_bumper_pipes(root, ir, component="bumperrrace"):
    """exhaust_pipes of the source's race rear bumper (its exterior LOD0 draws), [] without geometry."""
    if root is None:
        return []
    from .fh4 import load_draws
    out = []
    for source in ir["sections"]["geometry"]["data"]["models"]:
        if not source["role"].startswith("exterior") or not any(
                c["name"].casefold() == component for c in source["components"]):
            continue
        draws = [d for section, d in load_draws(root, source, source_game=ir["vehicle"]["source_game"])
                 if section.casefold() == component]
        out += exhaust_pipes(draws)
    return out


class NativeCarSceneContract:
    def __init__(self, ir, body_id, root=None):
        self.parts = []
        self.unresolved = []
        self.reserved_components = set()
        self.selected = set()
        models = ir["sections"]["geometry"]["data"]["models"]
        exterior = {c["name"].casefold() for m in models if m["role"].startswith("exterior")
                    for c in m["components"] if any(0 <= d["lod"] <= 5 for d in c["draws"])}
        tables = ir["sections"]["physics"]["data"]["tables"]
        # Single unlettered stock tips are shared by every rear bumper (508 of 585 FM4 stock `exhaust` tips have no
        # bumper of their own). SUB_ImprezaTommyKairaM20b_98's race bumper carries its own pipes (bumperRrace: a
        # 112-triangle chrome tube at x -0.56..-0.42 m, the stock tip at -0.40..-0.31): the stock tip stayed under
        # it, a second exhaust (owner, fixes16). With a race bumper whose chrome holds a tail-pipe tube
        # (exhaust_pipes: geometry, not a triangle count, so chrome mouldings do not count) the stock bumper owns
        # the unlettered tips. EXPANDED_GARAGE_RACE_PIPES=off: shared as before.
        bumper_rows = tables.get(REAR_BUMPER, ())
        self.race_pipes = []
        # Component ownership is unique, so this holds only where the stock and the race bumper are the only rows.
        race_rows = [x for x in bumper_rows if str(x["record"].get("PartsStringId")) == "54"]
        if ("exhaust" in exterior and "bumperrrace" in exterior and len(bumper_rows) == 2 and len(race_rows) == 1
                and any(x["record"]["IsStock"] for x in bumper_rows)
                and not any(n.startswith("exhaust") and n != "exhaust" for n in exterior)
                and os.environ.get("EXPANDED_GARAGE_RACE_PIPES") != "off"):
            self.race_pipes = race_bumper_pipes(root, ir)
        replaces_exhaust = bool(self.race_pipes)
        for family in FAMILIES:
            candidates = {prefix + suffix for prefix in family.prefixes
                          for suffix in (*"abcdefghijklmnopqrstuvwxyz", "race")}
            self.reserved_components.update(candidates)
            # Named race variants (FM4 Ford Mustangs, Shelby GT500, SAL_S281_00: hoodCIrace cowl induction and
            # hoodPSrace beside the stock hooda) are no stock part either: unreserved they drew on top of the
            # stock hood, the S281's huge scoop (owner, 2026-12-09). EXPANDED_GARAGE_NAMED_RACE_VARIANTS=stock.
            if os.environ.get("EXPANDED_GARAGE_NAMED_RACE_VARIANTS") != "stock":
                self.reserved_components.update(
                    name for name in exterior for prefix in family.prefixes
                    if name.startswith(prefix.casefold()) and name.endswith("race") and len(name) > len(prefix) + 4
                    and name[len(prefix):-4].isalpha())
            for entry in tables.get(family.table, []):
                row = entry["record"]
                field = next((v for k, v in row.items() if k.casefold() == "partsstringid"), None)
                if not str(field).isdecimal():
                    self.unresolved.append({"table": family.table, "id": row["Id"], "reason": "invalid FM4 part label"})
                    continue
                label = int(field)
                delta = label - family.first_label if family.first_label is not None else -1
                if family.race_label == label:
                    suffix = "race"
                elif 0 <= delta < 26:
                    suffix = chr(ord("a") + delta)
                else:
                    suffix = None
                components = tuple(prefix + suffix for prefix in family.prefixes
                                   if suffix is not None and prefix + suffix in exterior)
                if family.table == REAR_BUMPER and components:
                    # FM4 exhaust tips per rear bumper variant share its letter (ACU_NSX_05 exhaustLe/Re with
                    # bumperRe: 508 of 585 stock `a` tips and 74 of 84 others have their bumper); drawn always,
                    # the variant tips doubled the stock ones (owner, 2026-12-08).
                    tips = tuple(prefix + suffix for prefix in EXHAUST_PREFIXES if prefix + suffix in exterior)
                    if replaces_exhaust and row["IsStock"]:
                        tips += ("exhaust",)
                    components += tips
                    self.reserved_components.update(tips)
                if not components and not row["IsStock"]:
                    self.unresolved.append({"table": family.table, "id": row["Id"], "label": label,
                                            "reason": "no matching source mesh for this variant"})
                    continue
                # A stock row without a mesh is the bare body (NIS_Leaf_11: no stock wing, race wing optional):
                # it stays the group's stock part with no models, so the upgrade group keeps one stock entry.
                prior = self.selected.intersection(components)
                if prior and not row["IsStock"] and any(
                        part.family is family and part.label == label and part.components == components
                        for part in self.parts):
                    # The same variant listed twice at one level (FM4 PON_GTO_06 side skirts 83): kept once.
                    self.unresolved.append({"table": family.table, "id": row["Id"], "label": label,
                                            "reason": "duplicate source row of an already owned variant"})
                    continue
                if prior:
                    raise ValueError(f"Ambiguous FM4 upgrade geometry ownership: {sorted(prior)}")
                self.selected.update(components)
                self.parts.append(Part(family, row["Id"], body_id + row["Id"] % 1000,
                                       row["Level"], bool(row["IsStock"]), components, label))
        # Mesh-less stock parts only where the family has a modelled variant to switch to.
        modelled = {part.family for part in self.parts if part.components}
        for part in [p for p in self.parts if not p.components and p.family not in modelled]:
            self.parts.remove(part)
            self.unresolved.append({"table": part.family.table, "id": part.source_key, "label": part.label,
                                    "reason": "no matching source mesh for this variant"})
        for name in sorted(exterior & (self.reserved_components - self.selected)):
            self.unresolved.append({"component": name, "reason": "no mapped FM4 catalogue variant"})

    def use_component(self, role, name):
        name = name.casefold()
        if name in VIEW_ONLY:
            return False
        if role.startswith("exterior"):
            if name in self.reserved_components:
                return name in self.selected
            if name in {"wheel", "exhaustb", "exhaustlb", "exhaustrb"}:
                return False
        if role == "cockpit" and name in self.reserved_components and name not in self.selected:
            return False
        return True

    def groups(self, models):
        groups = {}
        for part in self.parts:
            owned = [m for m in models if m.kind in ("exterior", "cockpit") and m.component in part.components]
            # A part may own a second exterior model, its race livery (fh4.livery_draws).
            if len({m.component for m in owned if m.kind == "exterior"}) != len(part.components):
                raise ValueError(f"Unbuilt source variants {part.components}")
            groups.setdefault(part.family.part_type, []).append((part, owned))
        for kind, entries in groups.items():
            if sum(part.stock for part, _ in entries) != 1:
                raise ValueError(f"FH4 scene group {kind} lacks one stock part")
        return groups

    def receipt(self):
        return {
            "version": 5,
            "upgrade_format": "v3 shared references",
            "variant_bindings": [
                {"table": p.family.table, "part_type": p.family.part_type, "source_key": p.source_key,
                 "native_key": p.native_key, "source_parts_string_id": p.label, "level": p.level,
                 "stock": p.stock, "components": p.components} for p in self.parts
            ],
            "retained_in_ir": self.unresolved,
            "variant_evidence": "FM4 catalogue part labels reconciled against source component names",
            "runtime_status": "unverified",
        }
