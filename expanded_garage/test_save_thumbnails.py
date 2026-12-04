from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from zipfile import ZipFile

from PIL import Image

from expanded_garage import fh4_save_thumbnails, fh4_thumbnail


class SaveThumbnailTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.saved = os.environ.get("EXPANDED_GARAGE_THUMBNAILS")
        os.environ["EXPANDED_GARAGE_THUMBNAILS"] = str(self.root / "preferred")
        self.save = self.root / "remote"
        self.save.mkdir()
        self.db = self.root / "gamedb.sqlite"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE Data_Car (Id INTEGER, MediaName TEXT)")
            db.executemany("INSERT INTO Data_Car VALUES (?, ?)",
                           [(12040, "EG_FOR_GTX1_05"), (12041, "EG_TOY_Camry_07"), (295, "FOR_Focus_09")])

    def tearDown(self):
        if self.saved is None:
            os.environ.pop("EXPANDED_GARAGE_THUMBNAILS", None)
        else:
            os.environ["EXPANDED_GARAGE_THUMBNAILS"] = self.saved
        self.tmp.cleanup()

    def render(self, car_id, stamp, colour):
        image = Image.new("RGBA", (816, 459))
        image.paste(Image.new("RGBA", (400, 200), colour), (200, 200))
        image.save(self.save / f"GarageThumbnail_{car_id}_{stamp}.bigThumb.png")

    def test_newest_render_becomes_both_archives_and_the_preferred_file(self):
        self.render(12040, "20261120000000", (200, 0, 0, 255))
        self.render(12040, "20261129000000", (0, 0, 200, 255))
        self.render(295, "20261129000000", (0, 200, 0, 255))
        report = fh4_save_thumbnails.harvest(self.db, self.root / "out", self.save)
        self.assertEqual([p["car"] for p in report["packed"]], ["EG_FOR_GTX1_05"])
        self.assertEqual(report["not_bought"], ["EG_TOY_Camry_07"])
        preferred = fh4_thumbnail.preferred_thumbnail("EG_FOR_GTX1_05")
        self.assertEqual(preferred.read_bytes(),
                         (self.save / "GarageThumbnail_12040_20261129000000.bigThumb.png").read_bytes())
        for hires, path in enumerate(fh4_thumbnail.thumbnail_archives(12040)):
            blob = (self.root / "out" / path).read_bytes()
            fh4_thumbnail.audit_archive(blob, 12040, hires)
        with ZipFile(self.root / "out/media/stripped/RC12040.zip") as archive:
            big = fh4_thumbnail.decode_swatch(archive.read("Thumbnail_12040_Big.swatchbin"))
        self.assertEqual(big.size, (816, 459))
        r, g, b, a = big.getpixel((400, 300))
        self.assertGreater(b, 150)
        self.assertLess(r, 60)
        self.assertEqual(big.getpixel((10, 10))[3], 0)
        again = fh4_save_thumbnails.harvest(self.db, self.root / "out2", self.save)
        self.assertEqual((again["packed"], again["unchanged"]), ([], ["EG_FOR_GTX1_05"]))

    def test_preferred_lookup_off_and_missing(self):
        self.assertIsNone(fh4_thumbnail.preferred_thumbnail("EG_TOY_Camry_07"))
        logo = self.root / "preferred/manufacturers/BUS_small.png"
        logo.parent.mkdir(parents=True)
        Image.new("RGBA", (220, 184)).save(logo)
        self.assertEqual(fh4_thumbnail.preferred_logo("BUS", "small"), logo)
        self.assertIsNone(fh4_thumbnail.preferred_logo("BUS", "large"))
        os.environ["EXPANDED_GARAGE_THUMBNAILS"] = "off"
        self.assertIsNone(fh4_thumbnail.preferred_thumbnail("EG_TOY_Camry_07"))


if __name__ == "__main__":
    unittest.main()
