"""Собирает маленький ролик от отметок до финала. Нужны ffmpeg и ffprobe."""
import json
import math
import random
import sqlite3
import struct
import unittest
import wave
from pathlib import Path

import director
import effects
import motion
import music
from montage import (beat_counts, candidates, check_ranking, check_verdict, find_beats, lift_start,
                     measure, music_start, shot_moment, stretch)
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


class EffectsTest(unittest.TestCase):
    def test_ramp_time(self):
        for ramp in (None, "in", "out", "both"):
            for speed in (1, 2):
                length = effects.needed(3.2, (speed, speed), ramp)
                self.assertAlmostEqual(effects.shown(length, (speed, speed), ramp), 3.2)
                code = effects.timing(length, (speed, speed), ramp).replace("if(", "when(")
                names = {"when": lambda yes, a, b: a if yes else b, "lt": lambda a, b: a < b,
                         "max": max}
                times = [eval(code, names, {"T": length * i / 200}) for i in range(201)]
                self.assertAlmostEqual(times[0], 0)
                self.assertAlmostEqual(times[-1], 3.2)
                self.assertEqual(times, sorted(times))

    def test_sounds_stay_in_range(self):
        path = temp_folder(self) / "s.wav"
        effects.write_sounds(path, 3, [(1, "in")], 2)
        with wave.open(str(path)) as sound:
            self.assertEqual(sound.getnframes(), 3 * effects.RATE)
            data = sound.readframes(sound.getnframes())
        values = struct.unpack(f"<{len(data) // 2}h", data)
        self.assertLess(max(map(abs, values)), 32000)
        self.assertGreater(max(map(abs, values[40000:48000])), 1000)


def segment(n, **more):
    return {"id": n, "hash": f"clip{n}", "path": f"a/{n}.mp4", "start": 0.0, "end": 5.0, "height": 2160,
            "width": 3840, "fps": 30, "blur": 0, "grade": "обычный", "problems": "", "subject": f"место {n}",
            "size": "общий", "light": "день", "tags": f"тег{n}", "use": "", "rating": None, "speed": 0.05,
            "taken": f"2026-12-20T10:{n:02}:00", "shot": "2026-12-20", "motion_in": "[0, 0, 0]",
            "motion_out": "[0, 0, 0]", **more}


class DirectorTest(unittest.TestCase):
    slots = [{"beats": 4, "role": "начало"}, {"beats": 2, "via": "side"}, {"beats": 4, "role": "главный"}]

    def pick(self, rows, repeat=3):
        return director.choose(rows, self.slots, {}, lambda slot, place: True, lambda *_: False, repeat)

    def test_repeats_and_weak_shots_lose(self):
        same = {"subject": "церковь", "tags": "церковь", "light": "закат"}
        rows = [segment(0, **same), segment(1, **same), segment(2, grade="сильный"), segment(3, grade="сильный")]
        self.assertEqual(self.pick(rows)[1:], [2, 3])
        rows = [segment(1, blur=0.5), segment(2, problems="темно"), segment(3, grade="брак"), segment(4)]
        self.assertEqual([row["id"] for row in director.usable(rows)], [4])

    def test_same_picture_is_a_repeat(self):
        a, b = segment(1), segment(2)
        same, other = bytes([90] * 384), bytes([200] * 384)
        self.assertGreater(director.likeness(a, b, {1: same, 2: same}),
                           director.likeness(a, b, {1: same, 2: other}) + 0.4)

    def test_dark_shot_loses(self):
        rows = [segment(n) for n in range(4)]
        looks = {n: bytes([5 if n == 1 else 60 * n + 40] * 384) for n in range(4)}
        places = director.choose(rows, self.slots, looks, lambda *_: True, lambda *_: False, 3)
        self.assertEqual(places, [0, 2, 3])
        self.assertEqual(director.darkness(looks[1]), 1)

    def test_via_follows_motion(self):
        def row(x):
            return {"motion_in": f"[{x}, 0, 0]", "motion_out": f"[{x}, 0, 0]"}
        self.assertEqual(director.pick_via("side", row(0.3), row(0.2)), "right")
        self.assertEqual(director.pick_via("side", row(-0.2), row(0)), "left")
        self.assertEqual(director.pick_via("side", row(0.3), row(-0.3)), "in")
        self.assertEqual(director.pick_via("side", row(0.3), row(0.3), ["right", None, "right"]), "in")
        self.assertIsNone(director.pick_via(None, row(0.3), row(0.3)))

    def test_slow_motion_needs_fast_camera(self):
        self.assertEqual(director.slot_speed({"speed": 0.5}, segment(1)), 1)
        self.assertEqual(director.slot_speed({"speed": 0.5}, segment(1, fps=60)), 0.5)
        self.assertEqual(director.slot_speed({"speed": 2}, segment(1, speed=0.3)), 1)

    def test_bad_answers_are_refused(self):
        def check(*numbers, fits=lambda slot, place: True):
            data = {"shots": [{"n": n, "scene": "Дом"} for n in numbers]}
            return director.check_answer(data, [4, 7, 9, 12], self.slots, fits, lambda *_: False)
        self.assertEqual(check(1, 2, 4), [(4, "дом"), (7, "дом"), (12, "дом")])
        for numbers in ((1, 2), (2, 1, 3), (1, 1, 2), (0, 1, 2), (1, 2, 5)):
            with self.assertRaises(StationError):
                check(*numbers)
        with self.assertRaises(StationError):
            check(1, 2, 3, fits=lambda slot, place: place != 7)

    def test_every_style_is_complete(self):
        self.assertIn("динамичный", director.styles())
        for name in director.styles():
            style = director.read_style(name)
            self.assertEqual(sum(bool(slot.get("lift")) for slot in style["slots"]), 1, name)
            self.assertTrue(style["about"] and style["music"]["bpm"] and style["music"]["moods"], name)
            self.assertFalse(any(slot.get("via") and slot.get("mix") for slot in style["slots"]), name)

    def test_lift_meets_the_main_shot(self):
        slots = [{"beats": 4}, {"beats": 4, "lift": True}]
        self.assertAlmostEqual(music_start({"bpm": 60, "first": 0.5, "lift": 10.5}, slots), 6.5)
        self.assertEqual(music_start({"bpm": 60, "first": 0.5}, slots), 0.5)


class MusicTest(unittest.TestCase):
    def post(self, license="https://creativecommons.org/licenses/by/4.0/"):
        page = (f'<p>Calm piano.</p>Download <a href="{music.SITE}/wp-content/uploads/2026/01/a.mp3">MP3</a>'
                f'<a href="{license}">license</a>')
        return {"id": 1, "link": "https://example.com", "title": {"rendered": "A &#038; B"},
                "content": {"rendered": page}, "class_list": ["post", "genre-pop-2", "mood-calm"]}

    def test_only_free_license(self):
        track = music.read_post(self.post())
        self.assertEqual((track["title"], track["genres"], track["moods"]), ("A & B", ["pop"], ["calm"]))
        self.assertIn("CC-BY 4.0", track["credit"])
        self.assertIsNone(music.read_post(self.post("https://creativecommons.org/licenses/by-nc/4.0/")))

    def test_words_and_rhythm(self):
        track = music.read_post(self.post())
        wanted = {"bpm": [70, 100], "genres": [], "moods": []}
        self.assertGreater(music.suits(track, wanted, ["piano"]), music.suits(track, wanted, []))
        self.assertIsNone(music.rhythm({"bpm": 80, "confidence": 2}, wanted, 8))
        early, late = ({"bpm": 80, "confidence": 5, "lift": lift} for lift in (2, 20))
        self.assertGreater(music.rhythm(late, wanted, 8), music.rhythm(early, wanted, 8))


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
        self.run_it(MONTAGE, "draft", "Мой ролик", "--as-is")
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

    def test_plan_by_style(self):
        db = sqlite3.connect(self.base / "home" / "catalog.db")
        db.execute("UPDATE segments SET grade='обычный', subject='поле', problems='', blur=0, light='день',"
                   " size='общий', use='', tags='', what=''")
        db.commit()
        db.close()
        out = self.run_it(MONTAGE, "plan", "Мой ролик", "--style", "динамичный", "--title", "Озеро", "--no-gpt")
        self.assertIn("board.jpg", out)
        self.assertTrue((self.folder / "board.jpg").exists())
        data = json.loads((self.folder / "cut.json").read_text("utf-8"))
        self.assertEqual((data["title"]["text"], data["title"]["sub"]), ("20.12", "Озеро"))
        self.assertGreaterEqual(len(data["cuts"]), 3)
        self.assertTrue((self.folder / "pool.jpg").exists())
        number = data["cuts"][0]["segment"]
        self.run_it(MONTAGE, "swap", "Мой ролик", f"2={number}")
        data = json.loads((self.folder / "cut.json").read_text("utf-8"))
        self.assertEqual(data["cuts"][1]["segment"], number)
        self.assertIn("5=42", self.run_it(MONTAGE, "swap", "Мой ролик", "99=1", code=1))
        self.assertIn("--as-is", self.run_it(MONTAGE, "draft", "Мой ролик", code=1))
        self.run_it(MONTAGE, "draft", "Мой ролик", "--as-is")
        self.assertIn("не менялся", self.run_it(MONTAGE, "draft", "Мой ролик", code=1))
        for number in (2, 3):
            (self.folder / f"draft-{number}.json").write_text("{}", "utf-8")
        self.assertIn("--more", self.run_it(MONTAGE, "draft", "Мой ролик", code=1))
        click_track(self.base / "slow.wav", 75, 0.25, 30)
        self.run_it(MONTAGE, "music", "Мой ролик", "--music", self.base / "slow.wav")
        self.assertEqual(json.loads((self.folder / "beats.json").read_text("utf-8"))["bpm"] // 1, 75)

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
        out = self.run_it(MONTAGE, "draft", "Мой ролик", "--as-is")
        self.assertIn("растворение", out)
        self.assertTrue((self.folder / "joints-1.jpg").exists())
        self.assertAlmostEqual(probe(self.folder / "draft-1.mp4")["duration"], 4.25, delta=0.1)
        data["cuts"][1].update(mix=0.4, speed=[1, 2])
        self.write(data["cuts"])
        self.assertIn("mix", self.run_it(MONTAGE, "draft", "Мой ролик", "--as-is", code=1))

    def test_carried_joints(self):
        cuts = [{"clip": "DJI_0001", "in": 1, "beats": 4, "ramp": "out"}]
        cuts += [{"clip": "DJI_0001", "in": 5, "beats": 4, "via": via} for via in ("left", "out")]
        self.write(cuts, title={"text": "Озеро", "sub": "лето"})
        self.run_it(MONTAGE, "look", "Мой ролик")
        out = self.run_it(MONTAGE, "draft", "Мой ролик", "--as-is")
        self.assertIn("рывок влево", out)
        draft = probe(self.folder / "draft-1.mp4")
        self.assertAlmostEqual(draft["duration"], 6.25, delta=0.1)
        cuts[1]["mix"] = 0.4
        self.write(cuts)
        self.assertIn("via или mix", self.run_it(MONTAGE, "draft", "Мой ролик", code=1))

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
