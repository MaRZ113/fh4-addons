"""FH2 Xbox One source profile over the FM6 path (``import-fh2``).

FH2 ships FM6's model, texture and animation formats one generation earlier (Grub 1.0, see ``grub10``) and an
FH4-like install layout (``stripped/gamedbRC.slt``, ``stripped/stringtables``, thumbnails and logos in
``stripped/RC*.zip``). Its data files are read by ``durango``: LSB2 strings, ``physicsdefinition`` v20 and
``lights.bin`` v1 with a per-car ``lightpresets.bin``. The Fast & Furious expansion is a second complete install
(``fastandfurious/Mount``, its own GameDB and cars): pass that root for its cars.
"""

from functools import partial
from pathlib import Path
import struct

from . import durango, fm6, fm7, fm7_assets as assets, fm7_audio, fm7_catalogue, grub10


PILOTS = ("ALF_Giulietta_11", "JEE_Wagoneer_91", "TES_ModelS_14", "PG_BoxTruck_14")
# FH2 compound families without an FH4 namesake. "9_Offroad" is FH2's off-road upgrade offered on every car
# (road friction close to grand touring, offroad curve set): FH4's all-terrain (IsOffroad=1). "20_Truck" is the
# stock tyre of FH2's traffic box truck and bus (touring-like friction): FH4's modern low performance.
TIRE_FAMILIES = {**fm7_catalogue.TIRE_FAMILIES, "offroad": "allterrain", "truck": "modernlowperformance"}


class Lifted:
    """Archive view handing the importer Grub 1.1 bundles with FM6 vertex formats."""

    def __init__(self, inner):
        self.inner = inner
        self.file = getattr(inner, "file", None)
        self.names = getattr(inner, "names", None)

    def read(self, name):
        raw = self.inner.read(name)
        return grub10.lift(raw) if grub10.version(raw) == (1, 0) else raw

    def __contains__(self, path):
        return path in self.inner


class Source(fm6.Source):
    game = "fh2"
    collision = staticmethod(lambda data, open_wheel=False: durango.collision_v20(data))
    import_catalogue = staticmethod(partial(fm7_catalogue.import_rows, normalize_defaults=durango.target_defaults,
                                            tire_families=TIRE_FAMILIES))

    def __init__(self, stack, root, reader, *, fh4_root):
        self.fh4_root, self._target = fh4_root, None
        self.root = root if (root / "media").is_dir() else root / "Mount"
        self.stack, self.reader = stack, reader
        self.base = self.pc = self.root / "media"
        self.database = self.base / "stripped/gamedbRC.slt"
        if not self.database.is_file():
            raise ValueError(f"FH2 GameDB not found: {self.database}")
        self.locale = assets.Archive(stack, self.base / "stripped/stringtables/EN.zip", reader)
        self.strings = {}
        self.cars = {p.stem.casefold(): p for p in (self.base / "cars").glob("*.zip")}
        # The Fast & Furious install lacks the paired control car (HON_CivicTypeR_97): take it from the base game.
        base_game = self.root.parent.parent / "forzahorizon2/Mount/media/cars"
        if fm7.CONTROL.casefold() not in self.cars and base_game.is_dir():
            self.cars[fm7.CONTROL.casefold()] = base_game / f"{fm7.CONTROL}.zip"
        bank_root = self.base / "audio/fmodanthem/durango"
        self.banks = {p.stem.casefold(): p for p in bank_root.glob("PG_*.bank")}
        self.thumbnails = [assets.Archive(stack, p, reader) for p in
                           sorted((self.base / "stripped").glob("RC*.zip"), key=lambda p: int(p.stem[2:] or 0))]
        self.presets = {}
        self.libraries = fm6.SourceLibraries(self, Lifted(assets.Libraries(stack, self.root, reader, fm7=False)))
        self.engine_events = {}

    def text(self, table, value, default=None):
        if not isinstance(value, str) or not value.startswith("_&"):
            return value
        if table not in self.strings:
            if table + ".str" not in self.locale.names:
                if default is not None:
                    return default
                raise ValueError(f"{self.game.upper()} strings table missing: {table}")
            self.strings[table] = durango.lsb2_strings(self.locale.read(table + ".str"))
        found = self.strings[table].get(durango.lsb2_key(value), default)
        if found is None:
            raise ValueError(f"{self.game.upper()} {table} lacks string {value}")
        return found

    def car(self, name):
        if name.casefold() not in self.cars:
            raise ValueError(f"{self.game.upper()} vehicle archive unavailable: {name}")
        return Lifted(assets.Archive(self.stack, self.cars[name.casefold()], self.reader))

    def car_members(self, archive):
        members = super().car_members(archive)
        members["lights.bin"], self.presets = durango.lights_v2(
            members["lights.bin"], members["lightpresets.bin"], archive.read("lightpresets.bin_debug"))
        return members

    def prepare_dependencies(self, archive, members):
        if self._target is None:
            self._target = assets.Libraries(self.stack, self.fh4_root, self.reader, fm7=False)
        media = Path(str(archive.file)).stem.casefold()
        report = {"library_materials": durango.carry_library_materials(members, self.libraries, self._target, media)}
        if neutral := durango.neutral_missing_ao(members, media):
            report["neutral_missing_swatch_ao"] = neutral
        report.update(super().prepare_dependencies(archive, members))
        return report

    def adapt_material_shaders(self, members, media, target):
        return fm6.adapt_material_shaders(members, media, target, durango.local_shader_families(members, media, target))

    def engine_paths(self, event):
        config = self.base / "audio/cars" / f"{event}.xml"
        bank = self.banks.get(f"pg_{event}".casefold(), self.base / "audio/fmodanthem/durango" / f"PG_{event}.bank")
        return config, bank

    def thumbnail(self, ordinal):
        member = f"thumbnail_{ordinal}_big.swatchbin"
        for archive in self.thumbnails:
            if member in archive.names:
                return grub10.lift(archive.read(member)), str(archive.file)
        raise ValueError(f"{self.game.upper()} thumbnail unavailable: {ordinal}")

    def manufacturer_logo(self, code, *, large, hires):
        member = f"{'l_' if large else ''}manu_logo_{code.casefold()}.swatchbin"
        archive = next((a for a in self.thumbnails if member in a.names), None)
        if archive is None:
            raise ValueError(f"{self.game.upper()} manufacturer logo unavailable: {code}")
        raw = grub10.lift(archive.read(member))
        image = self.decode_art(raw)
        flags, = struct.unpack_from("<I", fm6.xbox_header(raw), 31)
        size = tuple(axis * 2 for axis in image.size) if hires else image.size
        return fm6.fh4_thumbnail.native_swatch(image, size, straight_alpha=not bool(flags & (1 << 27)))


def command(args):
    report = fm7.build(args.fh2_root.resolve(), args.fh4_root.resolve(), args.car or PILOTS,
                       args.out.resolve(), args.crypto.resolve(), args.studio.resolve(),
                       args.source_tools.resolve(), open_wheel=args.open_wheel_v29,
                       source_profile=partial(Source, fh4_root=args.fh4_root.resolve()))
    print(f"{len(report['cars'])} FH2 cars staged at {args.out.resolve()}")


def verify_command(args):
    fm6.verify_command(args, game="fh2", collision_version=20)
