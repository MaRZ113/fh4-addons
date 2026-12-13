"""FMOD bank strings table and car bank clone (expanded_garage/fmod_bank.py)."""

import struct
import unittest

from expanded_garage import fmod_bank as fb


def guid(n):
    return fb.new_guid(f"test{n}")


def test_strings_round_trip_with_prefix_paths_and_case():
    paths = {"event:/Master/Cars/A": guid(1), "event:/Master/Cars/AB": guid(2), "event:/Master/Cars/_x": guid(3),
             "event:/Master/Cars/Pz": guid(4), "bank:/PG_A": guid(5), "bus:/": guid(6)}
    table = fb.write_strings(paths)
    assert fb.read_strings(table) == paths
    count, at = fb.varint(table, 4)
    nodes = list(struct.iter_unpack("<II", table[at + 2:at + 2 + 8 * (count >> 1)]))
    keys = [w >> 24 for w, _ in nodes if w != fb.NONE]
    assert ord("P") not in keys and ord("p") in keys   # key bytes are folded to lower case
    assert any(w == fb.NONE for w, _ in nodes[1:])        # "A" is a prefix of "AB": empty terminal edge


def test_varint_two_words():
    for value in (5, 0x7fff, 0x8000, 123456):
        assert fb.varint(fb.put_varint(value), 0) == (value, len(fb.put_varint(value)))


def bank(ids, extra=()):
    bnki = ids["bank"] + bytes(16)
    event = (b"LIST", b"EVNT", [(b"EVTB", ids["event"] + ids["shared"] + b"data")])
    hash_rows = sorted([ids["event"] + b"\1\2\3\4", ids["shared"] + b"\5\6\7\x08"])
    tree = [(b"FMT ", struct.pack("<II", 0x64, 0x64)),
            (b"LIST", b"PROJ", [(b"BNKI", bnki), (b"LIST", b"EVTS", [(b"LCNT", b"\1\0\0\0"), event]),
                                (b"LIST", b"PRMS", [(b"LCNT", b"\1\0\0\0"), (b"LIST", b"PARM", [(b"PRMB", ids["shared"] + b"p")])]),
                                (b"STDT", b""), (b"HASH", fb.put_varint(5) + struct.pack("<H", 20) + b"".join(hash_rows))]),
            (b"SND ", b"FSB5" + ids["event"])]
    return fb.write_bank(tree)


def test_clone_renames_own_ids_keeps_shared_and_names_paths():
    ids = {"bank": guid(10), "event": guid(11), "shared": guid(12)}
    donor = bank(ids)
    paths = {"event:/Master/Cars/DON_X_10": ids["event"], "bank:/PG_DON_X_10": ids["bank"], "parameter:/rpm": ids["shared"]}
    owners = {ids["bank"]: {"PG_DON_X_10"}, ids["event"]: {"PG_DON_X_10"}, ids["shared"]: {"PG_DON_X_10", "PG_OTHER"}}
    clone, new_paths, renames = fb.clone_car_bank(donor, "DON_X_10", "EG_NEW_99", fb.kept_ids(owners, "PG_DON_X_10"), paths)
    assert set(renames) == {ids["bank"], ids["event"]}
    assert set(new_paths) == {"event:/Master/Cars/EG_NEW_99", "bank:/PG_EG_NEW_99"}
    meta = clone[:clone.index(b"SND ")]
    assert ids["event"] not in meta and ids["bank"] not in meta and ids["shared"] in meta
    assert clone[clone.index(b"SND "):] == donor[donor.index(b"SND "):]   # sample data untouched
    h = next(p for t, _, p in fb.leaf_chunks(fb.chunks(clone)) if t == b"HASH")
    rows = [h[4 + 20 * i:4 + 20 * i + 20] for i in range(2)]
    assert rows == sorted(rows) and renames[ids["event"]] + b"\1\2\3\4" in rows
    assert fb.object_ids(fb.chunks(clone)) == [renames[ids["bank"]], renames[ids["event"]], ids["shared"]]


def test_master_only_ids_are_the_cars_own():
    owners = {b"a": {"PG_X", "MasterBank"}, b"b": {"PG_X", "MasterBank", "PG_Y"}, b"c": {"PG_X"}}
    assert fb.kept_ids(owners, "PG_X") == {b"b"}


def test_clone_refuses_a_bank_without_the_car_event():
    ids = {"bank": guid(20), "event": guid(21), "shared": guid(22)}
    with unittest.TestCase().assertRaises(ValueError):
        fb.clone_car_bank(bank(ids), "DON_X_10", "EG_NEW_99", set(), {"bank:/PG_DON_X_10": ids["bank"]})


class FmodBank(unittest.TestCase):
    def test_strings_round_trip_with_prefix_paths_and_case(self):
        test_strings_round_trip_with_prefix_paths_and_case()

    def test_varint_two_words(self):
        test_varint_two_words()

    def test_clone_renames_own_ids_keeps_shared_and_names_paths(self):
        test_clone_renames_own_ids_keeps_shared_and_names_paths()

    def test_master_only_ids_are_the_cars_own(self):
        test_master_only_ids_are_the_cars_own()

    def test_clone_refuses_a_bank_without_the_car_event(self):
        test_clone_refuses_a_bank_without_the_car_event()


if __name__ == "__main__":
    unittest.main()
