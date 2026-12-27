"""Сборка ролика: отметки, частые кадры для Claude, биты музыки, черновик и финал.

  python montage.py new озеро --music D:\\track.mp3
  (впиши лучшие моменты в data\\projects\\озеро\\marks.txt)
  python montage.py look озеро
  (Claude пишет cut.json)
  python montage.py draft озеро
  python montage.py final озеро
  python montage.py final озеро --vertical
  python montage.py clean озеро

Черновик собирается из лёгких копий на ПК, поэтому внешний диск нужен только для look и final.
"""
import argparse
import array
import json
import math
import os
import re
import shutil
import subprocess
import sys
from fractions import Fraction
from pathlib import Path

from station import (GRID, HOME, StationError, connect, library, need_tool, safe_name)

PROJECTS = HOME / "projects"
PROXIES = HOME / "proxies"
WINDOW = 4.0  # секунд до и после отметки на листе частых кадров
BEAT_RATE = 100  # отсчётов громкости в секунду
MARKS_HELP = """# Лучшие моменты, по одному в строке: клип, время, что там.
# Время можно дать отрезком. Примеры:
# DJI_0042, 0:37, пролёт над водой
# DJI_0043, 1:05-1:12, облёт башни
"""


def run_ffmpeg(args, cwd=None, capture=False):
    result = subprocess.run([need_tool("ffmpeg"), "-v", "error", "-y", *map(str, args)],
                            cwd=cwd, capture_output=True)
    if result.returncode:
        message = result.stderr.decode("utf-8", "replace").strip()[-500:]
        raise StationError(f"ffmpeg: {message}")
    return result.stdout if capture else None


def project_folder(name, must_exist=True):
    folder = PROJECTS / safe_name(name)
    if must_exist and not folder.is_dir():
        raise StationError(f"Нет проекта {name}. Создай его: python montage.py new {name}")
    return folder


def seconds(text):
    parts = text.strip().split(":")
    if not 1 <= len(parts) <= 3:
        raise ValueError(text)
    value = 0.0
    for part in parts:
        value = value * 60 + float(part.replace(",", "."))
    if not 0 <= value < math.inf:
        raise ValueError(text)
    return value


def clock(value):
    minutes, rest = divmod(round(value, 1), 60)
    return f"{int(minutes)}:{rest:04.1f}"


def find_clip(db, name):
    """Находит один клип по имени файла или части пути."""
    wanted = str(name).strip().replace("\\", "/").casefold()
    rows = db.execute("SELECT * FROM clips ORDER BY path").fetchall()
    exact = [r for r in rows if wanted in (r["path"].casefold(),
                                           Path(r["path"]).name.casefold(),
                                           Path(r["path"]).stem.casefold())]
    found = exact or [r for r in rows if wanted and wanted in r["path"].casefold()]
    if len(found) == 1:
        return found[0]
    if not found:
        raise StationError(f"Нет клипа {name}")
    options = "\n  ".join(r["path"] for r in found[:10])
    raise StationError(f"Имя {name} подходит нескольким клипам, укажи путь:\n  {options}")


def read_marks(db, folder):
    marks = []
    text = (folder / "marks.txt").read_text(encoding="utf-8-sig")
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = re.split(r"\s*,\s*", line, maxsplit=2)
        try:
            start, _, end = parts[1].replace("–", "-").partition("-")
            start = seconds(start)
            end = seconds(end) if end else start
        except (IndexError, ValueError):
            raise StationError(f"marks.txt, строка {number}: нужно «клип, время, что там»") from None
        clip = find_clip(db, parts[0])
        if end < start or end > clip["duration"]:
            raise StationError(f"marks.txt, строка {number}: в клипе {clock(clip['duration'])},"
                               f" а отметка {parts[1]}")
        marks.append({"clip": clip, "start": start, "end": end,
                      "note": parts[2] if len(parts) > 2 else ""})
    if not marks:
        raise StationError(f"Впиши лучшие моменты в {folder / 'marks.txt'}")
    return marks


def find_beats(path):
    """Темп и время первой доли. Рассчитано на музыку с ровным ритмом."""
    raw = run_ffmpeg(["-i", path, "-vn", "-ac", "1", "-af", "lowpass=f=160", "-ar", "4000",
                      "-f", "s16le", "pipe:1"], capture=True)
    samples = array.array("h", raw[:len(raw) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    step = 4000 // BEAT_RATE
    level = [math.log1p(sum(map(abs, samples[i:i + step])) / step)
             for i in range(0, len(samples) - step + 1, step)]
    rise = [max(0.0, b - a) for a, b in zip(level, level[1:])]
    if len(rise) < BEAT_RATE * 5 or not any(rise):
        return None
    mean = sum(rise) / len(rise)
    rise = [value - mean for value in rise]
    power = sum(value * value for value in rise)

    def match(lag):
        return sum(a * b for a, b in zip(rise, rise[lag:])) / power

    # Берём темп 80-160: удвоенный и половинный темп дают ту же сетку склеек.
    lags = range(BEAT_RATE * 60 // 160, BEAT_RATE * 60 // 80 + 1)
    scores = {lag: match(lag) for lag in lags}
    lag = max(scores, key=scores.get)
    # Уточняем период по далёким повторам, иначе сетка уплывает к концу трека.
    period = float(lag)
    for times in (4, 16, 64):
        near = round(period * times)
        if near + 3 >= len(rise) // 2:
            break
        reach = 2 if times > 4 else 3
        best = max(range(near - reach, near + reach + 1), key=match)
        period = best / times

    def phase_score(start):
        total, position = 0.0, float(start)
        while position < len(rise):
            total += rise[int(position)]
            position += period
        return total

    first = max(range(math.ceil(period)), key=phase_score)
    return {"bpm": round(60 * BEAT_RATE / period, 2), "first": round((first + 1) / BEAT_RATE, 3),
            "confidence": round(scores[lag], 2)}


def make_proxy(root, clip):
    PROXIES.mkdir(exist_ok=True)
    proxy = PROXIES / f"{clip['hash'][:16]}.mp4"
    if not proxy.exists():
        part = proxy.with_name(f"part-{proxy.name}")
        run_ffmpeg(["-hwaccel", "auto", "-i", root / clip["path"], "-an",
                    "-vf", "scale=-2:720", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                    "-g", "30", "-pix_fmt", "yuv420p", part])
        os.replace(part, proxy)
    return proxy


def cmd_new(db, args):
    folder = project_folder(args.project, must_exist=False)
    if folder.exists():
        raise StationError(f"Проект уже есть: {folder}")
    music = Path(args.music).resolve() if args.music else None
    if music and not music.is_file():
        raise StationError(f"Нет такого файла: {music}")
    folder.mkdir(parents=True)
    (folder / "marks.txt").write_text(MARKS_HELP, encoding="utf-8")
    if music:
        shutil.copyfile(music, folder / f"music{music.suffix.lower()}")
    print(f"Проект создан. Впиши лучшие моменты: {folder / 'marks.txt'}")


def music_file(folder):
    return next(iter(sorted(folder.glob("music.*"))), None)


def cmd_look(db, args):
    folder = project_folder(args.project)
    marks = read_marks(db, folder)
    root = library(db)
    lines = [f"# {args.project}", ""]
    music = music_file(folder)
    beats = find_beats(music) if music else None
    (folder / "beats.json").write_text(json.dumps(beats), encoding="utf-8")
    if beats:
        lines.append(f"Музыка: {beats['bpm']} BPM, первая доля {beats['first']} с,"
                     f" уверенность {beats['confidence']} (меньше 0.2: проверь на слух)")
    else:
        lines.append("Музыка: ровный ритм не найден" if music else "Музыки нет")
    lines += ["", "| Отметка | Клип | Момент | Что там | Длина, с | Размер | FPS | Лист |",
              "| --- | --- | --- | --- | --- | --- | --- | --- |"]
    for number, mark in enumerate(marks, 1):
        clip = mark["clip"]
        print(f"[{number}/{len(marks)}] {clip['path']} {clock(mark['start'])}", flush=True)
        proxy = make_proxy(root, clip)
        start = max(0.0, mark["start"] - WINDOW)
        end = min(clip["duration"], mark["end"] + WINDOW)
        step = (end - start) / (GRID * GRID)
        sheet = f"mark-{number:02}.jpg"
        run_ffmpeg(["-ss", start, "-t", end - start, "-i", proxy, "-frames:v", "1", "-update", "1",
                    "-vf", f"fps={1 / step:.6f},scale=364:204:force_original_aspect_ratio=decrease,"
                    f"pad=364:204:(ow-iw)/2:(oh-ih)/2,tile={GRID}x{GRID}", "-q:v", "3",
                    folder / sheet])
        moment = clock(mark["start"])
        if mark["end"] > mark["start"]:
            moment += f"-{clock(mark['end'])}"
        lines.append(f"| {number} | {clip['path']} | {moment} | {mark['note'].replace('|', '/')} |"
                     f" {clip['duration']:.1f} | {clip['width']}x{clip['height']} | {clip['fps']} |"
                     f" {sheet}: {start:.2f}-{end:.2f} с, шаг {step:.2f} с |")
    (folder / "brief.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Готово. Задание для Claude: {folder / 'brief.md'}")


def number_in(cut, key, default, low, high):
    value = cut.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise StationError(f"cut.json: {key} должно быть числом от {low} до {high}")
    return float(value)


def read_speed(cut):
    speed = cut.get("speed", 1)
    pair = speed if isinstance(speed, list) else [speed, speed]
    if len(pair) != 2:
        raise StationError("cut.json: speed это число или пара [в начале, в конце]")
    return tuple(number_in({"speed": value}, "speed", 1, 0.1, 10) for value in pair)


def stretch(speed):
    """Во сколько раз фрагмент длиннее в ролике, чем в исходнике."""
    a, b = speed
    return 1 / a if abs(a - b) < 1e-6 else math.log(b / a) / (b - a)


def load_plan(db, folder):
    """Читает cut.json, проверяет его и подгоняет склейки под биты."""
    path = folder / "cut.json"
    if not path.exists():
        raise StationError(f"Нет списка склеек: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError as error:
        raise StationError(f"cut.json не читается: {error}") from None
    if not isinstance(data, dict) or not isinstance(data.get("cuts"), list) or not data["cuts"]:
        raise StationError("cut.json: нужен непустой список cuts")
    fps = Fraction(number_in(data, "fps", 30, 10, 120)).limit_denominator(1001)
    plan = {"fps": fps, "music_start": number_in(data, "music_start", 0, 0, 3600),
            "fade_in": number_in(data, "fade_in", 0, 0, 10),
            "fade_out": number_in(data, "fade_out", 1, 0, 10), "cuts": []}

    grid = None
    if data.get("snap", True):
        beats_file = folder / "beats.json"
        beats = json.loads(beats_file.read_text(encoding="utf-8")) if beats_file.exists() else None
        beats = {**(beats or {}), **{k: data[k] for k in ("bpm", "first") if k in data}}
        if "bpm" in beats:
            period = 60 / number_in(beats, "bpm", None, 40, 240)
            offset = (number_in(beats, "first", 0, 0, 3600) - plan["music_start"]) % period
            grid = (period, offset)

    position, frame = 0.0, 0
    for number, cut in enumerate(data["cuts"], 1):
        if not isinstance(cut, dict) or "clip" not in cut:
            raise StationError(f"cut.json, склейка {number}: нужен clip")
        clip = find_clip(db, cut["clip"])
        start = number_in(cut, "in", None, 0, clip["duration"])
        end = number_in(cut, "out", None, 0, clip["duration"])
        if end - start < 0.05:
            raise StationError(f"cut.json, склейка {number}: out должно быть больше in")
        speed = read_speed(cut)
        finish = position + (end - start) * stretch(speed)
        if grid:
            period, offset = grid
            beat = round((finish - offset) / period)
            snapped = offset + beat * period
            if snapped - position < period / 2:
                snapped += period
            new_end = start + (snapped - position) / stretch(speed)
            if new_end > clip["duration"]:
                snapped -= period
                new_end = start + (snapped - position) / stretch(speed)
            # Если до бита не хватает исходника, оставляем склейку где была.
            if snapped > position + 0.05 and new_end <= clip["duration"]:
                finish, end = snapped, new_end
        last = round(finish * fps)
        if last <= frame:
            raise StationError(f"cut.json, склейка {number}: короче одного кадра")
        plan["cuts"].append({
            "clip": clip, "start": start, "end": end, "speed": speed, "frames": last - frame,
            "at": position, "x": number_in(cut, "x", 0.5, 0, 1), "fit": cut.get("fit"),
            "contrast": number_in(cut, "contrast", 1, 0.5, 2),
            "saturation": number_in(cut, "saturation", 1, 0, 3),
            "brightness": number_in(cut, "brightness", 0, -0.5, 0.5),
            "lut": bool(cut.get("lut", True))})
        position, frame = finish, last
    plan["frames"] = frame
    plan["duration"] = float(frame / fps)
    return plan


def frame_filter(cut, width, height):
    """Вписывает кадр: на весь экран с обрезкой или целиком на размытом фоне."""
    clip = cut["clip"]
    fit = cut["fit"]
    if fit not in (None, "fill", "frame"):
        raise StationError("cut.json: fit это fill или frame")
    if fit is None:
        # Запись с очков 4:3 в широком ролике не растягиваем.
        narrow = clip["width"] / clip["height"] < 1.5 and width > height
        fit = "frame" if narrow else "fill"
    if fit == "fill":
        return (f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,"
                f"crop={width}:{height}:(iw-ow)*{cut['x']}:(ih-oh)/2")
    return (f"split[bg][fg];[bg]scale={width // 8}:{height // 8}:force_original_aspect_ratio="
            f"increase,crop={width // 8}:{height // 8},gblur=sigma={height / 120:.1f},scale={width}:{height},"
            f"eq=brightness=-0.15[bg];"
            f"[fg]scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos[fg];"
            f"[bg][fg]overlay=(W-w)/2:(H-h)/2")


def render(folder, plan, sources, size, quality, target):
    """Кодирует каждую склейку отдельно, затем соединяет их и добавляет музыку."""
    width, height = size
    work = folder / "work"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    lut = "look.cube" if (folder / "look.cube").exists() else None
    try:
        for number, (cut, source) in enumerate(zip(plan["cuts"], sources), 1):
            print(f"[{number}/{len(plan['cuts'])}] {cut['clip']['path']}", flush=True)
            length = cut["end"] - cut["start"]
            a, b = cut["speed"]
            if abs(a - b) < 1e-6:
                time = f"T/{a}"
            else:
                rate = (b - a) / length
                time = f"log(({a}+({rate})*T)/{a})/({rate})"
            chain = [f"setpts=PTS-STARTPTS,setpts='({time})/TB',fps={plan['fps']},"
                     f"tpad=stop_mode=clone:stop_duration=1", frame_filter(cut, width, height),
                     f"eq=contrast={cut['contrast']}:saturation={cut['saturation']}"
                     f":brightness={cut['brightness']}"]
            if lut and cut["lut"]:
                chain.append(f"lut3d=file={lut}")
            if number == 1 and plan["fade_in"]:
                chain.append(f"fade=t=in:d={plan['fade_in']}")
            if number == len(plan["cuts"]) and plan["fade_out"]:
                shown = float(cut["frames"] / plan["fps"])
                fade = min(plan["fade_out"], shown)
                chain.append(f"fade=t=out:st={shown - fade}:d={fade}")
            chain.append("setsar=1,format=yuv420p")
            run_ffmpeg(["-ss", cut["start"], "-t", length, "-i", source, "-an",
                        "-filter_complex", "[0:v]" + ",".join(chain) + "[v]", "-map", "[v]",
                        "-frames:v", cut["frames"], *quality, "-r", plan["fps"],
                        "-video_track_timescale", "90000", f"work/{number:03}.mp4"], cwd=folder)
        (work / "list.txt").write_text(
            "".join(f"file '{n:03}.mp4'\n" for n in range(1, len(plan["cuts"]) + 1)), "utf-8")
        args = ["-f", "concat", "-i", "work/list.txt"]
        music = music_file(folder)
        if music:
            fade = min(2.0, plan["duration"] / 4)
            args += ["-ss", plan["music_start"], "-i", music.name, "-map", "0:v", "-map", "1:a:0",
                     "-af", f"apad,atrim=0:{plan['duration']},"
                     f"afade=t=out:st={plan['duration'] - fade}:d={fade}",
                     "-c:a", "aac", "-b:a", "256k"]
        run_ffmpeg([*args, "-c:v", "copy", "-movflags", "+faststart", "work/out.mp4"], cwd=folder)
        part = target.with_name(f"part-{target.name}")
        try:
            shutil.copyfile(work / "out.mp4", part)
            os.replace(part, target)
        finally:
            part.unlink(missing_ok=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def next_version(folder, stem):
    numbers = [int(m.group(1)) for p in folder.glob(f"{stem}-*.mp4")
               if (m := re.fullmatch(re.escape(stem) + r"-(\d+)", p.stem))]
    return max(numbers, default=0) + 1


def describe_plan(plan):
    return "".join(f"{clock(cut['at'])}  склейка {n}: {cut['clip']['path']}"
                   f" {clock(cut['start'])}-{clock(cut['end'])}\n"
                   for n, cut in enumerate(plan["cuts"], 1))


def cmd_draft(db, args):
    folder = project_folder(args.project)
    plan = load_plan(db, folder)
    sources = []
    for cut in plan["cuts"]:
        proxy = PROXIES / f"{cut['clip']['hash'][:16]}.mp4"
        sources.append(proxy if proxy.exists() else make_proxy(library(db), cut["clip"]))
    version = next_version(folder, "draft")
    target = folder / f"draft-{version}.mp4"
    size = (720, 1280) if args.vertical else (1280, 720)
    quality = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23"]
    render(folder, plan, sources, size, quality, target)
    shutil.copyfile(folder / "cut.json", folder / f"draft-{version}.json")
    listing = describe_plan(plan)
    (folder / f"draft-{version}.txt").write_text(listing, encoding="utf-8")
    print(f"{listing}Черновик, {plan['duration']:.1f} с: {target}")


def cmd_final(db, args):
    folder = project_folder(args.project)
    plan = load_plan(db, folder)
    root = library(db)
    sources = [root / cut["clip"]["path"] for cut in plan["cuts"]]
    missing = [str(s) for s in sources if not s.exists()]
    if missing:
        raise StationError("Нет оригиналов:\n  " + "\n  ".join(missing))
    done = root / "03_Готовое" / folder.name
    done.mkdir(parents=True, exist_ok=True)
    short = min(2160, max(min(c["clip"]["width"], c["clip"]["height"]) for c in plan["cuts"]))
    short = args.height or (2160 if short >= 2160 else 1440 if short >= 1440 else 1080)
    wide = short * 16 // 9
    size = (short, wide) if args.vertical else (wide, short)
    stem = f"{folder.name}_{'9x16' if args.vertical else '16x9'}"
    target = done / f"{stem}-{next_version(done, stem)}.mp4"
    quality = ["-c:v", "libx264", "-preset", "medium", "-crf", "17",
               "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"]
    render(folder, plan, sources, size, quality, target)
    saved = root / "02_Проекты" / folder.name
    saved.mkdir(parents=True, exist_ok=True)
    for file in folder.iterdir():
        if file.is_file() and not file.name.startswith("draft-"):
            shutil.copyfile(file, saved / file.name)
    print(f"Финал {size[0]}x{size[1]}, {plan['duration']:.1f} с: {target}")


def cmd_clean(db, args):
    """Удаляет с ПК только то, что можно создать заново."""
    folder = project_folder(args.project)
    freed = 0
    files = list(folder.glob("draft-*.mp4"))
    used = {mark["clip"]["hash"][:16] for mark in read_marks(db, folder)}
    files += [PROXIES / f"{name}.mp4" for name in used]
    for file in files:
        if file.exists():
            freed += file.stat().st_size
            file.unlink()
    print(f"Освобождено на ПК: {freed / 1e6:.0f} МБ. Отметки, список склеек и финал на месте")


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Сборка ролика")
    sub = parser.add_subparsers(required=True, metavar="команда")
    for name, action, text in (
            ("new", cmd_new, "создать проект ролика"),
            ("look", cmd_look, "сделать частые кадры вокруг отметок и найти биты"),
            ("draft", cmd_draft, "собрать черновик по cut.json"),
            ("final", cmd_final, "собрать финал из оригиналов"),
            ("clean", cmd_clean, "удалить черновики и лёгкие копии проекта с ПК")):
        p = sub.add_parser(name, help=text)
        p.add_argument("project")
        if name == "new":
            p.add_argument("--music", help="файл с музыкой")
        if name in ("draft", "final"):
            p.add_argument("--vertical", action="store_true", help="9:16 для Shorts и Reels")
        if name == "final":
            p.add_argument("--height", type=int, choices=(1080, 1440, 2160))
        p.set_defaults(run=action)
    args = parser.parse_args()
    db = connect()
    try:
        args.run(db, args)
        return 0
    except (StationError, OSError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
