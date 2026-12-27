"""Приёмы монтажа: переходы движением, разгон внутри плана, общий цвет, титр и звуки переходов.

Картинку считает ffmpeg, звуки синтезируются здесь же, поэтому чужих лицензий на них нет.
"""
import array
import math
import os
import random
import sys
import wave
from pathlib import Path

from station import StationError

# Куда на стыке уносит картинку. in: влетаем вперёд, out: отлетаем назад.
VIAS = ("left", "right", "up", "down", "in", "out")
VIA_NAMES = {"left": "рывок влево", "right": "рывок вправо", "up": "рывок вверх",
             "down": "рывок вниз", "in": "влёт", "out": "отлёт"}
HALF = 0.27  # секунд занимает переход с каждой стороны стыка
SHARE = 0.9  # на какую часть кадра успевает уехать картинка
GROW = math.log(2.4)  # во сколько раз она успевает вырасти
SMEAR = 5  # 2**5 промежуточных положений на кадр: из них складывается смаз

RAMPS = {None: 0, "in": 1, "out": 1, "both": 2}
RAMP_FAST = 4  # во столько раз быстрее план на краю
RAMP_SPAN = 0.8  # секунд съёмки (при скорости 1) уходит на разгон
RAMP_SAVED = RAMP_SPAN * (1 - (1 + 1 / RAMP_FAST) / 2)  # на столько короче становится план

RATE = 44100
FONTS = ("seguisb.ttf", "segoeui.ttf", "arial.ttf")


def average(stages):
    """Складывает каждые 2**stages кадров в один: так получается смаз движения."""
    return ",".join(["tblend=all_mode=average,framestep=2"] * stages)


def timing(length, speed, ramp):
    """Выражение setpts: время в ролике по времени исходника. speed: пара в начале и в конце."""
    a, b = speed
    if abs(a - b) > 1e-6:
        rate = (b - a) / length
        return f"log(({a}+({rate})*T)/{a})/({rate})"
    if not RAMPS[ramp]:
        return f"T/{a}"

    def saved(t):
        # Разгон ровный: время на кадр растёт от 1/RAMP_FAST до обычного.
        curve = f"{1 - 1 / RAMP_FAST}*({t}-{t}*{t}/{2 * RAMP_SPAN})"
        return f"if(lt({t},{RAMP_SPAN}),{curve},{RAMP_SAVED})"

    total = f"T/{a}"
    if ramp in ("in", "both"):
        total += f"-{saved(f'(T/{a})')}"
    if ramp in ("out", "both"):
        total += f"-({RAMP_SAVED}-{saved(f'max(0,{length / a}-T/{a})')})"
    return total


def shown(length, speed, ramp=None):
    """Сколько секунд ролика займёт отрезок исходника."""
    a, b = speed
    return length * stretch(speed) - RAMPS[ramp] * RAMP_SAVED


def needed(seconds, speed, ramp=None):
    """Сколько секунд исходника нужно для плана такой длины."""
    return (seconds + RAMPS[ramp] * RAMP_SAVED) / stretch(speed)


def stretch(speed):
    """Во сколько раз фрагмент длиннее в ролике, чем в исходнике."""
    a, b = speed
    return 1 / a if abs(a - b) < 1e-6 else math.log(b / a) / (b - a)


def half_frames(fps):
    return max(3, round(HALF * float(fps)))


def carry(via, frames, size, fps, leaving):
    """Фильтр для края плана: кадр уносит с разгоном (leaving) или приносит с торможением."""
    width, height = size
    sub = 2 ** SMEAR
    done = f"(({{n}}+1)/{frames * sub})"
    # Скорость по обе стороны стыка одинаковая, поэтому склейки внутри смаза не видно.
    push = f"pow({done},3)" if leaving else f"-pow(1-{done},3)"
    # Каждый кадр повторяем sub раз, сдвигаем понемногу и складываем обратно.
    dense = f"setpts=N/({fps}*TB),fps={fps}*{sub}"
    if via in ("in", "out"):
        grow = f"exp({GROW if via == 'in' else -GROW}*{push.format(n='on')})"
        shrinks = (via == "out") == leaving
        tile = mirror(True, True) + "," if shrinks else ""
        zoom = f"3*{grow}" if shrinks else grow
        steps = (f"{tile}{dense},zoompan=z='{zoom}':x='iw/2-iw/zoom/2':y='ih/2-ih/zoom/2':d=1"
                 f":s={width}x{height}:fps={fps}*{sub}")
    else:
        across = via in ("left", "right")
        sign = "+" if via in ("left", "up") else "-"
        move = f"{SHARE}*{push.format(n='n')}"
        place = (f"x='{width}*(1{sign}({move}))':y=0" if across
                 else f"x=0:y='{height}*(1{sign}({move}))'")
        steps = f"{mirror(across, not across)},{dense},crop={width}:{height}:{place}"
    return f"{steps},format=yuv420p10le,{average(SMEAR)},setpts=N/({fps}*TB)"


def mirror(across, down):
    """Окружает кадр его отражениями, чтобы при сдвиге не было чёрных краёв."""
    mirror.count += 1
    tag = f"m{mirror.count}"
    steps = []
    for wanted, flip, stack in ((across, "hflip", "hstack"), (down, "vflip", "vstack")):
        if wanted:
            a, b, c, d, e = (f"[{tag}{flip}{i}]" for i in range(5))
            steps.append(f"split=3{a}{b}{c};{a}{flip}{d};{c}{flip}{e};{d}{b}{e}{stack}=3")
    return ",".join(steps)


mirror.count = 0


def edges(cut, following, size, fps):
    """Дополняет план переходами по краям. Пусто, если обе склейки прямые."""
    half = half_frames(fps)
    before, after = cut["via"], following["via"] if following else None
    if not before and not after:
        return ""
    frames = cut["frames"]
    parts = [(before, 0, half, False)] if before else []
    parts.append((None, half if before else 0, frames - (half if after else 0), None))
    if after:
        parts.append((after, frames - half, frames, True))
    names = "".join(f"[cut{i}]" for i in range(len(parts)))
    graph = f"trim=end_frame={frames},format=yuv420p,split={len(parts)}{names}"
    for i, (via, first, last, leaving) in enumerate(parts):
        steps = f"trim=start_frame={first}:end_frame={last},setpts=N/({fps}*TB)"
        if via:
            steps += "," + carry(via, half, size, fps, leaving)
        graph += f";[cut{i}]{steps},settb=1/90000,setsar=1,format=yuv420p10le[done{i}]"
    return (graph + ";" + "".join(f"[done{i}]" for i in range(len(parts)))
            + f"concat=n={len(parts)}:v=1:a=0,fps={fps}")


# Общий вид ролика: мягкий контраст, прохладные тени, тёплый свет, чуть темнее края, лёгкое зерно.
LOOKS = {
    "none": "",
    "film": "curves=master='0/0.02 0.12/0.125 0.5/0.52 0.78/0.83 1/0.985',"
            "colorbalance=rs=-0.03:bs=0.035:rm=0.012:bm=-0.012:rh=0.03:bh=-0.035,"
            "vibrance=intensity=0.18,vignette=angle=0.33,noise=alls=3:allf=t",
}


def find_font():
    folder = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    options = [folder / name for name in FONTS]
    options += sorted(Path("/usr/share/fonts").rglob("Inter-SemiBold.otf"))
    options += sorted(Path("/usr/share/fonts").rglob("DejaVuSans.ttf"))
    font = next((path for path in options if path.is_file()), None)
    if not font:
        raise StationError("Не нашёл шрифт для титра")
    return font


def title_filter(title, size, work, name):
    """Титр с плавным появлением, y это высота середины главной строки. Текст и шрифт кладёт в рабочую папку work."""
    (work / "font.ttf").write_bytes(find_font().read_bytes())
    start, end = title["from"], title["to"]
    soft = min(0.5, (end - start) / 3)
    alpha = f"min(1,min((t-{start})/{soft},({end}-t)/{soft}))"
    unit = min(size)
    middle = f"h*{title['y']}"
    rows = [(title["text"], unit * 0.18, f"{middle}-th/2")]
    if title["sub"]:
        rows.append((title["sub"], unit * 0.06, f"{middle}+{round(unit * 0.12)}"))
    steps = []
    for i, (text, height, y) in enumerate(rows):
        file = f"{name}-title-{i}.txt"
        (work / file).write_text(text, encoding="utf-8")
        steps.append(f"drawtext=fontfile=work/font.ttf:textfile=work/{file}:expansion=none"
                     f":fontsize={round(height)}:fontcolor=white:x=(w-tw)/2:y={y}"
                     f":shadowcolor=black@0.45:shadowx=0:shadowy={max(1, round(unit / 500))}"
                     f":alpha='{alpha}':enable='between(t,{start},{end})'")
    return ",".join(steps)


def add_sound(track, at, sound, loud):
    first = round(at * RATE)
    for i, value in enumerate(sound):
        if 0 <= first + i < len(track):
            track[first + i] += value * loud


def rush(length, peak, low, high, seed):
    """Шум воздуха: громче и выше всего в момент peak."""
    noise = random.Random(seed)
    band = lag = 0.0
    result = []
    for i in range(round(length * RATE)):
        t = i / RATE
        near = t / peak if t < peak else max(0.0, 1 - (t - peak) / (length - peak))
        cutoff = low + (high - low) * near ** 2
        step = 2 * math.sin(math.pi * cutoff / RATE)
        lag += step * band
        band += step * (noise.uniform(-1, 1) - lag - 0.9 * band)
        result.append(band * near ** 2.2)
    top = max(map(abs, result)) or 1
    return [value / top for value in result]


def boom(length=1.4):
    """Мягкий низкий удар."""
    phase, result = 0.0, []
    for i in range(round(length * RATE)):
        t = i / RATE
        phase += 2 * math.pi * (42 + 55 * math.exp(-t * 18)) / RATE
        result.append(math.sin(phase) * math.exp(-t * 3.6) * min(1, t * 400))
    return result


def write_sounds(path, duration, joints, lift=None):
    """Дорожка звуков: свист на переходах, нарастание и удар там, где музыка набирает силу."""
    track = [0.0] * round(duration * RATE)
    for number, (at, via) in enumerate(joints):
        high = 2600 if via in ("in", "out") else 3400
        add_sound(track, at - 0.36, rush(0.8, 0.36, 250, high, number), 0.16)
    if lift is not None and 0.5 < lift < duration - 0.5:
        rise = min(1.6, lift)
        add_sound(track, lift - rise, rush(rise + 0.15, rise, 200, 5000, 99), 0.12)
        add_sound(track, lift, boom(), 0.42)
    samples = array.array("h", (round(max(-1, min(1, value)) * 32767) for value in track))
    if sys.byteorder == "big":
        samples.byteswap()
    with wave.open(str(path), "wb") as out:
        out.setparams((1, 2, RATE, 0, "NONE", ""))
        out.writeframes(samples.tobytes())
