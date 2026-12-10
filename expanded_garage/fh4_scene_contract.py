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


class NativeCarSceneContract:
    def __init__(self, ir, body_id):
        self.parts = []
        self.unresolved = []
        self.reserved_components = set()
        self.selected = set()
        models = ir["sections"]["geometry"]["data"]["models"]
        exterior = {c["name"].casefold() for m in models if m["role"].startswith("exterior")
                    for c in m["components"] if any(0 <= d["lod"] <= 5 for d in c["draws"])}
        tables = ir["sections"]["physics"]["data"]["tables"]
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
