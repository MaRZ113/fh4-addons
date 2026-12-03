"""FM5 Xbox One source profile over the FM6 path (``import-fm5``).

FM5 has FM6's install layout (``db/gamedb.slt``, ``stringtables/EN.zip``, ``audio/fmod/durango/<car>.bank``,
``ui/textures/Thumbnails.zip``) with FH2's Grub 1.0 bundles and LSB2 strings (shared with ``fh2.Source``). It
differs from both in three places:

- no ``lights.bin`` and no light library at all (FM5 has no night): each car's emitters come from an FM6 light
  donor (``durango.transplant_lights``), the FM6 car sharing the most lamp models by path, same make first;
- ``physicsdefinition`` v13 point clouds carry flags 0x705 (FM6 0xF05); the hull is otherwise FM6's;
- no ``CarEngineEventMapping.xml``: the engine event is the media name (the default of ``fm7.source_sound``).
"""

from difflib import SequenceMatcher
from functools import partial
from pathlib import Path
import re
import struct

from . import durango, fh2, fm6, fm7, fm7_assets as assets, grub10


PILOTS = ("MCL_P1LCE_13", "BMW_M3Touring_12", "INF_Q50_14", "LOT_E21_13")
SOURCE_CLOUD_FLAGS = 0x705


def collision(data, open_wheel=False):
    """FM5 v13 hull: FM6's profile with point-cloud flags 0x705; the flags are not carried to FH4."""
    raw = bytearray(data)
    if len(raw) < 140 or struct.unpack_from("<I", raw, 8) != (13,):
        raise ValueError("Expected the sampled FM5 v13 vehicle collision profile")
    shapes, = struct.unpack_from("<I", raw, 136)
    cursor, flags_seen = 140, []
    for _ in range(shapes):
        if cursor + 56 > len(raw):
            raise ValueError("Truncated FM5 v13 point cloud")
        _, size, flags = struct.unpack_from("<IIQ", raw, cursor)
        if flags not in (SOURCE_CLOUD_FLAGS, 0xF05):
            raise ValueError(f"Unexpected FM5 v13 point cloud flags {flags:#x}")
        flags_seen.append(flags)
        struct.pack_into("<Q", raw, cursor + 8, 0xF05)
        cursor += 8 + size
    payload, result = assets.collision(bytes(raw), open_wheel, source_version=13)
    result["source_cloud_flags"] = [f"{f:#x}" for f in flags_seen]
    return payload, result


def model_key(name):
    """Make code and model words of a media name, without race numbers, year and FM5 edition suffixes."""
    make, *words = name.split("_")
    words = [w for w in words if not w.isdigit()]
    return make.casefold(), re.sub(r"(lce|fm)$", "", "".join(words).casefold())


class Archive(fh2.Lifted):
    """FM5 car archive with the transplanted ``lights.bin`` (FM5 ships none)."""

    def __init__(self, inner, source):
        super().__init__(inner)
        self.source = source
        self.names = {**inner.names, "lights.bin": None}

    def read(self, name):
        if name == "lights.bin":
            return self.source.lights_for(self)
        return super().read(name)


class Source(fh2.Source):
    game = "fm5"
    collision = staticmethod(collision)

    def __init__(self, stack, root, reader, *, fh4_root, fm6_root):
        self.fh4_root, self._target = fh4_root, None
        self.root = root if (root / "media").is_dir() else root / "Mount"
        self.stack, self.reader = stack, reader
        self.base = self.pc = self.root / "media"
        self.database = self.base / "db/gamedb.slt"
        if not self.database.is_file():
            raise ValueError(f"FM5 GameDB not found: {self.database}")
        self.locale = assets.Archive(stack, self.base / "stringtables/EN.zip", reader)
        self.strings = {}
        self.cars = {p.stem.casefold(): p for p in (self.base / "cars").glob("*.zip")}
        self.banks = {p.stem.casefold(): p for p in (self.base / "audio/fmod/durango").glob("*.bank")}
        # Thumbnails of cars added by FM5 updates (May14Update.zip, ...) sit in the data_bound archives.
        self.thumbnails = [assets.Archive(stack, p, reader) for p in
                           [self.base / "ui/textures/Thumbnails.zip",
                            *sorted((self.base / "ui/textures/data_bound").glob("*Update*.zip"))]]
        self.libraries = fm6.SourceLibraries(self, fh2.Lifted(assets.Libraries(stack, self.root, reader, fm7=False)))
        self.engine_events = {}
        # Light donors: FM6 cars and FM6's shared light preset library (FM5 has neither).
        self.fm6 = fm6_root / "Mount/media" if (fm6_root / "Mount/media").is_dir() else fm6_root / "media"
        lib = self.fm6 / "cars/_library"
        if not (lib / "lightpresets.bin").is_file():
            raise ValueError(f"FM6 light library not found for FM5 light donors: {lib}")
        self.presets = assets.light_presets((lib / "lightpresets.bin").read_bytes(),
                                            (lib / "lightpresets.bin_debug").read_bytes())
        self.donor_cars = {p.stem.casefold(): p for p in (self.fm6 / "cars").glob("*.zip")}
        self._donor_lamps, self._lights, self.light_donors = {}, {}, {}

    def car(self, name):
        if name.casefold() not in self.cars:
            raise ValueError(f"FM5 vehicle archive unavailable: {name}")
        return Archive(assets.Archive(self.stack, self.cars[name.casefold()], self.reader), self)

    def car_members(self, archive):
        members = fm6.Source.car_members(self, archive)
        members["lights.bin"] = self.lights_for(archive)
        return members

    def donor_lamps(self, name):
        """Relative paths of the models an FM6 car's lights attach to."""
        if name not in self._donor_lamps:
            archive = assets.Archive(self.stack, self.donor_cars[name], self.reader)
            prefix = f"game:/media/cars/{name}/"
            attachments, _, _ = assets.source_lights(archive.read("lights.bin"))
            self._donor_lamps[name] = {assets.key(p)[len(prefix):] for p, _ in attachments
                                       if assets.key(p).startswith(prefix)}
        return self._donor_lamps[name]

    def choose_donor(self, name, models):
        """The FM6 car whose lights attach to the most of this car's models; same make, nearest model name."""
        make, model = model_key(name)
        year = int(name.rsplit("_", 1)[1]) if name.rsplit("_", 1)[1].isdigit() else 0

        def rank(candidate, lamps):
            other_make, other_model = model_key(candidate)
            tail = candidate.rsplit("_", 1)[1]
            return (len(lamps & models), other_make == make, SequenceMatcher(None, model, other_model).ratio(),
                    -abs(((int(tail) if tail.isdigit() else 0) - year + 50) % 100 - 50), candidate)

        same_make = [c for c in self.donor_cars if model_key(c)[0] == make]
        pool = [(rank(c, self.donor_lamps(c)), c) for c in same_make]
        best = max(pool, default=None)
        if best is None or not best[0][0] or best[0][0] < len(self.donor_lamps(best[1])) // 2:
            pool += [(rank(c, self.donor_lamps(c)), c) for c in self.donor_cars if c not in same_make]
            best = max(pool)
        if not best[0][0]:
            raise ValueError(f"No FM6 light donor shares a lamp model with {name}")
        return best[1]

    def lights_for(self, archive):
        media = Path(str(archive.file)).stem.casefold()
        if media not in self._lights:
            inner = archive.inner if isinstance(archive, Archive) else archive
            names = [n for n in inner.names if n.endswith(".modelbin") and "/" in n]
            members = {n: inner.read(n) for n in names}
            models = {n for n in names if "/exterior/" in n or "/interior" in n}
            donor = self.choose_donor(media, models)
            source = assets.Archive(self.stack, self.donor_cars[donor], self.reader)
            donor_members = {n: source.read(n) for n in self.donor_lamps(donor) if n in source.names}
            donor_members = {n: grub10.lift(raw) for n, raw in donor_members.items()}
            lifted = {n: grub10.lift(raw) for n, raw in members.items() if n in donor_members}
            skeleton = f"scene/{media}_skeleton.modelbin"
            bones = [b for b, _ in assets.skeleton_world(grub10.lift(inner.read(skeleton)))]
            donor_bones = [b for b, _ in assets.skeleton_world(source.read(f"scene/{donor}_skeleton.modelbin"))]
            data, report = durango.transplant_lights(
                source.read("lights.bin"), f"game:/media/cars/{donor}/", donor_members, donor_bones,
                f"game:/media/cars/{media}/", lifted, bones)
            self._lights[media] = data
            self.light_donors[media] = {"fm6_donor": donor, **report,
                                        "unlit_lamp_models": sorted(n for n in models if "lights/" in n
                                                                    and n not in report["lit_models"])}
        return self._lights[media]

    def prepare_dependencies(self, archive, members):
        report = super().prepare_dependencies(archive, members)
        report["light_donor"] = self.light_donors[Path(str(archive.file)).stem.casefold()]
        return report

    def thumbnail(self, ordinal):
        member = f"thumbnail_{ordinal}_big.swatchbin"
        for archive in self.thumbnails:
            if member in archive.names:
                return grub10.lift(archive.read(member)), str(archive.file)
        raise ValueError(f"FM5 thumbnail unavailable: {ordinal}")

    def manufacturer_logo(self, code, *, large, hires):
        filename = "Manufacturer_Logos_Large.zip" if large else "Manufacturer_Logos.zip"
        archive = assets.Archive(self.stack, self.base / "ui/textures/data_bound" / filename, self.reader)
        raw = grub10.lift(archive.read(f"manu_logo_{code.casefold()}.swatchbin"))
        image = self.decode_art(raw)
        flags, = struct.unpack_from("<I", fm6.xbox_header(raw), 31)
        size = tuple(axis * 2 for axis in image.size) if hires else image.size
        return fm6.fh4_thumbnail.native_swatch(image, size, straight_alpha=not bool(flags & (1 << 27)))


def default_fm6_root(fm5_root):
    """FM6 next to FM5 (``…/Forza Motorsport 5/FM5`` -> ``…/Forza Motorsport 6/FM6``)."""
    return fm5_root.resolve().parent.parent / "Forza Motorsport 6" / "FM6"


def command(args):
    fm6_root = (args.fm6_root or default_fm6_root(args.fm5_root)).resolve()
    report = fm7.build(args.fm5_root.resolve(), args.fh4_root.resolve(), args.car or PILOTS,
                       args.out.resolve(), args.crypto.resolve(), args.studio.resolve(),
                       args.source_tools.resolve(), open_wheel=args.open_wheel_v29,
                       source_profile=partial(Source, fh4_root=args.fh4_root.resolve(), fm6_root=fm6_root))
    print(f"{len(report['cars'])} FM5 cars staged at {args.out.resolve()}")


def verify_command(args):
    fm6.verify_command(args, game="fm5", collision_version=13)
