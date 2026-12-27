"""Собирает маленький ролик от отметок до финала. Нужны ffmpeg и ffprobe."""
import json
import math
import random
import struct
import unittest
import wave
from pathlib import Path

import motion
from montage import (beat_counts, candidates, check_ranking, check_verdict, find_beats, lift_start,
                     measure, shot_moment, stretch)
from station import StationError, probe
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


def view(x, wide=64, high=36):
    """Кадр вымышленного пейзажа, камера смещена на x точек."""
    return bytes(int(128 + 50 * math.sin((x + i % wide) / 9) + 50 * math.sin((x + i % wide) / 23
                     + i // wide / 7)) for i in range(wide * high))


class PickTest(unittest.TestCase):
    def flight(self):
        """30 с при 10 к/с: полёт, помехи на 8-12 с, резкий поворот на 20-21 с."""
        noise = random.Random(1)
        frames, x = [], 0.0
        for i in range(300):
            x += 12 if 200 <= i < 210 else 0.6
            snow = 80 <= i < 120 and i % 3 == 0
            frames.append(noise.randbytes(64 * 36) if snow else view(x))
        return measure(frames)

    def test_turn_is_not_confused_with_flashes(self):
        rows = self.flight()
        best = candidates(rows, 30, "акро")[0]
        self.assertTrue(best["start"] <= 20 <= best["end"], best)
        self.assertGreater(sum(flash for _, flash, _ in rows[78:120]), 10)
        self.assertEqual(sum(flash for _, flash, _ in rows[190:220]), 0)

    def test_smooth_part_avoids_noise_and_turn(self):
        for item in candidates(self.flight(), 30, "синематик")[:1]:
            self.assertTrue(item["end"] <= 8.2 or item["start"] >= 11.8, item)
            self.assertTrue(item["end"] <= 20 or item["start"] >= 20.9, item)

    def test_bad_verdict_is_refused(self):
        good = {"kind": "трюк", "score": 8, "first": 3, "last": 9, "what": "флип"}
        self.assertEqual(check_verdict(good), good)
        for change in ({"score": 11}, {"first": 10}, {"kind": "кот"}, {"last": True}):
            with self.assertRaises(StationError):
                check_verdict({**good, **change})


class RulesTest(unittest.TestCase):
    def test_camera_direction(self):
        base = temp_folder(self)
        video(base / "wide.mp4", "mandelbrot=s=1200x400:r=1,trim=end_frame=1,loop=90:1,"
              "setpts=N/30/TB,fps=30,crop=400:400:x='if(lt(t,1.5),200,200+120*(t-1.5))':y=0")
        rows = motion.track(base / "wide.mp4")
        self.assertAlmostEqual(rows["x"][5], 0, delta=0.02)
        # Окно едет вправо на 120 из 400 точек за секунду, значит вид уходит влево.
        self.assertAlmostEqual(rows["x"][-5], -0.3, delta=0.05)
        self.assertAlmostEqual(rows["y"][-5], 0, delta=0.03)
        # Ровный отрезок не захватывает рывок на 1,5 с.
        start = motion.calm_start(rows, 0, 2.6, 1)
        self.assertTrue(start <= 0.5 or start >= 1.4, start)

    def test_light_steps_get_smaller(self):
        pair = [{"y": 100, "u": 128, "v": 128}] * 2
        dark = [{"y": 50, "u": 128, "v": 128}] * 2
        same, _ = motion.match_light([pair, pair])
        self.assertEqual(same, {"gamma": 1.0, "u": 0, "v": 0})
        bright, lifted = motion.match_light([pair, dark])
        self.assertLess(bright["gamma"], 1)
        self.assertGreater(lifted["gamma"], 1)

    def test_whole_bars(self):
        self.assertEqual(list(beat_counts(4, 0.6)), [8, 4])
        self.assertEqual(list(beat_counts(4, 0.5)), [8, 4])
        self.assertEqual(list(beat_counts(1, 0.6)), [4, 2])

    def test_music_lift_meets_a_cut(self):
        beats = {"bpm": 75, "first": 0.06, "lift": 12.86}
        self.assertAlmostEqual(lift_start(beats, [6, 4, 6, 8, 6]), 0.06)
        self.assertEqual(lift_start({**beats, "lift": 1}, [8, 8]), 0)

    def test_order_by_time_in_name(self):
        early = {"shot": "2026-12-25", "path": "a/dji_fly_20261225_163730_102_1_video.mp4"}
        late = {"shot": "2026-12-25", "path": "a/dji_fly_20261225_164154_001_1_video.mp4"}
        self.assertLess(shot_moment(early), shot_moment(late))

    def test_ranking_must_name_everything_once(self):
        shot = {"n": 1, "scene": "поле", "take": True, "why": ""}
        self.assertEqual(len(check_ranking({"shots": [shot, {**shot, "n": 2}]}, 2)), 2)
        for shots in ([shot], [shot, shot], [shot, {**shot, "n": 3}]):
            with self.assertRaises(StationError):
                check_ranking({"shots": shots}, 2)


class MontageTest(unittest.TestCase):
    def setUp(self):
        self.base = temp_folder(self)
        self.disk, card = self.base / "диск", self.base / "card"
        self.disk.mkdir()
        card.mkdir()
        video(card / "DJI_0001.MP4", "testsrc2=s=1280x720:r=60:d=12")
        video(card / "HDZ_0002.MOV", "smptebars=s=640x480:r=60:d=6")
        self.run_it(STATION, "init", self.disk)
        self.run_it(STATION, "import", card, "--name", "озеро", "--date", "2026-12-20", "--no-gpt")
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
        self.assertRegex((self.folder / "brief.md").read_text("utf-8"), r"(119\.9|120\.0)\d? BPM")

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

    def test_works_without_marks(self):
        self.assertIn("pick", self.run_it(MONTAGE, "look", "Мой ролик", code=1))
        self.run_it(MONTAGE, "pick", "Мой ролик", "--no-gpt")
        self.run_it(MONTAGE, "look", "Мой ролик")
        brief = (self.folder / "brief.md").read_text("utf-8")
        self.assertIn("| авто |", brief)
        self.assertNotIn("| автор |", brief)

    def test_plan_mix_and_check(self):
        self.write([], marks="DJI_0001, 0:03-0:06, раз\nHDZ_0002, 0:01-0:04, два\n")
        self.run_it(MONTAGE, "look", "Мой ролик")
        self.run_it(MONTAGE, "plan", "Мой ролик", "--pace", 2)
        self.assertTrue((self.folder / "cut-1.json").exists())
        data = json.loads((self.folder / "cut.json").read_text("utf-8"))
        self.assertEqual([cut["beats"] for cut in data["cuts"]], [4, 4])
        data["cuts"][1]["mix"] = 0.4
        self.write(data["cuts"], snap=True)
        out = self.run_it(MONTAGE, "draft", "Мой ролик")
        self.assertIn("растворение", out)
        self.assertTrue((self.folder / "joints-1.jpg").exists())
        self.assertAlmostEqual(probe(self.folder / "draft-1.mp4")["duration"], 4.25, delta=0.1)
        data["cuts"][1].update(mix=0.4, speed=[1, 2])
        self.write(data["cuts"])
        self.assertIn("mix", self.run_it(MONTAGE, "draft", "Мой ролик", code=1))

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
