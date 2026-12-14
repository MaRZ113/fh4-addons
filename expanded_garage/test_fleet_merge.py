"""Three-way merge of a fleet group into the live game (offline, synthetic databases, mappings and files)."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from . import fleet_merge as fm


def database(rows, table="T"):
    db = sqlite3.connect(":memory:")
    db.execute(f"CREATE TABLE {table} (Id INTEGER, Value TEXT)")
    db.executemany(f"INSERT INTO {table} VALUES (?, ?)", rows)
    return db


def rows(db, table="T"):
    return sorted(db.execute(f"SELECT Id, Value FROM {table}"))


def entry(media, engine):
    return f'    <Engine mediaName="{media}" engineName="{engine}" />\r\n'


def mapping(*blocks):
    return "<Engines>\r\n" + "".join(blocks) + "</Engines>\r\n"


class DatabaseMergeTests(unittest.TestCase):
    def test_applies_candidate_delta_with_multiplicity(self):
        base = database([(1, "a"), (2, "x"), (2, "x")])
        cand = database([(1, "b"), (2, "x"), (2, "x"), (2, "x")])
        live = database([(1, "a"), (2, "x"), (2, "x"), (9, "other group")])
        result = fm.merge_database(live, base, cand, "g")
        self.assertEqual(result.conflicts, [])
        self.assertEqual(rows(live), [(1, "b"), (2, "x"), (2, "x"), (2, "x"), (9, "other group")])

    def test_already_applied_is_left_alone(self):
        base, cand = database([(1, "a")]), database([(1, "b")])
        live = database([(1, "b")])
        result = fm.merge_database(live, base, cand, "g")
        self.assertEqual((result.conflicts, result.already), ([], {"g:T": [1, 1]}))
        self.assertEqual(rows(live), [(1, "b")])

    def test_row_changed_live_since_the_build_is_a_conflict(self):
        base, cand = database([(1, "a")]), database([(1, "b")])
        live = database([(1, "manual")])
        result = fm.merge_database(live, base, cand, "g")
        self.assertEqual(len(result.conflicts), 1)
        self.assertIn("not live as last built", result.conflicts[0])
        self.assertEqual(rows(live), [(1, "manual")])

    def test_removed_duplicate_needs_every_copy_live(self):
        base, cand = database([(2, "x"), (2, "x")]), database([])
        live = database([(2, "x")])
        self.assertEqual(len(fm.merge_database(live, base, cand, "g").conflicts), 1)

    def test_key_conflict_rolls_the_table_back(self):
        base = database([])
        live = sqlite3.connect(":memory:")
        live.execute("CREATE TABLE T (Id INTEGER PRIMARY KEY, Value TEXT)")
        live.execute("INSERT INTO T VALUES (5, 'taken')")
        cand = database([(4, "new"), (5, "new")])
        result = fm.merge_database(live, base, cand, "g")
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(rows(live), [(5, "taken")])

    def test_schema_difference_is_a_conflict(self):
        base, cand = database([]), sqlite3.connect(":memory:")
        cand.execute("CREATE TABLE T (Id INTEGER)")
        self.assertIn("g: schema of T differs from the base", fm.merge_database(database([]), base, cand, "g").conflicts)


class MappingMergeTests(unittest.TestCase):
    # The FH1 Apollo's build carries the FM4 Apollo's entry from its preimage: only exact owners are merged.
    FM4 = entry("EG_GUM_ApolloS_10", "MCL_720S_18")
    FH1 = entry("EG_GUM_ApolloS_10_FH1", "AUD_RS4Avant_13")

    def test_apollo_owners_do_not_touch_the_other_apollo(self):
        live = mapping(self.FM4, self.FH1)
        base = mapping(entry("EG_GUM_ApolloS_10", "OLD_DONOR"), self.FH1)
        cand = mapping(entry("EG_GUM_ApolloS_10", "OLD_DONOR"), entry("EG_GUM_ApolloS_10_FH1", "NEW_DONOR"))
        text, result = fm.merge_mapping(live, base, cand, {"eg_gum_apollos_10_fh1"}, "apollo-fh1")
        self.assertEqual(result.conflicts, [])
        self.assertIn(self.FM4, text)
        self.assertIn(entry("EG_GUM_ApolloS_10_FH1", "NEW_DONOR"), text)
        self.assertNotIn(self.FH1, text)

    def test_folder_derived_owner_would_have_hit_the_fm4_apollo(self):
        # The old installer owned "EG_" + folder name: for the FH1 build that is the FM4 car's entry.
        live = mapping(self.FM4, self.FH1)
        base = mapping(entry("EG_GUM_ApolloS_10", "OLD_DONOR"), self.FH1)
        _, result = fm.merge_mapping(live, base, base, {"eg_gum_apollos_10"}, "apollo-fh1")
        self.assertEqual(result.kept_live, ["apollo-fh1: eg_gum_apollos_10"])     # now at worst kept, never replaced

    def test_three_way_cases(self):
        a, b, m = entry("EG_A", "ONE"), entry("EG_A", "TWO"), entry("EG_A", "MANUAL")
        text, result = fm.merge_mapping(mapping(a), mapping(a), mapping(b), {"eg_a"}, "g")
        self.assertEqual((text, result.applied), (mapping(b), {"g:mapping": ["eg_a"]}))
        text, result = fm.merge_mapping(mapping(b), mapping(a), mapping(b), {"eg_a"}, "g")
        self.assertEqual((text, result.already), (mapping(b), {"g:mapping": ["eg_a"]}))
        text, result = fm.merge_mapping(mapping(m), mapping(a), mapping(a), {"eg_a"}, "g")
        self.assertEqual((text, result.kept_live), (mapping(m), ["g: eg_a"]))
        text, result = fm.merge_mapping(mapping(m), mapping(a), mapping(b), {"eg_a"}, "g")
        self.assertEqual((text, len(result.conflicts)), (mapping(m), 1))
        text, result = fm.merge_mapping(mapping(m), mapping(a), mapping(b), {"eg_a"}, "g", keep_live={"EG_A"})
        self.assertEqual((text, result.conflicts, result.kept_live), (mapping(m), [], ["g: eg_a"]))

    def test_added_and_removed_entries(self):
        swap = entry("EG_A_E1", "X")
        text, _ = fm.merge_mapping(mapping(), mapping(), mapping(swap), {"eg_a_e1"}, "g")
        self.assertEqual(text, mapping(swap))
        text, _ = fm.merge_mapping(mapping(swap), mapping(swap), mapping(), {"eg_a_e1"}, "g")
        self.assertEqual(text, mapping())

    def test_entry_mapped_twice_is_a_conflict(self):
        a = entry("EG_A", "ONE")
        _, result = fm.merge_mapping(mapping(a, a), mapping(a), mapping(a), {"eg_a"}, "g")
        self.assertTrue(any("mapped 2 times in the live" in c for c in result.conflicts), result.conflicts)

    def test_mapping_present_in_one_build_only(self):
        _, result = fm.merge_mapping(mapping(), None, mapping(), set(), "g")
        self.assertEqual(len(result.conflicts), 1)


class FilePlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def file(self, name, data):
        path = self.root / name
        path.write_bytes(data)
        return path

    def plan(self, base, cand, live, others=None, owner=lambda r: "g"):
        return fm.plan_files("g", base, cand, lambda r: live.get(r), lambda p: Path(p).read_bytes(),
                             others or {}, owner)

    def test_ship_keep_and_conflict(self):
        old, new = self.file("old", b"old"), self.file("new", b"new")
        ship, retire, result = self.plan({"a": old, "b": old, "c": old}, {"a": new, "b": old, "c": new},
                                         {"a": b"old", "b": b"overlay", "c": b"overlay"})
        self.assertEqual(ship, {"a": new})
        self.assertEqual(result.kept_live, ["g: b"])
        self.assertEqual(result.conflicts, ["g: c was changed live since the last build"])

    def test_unchanged_file_built_differently_by_another_group(self):
        same, other = self.file("same", b"same"), self.file("other", b"other")
        ship, _, result = self.plan({"s": same}, {"s": same}, {"s": b"same"}, others={"s": {"h": other}})
        self.assertEqual(ship, {})
        self.assertEqual(result.conflicts, ["g: s is built differently by h"])

    def test_owner_is_checked(self):
        new = self.file("new", b"new")
        _, _, result = self.plan({}, {"media/cars/EG_B.zip": new}, {}, owner=lambda r: "h")
        self.assertEqual(result.conflicts, ["g: media/cars/EG_B.zip belongs to h"])

    def test_retire_plan(self):
        old = self.file("old", b"old")
        _, retire, result = self.plan({"gone": old, "theirs": old, "edited": old}, {},
                                      {"gone": b"old", "theirs": b"old", "edited": b"manual"},
                                      owner=lambda r: "h" if r == "theirs" else "g")
        self.assertEqual(retire, ["gone"])
        self.assertEqual(result.conflicts, ["g: edited to retire was changed live since the last build"])


class GroupStateTests(unittest.TestCase):
    def test_per_group_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = fm.GroupState(path)
            self.assertIsNone(state.base("m20b"))
            state.record("m20b", "fleet05", Path(tmp) / "m20b/fleet", {"media/cars/EG_X.zip": "00"})
            again = fm.GroupState(path)
            self.assertEqual(again.base("m20b"), Path(tmp) / "m20b/fleet")
            self.assertIsNone(again.base("cayman"))
            self.assertEqual(json.loads(path.read_text())["groups"]["m20b"]["label"], "fleet05")


class StringMergeTests(unittest.TestCase):
    def test_keyed_three_way(self):
        live = {1: "a", 2: "manual", 3: "c", 9: "other group"}
        base = {1: "a", 2: "b", 3: "c", 4: "d"}
        cand = {1: "A", 2: "B", 4: "d", 5: "new"}
        result = fm.merge_keyed(live, base, cand, "g", "string T")
        self.assertEqual(live, {1: "A", 2: "manual", 9: "other group", 5: "new"})
        self.assertEqual(result.conflicts, ["g: string T 2 was changed live since the last build"])
        self.assertEqual(sorted(result.applied["g:string T"]), [1, 3, 5])


class RecordTests(unittest.TestCase):
    def test_state_moves_only_for_groups_that_read_back(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            for group, data in (("a", b"A"), ("b", b"B")):
                folder = tmp / "run" / group / "fleet/cars/X"
                folder.mkdir(parents=True)
                (folder / f"EG_{group}.zip").write_bytes(data)
            live = tmp / "live/media/cars"
            live.mkdir(parents=True)
            (live / "EG_a.zip").write_bytes(b"A")
            (live / "EG_b.zip").write_bytes(b"old")
            state = fm.GroupState(tmp / "state.json")
            bad = fm.record_installed(SimpleNamespace(), state, tmp / "run", tmp / "live",
                                      {"groups": ["a", "b"], "kept_live": []}, "next")
            self.assertEqual(bad, {"b": ["media/cars/EG_b.zip"]})
            self.assertEqual(state.base("a"), tmp / "run/a/fleet")
            self.assertIsNone(state.base("b"))
            bad = fm.record_installed(SimpleNamespace(), state, tmp / "run", tmp / "live",
                                      {"groups": ["b"], "kept_live": ["b: media/cars/EG_b.zip"]}, "next")
            self.assertEqual(bad, {})


if __name__ == "__main__":
    unittest.main()
