"""Driver IK anchors and scene locators transferred from a native donor car.

Every non-traffic FH4 car skeleton carries the driver anchors (anchor_butt,
hands on the steering spindle, pedal bones with foot anchors, shifter) and an
IKAnchorBones.xml. The purchase and entry cutscenes seat the avatar on them.
FM4 has no equivalent data, so the anchors are placed relative to the car's own
steering spindle with the donor's offsets, and the donor's locators are mapped
onto the car with a per-axis affine fit over the shared hardpoints.
"""

from importlib.resources import files
import json
import os
import re
import xml.etree.ElementTree as ET

import numpy as np

from .fh4_model import Bone, transform

RIG_FILE = "fh4-driver-rig-v1.json"
STEERING = "boneSteeringWheelSpindle"
# Shared hardpoints for the locator fit. Wheel locators are excluded: FM4 hub
# positions and FH4 wheel locators (outer tyre face) are different points.
FIT_PAIRS = {0: "carLocator_headlightL", 1: "carLocator_headlightR", 2: "carLocator_taillightL",
             3: "carLocator_taillightR", 9: "carLocator_steeringWheel"}
# Width: headlights of FH1 FOR_F350SuperDuty_08 sit 1.41x and of KEN_T440_12 1.70x the donor's apart; FM4
# FER_2_312PB_72's narrow lamps 0.69x, FH1 VW_IECorrado_95's 0.65x.
SCALE_LIMITS = (0.6, 1.8)
WHEEL_PAIRS = {5: "carLocator_wheelLF", 6: "carLocator_wheelRF", 7: "carLocator_wheelRR", 8: "carLocator_wheelLR"}
# Length varies far more than width: FM4 SMA_ForTwo_12 spans 0.62x the donor's length, FH1 BUS_TOUR_12 up to
# 3.44x (wheel-and-steering fit) and KEN_T440_12 2.63x.
LENGTH_LIMITS = (0.55, 3.6)


def load_rig():
    return json.loads(files(__package__).joinpath(RIG_FILE).read_text(encoding="utf-8"))


def _world(bones):
    world = []
    for bone in bones:
        local = transform(bone.translation, bone.rotation)
        world.append(local @ world[bone.parent] if bone.parent >= 0 else local)
    return world


def steering_spindle(bones):
    names = {bone.name: i for i, bone in enumerate(bones)}
    return _world(bones)[names[STEERING]][3, :3]


# Locators that frame the driver's head: placed from the car's steering spindle with the donor's offsets,
# like anchor_butt, so the cockpit camera sits where the avatar's head is.
DRIVER_FRAMED = ("carLocator_seatCamLF", "carLocator_seatCamRF")


# Donor (FOR_FiestaST_14) hand placement against its own rim section, in the spindle frame (mm): the hand point
# (anchor + IKAnchorBones offset) relative to the rim tube centre (radial, axial), and the measured section bounds
# (radial min/max, axial min/max). fh4-steering-grip-research, fixtures.json.
GRIP_DONOR = {"anchor_lefthand": {"offset": (15.75, 1.74), "bounds": (137.23, 186.9, -14.15, 25.82)},
              "anchor_righthand": {"offset": (16.06, -2.34), "bounds": (137.56, 186.97, -14.16, 24.96)}}
GRIP_SLICES_DEG = (-10.0, -5.0, -0.11, 5.0, 10.0)


def rim_section(triangles, angle):
    """Rim tube section on the outer side of the wheel at `angle` (spindle frame, Z the axis): its centre
    (radial, axial) and bounds (radial min/max, axial min/max), metres."""
    direction = np.array([np.cos(angle), np.sin(angle), 0.0])
    tangent = np.array([-direction[1], direction[0], 0.0])
    per_triangle = {}
    for a, b in ((0, 1), (1, 2), (2, 0)):
        u, v = triangles[:, a], triangles[:, b]
        x, y = u @ tangent, v @ tangent
        cut = ((x <= 0) != (y <= 0)) & (u @ direction + v @ direction > 0)
        points = u[cut] + (v[cut] - u[cut]) * (x[cut] / (x[cut] - y[cut]))[:, None]
        for i, point in zip(np.flatnonzero(cut), points):
            per_triangle.setdefault(int(i), []).append((float(point @ direction), float(point[2])))
    points = np.array([p for ps in per_triangle.values() if len(ps) == 2 for p in ps])
    if not len(points):
        raise ValueError("no rim section")
    outer = points[:, 0].max()
    if not 0.05 <= outer <= 0.35:
        raise ValueError(f"implausible steering radius {outer:.3f}")
    outer_z = np.median(points[points[:, 0] > outer - 0.004, 1])
    selected = points[(points[:, 0] > outer - 0.050) & (np.abs(points[:, 1] - outer_z) < 0.035)]
    if len(selected) < 6:
        raise ValueError("too few rim section points")
    radial, depth = selected.T
    cx, cz, _ = np.linalg.lstsq(np.c_[2 * selected, np.ones(len(selected))], (selected ** 2).sum(1), rcond=None)[0]
    if not (outer - 0.030 <= cx <= outer - 0.003 and depth.min() - 0.003 <= cz <= depth.max() + 0.003):
        cx, cz = (np.quantile(radial, 0.10) + outer) / 2, np.median(depth)
    return np.array([cx, cz]), (float(radial.min()), float(outer), float(depth.min()), float(depth.max()))


def grip_anchors(triangles, rig=None):
    """{hand anchor: local translation under boneSteeringWheelSpindle} on the car's own rim, or {} when the
    rim does not slice. Every port held the Fiesta's hands at X -169/+173 mm and Z 0 whatever its rim:
    in front of or behind it (ACU_TSX_10 ~55 mm, POR_CaymanS_06 ~15 mm) or inside it (fh4-steering-grip-research).
    The hand keeps the donor's angle and its offset from the rim tube centre, scaled by the section size."""
    rig = rig or load_rig()
    offsets = {}
    for node in ET.fromstring(rig["ik_anchor_xml"]).findall("Bone"):
        offsets[node.get("Name")] = np.array([float(node.get(a)) for a in ("OffsetX", "OffsetY", "OffsetZ")])
    out = {}
    for entry in rig["bones"]:
        name = entry["name"]
        if name not in GRIP_DONOR:
            continue
        anchor = np.array(entry["local_m"], float)
        offset = offsets.get(name, np.zeros(3))
        hand = anchor + offset
        angle = float(np.arctan2(hand[1], hand[0]))
        sections = [rim_section(triangles, angle + np.deg2rad(d)) for d in GRIP_SLICES_DEG]
        centre = np.median([c for c, _ in sections], axis=0)
        lo_r, hi_r, lo_z, hi_z = sections[2][1]
        dlo_r, dhi_r, dlo_z, dhi_z = GRIP_DONOR[name]["bounds"]
        scale = np.array([(hi_r - lo_r) / ((dhi_r - dlo_r) / 1000), (hi_z - lo_z) / ((dhi_z - dlo_z) / 1000)])
        radial, axial = centre + np.array(GRIP_DONOR[name]["offset"]) / 1000 * np.clip(scale, 0.5, 2.0)
        desired = np.array([radial * np.cos(angle), radial * np.sin(angle), axial])
        out[name] = tuple(float(v) for v in desired - offset)
    return out


def add_driver_bones(bones, driver_side, rig=None, grips=None):
    """Append the donor driver anchors to `bones` in place; existing indices stay stable."""
    rig = rig or load_rig()
    names = {bone.name: i for i, bone in enumerate(bones)}
    if STEERING not in names:
        raise ValueError("Driver anchors need the steering spindle bone")
    if driver_side not in ("L", "R"):
        raise ValueError(f"Unknown driver side {driver_side!r}")
    mirror = -1.0 if driver_side != rig["driver_side"] else 1.0
    spindle = _world(bones)[names[STEERING]][3, :3]
    added = []
    for entry in rig["bones"]:
        if entry["name"] in names:
            continue
        rotation = tuple(entry["rotation"])
        if mirror < 0:
            x, y, z, w = rotation
            rotation = (x, -y, -z, w)
        if entry["parent"] == "root":
            offset = np.array(entry["offset_from_steering_m"]) * (mirror, 1.0, 1.0)
            bone = Bone(entry["name"], names["root"], tuple((spindle + offset).tolist()), rotation)
        else:
            if entry["parent"] not in names:
                raise ValueError(f"Driver anchor parent {entry['parent']} is missing")
            local = (grips or {}).get(entry["name"], tuple(entry["local_m"]))
            bone = Bone(entry["name"], names[entry["parent"]], tuple(local), rotation)
        names[bone.name] = len(bones)
        bones.append(bone)
        added.append(bone.name)
    return {"donor": rig["donor"], "donor_sha256": rig["donor_sha256"], "driver_side": driver_side,
            "mirrored": mirror < 0, "bones": added,
            "placement": "donor offsets from the steering spindle; pedal anchors in donor local frames; hands "
                         + ("on the measured rim" if grips else "in donor local frames"),
            "grips_m": {k: [round(v, 4) for v in xyz] for k, xyz in (grips or {}).items()}}


def ik_anchor_xml(rig=None):
    rig = rig or load_rig()
    return rig["ik_anchor_xml"].encode("utf-8")


def validate_ik_anchor_xml(data, bone_names):
    root = ET.fromstring(data)
    if root.tag != "IKAnchorBones":
        raise ValueError("Unexpected IK anchor envelope")
    names = [node.get("Name") for node in root.findall("Bone")]
    missing = sorted(set(names) - set(bone_names))
    if not names or missing:
        raise ValueError(f"IK anchors without skeleton bones: {missing}")
    for node in root.findall("Bone"):
        if any(not np.isfinite(float(node.get(axis))) for axis in ("OffsetX", "OffsetY", "OffsetZ")):
            raise ValueError("Non-finite IK anchor offset")
    return names


MIRROR = np.diag([-1.0, 1.0, 1.0, 1.0])
SIDE_WORD = re.compile(r"Left|Right")
POPUP_CINEMATICS = {"headlightson": "headlightsonandup", "headlightsoff": "headlightsoffanddown"}


def mirrored_name(name):
    """Swap the side of corner and side-specific locator names (LF<->RF, skirtL<->skirtR, Left<->Right)."""
    swap = {"L": "R", "R": "L"}
    if m := re.fullmatch(r"(.*)(L|R)(F|R)", name):
        return m[1] + swap[m[2]] + m[3]
    # A single trailing L/R is a side, except bumperR (rear bumper).
    if (m := re.fullmatch(r"(.*)(L|R)", name)) and not m[1].endswith("bumper"):
        return m[1] + swap[m[2]]
    if m := re.fullmatch(r"(.*)(Left|Right)", name):
        return m[1] + ("Right" if m[2] == "Left" else "Left")
    return name


def donor_locators(rig, driver_side):
    """Donor locators, mirrored across X when the driver sides differ."""
    if driver_side == rig["driver_side"]:
        return [dict(loc) for loc in rig["locators"]]
    result = []
    for loc in rig["locators"]:
        matrix = (MIRROR @ np.array(loc["matrix"]).reshape(4, 4) @ MIRROR).ravel().tolist()
        result.append({**loc, "name": mirrored_name(loc["name"]), "matrix": matrix})
    return result


def fit_axes(points, locators):
    """Map donor positions onto the car: X and Z by least squares, Y by offset only.

    Lamp and steering heights do not constrain a vertical scale (the fit is
    degenerate on some cars), so the vertical axis keeps the donor's spacing.
    """
    donor = {loc["name"]: np.array(loc["matrix"][12:15]) for loc in locators}
    # FH1 trucks and buses leave unauthored hardpoints at the origin; they carry no position.
    pairs = [(donor[name], np.array(points[part].meters)) for part, name in FIT_PAIRS.items()
             if part in points and name in donor and any(points[part].meters)]
    if len(pairs) < 3:
        # Too few lamp and steering hardpoints (FM2 cars with lamps moulded into the body): the wheel centres,
        # always authored, where the donor has wheel locators.
        pairs += [(donor[name], np.array(points[part].meters)) for part, name in WHEEL_PAIRS.items()
                  if part in points and name in donor]
    if len(pairs) < 2:
        raise ValueError("Too few shared hardpoints for the locator transfer")
    src = np.array([p for p, _ in pairs])
    dst = np.array([q for _, q in pairs])
    coefficients = []
    for axis in range(3):
        # An axis the shared points do not span (FH1 FOR_F350SuperDuty_08: headlights only) keeps the donor's
        # spacing, as Y always does.
        if axis == 1 or np.ptp(src[:, axis]) < 0.5:
            a, b = 1.0, float(np.mean(dst[:, 1] - src[:, 1]))
        else:
            a, b = np.linalg.lstsq(np.c_[src[:, axis], np.ones(len(src))], dst[:, axis], rcond=None)[0]
        low, high = LENGTH_LIMITS if axis == 2 else SCALE_LIMITS
        if not low <= a <= high:
            raise ValueError(f"Implausible donor locator scale {a:.3f} on axis {'XYZ'[axis]}")
        coefficients.append((float(a), float(b)))
    residual = float(np.max(np.abs(src * [c[0] for c in coefficients] + [c[1] for c in coefficients] - dst)))
    return coefficients, residual


def transferred_locators(points, authored_names, driver_side, rig=None, spindle=None):
    rig = rig or load_rig()
    locators = donor_locators(rig, driver_side)
    coefficients, residual = fit_axes(points, locators)
    donor_spindle = np.array(rig["steering_spindle_m"]) * ((-1.0 if driver_side != rig["driver_side"] else 1.0), 1, 1)
    result = []
    framed = []
    for loc in locators:
        if loc["name"] in authored_names:
            continue
        matrix = list(loc["matrix"])
        if spindle is not None and loc["name"] in DRIVER_FRAMED:
            matrix[12:15] = (np.asarray(spindle) + np.array(matrix[12:15]) - donor_spindle).tolist()
            framed.append(loc["name"])
        else:
            for axis, (a, b) in enumerate(coefficients):
                matrix[12 + axis] = a * matrix[12 + axis] + b
        result.append({"name": safe_name(loc["name"]), "matrix": matrix, "upgrade": loc["upgrade"]})
    receipt = {"donor": rig["donor"], "mirrored": driver_side != rig["driver_side"],
               "fit": {"XYZ"[i]: {"scale": a, "offset_m": b} for i, (a, b) in enumerate(coefficients)},
               "max_hardpoint_residual_m": residual, "locators": [r["name"] for r in result],
               "driver_framed": framed,
               "bones": "donor door and accessory bones are absent; every transferred locator attaches to <root>"}
    return result, receipt


def safe_name(name):
    if not re.fullmatch(r"[A-Za-z0-9_]+", name):
        raise ValueError(f"Unexpected locator name {name!r}")
    return name


AUTOVISTA_FILE = "fh4-autovista-v1.json"


# Rear-door points of interest native two-door cars switch off (AH_3000_65: Visibility Enabled="0" on the
# template's rear doors, rear seats and the front-door variants that wait for an open rear door).
REAR_POI = re.compile(r"Rear(?:Door|Side|Open)|Rear$")
FOUR_DOOR_FILE = "fh4-four-door-cars.json"
AERO_PINS_FILE = "fh4-autovista-aero-v1.json"


def four_door(media_name):
    """Whether the source car has rear passenger doors (fh4-four-door-cars.json; the sources carry no count)."""
    record = json.loads(files(__package__).joinpath(FOUR_DOOR_FILE).read_text(encoding="utf-8"))
    return media_name.casefold() in {name.casefold() for name in record["cars"]}


def autovista(points, locator_names, driver_side, popups=False, rear_doors=True, aero_anchor=None):
    """<media>.avpins from the native donor: root-frame positions mapped onto the car.

    Every native archive (299 of 300 sampled) carries an Autovista points-of-interest
    file with seat views, camera distances and apex angles. Without it the garage
    presentation falls back to a 100/999 shot whose camera turns non-finite.
    Positions under Locator="root" are in car space and use the hardpoint fit;
    positions under other locators are local offsets and stay unchanged.
    """
    record = json.loads(files(__package__).joinpath(AUTOVISTA_FILE).read_text(encoding="utf-8"))
    # Right-hand drive keeps the donor file as it is. MRZ_IntegraJ_00 (owner's RHD port of ACU_IntegraR_01,
    # car 3477) ships the left-hand-drive ACU .avpins byte for byte and moves only carLocator_steeringWheel to
    # +X; Forzavista seats and starts it from the right. Without any .avpins (our RHD cars until visual-50) the
    # start sequence fell back to the left door (owner). EXPANDED_GARAGE_RHD_AUTOVISTA=off restores that.
    if driver_side != record["driver_side"] and os.environ.get("EXPANDED_GARAGE_RHD_AUTOVISTA") == "off":
        return None, {"donor": record["donor"], "generated": False,
                      "reason": "donor has the opposite driver side (EXPANDED_GARAGE_RHD_AUTOVISTA=off)"}
    fit_points = dict(record["fit_points"])
    if driver_side != record["driver_side"] and "carLocator_steeringWheel" in fit_points:
        # The wheel sits on the other side: mirror it for the axis fit only (the file itself stays as the donor's).
        x, y, z = fit_points["carLocator_steeringWheel"]
        fit_points["carLocator_steeringWheel"] = (-x, y, z)
    donor = [{"name": name, "matrix": [0.0] * 12 + list(xyz) + [1.0]} for name, xyz in fit_points.items()]
    coefficients, residual = fit_axes(points, donor)
    root = ET.fromstring(record["avpins"])
    referenced, moved = set(), 0
    # Right-hand drive: the donor template (FOR_FocusRS_17) places the seat views and the StartCar pin in car
    # space on the left (StartCar at X -0.225 under Locator="root", gated by InLeftFrontSeat), so the Integra
    # still got in and started from the left (owner, visual-51). Car-space positions and headings are mirrored
    # in X: the "left front seat" state then is the driver's seat on the right. Locator-relative offsets stay.
    mirror = driver_side != record["driver_side"] and os.environ.get("EXPANDED_GARAGE_RHD_MIRROR") != "off"
    # =positions: only Pos and Yaw mirrored, as visual-51 to fix09.
    full_mirror = os.environ.get("EXPANDED_GARAGE_RHD_MIRROR") != "positions"

    def walk(node, frame):
        nonlocal moved
        if popups and node.get("Cinematic") in POPUP_CINEMATICS:
            # Native pop-ups (HON_NSXR_92) raise the lamps with the light: headlightsonandup / headlightsoffanddown.
            node.set("Cinematic", POPUP_CINEMATICS[node.get("Cinematic")])
        if mirror and full_mirror:
            # Door cinematics and side locators by side code (opendoorLF, wheelLF, quarterPanelLR); a locator
            # only when the car has its mirror image.
            for key in ("Cinematic", "Locator", "TransitionLocator"):
                value = (node.get(key) or "").strip()
                if value in ("", "root"):
                    continue
                swapped = mirrored_name(value)
                if key == "Cinematic" or swapped in locator_names:
                    node.set(key, swapped)
        frame = node.get("Locator", frame)
        if node.get("Locator", "").strip():
            referenced.add(node.get("Locator"))
        if node.tag == "Pos" and frame == "root":
            for axis, (a, b) in zip("XYZ", coefficients):
                value = a * float(node.get(axis)) + b
                if mirror and axis == "X":
                    value = -value   # about the car's centre line
                node.set(axis, f"{value:.6f}")
            moved += 1
        if mirror and node.tag == "Axis" and frame == "root" and node.get("Yaw") is not None:
            node.set("Yaw", f"{(360.0 - float(node.get('Yaw'))) % 360.0:.6f}")
        if mirror and full_mirror:
            # Transition points (SetView, under TransitionLocator="root") are car-space positions too: they stayed
            # on the left, so getting in on the right swung the camera left and back (our RHD Integra Type R:
            # transition X -0.750, seat view +0.274; fh4-accessory-motion-research).
            if (node.get("TransitionLocator") or "").strip() == "root" and node.get("TransitionPoint.x") is not None:
                values = [float(node.get(f"TransitionPoint.{a}")) for a in "xyz"]
                if any(values):
                    for axis, (a, b), value in zip("xyz", coefficients, values):
                        value = a * value + b
                        node.set(f"TransitionPoint.{axis}", f"{(-value if axis == 'x' else value):.6f}")
            # Sides by their physical place: the native RHD HON_NSXR_92 gets in through GetInRightFrontSide into
            # RightFrontSeatView and starts from InRightFrontSeat. The mirrored file swaps every side name.
            for key in ("Name", "State"):
                if node.get(key):
                    node.set(key, SIDE_WORD.sub(lambda m: "Right" if m[0] == "Left" else "Left", node.get(key)))
        for child in node:
            walk(child, frame)

    walk(root, "root")
    seat_views(root, locator_names, referenced)
    # Two-door cars: the four-door donor's rear-door pins switched off (EXPANDED_GARAGE_REAR_DOORS=on keeps them).
    hidden = []
    if not rear_doors and os.environ.get("EXPANDED_GARAGE_REAR_DOORS") != "on":
        for poi in root.iter("PointOfInterest"):
            visibility = poi.find("Visibility")
            if REAR_POI.search(poi.get("Name", "")) and visibility is not None:
                visibility.set("Enabled", "0")
                hidden.append(poi.get("Name"))
    # Active rear wing (fh4_aero): the native Raise / Lower Wing pins (POR_911TurboS_14) at their donor offset from
    # the wing, closed at start as in the 210 native files that set ActiveAeroClosed.
    aero_pins = []
    if aero_anchor is not None:
        aero = json.loads(files(__package__).joinpath(AERO_PINS_FILE).read_text(encoding="utf-8"))
        offset = np.asarray(aero_anchor, float) - np.asarray(aero["wing_locator"], float)
        states = root.find("InitialStates")
        if states is None:
            states = ET.Element("InitialStates")
            root.insert(0, states)
        if not any(n.get("State") == aero["initial_state"] for n in states):
            ET.SubElement(states, "Set", State=aero["initial_state"], OverrideMode="Add")
        existing = {poi.get("Name") for poi in root.iter("PointOfInterest")}
        for text in aero["pins"]:
            poi = ET.fromstring(text)
            if poi.get("Name") in existing:
                continue
            pos = poi.find("Visibility/Pos")
            for axis, delta in zip("XYZ", offset):
                pos.set(axis, f"{float(pos.get(axis)) + delta:.6f}")
            root.append(poi)
            aero_pins.append(poi.get("Name"))
    unknown = sorted(r for r in referenced if r != "root" and r not in locator_names)
    if unknown:
        raise ValueError(f"Autovista references locators the car lacks: {unknown}")
    data = b"\xef\xbb\xbf" + ET.tostring(root, encoding="utf-8")
    return data, {"donor": record["donor"], "donor_sha256": record["donor_sha256"],
                  "template": root.get("Template"), "moved_root_positions": moved,
                  "max_hardpoint_residual_m": residual, "referenced_locators": sorted(referenced),
                  "driver_side": driver_side, "donor_driver_side": record["driver_side"], "mirrored_x": mirror,
                  "rear_doors": rear_doors, "hidden_rear_pins": hidden, "aero_pins": aero_pins}


# Front seat views on the car's seat camera locators, as native .avpins (ACU_IntegraR_01, ACU_RSXTypeS_02:
# View Locator="carLocator_seatCamLF"). The donor template's views are car-space points fitted through the lamp
# and wheel hardpoints: on our RHD Integra the driver's view sat 11 cm toward the centre and 6 cm low against the
# seat camera (owner, fix10: view, height and position off against the native Acura Integra). Our seat cameras
# come from the FOR_FiestaST_14 offsets to the steering spindle, and the Fiesta's own seat views lie on its seat
# cameras (view - seatCam: +-9 mm across, 2 mm forward). EXPANDED_GARAGE_SEAT_VIEW=template keeps the donor views.
SEAT_VIEWS = {"LeftFrontSeatView": ("carLocator_seatCamLF", 0.009), "RightFrontSeatView": ("carLocator_seatCamRF", -0.009)}


def seat_views(root, locator_names, referenced):
    if os.environ.get("EXPANDED_GARAGE_SEAT_VIEW") == "template":
        return
    for view in root.iter("View"):
        name = view.get("Name")
        if name not in SEAT_VIEWS or SEAT_VIEWS[name][0] not in locator_names:
            continue
        locator, across = SEAT_VIEWS[name]
        view.set("Locator", locator)
        referenced.add(locator)
        pos = view.find("Pos")
        if pos is None:
            pos = ET.SubElement(view, "Pos")
        pos.set("X", f"{across:.6f}")
        pos.set("Y", "0.000000")
        pos.set("Z", "0.002000")
        if view.find("Direction") is None:
            # Native seat views look straight ahead (ACU_IntegraR_01 Direction Yaw 0).
            direction = ET.Element("Direction", Yaw="0.000000")
            view.insert(list(view).index(pos) + 1, direction)


def validate_autovista(data, locator_names):
    root = ET.fromstring(data.decode("utf-8-sig"))
    if root.tag != "PointsOfInterest" or not root.get("Template"):
        raise ValueError("Unexpected Autovista envelope")
    refs = {n.get("Locator") for n in root.iter() if (n.get("Locator") or "").strip()}
    unknown = sorted(r for r in refs if r != "root" and r not in locator_names)
    if unknown:
        raise ValueError(f"Autovista references unknown locators {unknown}")
    for pos in root.iter("Pos"):
        if any(not np.isfinite(float(pos.get(a))) for a in "XYZ"):
            raise ValueError("Non-finite Autovista position")
    return root.get("Template")
