"""Tests for the FM7-to-FH4 wire conversions and package preflight."""

from contextlib import closing
from pathlib import Path
from struct import pack, pack_into, unpack_from
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import sqlite3
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

import numpy as np

from . import fh4_model, fh4_mtpr, fm7, fm7_assets, fm7_audio, fm7_optics
from .fh4_vehicle_systems import read_collision
from .vehicle_ir import sha256, write_json


class AssetTests(unittest.TestCase):
    def test_native_swap_requires_identity_and_an_existing_stock_curve(self):
        from .fm7_catalogue import ENGINE_IDENTITY, native_swap_engine

        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("CREATE TABLE List_UpgradeEngineCamshaft (EngineID, TorqueCurveFullThrottleID, IsStock);"
                             "CREATE TABLE List_TorqueCurve (TorqueCurveID, NumTorqueValues);")
            source = dict.fromkeys(ENGINE_IDENTITY, 1)
            source.update(MediaName="POR_Test", EngineID=3, MomentInertia=2)
            native = dict(source, MediaName="por_test", MomentInertia=4)
            self.assertFalse(native_swap_engine(source, native, db))
            db.execute("INSERT INTO List_UpgradeEngineCamshaft VALUES (3, 7, 1)")
            db.execute("INSERT INTO List_TorqueCurve VALUES (7, 101)")
            self.assertTrue(native_swap_engine(source, native, db))
            self.assertFalse(native_swap_engine(source, dict(native, CylinderID=2), db))

    def test_scene_upgrade_parent_uses_body_id_space(self):
        upgrade = {"id": 101, "parent": 100, "id_offset": 4, "parent_offset": 8}
        scene = {"media_name": "Test", "ordinal": 1, "ordinal_offset": 0,
                 "groups": [{"type": 41, "upgrades": [upgrade], "shared": []}]}

        def reader(raw):
            ordinal, = unpack_from("<I", raw)
            return SimpleNamespace(strings=[], scene=lambda: {**scene, "ordinal": ordinal})

        records = SimpleNamespace(name="Test", source_id=1, ordinal=2, upgrades=lambda _: {101: 401},
                                  rows={"Data_CarBody": [{"Id": 100}]},
                                  remap={("Data_CarBody", 100): 500})
        with patch.object(fm7.fh4, "previous_readers", return_value=(reader, None)):
            result, _, _ = fm7.scene_with_catalogue(pack("<Iii", 1, 101, 100), records, {})
        self.assertEqual(unpack_from("<Iii", result), (2, 401, 500))

    def test_amber_flare_only_maps_the_matching_turn_geometry(self):
        function = fm7_optics.FUNCTIONS[0]
        path = "scene/exterior/secondarylights/taillightl_a.modelbin"
        lower = ({function: 69}, np.array([-.65, .50, -2.1]), np.array([-.55, .57, -2.0]))
        upper = ({function: 71}, np.array([-.65, .65, -2.1]), np.array([-.55, .75, -2.0]))
        emitter_at = lambda y: pack("<3f", -.6, y, -2.05) + bytes(52)
        source_rig = ([(path, 0)], [(0x47, 0, emitter_at(.70), "amber_halogen"),
                                   (0x47, 0, emitter_at(.53), "amber_halogen"),
                                   (0x45, 0, emitter_at(.53), "red_halogen")], [])
        members = {path: b"source"}
        flares = set()
        with (patch.object(fm7_optics, "material_sections", return_value={1: lower, 2: upper}),
              patch.object(fm7_optics, "patch_sections", return_value=b"converted") as patch_sections):
            report = fm7_optics.convert_materials(members, source_rig, set(), flares)
        patch_sections.assert_called_once_with(b"source", {2: ({function: fm7_optics.LEFT_TURN}, None)})
        self.assertEqual(flares, {0})
        self.assertEqual(report, {"tail_turn_sections": 1})

    def test_split_lens_requires_adjacent_sections_of_a_common_width(self):
        lower = (np.array([.50, .20, 2.00]), np.array([.56, .23, 2.02]))
        upper = (np.array([.50, .23, 2.00]), np.array([.56, .26, 2.02]))
        records = {1: ({fm7_optics.FUNCTIONS[0]: 13}, *lower),
                   2: ({fm7_optics.FUNCTIONS[0]: 71}, *upper)}
        gap, _ = fm7_optics.split_boundary(records, "head")
        self.assertAlmostEqual(gap, .23)
        self.assertIsNone(fm7_optics.split_boundary(records, "tail"))
        records[2] = (records[2][0], upper[0] + [.1, 0, 0], upper[1] + [.1, 0, 0])
        self.assertIsNone(fm7_optics.split_boundary(records, "head"))

    def test_headlight_projection_has_native_low_and_high_modes(self):
        from .research.extract_light_rig import read_lights

        car = "game:/media/cars/test/"
        path = "scene/exterior/headlightl_a.modelbin"
        pose = pack("<16f", *fh4_model.IDENTITY)
        src = (pack("<III", 0xDEADBEEF, 2, 1) + fh4_model.string(car + path)
               + pack("<HIIII", 9, 1, 0xffffffff, 0x20046, 0) + pose
               + fh4_model.string("projection_halogen_left") + pack("<I", 0))
        tint = pack("<3f", 1, .7, .4)
        fields = [(0, b"\x01"), (11, b"/source.swatch\0"), (2, tint)]

        class Target:
            headlight_projectors = {
                ("l", mode): (mode << 16 | 0x47, [(0, b"\x01"), (11, b"/native.swatchpre\0"),
                                                   (3, pack("<f", 18 if mode == 1 else 120))])
                for mode in (1, 2)}

        rig, lights, details = fm7_assets.convert_lights(
            src, {"projection_halogen_left": fields}, {path: b""}, car, Target())
        attachments, emitters = read_lights(rig)
        self.assertEqual(attachments, [(car + path, 9)])
        self.assertEqual({x["flags"] for x in emitters}, {0x10047, 0x20047})
        self.assertTrue(all(x["attachment"] == 0 for x in emitters))
        self.assertEqual(details["added_projection_modes"], 1)
        self.assertEqual(details["native_front_projectors"], 1)
        table = fm7_assets.read_light_preset_blocks(lights)
        self.assertTrue(all(dict(block)[11] == b"/native.swatchpre\0" for block in table))

    def test_mesh_stream_view_follows_indexed_vertices(self):
        ident = ("Id  ", 0, pack("<I", 0))
        table = (pack("<HI", 1, 8) + b"POSITION" + pack("<H4h3iII", 1, 0, 0, 0, 0, 13, -1, 0, 49, 0))
        ib = pack("<IIHBBi3H", 3, 6, 2, 0, 0, 0, 1, 2, 4)
        vb = pack("<IIHBBi", 8, 64, 8, 0, 0, 0) + bytes(range(64))
        mesh = bytearray(79)
        pack_into("<BH6i", mesh, 20, 0, 4, 0, 0, 0, 2, 3, 1)
        pack_into("<Iii4I", mesh, 51, 3, 0, 1, 0, 0, 8, 0)
        bundle = fh4_model.bundle([fh4_model.Chunk("VLay", (1, 1), table, (ident,)),
                                   fh4_model.Chunk("IndB", (1, 0), ib, (ident,)),
                                   fh4_model.Chunk("VerB", (1, 0), vb, (ident,)),
                                   fh4_model.Chunk("Mesh", (1, 9), mesh, ())])
        _, geometry = fm7_assets.fh4.previous_readers()
        (streams, (token,)), = fm7_assets.buffer_views(bundle, geometry, 8)
        self.assertEqual(token[-2:], (24, 4))
        self.assertEqual(streams[token][1].tobytes(), bytes(range(24, 56)))

    def test_dashboard_sprite_premultiplies_alpha_and_retains_opaque_colour(self):
        path = "ui/textures/indicators.swatchbin"
        header = bytearray(88)
        pack_into("<IIIHBB", header, 24, 3, 1, 1, 1, 1, 0)
        pack_into("<I", header, 64, 13)
        pixels = bytes((23, 160, 24, 0, 238, 8, 8, 4, 26, 156, 46, 255))
        sprite = fh4_model.bundle([fh4_model.Chunk("TXCB", (0, 0), pixels, (("TXCH", 0, header),))])
        dash = b'<Canvas><Image Source="game:/media/cars/test/UI/Textures/Indicators.PNG"/></Canvas>'
        members = {path: sprite, "ui/test.xaml": dash}
        self.assertEqual(fm7_assets.ui_sprites(members), [path])
        result, = fm7_assets.chunks(members[path])
        self.assertEqual(result.data, bytes((0, 0, 0, 0, 4, 0, 0, 4, 26, 156, 46, 255)))
        self.assertEqual(result.meta[0][2][39], 2)
        self.assertEqual(members["ui/test.xaml"], dash)
        self.assertEqual(fm7_assets.ui_sprites(members), [])

    def test_promotes_motorsport_alpha_metadata_with_the_mesh_bucket(self):
        instance = fh4_model.bundle([fh4_model.Chunk("MATI", (1, 0), b"\x01x",
                                                     (("ATST", 1, b"\x01"),))])
        mesh = bytearray(79)
        pack_into("<h", mesh, 2, 7)
        pack_into("<H", mesh, 14, 0x3c)
        source = fh4_model.bundle([fh4_model.Chunk("MatI", (1, 0), instance, (("Id  ", 0, pack("<I", 7)),)),
                                  fh4_model.Chunk("Mesh", (1, 9), mesh, ())])
        converter = fm7_assets.Materials("test", {}, {}, {})
        material = next(fm7_assets.chunks(converter.patch_bundle(source)))
        self.assertEqual(next(fm7_assets.chunks(material.data)).meta, (("ATST", 2, b"\x01\x01"),))

    def test_shader_vertex_declarations_are_read_across_permutations(self):
        declarations = pack("<7I", 2, 1, 10, 0x25, 1, 11, 0x44e)
        shader = fh4_model.bundle([fh4_model.Chunk("LScn", (1, 0), b"",
                                                   (("VDCL", 3, declarations),))])
        self.assertEqual(fm7_assets.draw_input_flags(shader), 0x46f)

    def test_fm7_engine_tracks_prefer_direct_rpm_recordings(self):
        names = ["Unrelated_Shift_05", "Exhaust_1500"]
        for rpm in range(800, 7000, 1000):
            names.extend((f"Engine_{rpm:05d}", f"Exhaust_{rpm:05d}",
                          f"Donor_ENG_acc_{rpm:05d}", f"Donor_INT_{rpm:05d}"))
        tracks = fm7_audio.engine_samples(names)
        self.assertEqual({k: len(v) for k, v in tracks.items()}, {"eng": 7, "exh": 8, "int": 7})
        self.assertTrue(all(names[i].startswith("Engine_") for _, i in tracks["eng"]))
        self.assertEqual(fm7_audio.engine_samples(["Engine_03500", "Exhaust_04200"]), {})

    def test_fm7_mixed_bank_recognizes_long_role_names_on_throttle(self):
        names = [f"Bank_EXH_Dec_{rpm:04d}" for rpm in range(1200, 5400, 600)]
        for rpm in range(1200, 4800, 600):
            names.extend(f"Bank_{label}_Acc_{rpm:04d}" for label in ("ENG", "Exhaust", "Intake"))
        tracks = fm7_audio.engine_samples(names)
        self.assertEqual({k: len(v) for k, v in tracks.items()}, {"eng": 6, "exh": 6, "int": 6})
        self.assertTrue(all("_Acc_" in names[i] for rows in tracks.values() for _, i in rows))

    def test_fm7_loop_matching_limits_nearby_gain_changes_without_flattening_the_track(self):
        wave = np.sin(np.arange(128) * np.pi / 16)
        rpm = [1000, 2000, 2030, 3000, 4000]
        source = [wave * amplitude for amplitude in (.04, .1, .25, .32, .42)]
        result = fm7_audio.balance_loop_levels(list(zip(rpm, source, strict=True)))
        speeds, signals = zip(*result)
        levels = 20 * np.log10([np.std(signal) for signal in signals])
        self.assertEqual(list(speeds), rpm)
        self.assertTrue(np.all(np.abs(np.diff(levels)) <= np.diff(rpm) * fm7_audio.MAX_LEVEL_SLOPE + 1e-9))
        self.assertGreater(levels[-1] - levels[0], 12)
        self.assertAlmostEqual(max(np.max(np.abs(signal)) for signal in signals), fm7_audio.PACK_PEAK)
        for before, after in zip(source, signals, strict=True):
            np.testing.assert_allclose(before / np.std(before), after / np.std(after))

    def test_xma2_grid_keeps_source_endpoints_and_cleaner_nearby_recording(self):
        signal = np.sin(2 * np.pi * np.arange(128) / 128)
        rough = signal.copy()
        rough[-1] = 0.8
        points = [(900, signal), (923, signal), (2000, rough), (2030, signal),
                  (3950, signal), (4000, signal)]
        self.assertEqual([rpm for rpm, _ in fm7_audio.xma2_loop_grid(points)], [900, 2030, 4000])

    def test_secondary_vertex_stream_gets_native_paint_inputs_and_keeps_offsets(self):
        def layout(ident, fields, flags):
            names = list(dict.fromkeys(name for name, *_ in fields))
            data = pack("<H", len(names)) + b"".join(pack("<I", len(n)) + n for n in names)
            data += pack("<H", len(fields))
            data += b"".join(pack("<4h3i", names.index(n), i, slot, 0, fmt, -1, 0)
                             for n, i, slot, fmt, _ in fields)
            data += b"".join(pack("<I", storage) for *_, storage in fields) + pack("<I", flags)
            return fh4_model.Chunk("VLay", (1, 1), data, (("Id  ", 0, pack("<I", ident)),))

        position = [(b"POSITION", 0, 0, 13, 49)]
        fields = position + [(b"NORMAL", 0, 1, 37, 52)]
        fields += [(b"TEXCOORD", i, 1, 35, 46) for i in range(4)]
        fields += [(b"TANGENT", i, 1, 24, 48) for i in range(2)]
        buffer = fh4_model.Chunk("VerB", (1, 0), pack("<IIHBBi", 2, 56, 28, 0, 0, 0) + bytes(range(56)),
                                 (("Id  ", 0, pack("<I", 9)),))
        mesh = bytearray(79)
        pack_into("<Iii4I", mesh, 51, 1, 1, 1, 9, 1, 28, 28)
        raw = fh4_model.bundle([layout(0, position, 0), layout(1, fields, 0x6f), buffer,
                                fh4_model.Chunk("Mesh", (1, 9), mesh, ())])
        converted, report = fm7_assets.fm7_vertex_inputs(raw, raw)
        primary, secondary, vertices, draw = fm7_assets.chunks(converted)
        self.assertEqual(primary.data, layout(0, position, 0).data)
        self.assertEqual(unpack_from("<I", secondary.data, len(secondary.data) - 4)[0], 0x47f)
        self.assertEqual(unpack_from("<iiH", secondary.data, len(secondary.data) - 12), (48, 22, 0x47f))
        self.assertEqual(unpack_from("<4I", draw.data, 63), (9, 1, 36, 36))
        row = vertices.data[16 + 36:]
        self.assertEqual(row, bytes(range(28, 48)) + bytes(4) + bytes(range(48, 56)) + b"\xff" * 4)
        self.assertEqual(report, {"COLOR0": 1, "TEXCOORD4": 1, "neutral_COLOR0": 1})

    def test_native_vista_icon_does_not_change_action_or_add_icon_to_hidden_pin(self):
        class Target:
            def vista_icons(self):
                return {"ExteriorOpenLeftFrontDoor": {"Pin_OpenLeft": "OpenDoor"}}

        action = '<Action><Play Animation="DoorSource" /></Action>'
        raw = (f'<PointsOfInterest><PointOfInterest Name="ExteriorOpenLeftFrontDoorRearOpen" '
               f'IconType="CarInteraction" IconPath="Pin_OpenLeft">{action}</PointOfInterest>'
               '<PointOfInterest Name="Hidden" IconType="CarInteraction" IconPath=" " />'
               '</PointsOfInterest>').encode()
        converted, report = fm7_assets.vista_pins(raw, Target())
        door, hidden = ET.fromstring(converted)
        self.assertEqual((door.get("Icon"), door.find("Action/Play").get("Animation")), ("OpenDoor", "DoorSource"))
        self.assertIsNone(hidden.get("Icon"))
        self.assertEqual(report, {"icons_added": 1, "unresolved": []})

    def test_source_collision_preserves_xyz_at_fh4_margin(self):
        points = np.array([(1, .25, 1), (-1, .25, 1), (1, .25, -1), (-1, 1, -1)], dtype="<f4")
        cloud = np.column_stack([points, np.zeros(len(points), dtype="<f4")]).astype("<f4").tobytes()
        size = 48 + len(cloud)
        source = (pack("<QII", 1, 14, 1) + bytes(120) + pack("<III6Q", 1, 5, size, 0xf05, 48, len(points),
                                                               size, 0, 0) + cloud + bytes(12))
        payload, proof = fm7_assets.collision(source)
        header, result, tail = read_collision(payload)
        self.assertEqual((header["version"], proof["source_version"], tail), (27, 14, bytes(12)))
        self.assertEqual([kind for kind, _ in result], [0xe05, 0xb05])
        np.testing.assert_array_equal(result[0][1], np.unique(points, axis=0))
        with self.assertRaisesRegex(ValueError, "collision body or trailer"):
            fm7_assets.collision(source[:-1])
        auxiliary = points.copy()
        auxiliary[:, 2] = auxiliary[:, 2] * .1 + .7
        local = np.column_stack([auxiliary, np.zeros(len(points), dtype="<f4")]).astype("<f4").tobytes()
        shape_header = pack("<II6Q", 5, size, 0xf05, 48, len(points), size, 0, 0)
        multi = source[:136] + pack("<I", 2) + source[140:-12] + shape_header + local + bytes(12)
        translated, multi_proof = fm7_assets.collision(multi)
        self.assertEqual(translated, payload)
        self.assertEqual(multi_proof["unmapped_auxiliary_point_counts"], [4])
        with self.assertRaisesRegex(ValueError, "additional full-size"):
            fm7_assets.collision(multi[:-12-len(local)] + cloud + bytes(12))
        rear = auxiliary.copy()
        rear[:, 2] *= -1
        rear_bytes = np.column_stack([rear, np.zeros(len(rear), dtype="<f4")]).astype("<f4").tobytes()
        source_three = multi[:136] + pack("<I", 3) + multi[140:-12] + shape_header + rear_bytes + bytes(12)
        open_wheel, details = fm7_assets.collision(source_three, True)
        self.assertEqual(unpack_from("<I", open_wheel, 8), (29,))
        self.assertEqual(unpack_from("<I", open_wheel, 136), (5,))
        self.assertEqual(details["preserved_axle_point_counts"], [4, 4])
        self.assertEqual(open_wheel[196 + (size + 8):196 + (size + 8) + len(local)][:12], local[:12])
        self.assertEqual(open_wheel[-20:], pack("<5I", 0, 0, 0, 1, 0xffffffff))

    def test_named_lights_get_target_indices_and_preserve_transforms(self):
        debug = b"LDIB" + pack("<4sIII", b"NAME", 24, 1, 0) + b"Halogen\0"
        presets = pack("<4sIIIII", b"LDFB", 28, 1, 1, 12, 1) + bytes((1, 1, 1, 0))
        records = fm7_assets.light_presets(presets, debug)
        model = "game:\\media\\cars\\x\\scene\\lamp.modelbin"
        frame = pack("<16f", *fh4_model.IDENTITY)
        source = (pack("<III", 0xDEADBEEF, 2, 1) + fh4_model.string(model) + pack("<H", 4)
                  + pack("<IIII", 2, 0xffffffff, 0x46, 0) + frame + fh4_model.string("Halogen")
                  + pack("<III", 0xffffffff, 0x45, 0) + frame + fh4_model.string("HALOGEN") + pack("<I", 0))
        lamps, library, proof = fm7_assets.convert_lights(source, records, {"scene/lamp.modelbin": b""},
                                                        "game:/media/cars/x/", None)
        self.assertEqual(unpack_from("<3I", lamps), (0xDEADBEEF, 1, 1))
        first = 12 + len(fh4_model.string(model)) + 2 + 4
        self.assertEqual(unpack_from("<3I", lamps, first), (0, 0x46, 0))
        self.assertEqual(unpack_from("<3I", lamps, first + 76), (0, 0x45, 0))
        self.assertEqual(lamps[first + 12:first + 76], frame)
        self.assertEqual(library, presets)
        self.assertEqual(proof["presets"], ["halogen"])

    def test_case_fold_and_variable_swatch_path_length(self):
        self.assertEqual(fm7_assets.member_name("Scene\\GUID.ModelBin"), "scene/guid.modelbin")
        for value in ("../unsafe", "a/../unsafe", "C:/unsafe", "//unsafe"):
            with self.assertRaises(ValueError):
                fm7_assets.member_name(value)
        path = "/x/" + "a" * 160
        raw = fm7_assets.variable_string(path)
        size, offset = fh4_mtpr._varint(raw, 0)
        self.assertEqual((size, raw[offset:].decode("ascii")), (len(path), path))


class PackageTests(unittest.TestCase):
    def test_vista_mapping_keeps_the_last_original_entry(self):
        old = b'<CarEvents>\n    <Car friendlyName="old" ordinal="1" />\n</CarEvents>'
        new = b'    <Car friendlyName="new" ordinal="2" />\n'
        result = fm7.xml_entries(old, "</CarEvents>", [new])
        self.assertEqual(result.replace(new, b""), old)

    def test_payload_and_preimage_hashes(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            stock, package = root / "stock", root / "package"
            relative = "media/file"
            before = fm7.output_file(stock, relative, b"before")
            after = fm7.output_file(package / "files", relative, b"after")
            write_json(package / "receipt.json", {"files": [{
                "path": relative, "preimage": sha256(before), "sha256": sha256(after)}]})
            fm7.verify_package(package, stock)
            before.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "preimage"):
                fm7.verify_package(package, stock)
            after.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "payload"):
                fm7.verify_package(package)


if __name__ == "__main__":
    unittest.main()


class TurnFunctionTests(unittest.TestCase):
    def test_turn_sections_use_side_controllers(self):
        self.assertEqual(fm7_optics.turn_function((-0.8, 0, 2), (-0.6, 0.1, 2.1)), fm7_optics.LEFT_TURN)
        self.assertEqual(fm7_optics.turn_function((0.6, 0, 2), (0.8, 0.1, 2.1)), fm7_optics.RIGHT_TURN)
        self.assertEqual(fm7_optics.turn_function((-0.02, 0, 2), (0.02, 0.1, 2.1)), fm7_optics.NULL_FUNCTION)
        with unittest.mock.patch.dict("os.environ", {"EXPANDED_GARAGE_TURN_FUNCTION": "null"}):
            self.assertEqual(fm7_optics.turn_function((-0.8, 0, 2), (-0.6, 0.1, 2.1)), fm7_optics.NULL_FUNCTION)
