"""Движение камеры и свет: замеры на ПК, без GPT и Claude.

Скорости даны в ширинах (или высотах) кадра за секунду, яркость от 0 до 255.
"""
import array
import math
import statistics
import subprocess
import sys

from station import StationError, need_tool

RATE = 10  # замеров в секунду
LAG = 2  # сравниваем кадры через 0,2 с: так видно и медленное движение
LONG, STRIPS = 96, 4
REACH = 20  # наибольший сдвиг между кадрами, точек из LONG


def read_frames(path, start, length, picture, size, pixels="gray"):
    """Кадры из ffmpeg одним блоком байтов."""
    cut = ["-ss", str(start), "-t", str(length)] if length else []
    result = subprocess.run([need_tool("ffmpeg"), "-v", "error", *cut, "-i", str(path), "-an",
                             "-vf", picture, "-pix_fmt", pixels, "-f", "rawvideo", "pipe:1"],
                            capture_output=True)
    if result.returncode:
        raise StationError(f"ffmpeg: {result.stderr.decode('utf-8', 'replace').strip()[-300:]}")
    raw = result.stdout
    return [raw[i:i + size] for i in range(0, len(raw) - size + 1, size)]


def edges(raw, across):
    """Перепады яркости вдоль каждой полосы кадра."""
    values = array.array("H", raw)
    if sys.byteorder == "big":
        values.byteswap()
    lines = []
    for strip in range(STRIPS):
        line = (values[strip * LONG:(strip + 1) * LONG] if across else values[strip::STRIPS])
        lines.append([b - a for a, b in zip(line, line[2:])])
    return lines


def shift(one, two):
    """На сколько точек сместилась полоса и насколько уверенно это видно (0-1)."""
    size = len(one)
    reach = min(REACH, size // 3)
    scores = []
    for move in range(-reach, reach + 1):
        a = one[max(0, -move):size - max(0, move)]
        b = two[max(0, move):size - max(0, -move)]
        scores.append(sum(abs(x - y) for x, y in zip(a, b)) / len(a))
    best = min(range(len(scores)), key=scores.__getitem__)
    usual = statistics.fmean(scores)
    if usual <= 0:
        return 0.0, 0.0
    sure = 1 - scores[best] / usual
    if not 0 < best < len(scores) - 1:
        return float(best - reach), sure / 2
    left, middle, right = scores[best - 1:best + 2]
    bend = left - 2 * middle + right
    return best - reach + (0.5 * (left - right) / bend if bend > 0 else 0), sure


def strip_shift(before, after):
    """Сдвиг кадра по полосам: общий, разница между краями (наезд или отъезд), первая и вторая половины."""
    whole, spread = [], []
    half = (LONG - 2) // 2
    for one, two in zip(before, after):
        whole.append(shift(one, two))
        first, last = shift(one[:half], two[:half]), shift(one[half:], two[half:])
        spread.append((last[0] - first[0], min(first[1], last[1])))
    return [weighted_median(items) for items in (whole, spread, whole[:STRIPS // 2], whole[STRIPS // 2:])]


def weighted_median(items):
    items = sorted(items)
    half = sum(weight for _, weight in items) / 2
    total = 0.0
    for value, weight in items:
        total += weight
        if total >= half:
            return value
    return 0.0


def smooth(values, reach=2):
    return [statistics.median(values[max(0, i - reach):i + reach + 1]) for i in range(len(values))]


def track(path, start=0, length=None):
    """Скорость камеры по времени: вбок, вверх-вниз, наезд. Плюс значит вид уходит вправо и вниз.

    far и near: движение вбок отдельно в верхней и нижней половине кадра, вдали и вблизи.
    """
    lines = {}
    for name, size in (("x", f"{LONG}:{STRIPS}"), ("y", f"{STRIPS}:{LONG}")):
        frames = read_frames(path, start, length, f"fps={RATE},scale={size}:flags=area",
                             LONG * STRIPS * 2, "gray16le")
        lines[name] = [edges(raw, name == "x") for raw in frames]
    pace = RATE / LAG / LONG
    rows = {"x": [], "y": [], "zoom": [], "far": [], "near": []}
    for i in range(min(map(len, lines.values())) - LAG):
        x, wide, far, near = strip_shift(lines["x"][i], lines["x"][i + LAG])
        y, high, _, _ = strip_shift(lines["y"][i], lines["y"][i + LAG])
        rows["x"].append(x * pace)
        rows["y"].append(y * pace)
        rows["zoom"].append((wide + high) / 2 * pace)
        rows["far"].append(far * pace)
        rows["near"].append(near * pace)
    return {name: smooth(values) for name, values in rows.items()}


def speed_at(rows, i):
    return (rows["x"][i] ** 2 + rows["y"][i] ** 2 + rows["zoom"][i] ** 2) ** 0.5


def roughness(rows, first, last):
    """Насколько неровно летит камера в отрезке: рывки внутри, обрыв движения по краям, смаз."""
    names = ("x", "y", "zoom")
    last = min(last, len(rows["x"]))
    if last - first < 3:
        return 9.0
    jerk = sum(statistics.fmean(abs(rows[n][i + 1] - rows[n][i]) for i in range(first, last - 1))
               for n in names)
    edge = 0.0
    for start in (first, max(first, last - 6)):
        part = range(start, min(start + 6, last))
        edge += sum(max(rows[n][i] for i in part) - min(rows[n][i] for i in part) for n in names)
    pace = sorted(speed_at(rows, i) for i in range(first, last))
    fast = max(0.0, pace[int(len(pace) * 0.9)] - 0.35)
    still = max(0.0, 0.02 - pace[len(pace) // 2])
    return 10 * jerk + 2 * edge + 4 * fast + 5 * still


def calm_start(rows, low, high, length, prefer=None):
    """Начало самого ровного отрезка нужной длины между low и high (секунды)."""
    size = round(length * RATE)
    choices = range(max(0, round(low * RATE)), int(high * RATE) - size + 1)
    if not choices:
        return None
    if prefer is None:
        prefer = low

    def cost(first):
        # Немного тянем к месту, которое выбрал GPT или автор.
        return roughness(rows, first, first + size) + 0.03 * abs(first / RATE - prefer)

    return min(choices, key=cost) / RATE


def light(path, start, length=0.6):
    """Средний свет (по тёмным и светлым частям поровну) и оттенок U, V."""
    side = 24
    frames = read_frames(path, max(0, start), length, f"fps={RATE},scale={side}:{side}:flags=area",
                         side * side * 3, "yuv444p")
    if not frames:
        raise StationError(f"Нет кадров: {path}, {start:.1f} с")
    area = side * side
    logs = [math.log(max(value, 17) - 15) for raw in frames for value in raw[:area]]
    return {"y": math.exp(statistics.fmean(logs)),
            "u": statistics.fmean(sum(raw[area:2 * area]) / area for raw in frames),
            "v": statistics.fmean(sum(raw[2 * area:]) / area for raw in frames)}


def even_out(values, allowed, limit):
    """Поправки, после которых соседи отличаются не больше allowed, а сами поправки малы.

    values: пары (в начале плана, в конце плана). Разницу делят поровну оба соседа.
    """
    moves = [0.0] * len(values)
    for _ in range(200):
        for i in range(len(values) - 1):
            jump = values[i + 1][0] + moves[i + 1] - values[i][1] - moves[i]
            extra = max(0.0, abs(jump) - allowed) / 2 * (1 if jump > 0 else -1)
            moves[i] = min(limit, max(-limit, moves[i] + extra))
            moves[i + 1] = min(limit, max(-limit, moves[i + 1] - extra))
    return moves


def match_light(pairs):
    """Поправки цвета для планов. pairs: свет в начале и в конце каждого плана."""
    stops = even_out([[math.log2(side["y"]) for side in pair] for pair in pairs], 0.25, 0.55)
    tint = {key: even_out([[side[key] for side in pair] for pair in pairs], 6, 3)
            for key in ("u", "v")}
    result = []
    for i, pair in enumerate(pairs):
        middle = min(0.8, math.sqrt(pair[0]["y"] * pair[1]["y"]) / 220)
        wanted = min(0.9, middle * 2 ** stops[i])
        result.append({"gamma": round(math.log(middle) / math.log(wanted), 3),
                       "u": round(tint["u"][i], 1), "v": round(tint["v"][i], 1)})
    return result
