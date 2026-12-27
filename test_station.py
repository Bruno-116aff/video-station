"""Прогоняет скрипт целиком на маленьких сгенерированных видео. Нужны ffmpeg и ffprobe."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from station import PROJECT, find_tool, probe

SCRIPT = Path(__file__).with_name("station.py")


def temp_folder(test):
    """Временная папка внутри проекта, чтобы ничего не оставлять в системе."""
    parent = PROJECT / "data" / "tmp"
    parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.TemporaryDirectory(dir=parent)
    test.addCleanup(temp.cleanup)
    return Path(temp.name)


def video(path, source, created="2026-12-20T10:00:00Z"):
    subprocess.run([find_tool("ffmpeg") or "ffmpeg", "-v", "error", "-f", "lavfi", "-i", source,
                    "-metadata", f"creation_time={created}", str(path)], check=True)


def run_script(test, script, home, *args, code=0):
    result = subprocess.run([sys.executable, "-B", str(script), *map(str, args)],
                            env=dict(os.environ, VIDEOSTATION_HOME=str(home)),
                            capture_output=True, text=True, encoding="utf-8")
    test.assertEqual(result.returncode, code, result.stdout + result.stderr)
    return result.stdout + result.stderr


class StationTest(unittest.TestCase):
    def setUp(self):
        self.base = temp_folder(self)
        self.disk, self.card = self.base / "disk", self.base / "card"
        self.disk.mkdir()
        self.card.mkdir()
        video(self.card / "DJI_0001.MP4", "testsrc2=s=320x180:r=30:d=3")
        self.station("init", self.disk)

    def station(self, *args, code=0):
        return run_script(self, SCRIPT, self.base / "home", *args, code=code)

    def archived(self):
        return [p for p in (self.disk / "01_Архив").rglob("*") if p.is_file()]

    def test_import_verifies_and_skips_duplicates(self):
        self.assertIn("Добавлено: 1", self.station("import", self.card, "--name", "озеро", "--no-gpt"))
        self.assertIn("уже были: 1", self.station("import", self.card, "--name", "озеро", "--no-gpt"))
        copy, = self.archived()
        self.assertEqual(copy.read_bytes(), (self.card / "DJI_0001.MP4").read_bytes())
        self.assertEqual(list((self.disk / "00_Входящие").iterdir()), [])

    def test_broken_file_is_reported(self):
        (self.card / "bad.mp4").write_text("x")
        self.assertIn("НЕ очищай", self.station("import", self.card, "--name", "озеро", "--no-gpt", code=1))
        self.assertEqual(len(self.archived()), 1)
        self.assertTrue((self.card / "bad.mp4").exists())

    def test_inbox_import_moves_files(self):
        (self.card / "DJI_0001.MP4").rename(self.disk / "00_Входящие" / "phone.mp4")
        self.station("import", "--name", "дом", "--no-gpt")
        self.assertEqual([p.name for p in self.archived()], ["phone.mp4"])

    def test_inbox_sorts_itself(self):
        inbox = self.disk / "00_Входящие" / "DCIM"
        inbox.mkdir()
        (self.card / "DJI_0001.MP4").rename(inbox / "DJI_0001.MP4")
        old = inbox / "HDZ_0001.mov"
        video(old, "testsrc2=s=640x480:r=30:d=2", created="1980-01-01T00:00:00Z")
        os.utime(old, (0, 0))
        self.station("import", "--no-gpt")
        folders = {p.name: p.parent.name for p in self.archived()}
        self.assertEqual(folders["DJI_0001.MP4"], "2026-12-20_синематик")
        self.assertTrue(folders["HDZ_0001.mov"].endswith("_акро_дата-импорта"))

    def test_rotated_video_is_vertical(self):
        turned = self.card / "DJI_0002.MP4"
        subprocess.run([find_tool("ffmpeg"), "-v", "error", "-display_rotation", "90", "-i",
                        str(self.card / "DJI_0001.MP4"), "-c", "copy", str(turned)], check=True)
        info = probe(turned)
        self.assertEqual((info["width"], info["height"]), (180, 320))

    def test_catalog_works_without_disk(self):
        self.station("import", self.card, "--name", "озеро", "--no-gpt")
        self.disk.rename(self.base / "unplugged")
        self.assertIn("Найдено: 1", self.station("search", "ОЗЕРО"))
        self.station("rate", "DJI_0001", 5)
        self.assertIn("не подключён", self.station("import", self.card, "--name", "x", code=1))
        self.assertIn("фрагментов: 1", self.station("index", "--no-gpt"))
        self.assertTrue((self.card / "DJI_0001.MP4").exists())


if __name__ == "__main__":
    unittest.main()
