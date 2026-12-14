"""Manufacturer logos follow the make a car was compiled under, not the IR's make record (offline)."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from . import fh4_presentation


def spirra():
    # FM2 staging gives PRO_Spirra_06 the donor's List_CarMake record (KOE); the DB compiles it under PRO.
    ir = {"sections": {"physics": {"data": {"tables": {"List_CarMake": [{"record": {"ManufacturerCode": "KOE"}}]}}}},
          "presentation": {"textures": [{"name": "l_map/manufacturer_logos/l_man_protomotors_logo.xds",
                                         "provenance": {"asset": "logo"}}]}}
    return SimpleNamespace(identity={"car_id": 12452, "media_name": "EG_PRO_Spirra_06"}, ir=ir, root=Path("."))


class MakeArtTests(unittest.TestCase):
    def generate(self, makes):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(fh4_presentation, "xds_codec", lambda checkout: (lambda data: (4, 4, b"\0" * 64), None)), \
                mock.patch.object(fh4_presentation, "read_asset", lambda root, ir, digest: b""), \
                mock.patch.object(fh4_presentation, "swatch", lambda target, w, h, rgba: b"swatch"), \
                mock.patch.object(fh4_presentation, "preferred_thumbnail", lambda media: None), \
                mock.patch.object(fh4_presentation, "write_thumbnails", lambda *a: []):
            result = fh4_presentation.generate_art(Path(tmp), [spirra()], {"PRO"}, None, makes)
        return sorted(a["path"] for a in result["art"])

    def test_logo_of_the_compiled_make(self):
        self.assertEqual(self.generate({12452: "PRO"}),
                         ["media/expanded_garage/manufacturers/PRO_large.swatchbin",
                          "media/expanded_garage/manufacturers/PRO_small.swatchbin"])

    def test_ir_record_alone_misses_it(self):
        self.assertEqual(self.generate(None), [])


if __name__ == "__main__":
    unittest.main()
