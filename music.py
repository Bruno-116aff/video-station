"""Музыка: сам находит трек под стиль ролика, проверяет лицензию и ритм.

  python music.py find --style динамичный
  python music.py find --style спокойный --mood piano calm

Источник один: библиотека Скотта Бакли, вся музыка там под CC BY 4.0. Ролик с ней можно выкладывать на
YouTube и в Reels, если в описании указан автор. Готовая строка кладётся рядом с треком и с финалом.
"""
import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import urllib.error
import urllib.request

import director
from montage import DEFAULT_STYLE, PROJECTS, clock, find_beats
from station import HOME, StationError

SITE = "https://www.scottbuckley.com.au/library"
LICENSE = "creativecommons.org/licenses/by/4.0"
FOLDER = HOME / "music"
CATALOG = FOLDER / "catalog.json"
FRESH = 30  # дней до обновления списка треков
TRIES = 6  # столько треков скачиваем и меряем за один подбор
SURE = 3  # ниже этой уверенности ритм неровный
SEASONAL = {"christmas", "halloween"}


def download(address):
    request = urllib.request.Request(address, headers={"User-Agent": "video-station/1.0"})
    try:
        with urllib.request.urlopen(request, timeout=60) as answer:
            return answer.read(), answer.headers
    except (urllib.error.URLError, OSError) as error:
        raise StationError(f"Не скачалось: {address}: {error}") from None


def read_post(post):
    """Трек из записи сайта или None, если это не музыка или лицензия другая."""
    page = post["content"]["rendered"]
    file = re.search(re.escape(SITE) + r'/wp-content/uploads/[^"\s]+\.mp3', page)
    if not file or LICENSE not in page:
        return None
    words = {"genre": [], "mood": [], "instrumentation": []}
    for name in post["class_list"]:
        kind, _, word = name.partition("-")
        if kind in words:
            words[kind].append(re.sub(r"-\d+$", "", word))
    title = html.unescape(post["title"]["rendered"])
    about = html.unescape(re.sub(r"<[^>]+>", " ", page)).split("Download")[0]
    return {"id": post["id"], "title": title, "page": post["link"], "file": file[0],
            "genres": words["genre"], "moods": words["mood"], "instruments": words["instrumentation"],
            "about": " ".join(about.split())[:300],
            "credit": f"'{title}' by Scott Buckley - released under CC-BY 4.0. www.scottbuckley.com.au"}


def catalog():
    """Список треков с сайта. Хранится на ПК, поэтому сеть нужна раз в месяц."""
    old = json.loads(CATALOG.read_text(encoding="utf-8")) if CATALOG.exists() else None
    today = dt.date.today()
    if old:
        old.setdefault("rhythm", {})
    if old and (today - dt.date.fromisoformat(old["day"])).days < FRESH:
        return old
    tracks, page, pages = [], 1, 1
    try:
        while page <= pages:
            body, headers = download(f"{SITE}/wp-json/wp/v2/posts?per_page=100&page={page}"
                                     "&_fields=id,link,title,content,class_list")
            pages = int(headers.get("X-WP-TotalPages", 1))
            tracks += filter(None, map(read_post, json.loads(body)))
            page += 1
    except StationError:
        if old:
            return old
        raise
    data = {"day": today.isoformat(), "tracks": tracks, "rhythm": old.get("rhythm", {}) if old else {}}
    save(data)
    return data


def save(data):
    FOLDER.mkdir(parents=True, exist_ok=True)
    part = CATALOG.with_suffix(".part")
    part.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(part, CATALOG)


def suits(track, wanted, words):
    """Насколько описание трека подходит стилю. Слова автора важнее шаблона."""
    text = " ".join([track["title"], track["about"], *track["genres"], *track["moods"],
                     *track["instruments"]]).casefold()
    seasonal = SEASONAL & {*track["genres"], *track["moods"]} and not SEASONAL & set(words)
    return (5 * sum(word in text for word in words) + 2 * len({*wanted["moods"]} & {*track["moods"]})
            + 4 * len({*wanted["genres"]} & {*track["genres"]}) - 20 * bool(seasonal))


def rhythm(beats, wanted, before_lift):
    """Насколько музыку удобно резать: ясный ритм, нужный темп, подъём не раньше главного плана."""
    if not beats or beats["confidence"] < SURE:
        return None
    low, high = wanted["bpm"]
    value = min(beats["confidence"], 6) / 2 - max(0, low - beats["bpm"], beats["bpm"] - high) / 3
    need = before_lift * 60 / beats["bpm"]
    if "lift" in beats:
        value += 2 if beats["lift"] >= need else 0.5
        value -= max(0, beats["lift"] - 90) / 60  # вступление после минуты обычно обрывает мелодию
    return value


def used_sizes():
    """Размеры треков из прежних роликов: одну музыку дважды не берём."""
    return {file.stat().st_size for file in PROJECTS.glob("*/music.*")} if PROJECTS.exists() else set()


def ranked(style, words=()):
    """Лучшие по описанию треки, измеренные на ПК, от лучшего к худшему."""
    data = catalog()
    wanted = style["music"]
    words = [word.casefold() for word in words]
    used, before = used_sizes(), director.lift_beats(style["slots"])
    order = sorted(data["tracks"], key=lambda track: (-suits(track, wanted, words), -track["id"]))
    found, failed = [], 0
    for track in order[:TRIES * 3]:
        if len(found) == TRIES:
            break
        file = FOLDER / track["file"].rsplit("/", 1)[-1]
        print(f"слушаю ритм: {track['title']}", flush=True)
        try:
            if not file.exists():
                body, _ = download(track["file"])
                part = file.with_name(file.name + ".part")
                part.write_bytes(body)
                os.replace(part, file)
            if file.stat().st_size in used:
                print("    уже был в прошлом ролике")
                continue
            key = str(track["id"])
            if key not in data["rhythm"]:
                data["rhythm"][key] = find_beats(file)
                save(data)
        except StationError as error:
            failed += 1
            print(f"    {error}")
            if failed == 3:
                break
            continue
        beats = data["rhythm"][key]
        value = rhythm(beats, wanted, before)
        if value is None:
            print("    ритм неровный, пропускаю")
            continue
        found.append({**track, "path": file, "beats": beats,
                      "score": round(value + suits(track, wanted, words) / 2, 1)})
    if not found:
        raise StationError("Подходящей музыки не нашлось. Дай другие слова в --mood или свой файл в --music")
    return sorted(found, key=lambda track: -track["score"])


def credits_of(track):
    return (f"{track['credit']}\n\nСтрока выше обязательна в описании ролика.\n"
            f"Источник: {track['page']}\nЛицензия: CC BY 4.0, https://{LICENSE}/\n"
            f"Скачано: {dt.date.today().isoformat()}\n")


def pick(style, words=()):
    """Лучший трек: файл и текст с лицензией. Остальные скачанные файлы удаляем."""
    tracks = ranked(style, words)
    show(tracks)
    best = tracks[0]
    for track in tracks[1:]:
        track["path"].unlink(missing_ok=True)
    return best["path"], credits_of(best)


def show(tracks):
    for n, track in enumerate(tracks, 1):
        beats = track["beats"]
        lift = f", подъём на {clock(beats['lift'])}" if "lift" in beats else ""
        print(f"{n}. {track['title']}: {beats['bpm']} BPM, уверенность {beats['confidence']}{lift},"
              f" {', '.join(track['genres'] + track['moods'])}, оценка {track['score']}\n   {track['page']}")


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Подбор музыки с лицензией для роликов")
    sub = parser.add_subparsers(required=True, metavar="команда")
    p = sub.add_parser("find", help="найти и измерить треки, ничего не выбирая")
    p.add_argument("--style", default=DEFAULT_STYLE, help=", ".join(director.styles()))
    p.add_argument("--mood", nargs="*", default=[], help="слова по-английски: calm piano")
    args = parser.parse_args()
    try:
        tracks = ranked(director.read_style(args.style), args.mood)
        show(tracks)
        for track in tracks:
            track["path"].with_suffix(".txt").write_text(credits_of(track), encoding="utf-8")
        print(f"Файлы и строки об авторе: {FOLDER}. Взять трек: python montage.py new <имя> --music <файл>")
        return 0
    except (StationError, OSError) as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
