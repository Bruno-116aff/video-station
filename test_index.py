"""Индекс: границы фрагментов, проверка ответа GPT, поиск. Нужны ffmpeg и ffprobe."""
import json
import unittest
from unittest import mock

import index
import montage
import station
from station import StationError, matches, shot_time, stems
from test_station import SCRIPT, run_script, temp_folder, video


def shot(n, **more):
    return {"n": n, "subject": "дом с башней", "what": "Дрон летит к дому.", "light": "закат или рассвет",
            "size": "общий", "mood": "спокойно", "use": ["начало"], "tags": ["дом", "небо"],
            "problems": [], "grade": "сильный", **more}


class SplitTest(unittest.TestCase):
    def test_borders_follow_the_camera(self):
        still = [0.0] * 160
        rows = {"x": [0.2] * 45 + [0.0] * 50 + [-0.3] * 65, "y": still, "zoom": still}
        parts = index.split(rows)
        self.assertEqual((parts[0][0], parts[-1][1]), (0, 160))
        self.assertTrue(all(one[1] == two[0] for one, two in zip(parts, parts[1:])))
        self.assertTrue(all(30 <= last - first <= 60 for first, last in parts), parts)
        self.assertLessEqual({45, 95}, {last for _, last in parts})

    def test_any_length_is_covered(self):
        for count in (1, 29, 60, 61, 89, 121, 600):
            parts = index.split({name: [0.0] * count for name in ("x", "y", "zoom")})
            self.assertEqual(sum(last - first for first, last in parts), count)

    def test_move_words(self):
        self.assertEqual(index.move_words((0, 0, 0.1), 0.1), "вперёд, средне")
        self.assertEqual(index.move_words((-0.5, 0, 0), 0.5), "вправо, быстро")
        self.assertEqual(index.move_words((0.005, 0, 0), 0.006), "почти на месте")
        self.assertEqual(index.move_words((0.01, 0, 0), 0.33), "меняется, быстро")
        self.assertEqual(index.move_words((0.1, 0, 0), 0.1, 0.1, 0.12), "влево, средне")
        self.assertEqual(index.seen_from_above("вверх и назад, средне"), "вперёд и вверх, средне")

    def test_orbit_is_seen_in_the_picture(self):
        base = temp_folder(self)
        half = ("mandelbrot=s=1200x400:r=1,trim=end_frame=1,loop=90:1,setpts=N/30/TB,fps=30,"
                "crop=400:200:x='{}':y=100")
        for name, near in (("orbit", "300-60*t"), ("pan", "100+60*t")):
            video(base / f"{name}.mp4", f"{half.format('100+60*t')}[a];{half.format(near)}[b];[a][b]vstack")
        moves = {name: index.measure_clip(base / f"{name}.mp4", 3)[1][0]["move"] for name in ("orbit", "pan")}
        self.assertEqual(moves, {"orbit": "облёт, средне", "pan": "вправо, средне"})


class WordsTest(unittest.TestCase):
    def test_endings_do_not_matter(self):
        text = "Закат над крышами, пролёт вперёд ночью"
        for words in (["закаты"], ["крыша", "пролеты"], ["ночь"], ["Вперед,закатом"]):
            self.assertTrue(matches(text, stems(words)), words)
        self.assertFalse(matches(text, stems(["закат", "вода"])))

    def test_shot_time(self):
        self.assertEqual(shot_time("dji_fly_20261225_163730_1.mp4", None, "2026-12-25"),
                         "2026-12-25T16:37:30")
        self.assertIsNone(shot_time("DJI_0001.MP4", "1980-01-01T00:00:00Z", "2026-12-25"))
        self.assertIsNone(shot_time("DJI_0001.MP4", None, "2026-12-25"))


class AnswerTest(unittest.TestCase):
    def test_bad_answers_are_refused(self):
        self.assertEqual(len(index.check_shots({"shots": [shot(2), shot(1)]}, 2)), 2)
        for shots in ([shot(1)], [shot(1), shot(1)], [shot(1), shot(2, grade="ура")],
                      [shot(1), shot(2, use="начало")], [shot(1), shot(2, tags=[1])], [1, 2], None):
            with self.assertRaises(StationError):
                index.check_shots({"shots": shots}, 2)


class IndexTest(unittest.TestCase):
    def setUp(self):
        base = temp_folder(self)
        self.home = base / "home"
        (base / "disk").mkdir()
        (base / "card").mkdir()
        video(base / "card" / "DJI_0001.MP4", "testsrc2=s=640x360:r=30:d=14")
        run_script(self, SCRIPT, self.home, "init", base / "disk")
        run_script(self, SCRIPT, self.home, "import", base / "card", "--no-gpt")
        (base / "disk").rename(base / "unplugged")
        for target, name, value in ((station, "HOME", self.home), (index, "PAGE", self.home / "library.html"),
                                    (index, "STRIPS", self.home / "segments"),
                                    (montage, "PROXIES", self.home / "proxies"),
                                    (index, "find_tool", lambda name: name)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.db = station.connect()
        self.addCleanup(self.db.close)

    def test_described_once_and_found(self):
        rows = self.db.execute("SELECT * FROM segments ORDER BY start").fetchall()
        self.assertGreaterEqual(len(rows), 3)
        self.assertEqual(rows[0]["start"], 0)
        self.assertAlmostEqual(rows[-1]["end"], 14, delta=0.1)
        self.assertTrue(all((self.home / "segments" / index.strip_name(row)).exists() for row in rows))
        self.assertIn("y", json.loads(rows[0]["light_in"]))

        answer = {"shots": [shot(n + 1) for n in range(len(rows))]}
        answer["shots"][1].update(subject="</script>", grade="слабый", light="ночь")
        answer["shots"][2].update(problems=["смаз"], tags=["вид сверху"])
        with mock.patch.object(index, "ask_codex", side_effect=StationError("лимит")):
            self.assertEqual(index.update(self.db), 1)
        with mock.patch.object(index, "ask_codex", return_value=answer) as ask:
            self.assertEqual(index.update(self.db), 0)
            self.assertEqual(index.update(self.db), 0)
            self.assertEqual(ask.call_count, 1)
        self.assertEqual(len(index.find(self.db, ["закаты", "башня"])), len(rows) - 1)
        self.assertEqual([row["id"] for row in index.find(self.db, ["ночью"])], [rows[1]["id"]])
        self.assertEqual([row["grade"] for row in index.segments(self.db)][-2:], ["обычный", "слабый"])
        self.assertEqual(index.find(self.db, ["сверху"])[0]["size"], "вид сверху")
        clip = self.db.execute("SELECT * FROM clips").fetchone()
        self.assertIn("дом с башней", clip["description"])
        page = (self.home / "library.html").read_text("utf-8")
        self.assertEqual(page.count("</script>"), 1)
        self.assertEqual(index.update(self.db, use_gpt=False, again=True), 0)
        self.assertEqual([row["id"] for row in index.segments(self.db)], [row["id"] for row in rows])


class ParallelTest(unittest.TestCase):
    def test_clips_are_measured_in_order(self):
        base = temp_folder(self)
        (base / "disk").mkdir()
        (base / "card").mkdir()
        for number, seconds in ((1, 8), (2, 4), (3, 5)):
            video(base / "card" / f"DJI_000{number}.MP4", f"testsrc2=s=320x180:r=30:d={seconds}")
        run_script(self, SCRIPT, base / "home", "init", base / "disk")
        run_script(self, SCRIPT, base / "home", "import", base / "card", "--no-gpt")
        with mock.patch.object(station, "HOME", base / "home"):
            db = station.connect()
        self.addCleanup(db.close)
        paths = [row["path"][-8:] for row in db.execute(
            "SELECT c.path FROM segments s JOIN clips c USING (hash) ORDER BY s.id")]
        self.assertEqual(paths, sorted(paths))
        self.assertEqual(len(set(paths)), 3)

    def describe(self, answers):
        """Два съёмочных дня по 30 фрагментов, answers(номер запроса, фрагменты) отвечает за GPT."""
        base = temp_folder(self)
        with mock.patch.object(station, "HOME", base):
            db = station.connect()
        self.addCleanup(db.close)
        index.prepare(db)
        for day in ("2026-12-01", "2026-12-02"):
            db.execute("INSERT INTO clips (hash, path, shot) VALUES (?, ?, ?)", (day, day, day))
            db.executemany("INSERT INTO segments (hash, start, end, move, blur) VALUES (?, ?, ?, '', 0)",
                           [(day, n, n + 1) for n in range(30)])
        calls = []

        def group(codex, part, known):
            calls.append(part)
            return answers(len(calls), part)

        with mock.patch.object(index, "describe_group", group), \
                mock.patch.object(index, "find_tool", lambda name: name):
            left = index.describe_new(db)
        done = db.execute("SELECT count(*) FROM segments WHERE grade IS NOT NULL").fetchone()[0]
        self.assertEqual(left + done, 60)
        return left, calls

    def test_days_do_not_mix_and_one_error_is_retried(self):
        left, calls = self.describe(
            lambda number, part: "сбой" if number == 1 else [shot(n + 1) for n in range(len(part))])
        self.assertEqual((left, len(calls)), (0, 7))
        self.assertTrue(all(len({row["day"] for row in part}) == 1 for part in calls))

    def test_stops_at_the_limit(self):
        left, calls = self.describe(lambda number, part: "лимит")
        self.assertEqual(left, 60)
        self.assertLessEqual(len(calls), 2 + index.REQUESTS)


if __name__ == "__main__":
    unittest.main()
