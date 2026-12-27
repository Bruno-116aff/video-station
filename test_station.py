"""Прогоняет скрипт целиком на маленьких сгенерированных видео. Нужны ffmpeg и ffprobe."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from station import find_tool

SCRIPT = Path(__file__).with_name("station.py")


class StationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.disk, self.card = self.base / "disk", self.base / "card"
        self.disk.mkdir()
        self.card.mkdir()
        subprocess.run(
            [find_tool("ffmpeg") or "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=3",
             "-metadata", "creation_time=2026-12-20T10:00:00Z", str(self.card / "DJI_0001.MP4")],
            check=True)
        self.station("init", self.disk)

    def station(self, *args, code=0):
        env = dict(os.environ, VIDEOSTATION_HOME=str(self.base / "home"))
        result = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], env=env,
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout + result.stderr

    def archived(self):
        return [p for p in (self.disk / "01_Архив").rglob("*") if p.is_file()]

    def test_import_verifies_and_skips_duplicates(self):
        self.assertIn("Добавлено: 1", self.station("import", self.card, "--name", "озеро"))
        self.assertIn("уже были: 1", self.station("import", self.card, "--name", "озеро"))
        copy, = self.archived()
        self.assertEqual(copy.read_bytes(), (self.card / "DJI_0001.MP4").read_bytes())
        self.assertEqual(list((self.disk / "00_Входящие").iterdir()), [])

    def test_broken_file_is_reported(self):
        (self.card / "bad.mp4").write_text("x")
        self.assertIn("НЕ очищай", self.station("import", self.card, "--name", "озеро", code=1))
        self.assertEqual(len(self.archived()), 1)
        self.assertTrue((self.card / "bad.mp4").exists())

    def test_inbox_import_moves_files(self):
        (self.card / "DJI_0001.MP4").rename(self.disk / "00_Входящие" / "phone.mp4")
        self.station("import", "--name", "дом")
        self.assertEqual([p.name for p in self.archived()], ["phone.mp4"])

    def test_catalog_works_without_disk(self):
        self.station("import", self.card, "--name", "озеро")
        self.station("frames")
        self.disk.rename(self.base / "unplugged")
        self.assertIn("Найдено: 1", self.station("search", "ОЗЕРО"))
        self.station("rate", "DJI_0001", 5)
        self.assertIn("не подключён", self.station("import", self.card, "--name", "x", code=1))
        self.assertIn("не подключён", self.station("frames", code=1))
        self.assertTrue((self.card / "DJI_0001.MP4").exists())


if __name__ == "__main__":
    unittest.main()
