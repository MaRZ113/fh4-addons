import math
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from . import fm4
from .fh4_db_compiler import align_ride_heights
from .fh4_scene_contract import NativeCarSceneContract


def vertex(x):
    return SimpleNamespace(position=(x, 0.0, 0.0), normal=(0.0, 1.0, 0.0), uv0=(0.5, 0.5), uv1=(0.5, 0.5),
                           extra=(0, 0, 0, 0))


def subsection(material, uv_transform):
    return SimpleNamespace(material=material, lod=0, indices=[0, 1, 2], uv_transform=uv_transform,
                           index_type=4, triangles=lambda: [0, 1, 2])


class PlaceholderDrawTest(unittest.TestCase):
    def decode(self, *subsections):
        section = SimpleNamespace(name="body", lod0_vertices=[vertex(0), vertex(1), vertex(2)], lod_vertices=[],
                                  subsections=list(subsections), target_min=(0, 0, 0), target_max=(1, 1, 1),
                                  offset=(0, 0, 0))
        parsed = SimpleNamespace(sections=[section], declared=1, start=0, end=0)
        parser = SimpleNamespace(parse_full=lambda raw: parsed)
        with tempfile.TemporaryDirectory() as tmp:
            out = fm4.decode_carbin(Path(tmp), parser, "x_lod0.carbin", b"", "digest")
        return out["components"][0]["draws"], out["coverage"]["issues"]

    def test_draws_without_uv1_bounds_are_kept(self):
        # FM4 VOL_S60R_04 near body: the paint shell has UV0 bounds and NaN UV1 bounds; skipped as a placeholder
        # the car read see-through (owner, 2026-12-09).
        nan = math.nan
        draws, issues = self.decode(subsection("body", [0.1, 0.8, 0.2, 0.7, nan, nan, nan, nan]))
        self.assertEqual([d["material"] for d in draws], ["body"])
        self.assertEqual(draws[0]["uv_transform"], [0.1, 0.8, 0.2, 0.7, 0.1, 0.8, 0.2, 0.7])
        self.assertIn("UV0 bounds used", issues[0])

    def test_stubs_without_uv0_bounds_stay_skipped(self):
        # FH1 BUS_TOUR_12 cut-part stubs: empty UV0 bounds, or named <section>_LOD<n>.
        draws, issues = self.decode(subsection("glass", [math.inf, -math.inf, 0, 0, 0, 1, 0, 1]),
                                    subsection("body_LOD0", [0, 1, 0, 1, 0, 1, 0, 1]))
        self.assertEqual(draws, [])
        self.assertEqual(len(issues), 2)


class NamedRaceVariantTest(unittest.TestCase):
    def test_named_race_hoods_are_not_stock_parts(self):
        # FM4 SAL_S281_00 hoodCIrace / hoodPSrace drew over the stock hooda (owner, 2026-12-09).
        names = ["body", "hooda", "hoodCIrace", "hoodPSrace"]
        ir = {"sections": {"geometry": {"data": {"models": [{"role": "exterior", "components": [
            {"name": n, "draws": [{"lod": 0}]} for n in names]}]}},
            "physics": {"data": {"tables": {}}}}}
        contract = NativeCarSceneContract(ir, 0)
        self.assertFalse(contract.use_component("exterior", "hoodCIrace"))
        self.assertFalse(contract.use_component("exterior", "hoodPSrace"))
        self.assertTrue(contract.use_component("exterior", "body"))


class Fm2RideHeightTest(unittest.TestCase):
    def source(self):
        def entry(**record):
            return {"record": record}
        tables = {
            "Data_CarBody": [entry(ModelFrontStockRideHeight=0.07, ModelRearStockRideHeight=0.08)],
            "List_UpgradeSpringDamper": [entry(IsStock=1, FrontSpringDamperPhysicsID=1, RearSpringDamperPhysicsID=101),
                                         entry(IsStock=0, FrontSpringDamperPhysicsID=2, RearSpringDamperPhysicsID=102)],
            "List_SpringDamperPhysics": [
                entry(SpringDamperPhysicsID=i, DefRideHeight=d, MinRideHeight=d, MaxRideHeight=0.2,
                      MaxCompressHeight=0.14) for i, d in ((1, 0.2), (101, 0.2), (2, 0.18), (102, 0.18))]}
        return SimpleNamespace(entries=lambda t: tables.get(t, []),
                               stock=lambda t: next((e for e in tables.get(t, []) if e["record"].get("IsStock")), None))

    def test_fm2_springs_ride_at_the_modelled_height(self):
        # TOY_SupraVeilside99_98: donor springs 0.1822 m under a body modelled at 0.070 m (owner, 2026-12-09).
        src = self.source()
        self.assertEqual(align_ride_heights(src, "fm2"), {"Front": 0.35, "Rear": 0.4})
        rows = {e["record"]["SpringDamperPhysicsID"]: e["record"] for e in src.entries("List_SpringDamperPhysics")}
        self.assertAlmostEqual(rows[1]["DefRideHeight"], 0.07)
        self.assertAlmostEqual(rows[101]["DefRideHeight"], 0.08)
        self.assertAlmostEqual(rows[2]["DefRideHeight"], 0.063)                   # the upgrade keeps its drop
        self.assertLess(rows[1]["MaxCompressHeight"], rows[1]["DefRideHeight"])

    def test_other_games_keep_their_springs(self):
        src = self.source()
        self.assertEqual(align_ride_heights(src, "fm4"), {})
        with mock.patch.dict(os.environ, {"EXPANDED_GARAGE_FM2_RIDE_HEIGHT": "donor"}):
            self.assertEqual(align_ride_heights(src, "fm2"), {})


class PaintAreaTest(unittest.TestCase):
    def test_fm3_matte_colors_on_the_white_paint_area_take_the_paint_colour(self):
        # POR_CaymanS_06 wipers (wp01): 916 matte_colors triangles on white nodamage_LOD0 texels read white in FH4,
        # black in FM3 (PaintColor 0,0,0).
        import numpy as np
        from . import fh4_source_atlas as atlas
        from .fh4_model import Draw
        pixels = np.zeros((4, 4, 4), np.uint8)
        pixels[:, :2] = 255                                              # left half: the white paint area
        pixels[:, 2] = 20                                                # near-black trim
        pixels[:, 3] = 120                                               # grey art

        def draw(u):
            p = np.zeros((3, 3), np.float32)
            uv = np.float32([[u, 0.1], [u, 0.2], [u + 0.01, 0.1]])
            return Draw("matte_colors", 0, "matte_colors", atlas.EXTERIOR_ATLAS_PLASTIC + ".materialbin", False,
                        p, p, uv, uv, np.uint32([[0, 1, 2]]), {})
        grouped = {"cockpit": {"wiperl": [draw(0.1)], "a_pillar": [draw(0.1), draw(0.55)],
                               "seat": [draw(0.1), draw(0.8)]}}
        key = ("matte_colors", atlas.EXTERIOR_ATLAS_PLASTIC + ".materialbin")
        patched = []
        textures = SimpleNamespace(pixels=lambda suffix: pixels)
        with mock.patch.object(atlas, "Textures", lambda *a: textures),                 mock.patch.object(atlas, "atlas_source", lambda *a: "body"),                 mock.patch.object(atlas.fh4_mtpr, "patch", lambda block, values, version: patched.append(values) or b"x"):
            out = atlas.paint_area_parameters(None, {"vehicle": {"source_game": "fm3"}}, "car", grouped,
                                              {key: ((2, 0), b"")})
            self.assertEqual(sorted(out), [("cockpit", "a_pillar"), ("cockpit", "wiperl")])   # seat: grey art
            self.assertEqual(patched[:1], [{"CH1DiffColTextureSwitchBool": 0,
                                        "DiffuseColorGroupColorParam": (0.0, 0.0, 0.0, 1.0)}])
            self.assertEqual(atlas.paint_area_parameters(None, {"vehicle": {"source_game": "fm4"}}, "car", grouped,
                                                         {key: ((2, 0), b"")}), {})


if __name__ == "__main__":
    unittest.main()


class ImpactMaskTest(unittest.TestCase):
    def test_scratches_are_dark_on_white_like_native_masks(self):
        # Native impactMask (ACU_RSXTypeS_02 ... BMW_M5_95): mean ~245, dark scratches on the panels. The source
        # atlas difference was the inverse (ALF_Mito_09: white over 92 % of the atlas).
        import numpy as np
        from .fh1_effects import scratch_mask
        damaged = np.full((4, 4, 4), 255, np.uint8)
        damaged[:2, :, :3] = 160                                         # grey damaged paint, the clean level
        damaged[0, 0, :3] = 40                                           # a scratch
        changed = np.zeros((4, 4), bool)
        changed[:2] = True
        mask = scratch_mask(damaged, changed)
        self.assertEqual(int(mask[1, 1]), 255)                           # clean damaged paint
        self.assertLess(int(mask[0, 0]), 80)                             # the scratch
        self.assertTrue(np.all(mask[2:] == 255))                         # outside the damaged paint area


class FactoryFinishTest(unittest.TestCase):
    def test_paint_scale_darkens_the_matched_colour(self):
        # LAM_Gallardo_05 ColorShaderSettings1/4/9.xml: body PaintScale 0.8 (FM4 default 1.0).
        from . import fh4_paint
        files = {"/colorshadersettings4.xml": b'<ShaderSettings><body><PaintScale value="0.800000"/></body></ShaderSettings>'}
        self.assertEqual(fh4_paint.paint_scales(files.get), {4: 0.8})
        self.assertEqual(fh4_paint.scaled_rgb((255, 200, 0), 0.8), (230, 181, 0))
        with mock.patch.dict(os.environ, {"EXPANDED_GARAGE_PAINT_SCALE": "off"}):
            self.assertEqual(fh4_paint.paint_scales(files.get), {})

    def test_cabin_wood_takes_the_textured_cabin_shader(self):
        from .fh4_material_contract import CABIN_WOOD, COCKPIT_ATLAS_MATERIAL, surface_binding
        self.assertEqual(surface_binding(CABIN_WOOD, "cockpit", "interior").member, COCKPIT_ATLAS_MATERIAL + ".materialbin")
        self.assertEqual(surface_binding("wood", "cockpit", "interior").member, "interior_plastic/plastic_mgl.materialbin")
