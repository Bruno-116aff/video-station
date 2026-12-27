"""Собирает маленький ролик от отметок до финала. Нужны ffmpeg и ffprobe."""
import json
import math
import struct
import unittest
import wave
from pathlib import Path

from montage import find_beats, stretch
from station import probe
from test_station import run_script, temp_folder, video

MONTAGE = Path(__file__).with_name("montage.py")
STATION = Path(__file__).with_name("station.py")


def click_track(path, bpm, first, length):
    """Удары баса с заданным темпом и тихий тон между ними."""
    rate = 8000
    period = 60 / bpm
    frames = bytearray()
    for i in range(int(rate * length)):
        t = i / rate
        value = 0.05 * math.sin(2 * math.pi * 90 * t)
        if t >= first:
            since = (t - first) % period
            value += 0.8 * math.exp(-since * 25) * math.sin(2 * math.pi * 70 * since)
        frames += struct.pack("<h", int(value * 30000))
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(frames)


class BeatTest(unittest.TestCase):
    def test_tempo_and_first_beat(self):
        base = temp_folder(self)
        for bpm, first in ((120, 0.3), (97.5, 0.42), (140, 0.1)):
            with self.subTest(bpm=bpm):
                click_track(base / "a.wav", bpm, first, 40)
                beats = find_beats(base / "a.wav")
                self.assertAlmostEqual(beats["bpm"], bpm, delta=0.4)
                self.assertAlmostEqual(beats["first"], first, delta=0.04)


class MontageTest(unittest.TestCase):
    def setUp(self):
        self.base = temp_folder(self)
        self.disk, card = self.base / "диск", self.base / "card"
        self.disk.mkdir()
        card.mkdir()
        video(card / "DJI_0001.MP4", "testsrc2=s=1280x720:r=60:d=12")
        video(card / "HDZ_0002.MOV", "smptebars=s=640x480:r=60:d=6")
        self.run_it(STATION, "init", self.disk)
        self.run_it(STATION, "import", card, "--name", "озеро", "--date", "2026-12-20")
        click_track(self.base / "track.wav", 120, 0.25, 20)
        self.run_it(MONTAGE, "new", "Мой ролик", "--music", self.base / "track.wav")
        self.folder = self.base / "home" / "projects" / "Мой-ролик"

    def run_it(self, script, *args, code=0):
        return run_script(self, script, self.base / "home", *args, code=code)

    def write(self, cuts, marks="DJI_0001, 0:05, пролёт\nHDZ_0002, 0:01-0:03, флип\n", **more):
        (self.folder / "marks.txt").write_text(marks, encoding="utf-8")
        (self.folder / "cut.json").write_text(json.dumps({"cuts": cuts, **more}), "utf-8")

    def test_whole_path(self):
        self.write([{"clip": "DJI_0001", "in": 1, "out": 3.1},
                    {"clip": "HDZ_0002", "in": 1, "out": 2.4, "speed": [2, 0.5]},
                    {"clip": "DJI_0001", "in": 6, "out": 7.1, "speed": 0.5, "x": 0.2}])
        self.run_it(MONTAGE, "look", "Мой ролик")
        self.assertTrue((self.folder / "mark-02.jpg").exists())
        self.assertIn("120", (self.folder / "brief.md").read_text("utf-8"))

        self.disk.rename(self.base / "отключён")
        self.run_it(MONTAGE, "draft", "Мой ролик")
        self.assertIn("не подключён", self.run_it(MONTAGE, "final", "Мой ролик", code=1))
        (self.base / "отключён").rename(self.disk)
        draft = probe(self.folder / "draft-1.mp4")
        self.assertEqual((draft["width"], draft["height"], draft["fps"]), (1280, 720, 30))
        # Последняя склейка попадает на бит: 0.25 с + целое число долей по 0.5 с.
        beat = (draft["duration"] - 0.25) / 0.5
        self.assertAlmostEqual(beat, round(beat), delta=0.15)

        self.run_it(MONTAGE, "final", "Мой ролик", "--vertical", "--height", 1080)
        final, = (self.disk / "03_Готовое").rglob("*.mp4")
        self.assertEqual(probe(final)["width"], 1080)
        self.assertAlmostEqual(probe(final)["duration"], draft["duration"], delta=0.1)
        self.run_it(MONTAGE, "clean", "Мой ролик")
        self.assertFalse((self.folder / "draft-1.mp4").exists())
        self.assertTrue(final.exists() and (self.folder / "cut.json").exists())

    def test_mistakes_are_explained(self):
        self.write([{"clip": "DJI_0001", "in": 1, "out": 99}])
        self.assertIn("out", self.run_it(MONTAGE, "draft", "Мой ролик", code=1))
        self.write([{"clip": "NOPE", "in": 1, "out": 2}])
        self.assertIn("Нет клипа", self.run_it(MONTAGE, "draft", "Мой ролик", code=1))
        self.write([], marks="DJI_0001, 9:99:x, что\n")
        self.assertIn("строка 1", self.run_it(MONTAGE, "look", "Мой ролик", code=1))

    def test_ramp_length(self):
        self.assertAlmostEqual(stretch((1, 1)), 1)
        self.assertAlmostEqual(stretch((1, 2)), math.log(2))


if __name__ == "__main__":
    unittest.main()
