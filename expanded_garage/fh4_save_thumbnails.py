"""Take FH4's own autoshow-style renders of converted cars from the save and make them the cars' thumbnails.

When a car is bought FH4 renders `GarageThumbnail_<CarId>_<yyyymmddhhmmss>.bigThumb.png` (816x459, straight alpha,
transparent around the car) into the save, with the camera, light and frame of the shipped autoshow thumbnails.
For every converted car (`EG_` in Data_Car) the newest render:
  1. is copied to the preferred-thumbnail folder as `<MediaName>.png` (`fh4_thumbnail.preferred_directory`),
     so every later build of that car uses it instead of the source game's art or a placeholder;
  2. is packed into `media/stripped/RC<CarId>.zip` and `RC<CarId>HiRes.zip` under `--out`, ready to install as
     an overlay above the live stack.

Buy the car stock, in its factory colour: the render shows the car as it was bought.

usage: python -m expanded_garage.fh4_save_thumbnails --db <decrypted gamedb.sqlite> --out <package dir>
       [--save <remote folder>] [--car <MediaName> ...] [--all]
Without --all only cars whose render differs from the preferred file already saved are packed.
"""

import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3

from . import fh4_thumbnail

NAME = re.compile(r"GarageThumbnail_(\d+)_(\d{14})\.bigThumb\.png$", re.IGNORECASE)


def default_save():
    return Path(os.environ.get("APPDATA", "")) / "Goldberg SteamEmu Saves" / "1293830" / "remote"


def newest_renders(save):
    """{CarId: path of the newest bigThumb render}."""
    newest = {}
    for path in Path(save).iterdir():
        match = NAME.match(path.name)
        if match:
            car, stamp = int(match[1]), match[2]
            if car not in newest or stamp > newest[car][0]:
                newest[car] = (stamp, path)
    return {car: path for car, (_, path) in newest.items()}


def converted_cars(db):
    with closing(sqlite3.connect(db)) as connection:
        return dict(connection.execute(
            "SELECT Id, MediaName FROM Data_Car WHERE MediaName LIKE 'EG\\_%' ESCAPE '\\'"))


def harvest(db, out, save=None, cars=None, everything=False):
    directory = fh4_thumbnail.preferred_directory()
    if directory is None:
        raise SystemExit("EXPANDED_GARAGE_THUMBNAILS=off: nowhere to keep the renders")
    directory.mkdir(parents=True, exist_ok=True)
    renders = newest_renders(save or default_save())
    wanted = {c.casefold() for c in cars or ()}
    report = {"packed": [], "unchanged": [], "not_bought": []}
    for car_id, media in sorted(converted_cars(db).items()):
        if wanted and media.casefold() not in wanted and media[3:].casefold() not in wanted:
            continue
        render = renders.get(car_id)
        if render is None:
            report["not_bought"].append(media)
            continue
        preferred = directory / f"{media}.png"
        data = render.read_bytes()
        same = preferred.is_file() and sha256(preferred.read_bytes()).digest() == sha256(data).digest()
        if not same:
            shutil.copyfile(render, preferred)
        if same and not everything:
            report["unchanged"].append(media)
            continue
        fh4_thumbnail.write_framed_thumbnails(out, car_id, preferred)
        report["packed"].append({"car": media, "id": car_id, "render": render.name})
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--save", type=Path)
    parser.add_argument("--car", action="append")
    parser.add_argument("--all", action="store_true")
    args = parser.parse_args(argv)
    report = harvest(args.db, args.out, args.save, args.car, args.all)
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
