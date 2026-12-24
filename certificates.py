"""
Certificate images for Read & Record milestones and voice chat trophies.

Each track has its own layout, and each of the fifteen awards its own colours:
recording is a framed page, voice chat days has a side panel, voice chat hours has a top banner.
The two voice chat tracks carry a 3D-rendered trophy (assets/trophies) with an engraved plate.
Backgrounds are flat so that the name and the words stand out.
Drawn at double size and scaled down so lines stay smooth.
"""
from __future__ import annotations

import io
import math
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image, ImageColor, ImageDraw, ImageFilter, ImageFont

_FONTS = Path(__file__).resolve().parent / "assets" / "fonts"
_TROPHIES = Path(__file__).resolve().parent / "assets" / "trophies"
_CUPS = {50: "bronze", 100: "silver", 150: "gold", 200: "platinum", 300: "diamond"}
# nameplate: light edge, face, engraving
_PLATE = {50: ("#f0b98e", "#b97a4e", "#2e1608"), 100: ("#f4f6f9", "#b9c0ca", "#1e242c"),
          150: ("#fbe7a6", "#c9a24b", "#352305"), 200: ("#ffffff", "#d8d6cf", "#23231f"), 300: ("#f2fcff", "#b4d8ea", "#0d2a3a")}
W, H, S = 1600, 1200, 2
FOOTER_1 = "Powered by Variable Tribe"
FOOTER_2 = "in the BooksDiscuss Telegram group  ·  t.me/booksdiscuss"

def printable(name: str) -> str:
    """The part of a name the certificate fonts can draw (emoji and some scripts can't be)."""
    text = unicodedata.normalize("NFKC", name)
    text = "".join(c for c in text if ord(c) < 0x530 and c.isprintable())
    return " ".join(text.split()) or "Our Reader"


def _font(file: str, size: int, weight: int | None = None):
    font = ImageFont.truetype(str(_FONTS / file), size * S)
    if file == "Cinzel.ttf":
        try:
            font.set_variation_by_axes([550])
        except (OSError, AttributeError):
            pass  # no variable-font support: the regular weight is used
    if weight:
        try:
            font.set_variation_by_axes([weight])
        except (OSError, AttributeError):
            pass
    return font


def _p(*values):
    return [v * S for v in values]


_GOLD, _BRIGHT = "#a8843c", "#d9b869"          # for light and for dark backgrounds
_BRONZE, _SILVER = "#a0623a", "#8d97a3"
_IVORY = "#fbf6e9"
_PLATINUM = "#d3d2ca"

# layout, paper, text, quiet text, accent (title, ribbons, panel or banner), metal, frame
THEMES = {
    ("rnr", 50):    ("page", "#fbf6e9", "#1c2740", "#4f5870", "#1f3a68", _BRONZE, 1),
    ("rnr", 100):   ("page", "#e9f0e6", "#15291f", "#44584c", "#1f5138", _SILVER, 2),
    ("rnr", 150):   ("page", "#4a1420", "#fbefe4", "#dcc3b6", "#f0d08a", _BRIGHT, 3),
    ("rnr", 200):   ("page", "#14120f", "#f6f4ee", "#c4c1b8", "#e6e4dc", _PLATINUM, 4),
    ("rnr", 300):   ("page", "#0a1730", "#f2f9fd", "#b5cbda", "#cdeefb", "#a9dcf0", 5),
    ("days", 50):   ("panel", "#fbf5ec", "#1d2b3a", "#4e5d6e", "#22384f", "#e9b98c", 0),
    ("days", 100):  ("panel", "#f8f3f4", "#2e1820", "#69505a", "#4d1c2e", "#d5dde6", 0),
    ("days", 150):  ("panel", "#fbf7ea", "#14302a", "#48605a", "#0d4f40", _BRIGHT, 0),
    ("days", 200):  ("panel", "#fdfbf5", "#111c30", "#465066", "#0c1c3d", _PLATINUM, 0),
    ("days", 300):  ("panel", "#f5fbfd", "#0e1a22", "#44575f", "#0b0d12", "#a9dcf0", 0),
    ("hours", 50):  ("banner", "#f4faf8", "#10302f", "#44605e", "#0f6466", "#bfe3da", 0),
    ("hours", 100): ("banner", "#f6f5fc", "#1e1b3d", "#524f70", "#37327a", "#d3d1f0", 0),
    ("hours", 150): ("banner", "#fcf6ee", "#33190f", "#6b4a3c", "#7c2d1c", _BRIGHT, 0),
    ("hours", 200): ("banner", "#211029", "#f6ecf7", "#c9b5cd", "#5a1f63", _PLATINUM, 0),
    ("hours", 300): ("banner", "#081422", "#eef8fc", "#aec6d4", "#12395c", "#a9dcf0", 0),
}


def _rect(d, box, width, colour):
    d.rectangle(_p(*box), outline=colour, width=max(1, int(width * S)))


def _inset(n):
    return (n, n, W - n, H - n)


def _diamond(d, x, y, r, colour):
    d.polygon([tuple(_p(x, y - r)), tuple(_p(x + r, y)), tuple(_p(x, y + r)), tuple(_p(x - r, y))], fill=colour)


def _frame(d, style, paper, metal):
    """The four frames of the recording certificates, richer at each level."""
    corners = [(x, sx, y, sy) for x, sx in ((0, 1), (W, -1)) for y, sy in ((0, 1), (H, -1))]
    if style == 1:
        _rect(d, _inset(40), 3, metal)
        _rect(d, _inset(56), 1, metal)
    elif style == 2:          # notched corners
        for n, width in ((40, 5), (60, 1.5)):
            c = 46
            pts = [(n + c, n), (W - n - c, n), (W - n - c, n + c), (W - n, n + c), (W - n, H - n - c),
                   (W - n - c, H - n - c), (W - n - c, H - n), (n + c, H - n), (n + c, H - n - c),
                   (n, H - n - c), (n, n + c), (n + c, n + c), (n + c, n)]
            d.line([tuple(_p(*q)) for q in pts], fill=metal, width=int(width * S))
    elif style == 3:          # heavy gold with diamonds
        _rect(d, _inset(34), 12, metal)
        _rect(d, _inset(56), 1.5, metal)
        for x, sx, y, sy in corners:
            d.rectangle(_p(min(x + 30 * sx, x + 90 * sx), min(y + 30 * sy, y + 90 * sy),
                           max(x + 30 * sx, x + 90 * sx), max(y + 30 * sy, y + 90 * sy)),
                        fill=paper, outline=metal, width=4 * S)
            _diamond(d, x + 60 * sx, y + 60 * sy, 17, metal)
    else:                     # stepped art deco corners
        _rect(d, _inset(36), 6, metal)
        _rect(d, _inset(52), 1.5, metal)
        for x, sx, y, sy in corners:
            for i in range(4):
                o, length = 68 + i * 11, 230 - i * 48
                d.line(_p(x + o * sx, y + o * sy, x + (o + length) * sx, y + o * sy), fill=metal, width=3 * S)
                d.line(_p(x + o * sx, y + o * sy, x + o * sx, y + (o + length) * sy), fill=metal, width=3 * S)
    if style == 5:            # the diamond frame: stones on top of the stepped corners
        for x, sx, y, sy in corners:
            _diamond(d, x + 44 * sx, y + 44 * sy, 24, metal)
            _diamond(d, x + 44 * sx, y + 44 * sy, 11, paper)
        for y in (44, H - 44):
            _diamond(d, W / 2, y, 20, metal)
            _diamond(d, W / 2, y, 9, paper)


def _rule(d, cx, y, half, colour):
    for side in (-1, 1):
        d.line(_p(cx + side * 18, y, cx + side * half, y), fill=colour, width=S)
    _diamond(d, cx, y, 7, colour)


def _seal(d, cx, cy, r, ribbon, metal):
    """A rosette with two ribbon tails; the number is written on it by the caller."""
    k = r / 96
    for side in (-1, 1):
        d.polygon([tuple(_p(cx + side * x * k, cy + y * k))
                   for x, y in ((8, 40), (58, 40), (82, 138), (56, 122), (32, 144))], fill=ribbon)
    edge = [tuple(_p(cx + (r if i % 2 == 0 else r * 0.92) * math.cos(math.pi * i / 40),
                     cy + (r if i % 2 == 0 else r * 0.92) * math.sin(math.pi * i / 40))) for i in range(80)]
    d.polygon(edge, fill=metal)
    for ratio, fill in ((0.83, _IVORY), (0.77, metal), (0.74, _IVORY)):
        d.ellipse(_p(cx - r * ratio, cy - r * ratio, cx + r * ratio, cy + r * ratio), fill=fill)


def _drawn_cup(level):
    """A simple cup drawn in code, used when assets/trophies/<metal>.png is not there.
    Same 900 x 1130 layout as the images: plate at (305..595, 900..982)."""
    light, face, dark = _PLATE[level]
    cup = Image.new("RGBA", (900, 1130), (0, 0, 0, 0))
    d = ImageDraw.Draw(cup)
    for box in ((110, 170, 390, 500), (510, 170, 790, 500)):          # handles
        d.ellipse(box, outline=face, width=44)
    bowl = [(220, 120), (680, 120), (668, 300), (625, 450), (545, 550), (450, 590),
            (355, 550), (275, 450), (232, 300)]
    d.polygon(bowl, fill=face)
    d.polygon([(265, 140), (335, 140), (355, 380), (430, 545), (355, 510), (290, 400)], fill=light)  # shine
    d.rounded_rectangle((200, 90, 700, 140), radius=25, fill=light, outline=face, width=8)          # rim
    d.polygon([(415, 575), (485, 575), (470, 740), (545, 800), (355, 800), (430, 740)], fill=face)  # stem
    d.ellipse((400, 640, 500, 690), fill=light)
    d.rounded_rectangle((320, 790, 580, 850), radius=20, fill=face, outline=light, width=6)
    d.rounded_rectangle((240, 840, 660, 1040), radius=18, fill="#3a2a22")                           # wooden base
    d.rounded_rectangle((200, 1030, 700, 1090), radius=16, fill="#261b16")
    return cup


def _trophy(img, level, cx, top, height, label):
    """Pastes the rendered cup, grounds it with a soft shadow and engraves its plate."""
    path = _TROPHIES / f"{_CUPS[level]}.png"
    cup = Image.open(path).convert("RGBA") if path.is_file() else _drawn_cup(level)
    k = height / cup.height                               # certificate units per trophy pixel
    width = cup.width * k
    cup = cup.resize((round(width * S), round(height * S)), Image.LANCZOS)
    left = cx - width / 2

    def at(x, y):                                         # a point given in trophy pixels
        return left + x * k, top + y * k

    shade = Image.new("L", img.size, 0)
    ImageDraw.Draw(shade).ellipse(_p(*at(140, 1062), *at(760, 1120)), fill=150)
    img.paste((0, 0, 0), (0, 0), shade.filter(ImageFilter.GaussianBlur(9 * S)))
    img.paste(cup, (round(left * S), round(top * S)), cup)

    light, face, cut = _PLATE[level]
    d = ImageDraw.Draw(img)
    box = _p(*at(305, 900), *at(595, 982))
    d.rounded_rectangle(box, radius=6 * S, fill=face, outline=light, width=2 * S)
    size = max(12, int(46 * k))
    font = _font("Cinzel.ttf", size)
    x, y = (v * S for v in at(450, 942))
    d.text((x, y + S), label, font=font, fill=light, anchor="mm")    # the lit lower edge of the cut
    d.text((x, y), label, font=font, fill=cut, anchor="mm")


def _spaced(d, x, y, value, font, fill, spacing):
    """Centred text with letter spacing."""
    widths = [d.textlength(c, font=font) for c in value]
    cursor = x * S - (sum(widths) + spacing * S * (len(value) - 1)) / 2
    for c, width in zip(value, widths):
        d.text((cursor, y * S), c, font=font, fill=fill, anchor="lm")
        cursor += width + spacing * S


def render(track: str, level: int, name: str, heading: str, title: str, praise: list[str],
           when: datetime | None = None) -> bytes:
    """track is 'rnr', 'days' or 'hours'."""
    layout, paper, ink, soft, accent, metal, frame = THEMES[(track, level)]
    img = Image.new("RGB", (W * S, H * S), paper)
    d = ImageDraw.Draw(img)

    def text(x, y, value, file, size, fill, max_width, spacing=0, weight=None):
        font = _font(file, size, weight)
        while d.textlength(value, font=font) + spacing * S * (len(value) - 1) > max_width * S and size > 14:
            size -= 2
            font = _font(file, size, weight)
        if spacing:
            _spaced(d, x, y, value, font, fill, spacing)
        else:
            d.text((x * S, y * S), value, font=font, fill=fill, anchor="mm")

    def person(cx, y, width):
        shown = printable(name)
        text(cx, y, shown, "EBGaramond.ttf", 112, ink, width, weight=600)

    def body(cx, y, width, size=40):
        for i, line in enumerate(praise):
            text(cx, y + i * (size + 18), line, "EBGaramond.ttf", size, ink, width)

    def seal(cx, cy, r, ribbon):
        _seal(d, cx, cy, r, ribbon, metal)
        text(cx, cy - r * 0.12, str(level), "EBGaramond.ttf", int(r * 0.66), "#26221c", r * 1.3)
        text(cx, cy + r * 0.38, "HOURS" if track == "hours" else "DAYS", "Cinzel.ttf", int(r * 0.23),
             "#5c5346", r * 1.2, spacing=3)

    def footer(cx, y, width, strong):
        text(cx, y, FOOTER_1.upper(), "Cinzel.ttf", 28, strong, width, spacing=5)
        text(cx, y + 45, FOOTER_2, "EBGaramond.ttf", 33, soft, width)

    def signed(x, y, value, label, value_colour, label_colour, line):
        text(x, y, value, "EBGaramond.ttf", 40, value_colour, 330)
        d.line(_p(x - 150, y + 32, x + 150, y + 32), fill=line, width=S)
        text(x, y + 68, label, "EBGaramond-Italic.ttf", 34, label_colour, 330)

    issued = (when or datetime.now(timezone.utc)) + timedelta(hours=5, minutes=30)
    date = f"{issued.day} {issued:%B %Y}"
    intro = "This is presented, with our warm regards, to"

    if layout == "page":
        cx = W / 2
        _frame(d, frame, paper, metal)
        text(cx, 156, "BOOKSDISCUSS", "Cinzel.ttf", 30, accent, 900, spacing=10)
        text(cx, 236, heading, "Cinzel.ttf", 62, accent, 1250, spacing=1)
        _rule(d, cx, 298, 230, metal)
        text(cx, 348, intro, "EBGaramond-Italic.ttf", 36, soft, 1000)
        person(cx, 468, 1150)
        d.line(_p(cx - 420, 548, cx + 420, 548), fill=metal, width=S)
        body(cx, 606, 1250)
        seal(cx, 862, 96, metal)
        signed(340, 900, date, "Date", ink, soft, soft)
        signed(W - 340, 900, title, "Title earned", ink, soft, soft)
        footer(cx, 1052, 900, accent)
    elif layout == "panel":
        side, cx = 440, 1020
        d.rectangle(_p(0, 0, side, H), fill=accent)
        d.rectangle(_p(side, 0, side + 10, H), fill=metal)
        _rect(d, (26, 26, side - 26, H - 26), 1.5, metal)
        _rect(d, (side + 40, 30, W - 30, H - 30), 1.5, accent)
        text(side / 2, 120, "BOOKSDISCUSS", "Cinzel.ttf", 30, _IVORY, 340, spacing=7)
        _trophy(img, level, side / 2, 160, 530, f"{level} DAYS")
        signed(side / 2, 760, title, "Title earned", _IVORY, _IVORY, metal)
        signed(side / 2, 960, date, "Date", _IVORY, _IVORY, metal)
        text(cx, 200, heading, "Cinzel.ttf", 68, accent, 1000, spacing=1)
        _rule(d, cx, 268, 230, accent)
        text(cx, 370, intro, "EBGaramond-Italic.ttf", 36, soft, 900)
        person(cx, 500, 1000)
        d.line(_p(cx - 400, 590, cx + 400, 590), fill=accent, width=S)
        body(cx, 704, 1040, 46)
        footer(cx, 1060, 900, accent)
    else:
        cx = W / 2
        d.rectangle(_p(0, 0, W, 340), fill=accent)
        d.rectangle(_p(0, 340, W, 350), fill=metal)
        _rect(d, (26, 26, W - 26, 314), 1.5, metal)
        _rect(d, (26, 376, W - 26, H - 26), 1.5, metal)
        text(cx, 100, "BOOKSDISCUSS", "Cinzel.ttf", 30, metal, 900, spacing=10)
        text(cx, 200, heading, "Cinzel.ttf", 72, _IVORY, 1300, spacing=2)
        side, cx = 330, 1035
        _trophy(img, level, side, 385, 640, f"{level} HOURS")
        text(cx, 445, intro, "EBGaramond-Italic.ttf", 36, soft, 850)
        person(cx, 570, 930)
        d.line(_p(cx - 400, 660, cx + 400, 660), fill=metal if sum(ImageColor.getrgb(paper)) < 300 else accent, width=S)
        body(cx, 724, 950)
        signed(cx - 240, 925, date, "Date", ink, soft, soft)
        signed(cx + 240, 925, title, "Title earned", ink, soft, soft)
        footer(cx, 1065, 760, ink)

    out = io.BytesIO()
    img.resize((W, H), Image.LANCZOS).save(out, "PNG")
    return out.getvalue()
