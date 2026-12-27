"""Видеостанция: импорт, архив и каталог дрон-видео.

Нужны Python 3.10+, ffmpeg и ffprobe. Для описаний нужен Codex со входом через ChatGPT.

  python station.py init E:\\video-station-damp
  python station.py check
  python station.py import F:\\DCIM --name "озеро" --style синематик
  python station.py import
  python station.py index
  python station.py search закат вперёд
  python station.py backup

Всё своё станция держит рядом со скриптом: каталог, кадры и лёгкие копии в data, портативные
программы (например, ffmpeg) в tools. Поэтому поиск, оценки и просмотр фрагментов
работают и с отключённым внешним диском.
Скрипт никогда не удаляет файлы с флешки и телефона.
"""
import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parent
TOOLS = PROJECT / "tools"
HOME = Path(os.environ.get("VIDEOSTATION_HOME", PROJECT / "data"))
FOLDERS = ["00_Входящие", "01_Архив", "02_Проекты", "03_Готовое",
           "04_Музыка_и_LUT", "05_Копия_каталога"]
INBOX, ARCHIVE, BACKUP = FOLDERS[0], FOLDERS[1], FOLDERS[5]
VIDEO = {".mp4", ".mov", ".mkv", ".avi", ".ts"}
MODEL = "gpt-6-luna"
GRID = 4
CHUNK = 8 * 1024 * 1024
ENDING = re.compile(r"^(.{3,}?)(ами|ями|ого|его|ому|ему|ыми|ими|ью|ов|ев|ей|ой|ый|ий|ая|яя|ое|ее|ые|ие"
                    r"|ах|ях|ам|ям|ом|ем|ую|юю|[аеиоуыэюяйь])$")


class StationError(Exception):
    pass


def find_tool(name):
    """Ищет программу в папке tools, потом в системе, а Codex ещё и в его приложении."""
    file = name + (".exe" if os.name == "nt" else "")
    local = sorted(p for p in TOOLS.rglob(file) if p.is_file())
    if local:
        return str(local[0])
    path = shutil.which(name)
    if not path and name == "codex" and os.environ.get("LOCALAPPDATA"):
        # Приложение Codex хранит программу в папке, имя которой меняется при обновлениях.
        copies = (Path(os.environ["LOCALAPPDATA"]) / "OpenAI/Codex/bin").glob("*/" + file)
        path = max(map(str, copies), key=os.path.getmtime, default=None)
    return path


def need_tool(name):
    path = find_tool(name)
    if not path:
        raise StationError(f"Не найден {name}. Положи его в {TOOLS}")
    return path


def connect():
    HOME.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(HOME / "catalog.db")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS clips (
            hash TEXT PRIMARY KEY, path TEXT NOT NULL, shot TEXT, style TEXT, name TEXT,
            size INTEGER, duration REAL, width INTEGER, height INTEGER, fps REAL, codec TEXT,
            sheet INTEGER DEFAULT 0, peaks TEXT, description TEXT, tags TEXT, place TEXT,
            light TEXT, problems TEXT, described_by TEXT, rating INTEGER, batch TEXT);
    """)
    columns = {row["name"] for row in db.execute("PRAGMA table_info(clips)")}
    for name in ("batch", "taken", "track"):  # taken: дата и время съёмки, track: движение камеры
        if name not in columns:
            db.execute(f"ALTER TABLE clips ADD COLUMN {name} TEXT")
    return db


def library(db):
    row = db.execute("SELECT value FROM settings WHERE key = 'library'").fetchone()
    if not row:
        raise StationError("Сначала выполни: python station.py init <папка на внешнем диске>")
    root = Path(row["value"])
    if not (root / ARCHIVE).is_dir():
        raise StationError(f"Внешний диск не подключён: не вижу {root}. Поиск, оценки и описания"
                           " работают и без него. Если сменилась буква диска, повтори init")
    return root


def file_hash(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        while chunk := source.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def copy_verified(source, target):
    """Копирует файл и сверяет копию, перечитывая её с диска."""
    part = target.with_name(target.name + ".part")
    digest = hashlib.sha256()
    try:
        with open(source, "rb") as src, open(part, "wb") as dst:
            while chunk := src.read(CHUNK):
                digest.update(chunk)
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        if file_hash(part) != digest.hexdigest():
            raise StationError(f"Копия не совпала с оригиналом: {source.name}")
        shutil.copystat(source, part)
        os.replace(part, target)
    finally:
        part.unlink(missing_ok=True)
    return digest.hexdigest()


def probe(path):
    result = subprocess.run(
        [need_tool("ffprobe"), "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
         str(path)], capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        data = json.loads(result.stdout)
        video = next(s for s in data["streams"] if s["codec_type"] == "video")
        duration = float(data["format"]["duration"])
    except (ValueError, KeyError, StopIteration):
        raise StationError(f"Видео не читается: {path.name}") from None
    top, _, bottom = video.get("avg_frame_rate", "0/1").partition("/")
    fps = float(top) / float(bottom) if float(bottom or 0) else 0.0
    width, height = video["width"], video["height"]
    turn = next((d["rotation"] for d in video.get("side_data_list", []) if "rotation" in d), 0)
    if round(abs(float(turn))) % 180 == 90:  # вертикальное видео с пометкой о повороте
        width, height = height, width
    return {"duration": duration, "width": width, "height": height,
            "fps": round(fps, 2), "codec": video["codec_name"],
            "created": data["format"].get("tags", {}).get("creation_time")}


def shot_date(path, created, forced):
    """Дата съёмки: заданная вручную, из видео или из файла."""
    if forced:
        return forced
    dates = []
    if created:
        try:
            dates.append(dt.datetime.fromisoformat(created.replace("Z", "+00:00"))
                         .astimezone().date())
        except (ValueError, OverflowError, OSError):
            pass
    dates.append(dt.date.fromtimestamp(path.stat().st_mtime))
    today = dt.date.today()
    for date in dates:
        if dt.date(2015, 1, 1) < date <= today:
            return date.isoformat()
    return None


def shot_time(name, created, date):
    """Дата и время съёмки: из имени файла, иначе из видео, если там тот же день."""
    named = re.search(r"(20\d{6})[_-]?(\d{6})", Path(name).name)
    try:
        if named:
            return dt.datetime.strptime(named[1] + named[2], "%Y%m%d%H%M%S").isoformat()
        moment = dt.datetime.fromisoformat((created or "").replace("Z", "+00:00")).astimezone()
        return moment.replace(tzinfo=None).isoformat() if moment.date().isoformat() == date else None
    except (ValueError, OverflowError, OSError):
        return None


def guess_style(name, info, size):
    """Угадывает стиль по камере: Mini 3 Pro, телефон или запись с очков."""
    if name.upper().startswith("DJI"):
        return "синематик"
    if re.match(r"(VID_)?20\d{6}_\d{6}", name):
        return "телефон"
    bitrate = size * 8 / max(info["duration"], 0.1)
    if bitrate < 12e6 and min(info["width"], info["height"]) <= 1080:
        return "акро"
    return None


def free_name(folder, name, digest):
    target = folder / name
    if target.exists():
        target = folder / f"{Path(name).stem}_{digest[:8]}{Path(name).suffix}"
    if target.exists():
        raise StationError(f"Файл уже есть: {target}")
    return target


def safe_name(text):
    return re.sub(r'[<>:"/\\|?*\s]+', "-", text).strip("-.") or "съёмка"


def videos_in(folder):
    return sorted(p for p in folder.rglob("*")
                  if p.is_file() and p.suffix.lower() in VIDEO and not p.name.startswith("."))


def cmd_init(db, args):
    root = Path(args.folder).resolve()
    if not root.is_dir():
        raise StationError(f"Нет такой папки: {root}. Внешний диск подключён?")
    for name in FOLDERS:
        (root / name).mkdir(parents=True, exist_ok=True)
    db.execute("INSERT OR REPLACE INTO settings VALUES ('library', ?)", (str(root),))
    db.commit()
    print(f"Библиотека готова: {root}")


def cmd_check(db, args):
    problems = 0
    for tool, why in (("ffmpeg", "индекс и монтаж"), ("ffprobe", "импорт"), ("codex", "описания")):
        path = find_tool(tool)
        problems += not path
        print(f"{tool}: {path or f'не найден, без него не работают {why}'}")
    total, described = db.execute("SELECT count(*), count(description) FROM clips").fetchone()
    print(f"Каталог: {HOME}, клипов {total}, описано {described}")
    try:
        root = library(db)
        probe_file = root / INBOX / f".check-{os.getpid()}"
        probe_file.write_text("ok", encoding="utf-8")
        probe_file.unlink()
        print(f"Внешний диск: {root}, запись работает,"
              f" свободно {shutil.disk_usage(root).free / 1e12:.2f} ТБ")
    except (StationError, OSError) as error:
        print(f"Внешний диск: {error}")
    return 1 if problems else 0


def cmd_import(db, args):
    root = library(db)
    inbox = root / INBOX
    source = Path(args.source).resolve() if args.source else inbox
    if not source.is_dir():
        raise StationError(f"Нет такой папки: {source}")
    from_inbox = source == inbox or inbox in source.parents
    if not from_inbox and (source == root or root in source.parents or source in root.parents):
        raise StationError("Источник не может быть самой библиотекой или её диском")

    need_tool("ffprobe")
    files = videos_in(source)
    if not from_inbox:
        need = sum(f.stat().st_size for f in files)
        if need > shutil.disk_usage(root).free:
            raise StationError("На внешнем диске не хватает места")
    batch = dt.datetime.now().isoformat(timespec="seconds")
    added = repeated = 0
    failed = []
    for number, file in enumerate(files, 1):
        print(f"[{number}/{len(files)}] {file.name}", flush=True)
        working = file
        try:
            if from_inbox:
                before = file.stat()
                digest = file_hash(file)
                after = file.stat()
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    raise StationError("файл ещё копируется, повтори позже")
            else:
                working = inbox / f"import-{os.getpid()}-{number}{file.suffix.lower()}"
                digest = copy_verified(file, working)
            known = db.execute("SELECT path FROM clips WHERE hash = ?", (digest,)).fetchone()
            if known and (root / known["path"]).exists():
                repeated += 1
                print(f"    уже в архиве: {known['path']}")
                if not from_inbox:
                    working.unlink()
                continue
            info = probe(working)
            size = working.stat().st_size
            style = args.style or guess_style(file.name, info, size)
            date = shot_date(file, info["created"], args.date)
            parts = [args.name, style]
            if not date:
                date = dt.date.today().isoformat()
                parts.append("дата-импорта")
                print("    дата в файле неверная, ставлю сегодняшнюю")
            folder = root / ARCHIVE / date[:4] / "_".join(
                [date, *(safe_name(part) for part in parts if part)])
            folder.mkdir(parents=True, exist_ok=True)
            target = free_name(folder, file.name, digest)
            os.replace(working, target)
            relative = target.relative_to(root).as_posix()
            if known:
                db.execute("UPDATE clips SET path = ?, batch = ? WHERE hash = ?",
                           (relative, batch, digest))
            else:
                db.execute(
                    "INSERT INTO clips (hash, path, shot, style, name, size, duration, width,"
                    " height, fps, codec, batch, taken) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (digest, relative, date, style, args.name, size, info["duration"],
                     info["width"], info["height"], info["fps"], info["codec"], batch,
                     shot_time(file.name, info["created"], date)))
            db.commit()
            added += 1
        except (StationError, OSError) as error:
            failed.append(f"{file.name}: {error}")
            if not from_inbox and working != file:
                try:
                    working.unlink(missing_ok=True)
                except OSError:
                    pass

    print(f"\nДобавлено: {added}, уже были: {repeated}, с ошибкой: {len(failed)}")
    for line in failed:
        print("  " + line)
    if failed:
        print("Эти файлы остались во «Входящих»." if from_inbox
              else "НЕ очищай флешку: скопировано не всё.")
    elif files and not from_inbox:
        print("Все видео скопированы и сверены, флешку можно вынимать.")
    return max(cmd_index(db, args), 1 if failed else 0)


def cmd_rescan(db, args):
    """Заново читает размер кадра, длину и частоту у клипов в архиве."""
    root = library(db)
    changed = 0
    for clip in db.execute("SELECT * FROM clips").fetchall():
        try:
            info = probe(root / clip["path"])
        except StationError as error:
            print(error)
            continue
        new = tuple(info[key] for key in ("duration", "width", "height", "fps", "codec"))
        if new != tuple(clip[key] for key in ("duration", "width", "height", "fps", "codec")):
            db.execute("UPDATE clips SET duration=?, width=?, height=?, fps=?, codec=?"
                       " WHERE hash=?", (*new, clip["hash"]))
            changed += 1
    db.commit()
    print(f"Исправлено клипов: {changed}")


def ask_codex(codex, folder, image, prompt, schema):
    """Отправляет картинки в Codex и возвращает ответ по схеме. Можно вызывать параллельно."""
    images = [image] if isinstance(image, (str, Path)) else image
    stem = Path(images[0]).stem
    answer = folder / f"answer-{stem}.json"
    form = folder / f"schema-{stem}.json"
    form.write_text(json.dumps(schema), encoding="utf-8")
    try:
        result = subprocess.run(
            [codex, "exec", "--model", MODEL, "--sandbox", "read-only", "--ephemeral",
             "--skip-git-repo-check", "--output-schema", form.name, "-o", answer.name,
             *(part for name in images for part in ("--image", name)), "-"],
            input=prompt, cwd=folder, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=300)
        if result.returncode or not answer.exists():
            raise StationError((result.stderr or result.stdout).strip()[-400:] or "нет ответа")
        return json.loads(answer.read_text(encoding="utf-8"))
    except ValueError:
        raise StationError("ответ не в формате JSON") from None
    except subprocess.TimeoutExpired:
        raise StationError("GPT не ответил за 5 минут") from None
    finally:
        answer.unlink(missing_ok=True)
        form.unlink(missing_ok=True)


def stems(words):
    """Слова без окончаний, чтобы «закаты» находили «закат»."""
    return [ENDING.sub(r"\1", word) for word in " ".join(words).casefold().replace("ё", "е")
            .replace(",", " ").split()]


def matches(text, wanted):
    text = text.casefold().replace("ё", "е")
    return all(word in text for word in wanted)


def cmd_index(db, args):
    import index  # здесь, потому что index сам пользуется этим модулем
    return index.update(db, not args.no_gpt, getattr(args, "again", False))


def cmd_search(db, args):
    import index
    index.show(db, args.words)


def cmd_rate(db, args):
    if not 1 <= args.rating <= 5:
        raise StationError("Оценка от 1 до 5")
    rows = [r for r in db.execute("SELECT hash, path FROM clips")
            if args.clip.casefold() in r["path"].casefold()]
    if len(rows) != 1:
        raise StationError(f"Подходит клипов: {len(rows)}. Укажи путь точнее")
    db.execute("UPDATE clips SET rating = ? WHERE hash = ?", (args.rating, rows[0]["hash"]))
    db.commit()
    print(f"{rows[0]['path']}: {args.rating}")


def cmd_backup(db, args):
    folder = library(db) / BACKUP
    part = folder / "catalog.db.part"
    part.unlink(missing_ok=True)
    copy = sqlite3.connect(part)
    db.backup(copy)
    copy.close()
    os.replace(part, folder / "catalog.db")
    rows = db.execute("SELECT * FROM clips ORDER BY shot, path").fetchall()
    with open(folder / "catalog.csv", "w", newline="", encoding="utf-8-sig") as out:
        writer = csv.writer(out, delimiter=";")
        if rows:
            keys = [key for key in rows[0].keys() if key != "track"]
            writer.writerow(keys)
            writer.writerows([row[key] for key in keys] for row in rows)
    print(f"Копия каталога сохранена: {folder}")


def valid_date(text):
    try:
        return dt.date.fromisoformat(text).isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError("дата в виде ГГГГ-ММ-ДД") from None


def main():
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="Видеостанция: импорт, архив и каталог")
    sub = parser.add_subparsers(required=True, metavar="команда")

    p = sub.add_parser("init", help="создать папки на внешнем диске")
    p.add_argument("folder")
    p.set_defaults(run=cmd_init)
    p = sub.add_parser("check", help="проверить программы, каталог и внешний диск")
    p.set_defaults(run=cmd_check)
    p = sub.add_parser("import", help="забрать видео с флешки или разобрать «Входящие»")
    p.add_argument("source", nargs="?")
    p.add_argument("--name", help="место или событие, можно не указывать")
    p.add_argument("--style", help="синематик или акро, без ключа угадывается по файлу")
    p.add_argument("--date", type=valid_date, help="дата съёмки, если в файле она неверная")
    p.add_argument("--no-gpt", action="store_true", help="только замеры на ПК, без описаний")
    p.set_defaults(run=cmd_import)
    p = sub.add_parser("rescan", help="заново прочитать размеры и длину клипов")
    p.set_defaults(run=cmd_rescan)
    p = sub.add_parser("index", help="разобрать на фрагменты и описать то, что ещё не разобрано")
    p.add_argument("--no-gpt", action="store_true", help="только замеры на ПК, без описаний")
    p.add_argument("--again", action="store_true", help="стереть индекс и собрать заново, GPT тратится ещё раз")
    p.set_defaults(run=cmd_index)
    p = sub.add_parser("search", help="найти фрагменты по словам")
    p.add_argument("words", nargs="+")
    p.set_defaults(run=cmd_search)
    p = sub.add_parser("rate", help="поставить клипу оценку от 1 до 5")
    p.add_argument("clip")
    p.add_argument("rating", type=int)
    p.set_defaults(run=cmd_rate)
    p = sub.add_parser("backup", help="сохранить копию каталога на внешний диск")
    p.set_defaults(run=cmd_backup)

    args = parser.parse_args()
    db = connect()
    try:
        return args.run(db, args) or 0
    except StationError as error:
        print(f"Ошибка: {error}", file=sys.stderr)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    import station  # тот же модуль, которым пользуются index и montage: общие ошибки и настройки
    sys.exit(station.main())
