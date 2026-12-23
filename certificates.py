"""
Certificate images for Read & Record milestones and voice chat trophies.

Twelve themes: one for each of the three tracks (recording, days, hours) at 50, 100, 150 and 200.
Drawn at double size and scaled down so lines stay smooth.
"""
from __future__ import annotations

import io
import math
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

_FONTS = Path(__file__).resolve().parent / "assets" / "fonts"
W, H, S = 1600, 1130, 2
FOOTER = "Powered by Variable Tribe  ·  Telegram group t.me/booksdiscuss"

# (background, text, accent, soft accent, frame, backdrop)
THEMES = {
    ("rnr", 50):    ("#f8f4ea", "#1f2a44", "#9a7338", "#eae1cc", "double", None),
    ("rnr", 100):   ("#0f2145", "#eef2f8", "#b9c6da", "#182d58", "fans", None),
    ("rnr", 150):   ("#0e3b2e", "#f3efe2", "#cdb073", "#175040", "double", "rosette"),
    ("rnr", 200):   ("#111013", "#f7efd9", "#d4af37", "#2a261c", "deco", "sunburst"),
    ("days", 50):   ("#fbf7f2", "#3a2a22", "#a8552f", "#f0e3d8", "sideband", None),
    ("days", 100):  ("#f4f6f8", "#222b33", "#5b6b7a", "#dde3e9", "bands", "lattice"),
    ("days", 150):  ("#4a1420", "#f8ede3", "#d9ae6a", "#5e1f2c", "corners", "rosette"),
    ("days", 200):  ("#0a1a2a", "#eefaff", "#8fd3e8", "#142c42", "facets", None),
    ("hours", 50):  ("#f5f1e8", "#12383c", "#1f7a7a", "#dce9e4", "thin", "waves"),
    ("hours", 100): ("#1c1b41", "#eeedf9", "#a9a4e0", "#2a2959", "arches", None),
    ("hours", 150): ("#24262a", "#f2ece6", "#c98a5e", "#33363b", "diagonal", None),
    ("hours", 200): ("#f7f3f6", "#3b1a3d", "#7a3b7d", "#eadfea", "deco", "lattice"),
}


def printable(name: str) -> str:
    """The part of a name the certificate fonts can draw (emoji and some scripts can't be)."""
    text = unicodedata.normalize("NFKC", name)
    text = "".join(c for c in text if ord(c) < 0x530 and c.isprintable())
    return " ".join(text.split()) or "Our Reader"


def _font(file: str, size: int):
    font = ImageFont.truetype(str(_FONTS / file), size * S)
    if file == "Cinzel.ttf":
        try:
            font.set_variation_by_axes([700])
        except (OSError, AttributeError):
            pass  # no variable-font support: the regular weight is used
    return font


def _p(*values):
    return [v * S for v in values]


def _backdrop(d, kind, soft):
    if kind == "rosette":
        for k in range(36):
            a = math.radians(k * 10)
            x, y = W / 2 + 130 * math.cos(a), 560 + 130 * math.sin(a)
            d.ellipse(_p(x - 250, y - 250, x + 250, y + 250), outline=soft, width=S)
    elif kind == "sunburst":
        for k in range(0, 360, 6):
            a, b = math.radians(k), math.radians(k + 2.2)
            d.polygon([tuple(_p(W / 2, 520)), tuple(_p(W / 2 + 1200 * math.cos(a), 520 + 1200 * math.sin(a))),
                       tuple(_p(W / 2 + 1200 * math.cos(b), 520 + 1200 * math.sin(b)))], fill=soft)
    elif kind == "lattice":
        for x in range(-H, W + H, 70):
            d.line(_p(x, 0, x + H, H), fill=soft, width=S)
            d.line(_p(x, H, x + H, 0), fill=soft, width=S)
    elif kind == "waves":
        for row in range(14):
            pts = [tuple(_p(x, 70 + row * 78 + 16 * math.sin(x / 90 + row * 0.7))) for x in range(0, W + 10, 10)]
            d.line(pts, fill=soft, width=2 * S)


def _frame(d, kind, accent, soft, bg):
    def box(inset, width, colour=accent):
        d.rectangle(_p(inset, inset, W - inset, H - inset), outline=colour, width=width * S)

    corners = [(0, 0, 1, 1), (W, 0, -1, 1), (0, H, 1, -1), (W, H, -1, -1)]
    if kind == "double":
        box(34, 8); box(56, 2)
        for x, y, sx, sy in corners:
            cx, cy = x + 56 * sx, y + 56 * sy
            d.rectangle(_p(cx - 14, cy - 14, cx + 14, cy + 14), fill=bg, outline=accent, width=3 * S)
    elif kind == "fans":
        box(34, 3); box(46, 1)
        for x, y, sx, sy in corners:
            for r in (60, 90, 120, 150):
                start = {(1, 1): 0, (-1, 1): 90, (-1, -1): 180, (1, -1): 270}[(sx, sy)]
                cx, cy = x + 46 * sx, y + 46 * sy
                d.arc(_p(cx - r, cy - r, cx + r, cy + r), start, start + 90, fill=accent, width=2 * S)
    elif kind == "deco":
        box(30, 3); box(62, 2)
        for x, y, sx, sy in corners:
            for i in range(4):
                o, length = 30 + i * 11, 210 - i * 40
                d.line(_p(x + o * sx, y + o * sy, x + (o + length) * sx, y + o * sy), fill=accent, width=4 * S)
                d.line(_p(x + o * sx, y + o * sy, x + o * sx, y + (o + length) * sy), fill=accent, width=4 * S)
    elif kind == "sideband":
        d.rectangle(_p(0, 0, 70, H), fill=accent)
        d.rectangle(_p(86, 0, 92, H), fill=accent)
        d.rectangle(_p(W - 40, 40, W - 36, H - 40), fill=accent)
    elif kind == "bands":
        d.rectangle(_p(0, 0, W, 38), fill=accent); d.rectangle(_p(0, H - 38, W, H), fill=accent)
        d.rectangle(_p(0, 52, W, 56), fill=accent); d.rectangle(_p(0, H - 56, W, H - 52), fill=accent)
    elif kind == "corners":
        box(46, 2)
        for x, y, sx, sy in corners:
            d.line(_p(x + 30 * sx, y + 30 * sy, x + 240 * sx, y + 30 * sy), fill=accent, width=10 * S)
            d.line(_p(x + 30 * sx, y + 30 * sy, x + 30 * sx, y + 240 * sy), fill=accent, width=10 * S)
    elif kind == "facets":
        for x, y, sx, sy in corners:
            for reach, colour in ((300, soft), (190, accent), (150, bg)):
                d.polygon([tuple(_p(x, y)), tuple(_p(x + reach * sx, y)), tuple(_p(x, y + reach * sy))], fill=colour)
        box(40, 2)
    elif kind == "thin":
        box(40, 2); box(52, 6); box(68, 1)
    elif kind == "arches":
        for inset in (36, 54):
            r = 90
            d.line(_p(inset + r, inset, W - inset - r, inset), fill=accent, width=3 * S)
            d.line(_p(inset + r, H - inset, W - inset - r, H - inset), fill=accent, width=3 * S)
            d.line(_p(inset, inset + r, inset, H - inset - r), fill=accent, width=3 * S)
            d.line(_p(W - inset, inset + r, W - inset, H - inset - r), fill=accent, width=3 * S)
            for x, y, start in ((inset, inset, 0), (W - inset, inset, 90), (W - inset, H - inset, 180), (inset, H - inset, 270)):
                d.arc(_p(x - r, y - r, x + r, y + r), start, start + 90, fill=accent, width=3 * S)
    elif kind == "diagonal":
        for x, y, sx, sy in (corners[0], corners[3]):
            for i, width in enumerate((60, 18, 8)):
                reach = 180 + i * 55
                d.line(_p(x + reach * sx, y, x, y + reach * sy), fill=accent, width=width * S)
        box(30, 2)


def _seal(d, level, bg, ink, accent):
    cx, cy = W / 2, 846
    for dx in (-1, 1):  # ribbon tails
        d.polygon([tuple(_p(cx + 12 * dx, cy + 40)), tuple(_p(cx + 70 * dx, cy + 30)),
                   tuple(_p(cx + 100 * dx, cy + 138)), tuple(_p(cx + 68 * dx, cy + 118)),
                   tuple(_p(cx + 44 * dx, cy + 144))], fill=accent)
    edge = [tuple(_p(cx + (96 if k % 2 == 0 else 87) * math.cos(math.pi * k / 40),
                     cy + (96 if k % 2 == 0 else 87) * math.sin(math.pi * k / 40))) for k in range(80)]
    d.polygon(edge, fill=accent)
    d.ellipse(_p(cx - 74, cy - 74, cx + 74, cy + 74), fill=bg, outline=ink, width=2 * S)
    d.text(tuple(_p(cx, cy - 12)), str(level), font=_font("Cinzel.ttf", 58), fill=ink, anchor="mm")
    d.text(tuple(_p(cx, cy + 38)), "DAYS", font=_font("Cinzel.ttf", 18), fill=ink, anchor="mm")


def _trophy(img, level, unit, ink, accent):
    """A cup with a metallic sheen, then its number underneath."""
    cx, top = W / 2, 772
    mask = Image.new("L", img.size, 0)
    m = ImageDraw.Draw(mask)
    m.rectangle(_p(cx - 66, top, cx + 66, top + 10), fill=255)
    m.pieslice(_p(cx - 58, top - 82, cx + 58, top + 100), 0, 180, fill=255)
    for dx in (-1, 1):
        x0, x1 = sorted((cx + 36 * dx, cx + 88 * dx))
        m.arc(_p(x0, top + 14, x1, top + 72), 270 if dx > 0 else 90, 90 if dx > 0 else 270, fill=255, width=9 * S)
    m.rectangle(_p(cx - 9, top + 96, cx + 9, top + 126), fill=255)
    m.polygon([tuple(_p(cx - 30, top + 124)), tuple(_p(cx + 30, top + 124)),
               tuple(_p(cx + 46, top + 144)), tuple(_p(cx - 46, top + 144))], fill=255)
    base = tuple(int(accent[i:i + 2], 16) for i in (1, 3, 5))
    sheen = Image.new("RGB", (img.width, 1))
    px = sheen.load()
    for x in range(img.width):
        light = max(0.0, 1 - abs(x / S - (cx - 24)) / 46) * 0.75
        shade = min(0.35, max(0.0, (x / S - cx - 8) / 160))
        px[x, 0] = tuple(int((c + (255 - c) * light) * (1 - shade)) for c in base)
    img.paste(sheen.resize(img.size), (0, 0), mask)
    d = ImageDraw.Draw(img)
    d.text(tuple(_p(cx, top + 180)), f"{level} {unit.upper()}", font=_font("Cinzel.ttf", 30), fill=ink, anchor="mm")


def render(track: str, level: int, name: str, heading: str, title: str, praise: list[str],
           when: datetime | None = None) -> bytes:
    """track is 'rnr', 'days' or 'hours'."""
    bg, ink, accent, soft, frame, backdrop = THEMES[(track, level)]
    img = Image.new("RGB", (W * S, H * S), bg)
    d = ImageDraw.Draw(img)
    _backdrop(d, backdrop, soft)
    _frame(d, frame, accent, soft, bg)

    def text(x, y, value, file, size, colour, max_width=W - 260):
        font = _font(file, size)
        while d.textlength(value, font=font) > max_width * S and size > 14:
            size -= 2
            font = _font(file, size)
        d.text((x * S, y * S), value, font=font, fill=colour, anchor="mm")

    text(W / 2, 140, "BOOKSDISCUSS", "Cinzel.ttf", 28, accent)
    text(W / 2, 222, heading.upper(), "Cinzel.ttf", 60, ink)
    text(W / 2, 312, "proudly presented to", "DejaVuSerif-Italic.ttf", 28, ink)
    shown = printable(name)
    latin = all(ord(c) < 0x250 for c in shown)  # the script font covers Latin names only
    text(W / 2, 425, shown, "GreatVibes-Regular.ttf" if latin else "DejaVuSerif-Bold.ttf",
         120 if latin else 72, accent)
    d.line(_p(W / 2 - 330, 515, W / 2 + 330, 515), fill=accent, width=2 * S)
    for i, line in enumerate(praise):
        text(W / 2, 572 + i * 48, line, "DejaVuSerif.ttf", 28, ink)

    if track == "rnr":
        _seal(d, level, bg, ink, accent)
    else:
        _trophy(img, level, track, ink, accent)
        d = ImageDraw.Draw(img)

    issued = (when or datetime.now(timezone.utc)) + timedelta(hours=5, minutes=30)
    for x, value, label in ((330, issued.strftime("%d %B %Y"), "DATE"), (W - 330, title, "TITLE EARNED")):
        text(x, 880, value, "Cinzel.ttf", 30, ink, 360)
        d.line(_p(x - 170, 912, x + 170, 912), fill=accent, width=2 * S)
        text(x, 942, label, "Cinzel.ttf", 18, accent)

    text(W / 2, H - 92, FOOTER, "DejaVuSerif.ttf", 22, ink)
    out = io.BytesIO()
    img.resize((W, H), Image.LANCZOS).save(out, "PNG")
    return out.getvalue()
