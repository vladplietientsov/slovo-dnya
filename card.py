"""Картинка результату: шлях гравця до слова без жодного спойлера.

Кожен стовпчик — одна спроба: що вищий, то ближче було слово. Картку можна
переслати будь-кому, відповіді на ній немає.
"""
from __future__ import annotations

import io
import random
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

import engine

ASSETS = Path(__file__).parent / "assets"
W, H = 1200, 900
S = 2                     # малюємо вдвічі більшим, щоб краї були гладкі
MARGIN = 72

INK = (244, 240, 230)
MUTED = (150, 163, 190)
RAIL = (38, 51, 82)
GOLD = (255, 205, 92)
TIERS = [(engine.HOT, (255, 122, 69)), (engine.GREEN, (79, 201, 138)),
         (engine.YELLOW, (240, 196, 83)), (None, (112, 128, 166))]
BULBS = [(255, 122, 69), GOLD, (79, 201, 138), (104, 178, 255)]
# більше стовпчиків злилося б у суцільну смугу
MAX_BARS = 90


@dataclass
class Lane:
    """Один гравець на картці."""
    ranks: list[int]      # позиції в порядку спроб; остання 1 — вгадано
    solved: bool
    attempts: int
    name: str = ""
    winner: bool = False


@lru_cache(maxsize=None)
def _font(name: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(ASSETS / f"{name}.ttf"), size * S)


def _big(size):
    return _font("Unbounded_800ExtraBold", size)


def _mid(size):
    return _font("Unbounded_500Medium", size)


def _text(size):
    return _font("GolosText_500Medium", size)


def _plain(name: str, limit: int = 16) -> str:
    """Імʼя без емодзі: у шрифті їх немає, вийшли б порожні квадратики."""
    clean = "".join(c for c in name if c.isalnum() or c in " .-'’ʼ").strip()
    clean = clean or "Гравець"
    return clean if len(clean) <= limit else clean[:limit - 1] + "…"


def _color(rank: int):
    if rank == 1:
        return GOLD
    return next(c for top, c in TIERS if top is None or rank <= top)


def _backdrop(festive: bool, seed: int) -> Image.Image:
    img = Image.new("RGB", (1, H))
    top, bottom = (22, 34, 66), (11, 17, 36)
    for y in range(H):
        t = y / H
        img.putpixel((0, y), tuple(round(a + (b - a) * t) for a, b in zip(top, bottom)))
    img = img.resize((W * S, H * S))
    if festive:
        d = ImageDraw.Draw(img)
        rnd = random.Random(seed)
        for _ in range(110):
            x, y, r = rnd.randrange(W), rnd.randrange(H), rnd.choice((1.5, 2, 2.5, 4))
            shade = rnd.choice(((52, 68, 108), (70, 88, 130), (96, 114, 156)))
            d.ellipse([(x - r) * S, (y - r) * S, (x + r) * S, (y + r) * S], fill=shade)
        _garland(d)
    return img


def _garland(d: ImageDraw.ImageDraw) -> None:
    """Гірлянда вздовж верхнього краю: чотири провислі дуги з лампочками."""
    spans, sag = 4, 34
    step = W / spans
    points = []
    for i in range(spans * 40 + 1):
        x = i * step / 40
        t = (x % step) / step
        points.append((x * S, (6 + sag * 4 * t * (1 - t)) * S))
    d.line(points, fill=(72, 90, 132), width=3 * S, joint="curve")
    n = 0
    for span in range(spans):
        for t in (0.14, 0.38, 0.62, 0.86):
            x = (span + t) * step
            y = 6 + sag * 4 * t * (1 - t)
            c = BULBS[n % len(BULBS)]
            n += 1
            d.rectangle([(x - 4) * S, y * S, (x + 4) * S, (y + 8) * S], fill=(72, 90, 132))
            d.ellipse([(x - 9) * S, (y + 6) * S, (x + 9) * S, (y + 30) * S], fill=c)


def _bars(d: ImageDraw.ImageDraw, lane: Lane, box, total: int) -> None:
    x0, y0, x1, y1 = box
    ranks = lane.ranks[-MAX_BARS:]
    d.line([x0 * S, y1 * S, x1 * S, y1 * S], fill=RAIL, width=3 * S)
    if not ranks:
        return
    # мало спроб — стовпчики не розтягуємо на всю ширину
    slot = min((x1 - x0) / len(ranks), 74)
    width = slot * 0.72
    for i, rank in enumerate(ranks):
        h = max(8.0, engine.closeness(rank, total) * (y1 - y0))
        left = x0 + i * slot
        d.rounded_rectangle(
            [left * S, (y1 - h) * S, (left + width) * S, y1 * S],
            radius=min(width / 2, 10) * S, fill=_color(rank),
            corners=(True, True, False, False),
        )


def _attempts_label(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "спроба"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return "спроби"
    return "спроб"


def _score(d: ImageDraw.ImageDraw, lane: Lane, x: int, y: int, size: int) -> None:
    """Велике число спроб і підпис на спільній базовій лінії."""
    if not lane.solved:
        d.text((x * S, y * S), "Не вгадано", font=_big(size // 2), fill=MUTED, anchor="ls")
        return
    num = str(lane.attempts)
    d.text((x * S, y * S), num, font=_big(size), fill=GOLD, anchor="ls")
    w = d.textlength(num, font=_big(size)) / S
    d.text(((x + w + size * 0.22) * S, y * S), _attempts_label(lane.attempts),
           font=_text(round(size * 0.42)), fill=INK, anchor="ls")


def draw(title: str, date_text: str, lanes: list[Lane], total: int, *,
         note: str = "", festive: bool = False, seed: int = 0) -> bytes:
    """PNG картки: один гравець — слово дня, двоє — дуель."""
    img = _backdrop(festive, seed)
    d = ImageDraw.Draw(img)
    right = W - MARGIN
    d.text((MARGIN * S, 132 * S), title, font=_big(46), fill=INK, anchor="ls")
    d.text((right * S, 132 * S), date_text, font=_mid(28), fill=MUTED, anchor="rs")

    if len(lanes) == 1:
        lane = lanes[0]
        _score(d, lane, MARGIN, 300, 118)
        if note:
            d.text((right * S, 300 * S), note, font=_text(38), fill=INK, anchor="rs")
        _bars(d, lane, (MARGIN, 372, right, 780), total)
    else:
        for lane, y in zip(lanes, (180, 490)):
            name = _plain(lane.name)
            d.text((MARGIN * S, (y + 56) * S), name, font=_mid(36), fill=INK, anchor="ls")
            if lane.winner:
                w = d.textlength(name, font=_mid(36)) / S
                x = MARGIN + w + 22
                label_w = d.textlength("перемога", font=_text(26)) / S
                d.rounded_rectangle(
                    [x * S, (y + 22) * S, (x + label_w + 32) * S, (y + 64) * S],
                    radius=21 * S, fill=GOLD)
                d.text(((x + 16) * S, (y + 52) * S), "перемога", font=_text(26),
                       fill=(24, 30, 54), anchor="ls")
            _score_right(d, lane, right, y + 58)
            _bars(d, lane, (MARGIN, y + 92, right, y + 278), total)

    d.text((MARGIN * S, 846 * S), "Стовпчик — одна спроба. Вищий — ближче до слова.",
           font=_text(27), fill=MUTED, anchor="ls")
    img = img.resize((W, H), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _score_right(d: ImageDraw.ImageDraw, lane: Lane, right: int, y: int) -> None:
    if lane.solved:
        text = f"{lane.attempts} {_attempts_label(lane.attempts)}"
    else:
        text = "не вгадано"
    d.text((right * S, y * S), text, font=_mid(34),
           fill=GOLD if lane.solved else MUTED, anchor="rs")
