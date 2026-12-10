import unittest

from .fh4_scene_contract import CAGE, NativeCarSceneContract


def source(cage_mesh=True, rows=((1, 1, 2, 0), (3, 0, 3, 136))):
    components = [{"name": "body", "draws": [{"lod": 0}]}]
    cockpit = []
    if cage_mesh:
        components.append({"name": "cagerace", "draws": [{"lod": lod} for lod in range(1, 6)]})
        cockpit.append({"name": "cagerace", "draws": [{"lod": 0}]})
    tables = {CAGE: [{"record": {"Id": 7000 + i, "IsStock": stock, "Level": level, "PartsStringID": label}}
                     for i, stock, level, label in rows]}
    return {"sections": {"geometry": {"data": {"models": [{"role": "exterior", "components": components},
                                                          {"role": "cockpit", "components": cockpit}]}},
                         "physics": {"data": {"tables": tables}}}}


class RollCageTest(unittest.TestCase):
    def test_race_row_owns_the_cage_and_the_stock_row_is_bare(self):
        # FM4 AUD_TT_07: stock Level 2 (label 0), race Level 3 (label 136) with cagerace.
        contract = NativeCarSceneContract(source(), 12130000)
        parts = {p.level: p for p in contract.parts if p.family.table == CAGE}
        self.assertEqual(parts[3].components, ("cagerace",))
        self.assertEqual(parts[3].native_key, 12130003)
        self.assertEqual(parts[2].components, ())
        self.assertTrue(parts[2].stock)
        self.assertTrue(contract.use_component("cockpit", "cagerace"))
        self.assertTrue(contract.use_component("exterior", "cagerace"))

    def test_race_row_without_a_mesh_stays_physics_only(self):
        # FM4 JAG_XFR_10: a race row but no cagerace mesh; no group, no model.
        contract = NativeCarSceneContract(source(cage_mesh=False), 1000)
        self.assertFalse([p for p in contract.parts if p.family.table == CAGE])

    def test_street_levels_get_no_letter_variant(self):
        # FM4 VW_GolfGTi_06 Level 2 has label 0: physics only, never mapped to a cage letter.
        contract = NativeCarSceneContract(source(rows=((1, 1, 1, 0), (2, 0, 2, 0), (3, 0, 3, 136))), 352000)
        self.assertEqual(sorted(p.level for p in contract.parts if p.family.table == CAGE), [1, 3])


if __name__ == "__main__":
    unittest.main()
