"""FM5/FH2 data readers (``durango``, ``fm5``, MNCL lift in ``grub10``) on synthetic files shaped like the games'."""
import struct
import unittest

import numpy as np

from . import durango, fh4_model, fm5, fm7_assets, grub10
from .fh4_vehicle_systems import read_collision


def lsb2(rows):
    """Little-endian LSB2 table with one text section (FH2/FM5 layout: header 36, four section offsets)."""
    text = b"".join(s.encode("utf-16-le") + b"\0\0" for _, s in rows)
    offsets, at = [], 0
    for _, s in rows:
        offsets.append(at)
        at += len(s) + 1
    table = b"".join(struct.pack("<HI", n, o) for (n, _), o in zip(rows, offsets)) + struct.pack("<HI", 0, at)
    section = struct.pack("<II", 8 + len(table) + len(text), len(rows)) + table + text
    end = 36 + len(section)
    return b"LSB2" + struct.pack("<8I", 0, 0x200, 36, 4, 36, end, end, end) + section


def cloud(flags, points):
    packed = np.column_stack((points, np.zeros(len(points)))).astype("<f4").tobytes()
    size = 48 + len(packed)
    return struct.pack("<II6Q", 5, size, flags, 48, len(points), size, 0, 0) + packed


def physics(version, clouds, trailer=8):
    head = bytearray(struct.pack("<QII", 1, version, 1) + bytes(120))
    struct.pack_into("<I", head, 136 - 4, 0)
    return bytes(head[:136]) + struct.pack("<I", len(clouds)) + b"".join(clouds) + bytes(trailer)


BOX = np.array([[x, y, z] for x in (-.9, .9) for y in (-.05, 1.3) for z in (-2.1, 2.2)], np.float32)


def preset_files(names, compiled):
    blocks = b""
    for index in range(compiled):
        body = struct.pack("<BB", 0, 1) + bytes([index]) + bytes(1)
        blocks += struct.pack("<II", 8 + len(body), 1) + body
    lightpresets = struct.pack("<4sIII", b"LDFB", 16 + len(blocks), 1, compiled) + blocks
    pool = b"".join(n.encode() + b"\0" for n in names)
    offsets, at = [], 0
    for n in names:
        offsets.append(at)
        at += len(n) + 1
    name_section = b"NAME" + struct.pack("<II", 12 + 4 * len(names) + len(pool), len(names))
    name_section += struct.pack(f"<{len(names)}I", *offsets) + pool
    head = b"LDIB" + struct.pack("<II", 0, 2) + b"car:test".ljust(256, b"\0")
    prst = b"PRST" + struct.pack("<III", 12, len(names), compiled)
    debug = bytearray(head + prst + name_section)
    struct.pack_into("<I", debug, 4, len(debug))
    return lightpresets, bytes(debug)


def lights_v1(paths, emitters):
    out = struct.pack("<III", 0xDEADBEEF, 1, len(paths))
    out += b"".join(fh4_model.string(p) + struct.pack("<H", 1) for p in paths)
    out += struct.pack("<I", len(emitters))
    for preset, flags, att, pos in emitters:
        out += struct.pack("<III", preset, flags, att) + struct.pack("<16f", *pos, 0, 0, 0, 1, *pos, 0, 0, 0, 1)
    return out + struct.pack("<I", 0)


class StringsTest(unittest.TestCase):
    def test_lsb2_little_endian(self):
        raw = lsb2([(524, "VW Scirocco R"), (589, "Ford Mustang '69"), (7, "Tipo 61 Birdcage")])
        self.assertEqual(durango.lsb2_strings(raw), {524: "VW Scirocco R", 589: "Ford Mustang '69",
                                                     7: "Tipo 61 Birdcage"})
        # FH2 Data_Car.DisplayName "_&3444158956" = 0xcd49b1ec: the text number is the low 16 bits
        self.assertEqual(durango.lsb2_key("_&3444158956"), 0xb1ec)

    def test_rejects_big_endian(self):
        raw = bytearray(lsb2([(1, "a")]))
        raw[12:16] = struct.pack(">I", 36)
        with self.assertRaises(ValueError):
            durango.lsb2_strings(bytes(raw))


class CollisionTest(unittest.TestCase):
    def test_v20_two_clouds_become_fh4_v27(self):
        elevated = BOX.copy()
        elevated[:, 1] = np.maximum(np.maximum(BOX[:, 1], 0), .1)
        floored = BOX.copy()
        floored[:, 1] = np.maximum(BOX[:, 1], 0)
        payload, report = durango.collision_v20(physics(20, [cloud(0x605, floored), cloud(0x305, elevated)]))
        envelope, readback, _ = read_collision(payload)
        self.assertEqual(struct.unpack_from("<I", payload, 8)[0], 27)
        self.assertEqual((report["source_version"], report["source_point_count"]), (20, 8))
        self.assertAlmostEqual(report["source_elevated_plane_m"], .1, places=4)
        self.assertEqual(envelope["shape_count"], 2)
        self.assertTrue(np.array_equal(np.unique(readback[0][1], axis=0), np.unique(floored, axis=0)))

    def test_v20_accepts_separately_authored_elevated_hull(self):
        floored = BOX.copy()
        floored[:, 1] = np.maximum(BOX[:, 1], 0)
        denser = np.concatenate([floored, [[0, .7, 2.2], [0, 1.3, 0]]]).astype(np.float32)
        denser[:, 1] = np.maximum(denser[:, 1], .1)
        _, report = durango.collision_v20(physics(20, [cloud(0x605, floored), cloud(0x305, denser)]))
        self.assertEqual((report["source_point_count"], report["source_elevated_point_count"]), (8, 10))

    def test_v20_rejects_unrelated_second_cloud(self):
        other = BOX.copy() * 2
        with self.assertRaises(ValueError):
            durango.collision_v20(physics(20, [cloud(0x605, BOX), cloud(0x305, other)]))

    def test_fm5_v13_accepts_0x705(self):
        payload, report = fm5.collision(physics(13, [cloud(0x705, BOX)]))
        self.assertEqual(report["source_cloud_flags"], ["0x705"])
        self.assertEqual(report["source_version"], 13)
        self.assertEqual(struct.unpack_from("<I", payload, 8)[0], 27)
        with self.assertRaises(ValueError):
            fm5.collision(physics(13, [cloud(0x305, BOX)]))


class LightsTest(unittest.TestCase):
    def test_v1_preset_indices_become_named_v2(self):
        names = ["PG_Function_Headlight_XENON_A", "PG_Function_TailAndBrake_LED_RED_A", "BrakeLight", "Default"]
        lightpresets, debug = preset_files(names, 2)
        paths = ["game:\\media\\cars\\test\\scene\\exterior\\primarylights\\headlightl_a.modelbin",
                 "game:\\media\\cars\\test\\scene\\exterior\\secondarylights\\taillightl_a.modelbin"]
        v1 = lights_v1(paths, [(0, 0xd, 0, (-.6, .5, 1.9, 0)), (1, 0x45, 1, (-.6, .8, -1.9, 0))])
        v2, presets = durango.lights_v2(v1, lightpresets, debug)
        attachments, emitters, overrides = fm7_assets.source_lights(v2)
        self.assertEqual([p for p, _ in attachments], paths)
        self.assertEqual([(f, a, n) for f, a, _, n in emitters],
                         [(0xd, 0, "pg_function_headlight_xenon_a"), (0x45, 1, "pg_function_tailandbrake_led_red_a")])
        self.assertEqual(emitters[0][2], v1[12 + sum(6 + len(p) for p in paths) + 4 + 12:][:64])
        self.assertEqual(list(presets), ["pg_function_headlight_xenon_a", "pg_function_tailandbrake_led_red_a"])
        self.assertEqual(presets["pg_function_tailandbrake_led_red_a"], [(0, b"\x01")])
        self.assertEqual(overrides, [])

    def test_compiled_count_must_match(self):
        lightpresets, debug = preset_files(["a", "b", "c"], 2)
        bad = bytearray(lightpresets)
        struct.pack_into("<I", bad, 12, 3)
        with self.assertRaises(ValueError):
            durango.preset_names(bytes(bad), debug)

    def test_remap_point_follows_lamp_bounds(self):
        source = (np.array([0., 0, 0]), np.array([1., 2, 4]))
        target = (np.array([10., 10, 10]), np.array([12., 11, 18]))
        self.assertTrue(np.allclose(durango.remap_point(np.array([.5, 1, 1]), source, target), [11, 10.5, 12]))
        flat = (np.array([0., 0, 0]), np.array([1., 0, 1]))
        self.assertTrue(np.allclose(durango.remap_point(np.array([1., 0, 0]), flat, target), [12, 10.5, 10]))

    def test_fm5_model_key(self):
        self.assertEqual(fm5.model_key("MCL_P1LCE_13"), fm5.model_key("MCL_P1_13"))
        self.assertEqual(fm5.model_key("HOL_10_CommodoreVF_13"), ("hol", "commodorevf"))
        self.assertEqual(fm5.model_key("AUD_R8V10FM_10"), ("aud", "r8v10"))


def mncl(colours, wide):
    """Colours are lists of (id, rgb, path) layers (two layers for a two-tone paint)."""
    out = bytearray([len(colours)])
    for layers in colours:
        out.append(len(layers))
        for ident, rgb, path in layers:
            out += struct.pack("<I" if wide else "<H", ident) + struct.pack("<3f", *rgb)
            out += fm7_assets.variable_string(path)
    return bytes(out)


COLOURS = [[(29, (.87, .86, .85), "Game:\\Media\\cars\\_library\\materials\\carcolors\\biancoghiaccio.materialbin")],
           [(29, (.03, .03, .03), "Game:\\Media\\cars\\_library\\materials\\carcolors\\black.materialbin"),
            (2, (.89, .89, .89), "Game:\\Media\\cars\\_library\\materials\\carColors\\AlpineWhite.materialbin")]]


class MaterialsTest(unittest.TestCase):
    def test_mncl_10_widens_ids(self):
        self.assertEqual(grub10.manufacturer_colors_11(mncl(COLOURS, False)), mncl(COLOURS, True))
        with self.assertRaises(ValueError):
            grub10.manufacturer_colors_11(mncl(COLOURS, False) + b"\0")

    def test_library_map_and_parent_rewrite(self):
        lib = durango.LIBRARY_MATERIALS
        target = {lib + "exterior_misc/carpaint.materialbin", lib + "mfr_badges/alf_badge_005.materialbin",
                  lib + "carcolors/biancoghiaccio.materialbin"}
        parents = {lib + "basematerials/carpaint.materialbin", lib + "badges/alf_badge_005.materialbin",
                   lib + "badges/alf_emblem_011.materialbin", lib + "carcolors/biancoghiaccio.materialbin"}
        mapping = durango.library_material_map(parents, target, "alf_giulietta_11")
        self.assertEqual(mapping[lib + "badges/alf_badge_005.materialbin"],
                         (lib + "mfr_badges/alf_badge_005.materialbin", None))
        self.assertEqual(mapping[lib + "basematerials/carpaint.materialbin"],
                         ("game:/media/cars/alf_giulietta_11/materials/_library/basematerials/carpaint.materialbin",
                          "materials/_library/basematerials/carpaint.materialbin"))
        self.assertNotIn(lib + "carcolors/biancoghiaccio.materialbin", mapping)

        mati = fh4_model.Chunk("MATI", (1, 0), fm7_assets.variable_string(
            "Game:\\Media\\Cars\\_Library\\Materials\\BaseMaterials\\CarPaint.materialbin") + b"\x07", ())
        model = fh4_model.bundle([fh4_model.Chunk("MatI", (1, 0), fh4_model.bundle([mati]), ())])
        paths = {p: d for p, (d, _) in mapping.items()}
        rewritten = durango.remap_material_parents(model, paths)
        inner, = fm7_assets.chunks(next(fm7_assets.chunks(rewritten)).data)
        self.assertEqual(inner.data, fm7_assets.variable_string(
            "game:\\media\\cars\\alf_giulietta_11\\materials\\_library\\basematerials\\carpaint.materialbin") + b"\x07")

        colours = durango.manufacturer_colors(mncl(COLOURS, True),
                                              {lib + "carcolors/alpinewhite.materialbin": "game:/x/y.materialbin"})
        two_tone = [COLOURS[1][0], (2, COLOURS[1][1][1], "game:\\x\\y.materialbin")]
        self.assertEqual(colours, mncl([COLOURS[0], two_tone], True))


if __name__ == "__main__":
    unittest.main()
