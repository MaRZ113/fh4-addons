"""Extract the native Autovista wing pins (OpenActiveAero / CloseActiveAero) and the donor's wing locator.

Converted cars with an active rear wing (fh4_aero) get these two points of interest beside their own wing: the
pins keep their offset from the donor's carLocator_wing. Their PartVisibilityAffects (the donor's own wing upgrade
part id) is dropped. Writes expanded_garage/fh4-autovista-aero-v1.json.

    python -m expanded_garage.research.extract_autovista_aero <media/cars/POR_911TurboS_14.zip>
"""

import argparse
import hashlib
import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from zipfile import ZipFile

PINS = ("OpenActiveAero", "CloseActiveAero")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("donor", type=Path)
    parser.add_argument("--out", type=Path, default=Path(__file__).resolve().parents[1] / "fh4-autovista-aero-v1.json")
    args = parser.parse_args()
    media = args.donor.stem
    with ZipFile(args.donor) as z:
        names = {n.lower(): n for n in z.namelist()}
        root = ET.fromstring(z.read(names[f"{media.lower()}.avpins"]).decode("utf-8-sig"))
        locators = z.read(names["locators.xml"]).decode("utf-8", "replace")
    block = next(b for b in re.findall(r"<Locator .*?</Locator>", locators, re.S) if '"carLocator_wing"' in b)
    m = dict(re.findall(r'value\._(\d\d)="([^"]*)"', block))
    wing = [float(m["41"]), float(m["42"]), float(m["43"])]
    pins = []
    for poi in root.iter("PointOfInterest"):
        if poi.get("Name") in PINS:
            visibility = poi.find("Visibility")
            if visibility.get("Locator") != "root":
                raise SystemExit(f"{poi.get('Name')} is not placed in car space")
            for affects in visibility.findall("PartVisibilityAffects"):
                visibility.remove(affects)
            pins.append(ET.tostring(poi, encoding="unicode").strip())
    if len(pins) != len(PINS):
        raise SystemExit(f"Donor lacks {PINS}")
    record = {"format": "fh4-autovista-aero-v1", "donor": media,
              "donor_sha256": hashlib.sha256(args.donor.read_bytes()).hexdigest(),
              "wing_locator": wing, "initial_state": "ActiveAeroClosed", "pins": pins}
    args.out.write_text(json.dumps(record, indent=1) + "\n", encoding="utf-8")
    print(f"{args.out}: {PINS} from {media}, wing locator {wing}")


if __name__ == "__main__":
    main()
