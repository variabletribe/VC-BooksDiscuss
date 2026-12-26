"""
Daily Read & Record passage: a bot admin sends an EPUB, the bot posts one passage a day
as an image in the group, continuing where it stopped until the book ends.

How to use (bot admins, in a private chat with the bot)
    /addbook                reply to an .epub file (or use it as the caption): the bot shows the chapters and a Day 1 preview, with Start / Cancel
    /bookstatus             current book, position and chapter numbers
    /bookfrom N             continue from chapter N (skip contents, preface, etc.)
    /bookskip               skip the rest of the current chapter
    /bookpreview            see the next passage (changes nothing)
    /booknext               move ahead one passage and see it
    /booknow                post today's passage now
    /bookwords N            words per day (100-350)
    /bookday N              number the next post "Day N" (the count carries on across books)
    /bookpause /bookresume /bookstop

Environment variables (all optional)
    BOOK_CHAT_ID     default @booksdiscuss
    BOOK_DAILY_AT    default 07:00
    BOOK_TZ          default Asia/Kolkata
    BOOK_PREVIEW_AT  default 16:00 (bot admins get tomorrow's words; /bookcheck asks any time)
    BOOK_WORDS       default 250
    BOOK_START_DAY   default 168 (number of the very first post)
    BOOK_LINK        default t.me/booksdiscuss (printed on the image)

Optional logo: put the official Telegram logo at assets/telegram_logo.png and it is
printed next to the link. Without the file, only the link is printed.
"""
from __future__ import annotations

from urllib.parse import quote
import asyncio
import html
import io
import logging
import os
import posixpath
import re
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from datetime import time as dt_time
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw, ImageFont
from pymongo.errors import DuplicateKeyError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (ApplicationHandlerStop, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

import db as dbmod
import hard_words
import state as app_state
import vocab

logger = logging.getLogger(__name__)

_ASSETS = Path(__file__).resolve().parent / "assets"
_CATCH_UP_HOURS = 4
_MAX_EPUB_BYTES = 20 * 1024 * 1024        # Telegram does not let bots download more
_MAX_UNZIPPED_BYTES = 40 * 1024 * 1024
_MAX_TEXT_CHARS = 5_000_000               # MongoDB documents are limited to 16 MB
_MIN_CHAPTER_WORDS = 60
_lock = asyncio.Lock()


# ---- settings ----------------------------------------------------------------------------
def _chat_id():
    raw = os.environ.get("BOOK_CHAT_ID", "").strip() or "@booksdiscuss"
    return int(raw) if raw.lstrip("-").isdigit() else raw


def _tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(os.environ.get("BOOK_TZ", "").strip() or "Asia/Kolkata")
    except Exception:
        return timezone(timedelta(hours=5, minutes=30))


def _daily_time() -> dt_time:
    try:
        hh, mm = (int(x) for x in os.environ.get("BOOK_DAILY_AT", "07:00").split(":"))
        return dt_time(hour=hh, minute=mm, tzinfo=_tz())
    except Exception:
        logger.warning("Bad BOOK_DAILY_AT, using 07:00")
        return dt_time(hour=7, tzinfo=_tz())


def _default_words() -> int:
    try:
        return min(350, max(100, int(os.environ.get("BOOK_WORDS", "250"))))
    except ValueError:
        return 250


def _now() -> datetime:
    return datetime.now(_tz())


def _todays_slot(now: datetime) -> datetime:
    at = _daily_time()
    return now.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)


# ---- reading the EPUB ----------------------------------------------------------------------
_BLOCK = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "section", "br", "tr"}
_VOID = {"br", "img", "hr", "meta", "link", "input", "source", "area", "base", "col", "wbr"}
_HEADING = {"h1", "h2", "h3", "h4", "h5", "h6"}
_SKIP_TITLE = re.compile(
    r"^\W*(table of contents|contents|copyright.*|cover|title page|half title|dedication|colophon|imprint|"
    r"index|bibliography|acknowledg.*|also by.*|about the (author|publisher).*|"
    r".*project gutenberg.*license.*|list of illustrations)\W*$", re.I)


class _Page(HTMLParser):
    """Turns one XHTML file into ('anchor', id) and ('text', paragraph, is_heading) events."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.events: list[tuple] = []
        self._buf: list[str] = []
        self._skip: list[str] = []
        self._heading = False

    def flush(self):
        text = " ".join("".join(self._buf).split())
        self._buf = []
        if text:
            self.events.append(("text", text, self._heading))

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if self._skip:
            if tag == self._skip[0] and tag not in _VOID:
                self._skip.append(tag)
            return
        classes = a.get("class") or ""
        if (tag in ("head", "script", "style", "nav", "sup", "table")
                or "pg-boilerplate" in classes or "pagenum" in classes
                or "noteref" in (a.get("epub:type") or "")):
            if tag not in _VOID:
                if tag in _BLOCK:
                    self.flush()
                self._skip = [tag]
            return
        if tag in _BLOCK:
            self.flush()
            self._heading = tag in _HEADING
        if a.get("id"):
            self.flush()
            self.events.append(("anchor", a["id"]))

    def handle_endtag(self, tag):
        if self._skip:
            if tag == self._skip[-1]:
                self._skip.pop()
            return
        if tag in _BLOCK:
            self.flush()
            self._heading = False

    def handle_data(self, data):
        if not self._skip:
            self._buf.append(data)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _resolve(base: str, href: str) -> tuple[str, str]:
    path, _, frag = href.partition("#")
    full = posixpath.normpath(posixpath.join(posixpath.dirname(base), unquote(path))) if path else base
    return full, unquote(frag)


def _toc(z: zipfile.ZipFile, nav: str | None, ncx: str | None) -> dict[tuple[str, str], str]:
    """(file, anchor) -> chapter title, from the EPUB 3 nav page or the EPUB 2 NCX."""
    out: dict[tuple[str, str], str] = {}
    if nav:
        try:
            root = ET.fromstring(z.read(nav))
            for el in root.iter():
                if _local(el.tag) == "nav" and any(
                        _local(k) == "type" and "toc" in v for k, v in el.attrib.items()):
                    for link in el.iter():
                        if _local(link.tag) == "a" and link.get("href"):
                            title = " ".join("".join(link.itertext()).split())
                            out.setdefault(_resolve(nav, link.get("href")), title)
        except (ET.ParseError, KeyError):
            pass
    if not out and ncx:
        try:
            for point in ET.fromstring(z.read(ncx)).iter():
                if _local(point.tag) != "navPoint":
                    continue
                title = src = ""
                for child in point:
                    if _local(child.tag) == "navLabel":
                        title = " ".join("".join(child.itertext()).split())
                    elif _local(child.tag) == "content":
                        src = child.get("src", "")
                if src:
                    out.setdefault(_resolve(ncx, src), title)
        except (ET.ParseError, KeyError):
            pass
    return out


_ABBREV = re.compile(r"(?:\b(?:Mr|Mrs|Ms|Dr|Prof|St|Sr|Jr|Mt|vs|etc|e\.g|i\.e|Rev|Col|Gen|Capt|Lt|No)|\b[A-Z])\.$")
_SENT_END = re.compile(r"""(?<=[.!?…])["”’')\]]*\s+(?=["“‘'(\[]?[A-Z0-9])""")


def split_sentences(paragraph: str) -> list[str]:
    parts, start = [], 0
    for m in _SENT_END.finditer(paragraph):
        piece = paragraph[start:m.end()].rstrip()
        if _ABBREV.search(piece):
            continue
        parts.append(piece)
        start = m.end()
    parts.append(paragraph[start:].strip())
    out = []
    for s in filter(None, parts):
        words = s.split()
        while len(words) > 70:  # a very long sentence: break at punctuation
            cut = next((i + 1 for i in range(65, 30, -1) if words[i][-1] in ",;:—"), 60)
            out.append(" ".join(words[:cut]))
            words = words[cut:]
        out.append(" ".join(words))
    return out


def parse_epub(data: bytes) -> dict:
    """{'title', 'author', 'chapters': [{'title', 'sentences': [[text, new_paragraph], ...]}], 'skipped'}"""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        if sum(i.file_size for i in z.infolist()
               if i.filename.lower().endswith((".html", ".xhtml", ".htm", ".opf", ".ncx", ".xml"))) > _MAX_UNZIPPED_BYTES:
            raise ValueError("This book is too large.")
        names = set(z.namelist())
        if "META-INF/encryption.xml" in names:
            enc = z.read("META-INF/encryption.xml").decode("utf-8", "ignore")
            if re.search(r"\.x?html?\b", enc, re.I):
                raise ValueError("This EPUB is DRM protected, so its text can't be read.")
        opf_path = next(e.get("full-path") for e in ET.fromstring(z.read("META-INF/container.xml")).iter()
                        if _local(e.tag) == "rootfile")
        opf = ET.fromstring(z.read(opf_path))
    except ValueError:
        raise
    except Exception:
        raise ValueError("I couldn't open this file as an EPUB.") from None

    title = author = ""
    items, spine, ncx_id = {}, [], None
    for el in opf.iter():
        tag = _local(el.tag)
        if tag == "title" and not title:
            title = (el.text or "").strip()
        elif tag == "creator" and not author:
            author = (el.text or "").strip()
        elif tag == "item":
            items[el.get("id")] = (_resolve(opf_path, el.get("href", ""))[0],
                                   el.get("properties") or "", el.get("media-type") or "")
        elif tag == "spine":
            ncx_id = el.get("toc")
        elif tag == "itemref" and el.get("linear") != "no":
            spine.append(el.get("idref"))
    nav = next((p for p, props, _ in items.values() if "nav" in props.split()), None)
    ncx = items[ncx_id][0] if ncx_id in items else next(
        (p for p, _, mt in items.values() if mt == "application/x-dtbncx+xml"), None)
    toc = _toc(z, nav, ncx)

    raw: list[dict] = []

    def new_chapter(name: str):
        raw.append({"title": name, "paragraphs": []})

    for idref in spine:
        if idref not in items or items[idref][0] not in names or items[idref][0] == nav:
            continue
        path = items[idref][0]
        page = _Page()
        page.feed(z.read(path).decode("utf-8", "replace"))
        page.close()
        page.flush()
        if (path, "") in toc:
            new_chapter(toc[(path, "")])
        elif not toc:
            new_chapter(next((e[1] for e in page.events if e[0] == "text" and e[2]), ""))
        for ev in page.events:
            if ev[0] == "anchor":
                if (path, ev[1]) in toc:
                    new_chapter(toc[(path, ev[1])])
            elif not ev[2]:  # headings are shown as the chapter title, not read
                if not raw:
                    new_chapter("")
                raw[-1]["paragraphs"].append(ev[1])

    chapters, skipped, chars = [], [], 0
    for ch in raw:
        words = sum(len(p.split()) for p in ch["paragraphs"])
        if not words:
            continue
        if words < _MIN_CHAPTER_WORDS or _SKIP_TITLE.match(ch["title"]):
            skipped.append(ch["title"] or "(untitled)")
            continue
        sentences = [[s, i == 0] for p in ch["paragraphs"] for i, s in enumerate(split_sentences(p))]
        chars += sum(len(s) for s, _ in sentences)
        chapters.append({"title": ch["title"][:120] or f"Section {len(chapters) + 1}", "sentences": sentences})
    if not chapters:
        raise ValueError("I found no readable text in this book (scanned-image books don't work).")
    if chars > _MAX_TEXT_CHARS:
        raise ValueError("This book is too long. Split it into parts and upload one part.")
    return {"title": title or "Untitled", "author": author, "chapters": chapters, "skipped": skipped}


# ---- cutting passages ----------------------------------------------------------------------
def take(sentences: list, pos: int, target: int) -> int:
    """End index of the passage starting at pos: whole sentences, about `target` words."""
    total, end = 0, pos
    while end < len(sentences):
        n = len(sentences[end][0].split())
        if total and total + n > target and total + n - target > target - total:
            break
        total += n
        end += 1
    if sum(len(s.split()) for s, _ in sentences[end:]) < target * 0.4:
        end = len(sentences)  # don't leave a tiny tail for another day
    return end


def count_parts(sentences: list, pos: int, target: int) -> int:
    n = 0
    while pos < len(sentences):
        pos, n = take(sentences, pos, target), n + 1
    return n


def next_passage(book: dict) -> dict | None:
    ci, pos, target = book["chapter"], book["pos"], book["words"]
    if ci >= len(book["chapters"]):
        return None
    sentences = book["chapters"][ci]["sentences"]
    end = take(sentences, pos, target)
    paragraphs: list[str] = []
    for text, new in sentences[pos:end]:
        if new or not paragraphs:
            paragraphs.append(text)
        else:
            paragraphs[-1] += " " + text
    part = book["part"] + 1
    done = end >= len(sentences)
    return {"paragraphs": paragraphs, "chapter_title": book["chapters"][ci]["title"], "day": book["day"] + 1,
            "part": part, "parts": part + count_parts(sentences, end, target),
            "after": {"chapter": ci + 1 if done else ci, "pos": 0 if done else end,
                      "part": 0 if done else part, "day": book["day"] + 1}}


# ---- drawing -------------------------------------------------------------------------------
def _font(style: str, size: int):
    name = {"regular": "DejaVuSerif.ttf", "bold": "DejaVuSerif-Bold.ttf", "italic": "DejaVuSerif-Italic.ttf"}[style]
    path = _ASSETS / "fonts" / name
    if not path.exists():
        path = _ASSETS / "fonts" / "DejaVuSerif.ttf"
    return ImageFont.truetype(str(path), size)


def _wrap(draw, text: str, font, width: int) -> list[str]:
    lines, cur = [], ""
    for word in text.split():
        trial = f"{cur} {word}".strip()
        if cur and draw.textlength(trial, font=font) > width:
            lines.append(cur)
            cur = word
        else:
            cur = trial
        while draw.textlength(cur, font=font) > width and len(cur) > 1:
            cut = len(cur) - 1
            while cut > 1 and draw.textlength(cur[:cut], font=font) > width:
                cut -= 1
            lines.append(cur[:cut])
            cur = cur[cut:]
    if cur:
        lines.append(cur)
    return lines


def render(book: dict, p: dict) -> bytes:
    W, M = 1080, 90
    probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    head = [(line, _font("bold", 46), "#3b2a1a", 64)
            for line in _wrap(probe, book["title"].upper(), _font("bold", 46), W - 2 * M)[:3]]
    sub = "  ·  ".join(x for x in (book["author"], p["chapter_title"]) if x)
    head += [(line, _font("italic", 30), "#8a6d4b", 46)
             for line in _wrap(probe, sub, _font("italic", 30), W - 2 * M)[:2]]
    body_font = _font("regular", 34)
    body: list[tuple[str, int]] = []
    for para in p["paragraphs"]:
        body += [(line, 50) for line in _wrap(probe, para, body_font, W - 2 * M)]
        body.append(("", 18))

    top = 70 + sum(h for *_, h in head) + 60
    height = max(1350, top + sum(h for _, h in body) + 150)
    img = Image.new("RGB", (W, height), "#f7f1e3")
    d = ImageDraw.Draw(img)
    y = 70
    for line, font, colour, step in head:
        d.text((W / 2, y), line, font=font, fill=colour, anchor="ma")
        y += step
    d.line((M, y + 20, W - M, y + 20), fill="#c9b694", width=2)
    y = top
    words, done = hard_words.pick(p["paragraphs"]), set()
    for line, step in body:
        d.text((M, y), line, font=body_font, fill="#222222")
        for start, end in hard_words.spans(line, words, done):       # C1/C2 words
            x0 = M + d.textlength(line[:start], font=body_font)
            x1 = M + d.textlength(line[:end], font=body_font)
            d.line((x0, y + 41, x1, y + 41), fill="#a4552d", width=3)
        y += step

    d.line((M, height - 115, W - M, height - 115), fill="#c9b694", width=2)
    foot = _font("regular", 26)
    link = os.environ.get("BOOK_LINK", "").strip() or "t.me/booksdiscuss"
    text = f"{link}  ·  Day {p['day']}  ·  Read aloud, then reply /rnr"
    logo = None
    try:
        with Image.open(_ASSETS / "telegram_logo.png") as im:
            logo = im.convert("RGBA")
        logo.thumbnail((34, 34))
    except OSError:
        pass
    extra = logo.width + 12 if logo else 0
    x = (W - d.textlength(text, font=foot) - extra) / 2
    if logo:
        img.paste(logo, (int(x), height - 75 - logo.height // 2), logo)
    d.text((x + extra, height - 75), text, font=foot, fill="#8a6d4b", anchor="lm")
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def _word_link(word: str, bot_username: str) -> str:
    """Opens the bot with the word; Cambridge if Telegram can't carry it in a start link."""
    if bot_username and re.fullmatch(r"[A-Za-z-]{1,60}", word):
        return f"https://t.me/{bot_username}?start=def_{word}"
    return f"https://dictionary.cambridge.org/dictionary/english/{quote(word)}"


def caption(book: dict, p: dict, bot_username: str = "") -> str:
    text = (f"Read and record activity\nDay {p['day']}\n\n"
            f"Book 📖 - {html.escape(book['title'][:200])}\n\n"
            "Note: Be calm, take right pauses, pronounce words clearly.\n\n"
            "𝗠𝗮𝗻𝘁𝗮𝗶𝗻 𝘁𝗵𝗲 𝘀𝘁𝗿𝗲𝗮𝗸, 𝗱𝗼 𝗶𝘁 𝗿𝗲𝗴𝘂𝗹𝗮𝗿𝗹𝘆.\nAnd see the results after 200 days.")
    words = hard_words.pick(p["paragraphs"])
    if words:  # each link opens the bot, which sends the meaning and the pronunciation
        links = " · ".join(f'<a href="{_word_link(base, bot_username)}">{base}</a>'
                           for base in words.values())
        text += f"\n\n🔎 Underlined words (tap for meaning and pronunciation):\n{links}"
    return text


# ---- storage -------------------------------------------------------------------------------
def _books():
    return dbmod._coll("book_library")


def _posts():
    return dbmod._coll("book_posts")


def _meta():
    return dbmod._coll("book_meta")


def _last_day() -> int:
    """Number of the last "Day N" posted. It carries on from one book to the next."""
    row = _meta().find_one({"_id": "day"})
    if row:
        return int(row["value"])
    raw = os.environ.get("BOOK_START_DAY", "").strip()
    return (int(raw) if raw.isdecimal() and int(raw) > 0 else 168) - 1


def _set_meta(key: str, value: int) -> None:
    _meta().update_one({"_id": key}, {"$set": {"value": value}}, upsert=True)


def _current() -> dict | None:
    book = _books().find_one({"status": {"$in": ["active", "paused"]}})
    if book:
        book["day"] = _last_day()
    return book


def _set(book_id: str, **fields) -> None:
    _books().update_one({"_id": book_id}, {"$set": fields})


# ---- posting -------------------------------------------------------------------------------
async def _send_passage(bot, chat_id, book: dict, p: dict):
    png = await asyncio.to_thread(render, book, p)
    return await bot.send_photo(chat_id, png, caption=caption(book, p, bot.username), parse_mode="HTML")


async def _pin(bot, message_id: int) -> None:
    """Pin today's passage and unpin yesterday's. A failure here never re-sends the post."""
    old = await asyncio.to_thread(_meta().find_one, {"_id": "pin"})
    try:
        await bot.pin_chat_message(_chat_id(), message_id, disable_notification=True)
    except Exception:
        logger.exception("Could not pin the daily passage")
        await _tell_admins(bot, "📌 I posted today's passage but couldn't pin it. "
                                "Please give me the 'Pin messages' permission in the group.")
        return
    await asyncio.to_thread(_set_meta, "pin", message_id)
    if old:
        try:
            await bot.unpin_chat_message(_chat_id(), old["value"])
        except Exception:
            logger.info("Could not unpin the previous passage")


async def _tell_admins(bot, text: str) -> None:
    for uid in app_state.parse_admin_user_ids():
        try:
            await bot.send_message(uid, text)
        except Exception:
            logger.info("Could not message bot admin %s", uid)


async def post_today(bot) -> str:
    """Post today's passage once. Returns a short result for /booknow."""
    async with _lock:
        book = await asyncio.to_thread(_current)
        if not book or book["status"] != "active":
            return "No active book."
        p = next_passage(book)
        if p is None:
            return "The book is already finished."
        claim = f"{_now().date().isoformat()}:{book['_id']}"
        try:
            await asyncio.to_thread(_posts().insert_one, {"_id": claim})
        except DuplicateKeyError:
            return "Today's passage was already posted."
        try:
            sent = await _send_passage(bot, _chat_id(), book, p)
        except Exception:
            await asyncio.to_thread(_posts().delete_one, {"_id": claim})  # retry later, nothing is skipped
            raise
        await asyncio.to_thread(_set, book["_id"], **p["after"])
        await asyncio.to_thread(_set_meta, "day", p["day"])
        await _pin(bot, sent.message_id)
        if p["after"]["chapter"] >= len(book["chapters"]):
            await asyncio.to_thread(_set, book["_id"], status="finished")
            try:
                await bot.send_message(_chat_id(), f"🎉 We finished {book['title']}! Well read, everyone.")
            except Exception:
                logger.exception("Could not post the finished message")
            await _tell_admins(bot, f"📚 {book['title']} is finished. Send me the next EPUB and reply /addbook when ready.")
        return "Posted."


async def daily_book_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """At the daily time, then every 10 minutes for a few hours to catch up."""
    now = _now()
    start = _todays_slot(now)
    if not start <= now < start + timedelta(hours=_CATCH_UP_HOURS):
        return
    try:
        book = await asyncio.to_thread(_current)
        if book and book.get("first_day", "") <= now.date().isoformat():
            await post_today(context.bot)
    except Exception:
        logger.exception("Could not post the daily book passage")


# ---- tomorrow's words, sent to the bot admins the day before -----------------------------
def _preview_time() -> dt_time:
    try:
        hh, mm = (int(x) for x in os.environ.get("BOOK_PREVIEW_AT", "16:00").split(":"))
        return dt_time(hour=hh, minute=mm, tzinfo=_tz())
    except Exception:
        logger.warning("Bad BOOK_PREVIEW_AT, using 16:00")
        return dt_time(hour=16, tzinfo=_tz())


async def word_report() -> str:
    """The next passage's words, and what the dictionary has for each."""
    book = await asyncio.to_thread(_current)
    if not book or book["status"] != "active":
        return "No active book."
    p = next_passage(book)
    if p is None:
        return "The book is already finished."
    words = list(hard_words.pick(p["paragraphs"]).values())
    if not words:
        return f"Day {p['day']} has no underlined words."
    rows = []
    for word in words:
        status, data = await vocab._api("/lookup", word=word)
        entry = data.get("word")
        if status == 200 and data.get("ok") and isinstance(entry, dict):
            audio = entry.get("audio") if isinstance(entry.get("audio"), dict) else {}
            have = [label for key, label in (("uk", "UK"), ("us", "US"))
                    if str(audio.get(key) or "").startswith("http")]
            missing = [label for label in ("UK", "US") if label not in have]
            if not missing:
                rows.append(f"✅ {word}: meaning, UK and US audio")
            elif have:
                rows.append(f"⚠️ {word}: meaning, no {missing[0]} audio")
            else:
                rows.append(f"🔇 {word}: meaning, no audio")
        elif status == 404:
            rows.append(f"❌ {word}: not in the dictionary (add meaning and audio)")
        else:
            rows.append(f"❓ {word}: couldn't check, try /bookcheck later")
    return f"📝 Words for the next post (Day {p['day']}):\n\n" + "\n".join(rows)


async def word_preview_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        report = await word_report()
        if report != "No active book.":
            await _tell_admins(context.bot, report)
    except Exception:
        logger.exception("Could not send tomorrow's words")


# ---- upload --------------------------------------------------------------------------------
def _is_admin(update: Update) -> bool:
    return bool(update.effective_user) and update.effective_user.id in app_state.parse_admin_user_ids()


def _chapter_list(book: dict) -> str:
    rows = [f"{i + 1}. {c['title'][:60]}" for i, c in enumerate(book["chapters"])]
    text = "\n".join(rows[:50])
    return text + (f"\n+{len(rows) - 50} more" if len(rows) > 50 else "")


def _is_epub(doc) -> bool:
    return bool(doc) and (doc.file_name or "").lower().endswith(".epub")


async def on_epub(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A bot admin sent an EPUB in private: nothing is read without /addbook, and it is never relayed."""
    msg = update.message
    doc = msg.document if msg else None
    if not _is_admin(update) or not _is_epub(doc):
        return
    words = (msg.caption or "").split()
    if words and words[0].split("@")[0].lower() == "/addbook":
        await _load_book(update, context, doc)
    else:
        await msg.reply_text("To add this book, reply to the file with /addbook.")
    raise ApplicationHandlerStop  # keeps the file out of the admin DM relay


async def cmd_addbook(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/addbook as a reply to an EPUB."""
    msg, chat = update.message, update.effective_chat
    if not msg or not chat:
        return
    if not _is_admin(update):
        await msg.reply_text("Only bot admins can use this.")
        return
    doc = msg.reply_to_message.document if msg.reply_to_message else None
    if chat.type != "private" or not _is_epub(doc):
        await msg.reply_text("In a private chat with me, send the .epub file, then reply to it with /addbook.")
        return
    await _load_book(update, context, doc)


async def _load_book(update: Update, context: ContextTypes.DEFAULT_TYPE, doc) -> None:
    msg = update.message
    try:
        if (doc.file_size or 0) > _MAX_EPUB_BYTES:
            await msg.reply_text("This file is over 20 MB, which Telegram does not let bots download.")
        else:
            await msg.reply_text("Reading the book…")
            tg_file = await context.bot.get_file(doc.file_id)
            data = bytes(await tg_file.download_as_bytearray())
            parsed = await asyncio.to_thread(parse_epub, data)
            skipped = parsed.pop("skipped")
            book = {"_id": uuid.uuid4().hex[:12], "status": "pending", "chapter": 0, "pos": 0, "part": 0,
                    "day": await asyncio.to_thread(_last_day), "words": _default_words(), **parsed}
            await asyncio.to_thread(_books().delete_many, {"status": "pending"})
            await asyncio.to_thread(_books().insert_one, book)
            await _send_passage(context.bot, msg.chat_id, book, next_passage(book))
            total = sum(len(s.split()) for c in book["chapters"] for s, _ in c["sentences"])
            text = (f"Preview of Day 1 is above.\n{book['title']}: about {total:,} words, "
                    f"roughly {max(1, round(total / book['words']))} days.\n\nChapters:\n{_chapter_list(book)}")
            if skipped:
                text += f"\n\nLeft out ({len(skipped)}): " + ", ".join(skipped[:8])[:300]
            if await asyncio.to_thread(_current):
                text += "\n\n⚠️ Starting this replaces the book that is running now."
            keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("▶️ Start", callback_data=f"book:start:{book['_id']}"),
                InlineKeyboardButton("✖️ Cancel", callback_data=f"book:cancel:{book['_id']}")]])
            await msg.reply_text(text[:4000], reply_markup=keyboard)
    except ValueError as exc:
        await msg.reply_text(str(exc))
    except Exception:
        logger.exception("Book upload failed")
        await msg.reply_text("Something went wrong while reading this book. Check the logs.")


async def on_book_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not _is_admin(update):
        await query.answer("Bot admins only.")
        return
    await query.answer()
    _, action, book_id = query.data.split(":", 2)
    async with _lock:
        book = await asyncio.to_thread(_books().find_one, {"_id": book_id, "status": "pending"})
        if not book:
            await query.edit_message_text("This upload has expired. Reply /addbook to the EPUB again.")
            return
        if action == "cancel":
            await asyncio.to_thread(_books().delete_one, {"_id": book_id})
            await query.edit_message_text("Cancelled.")
            return
        now = _now()
        first = now.date() if now < _todays_slot(now) else now.date() + timedelta(days=1)
        await asyncio.to_thread(_books().update_many, {"status": {"$in": ["active", "paused"]}},
                                {"$set": {"status": "stopped"}})
        await asyncio.to_thread(_set, book_id, status="active", first_day=first.isoformat())
    await query.edit_message_text(
        f"✅ {book['title']} is set. First post: {first.strftime('%d %b')} at {_daily_time().strftime('%H:%M')}.\n"
        "/booknow posts it right away. /bookfrom N starts from another chapter.")


# ---- commands ------------------------------------------------------------------------------
async def cmd_book(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat = update.message, update.effective_chat
    if not msg or not chat:
        return
    if not _is_admin(update):
        await msg.reply_text("Only bot admins can use this.")
        return
    if chat.type != "private":
        await msg.reply_text("Send this to me in a private chat.")
        return
    cmd = msg.text.split()[0].lstrip("/").split("@")[0].lower()
    arg = context.args[0] if context.args else ""
    if cmd == "booknow":
        try:
            await msg.reply_text(await post_today(context.bot))
        except Exception as exc:
            logger.exception("/booknow failed")
            await msg.reply_text(f"Could not post: {exc}")
        return
    if cmd == "bookcheck":
        await msg.reply_text(await word_report())
        return
    async with _lock:
        if cmd == "bookday":
            if not (arg.isdecimal() and 1 <= int(arg) <= 100000):
                await msg.reply_text("Usage: /bookday 167")
                return
            await asyncio.to_thread(_set_meta, "day", int(arg) - 1)
            await msg.reply_text(f"The next post will be Day {int(arg)}.")
            return
        book = await asyncio.to_thread(_current)
        if not book:
            await msg.reply_text("No book is running. Send me an .epub file and reply to it with /addbook.")
            return
        total = len(book["chapters"])
        if cmd == "bookpreview":
            p = next_passage(book)
            await _send_passage(context.bot, chat.id, book, p)
            return
        if cmd == "booknext":
            p = next_passage(book)
            after = {**p["after"], "day": book["day"]}  # nothing was posted, so the day number stays
            if after["chapter"] >= total:
                await msg.reply_text("This is the last passage. Use /bookstop to end the book.")
                return
            await asyncio.to_thread(_set, book["_id"], **after)
            book.update(after)
            await _send_passage(context.bot, chat.id, book, next_passage(book))
            await msg.reply_text("Moved ahead. This is now the next post. /booknext again to move further.")
            return
        if cmd == "bookfrom":
            if not (arg.isdecimal() and 1 <= int(arg) <= total):
                await msg.reply_text(f"Usage: /bookfrom 1-{total}\n\n{_chapter_list(book)}"[:4000])
                return
            await asyncio.to_thread(_set, book["_id"], chapter=int(arg) - 1, pos=0, part=0)
            reply = f"Next post starts at: {book['chapters'][int(arg) - 1]['title']}"
        elif cmd == "bookskip":
            if book["chapter"] + 1 >= total:
                await msg.reply_text("This is the last chapter. Use /bookstop to end the book.")
                return
            await asyncio.to_thread(_set, book["_id"], chapter=book["chapter"] + 1, pos=0, part=0)
            reply = f"Skipped. Next post starts at: {book['chapters'][book['chapter'] + 1]['title']}"
        elif cmd == "bookwords":
            if not (arg.isdecimal() and 100 <= int(arg) <= 350):
                await msg.reply_text("Usage: /bookwords 100-350")
                return
            await asyncio.to_thread(_set, book["_id"], words=int(arg))
            reply = f"About {int(arg)} words a day from the next post."
        elif cmd in ("bookpause", "bookresume"):
            status = "paused" if cmd == "bookpause" else "active"
            await asyncio.to_thread(_set, book["_id"], status=status)
            reply = f"{book['title']} is {status}."
        elif cmd == "bookstop":
            await asyncio.to_thread(_set, book["_id"], status="stopped")
            reply = f"Stopped {book['title']}."
        else:  # bookstatus
            reply = (f"📚 {book['title']} ({book['status']})\nNext post: Day {book['day'] + 1}\n"
                     f"Next: chapter {book['chapter'] + 1} of {total}, {book['chapters'][book['chapter']]['title']}\n"
                     f"Words a day: {book['words']}\nPosts at {_daily_time().strftime('%H:%M')} to {_chat_id()}\n\n"
                     f"{_chapter_list(book)}")
        await msg.reply_text(reply[:4000])


_COMMANDS = {
    "bookstatus": ("/bookstatus", "Current book and chapter numbers."),
    "bookfrom": ("/bookfrom N", "Continue from chapter N."),
    "bookskip": ("/bookskip", "Skip the rest of the current chapter."),
    "bookcheck": ("/bookcheck", "Check the next post's words in the dictionary."),
    "bookpreview": ("/bookpreview", "See the next passage."),
    "booknext": ("/booknext", "Move ahead one passage and see it."),
    "booknow": ("/booknow", "Post today's passage now."),
    "bookday": ("/bookday N", "Number the next post Day N."),
    "bookwords": ("/bookwords 100-350", "Set words per day."),
    "bookpause": ("/bookpause", "Pause the daily passage."),
    "bookresume": ("/bookresume", "Resume the daily passage."),
    "bookstop": ("/bookstop", "End the current book."),
}


# ---- reminder under the daily post ---------------------------------------------------------
_REMINDER_SECONDS = 30


async def _delete_reminder(context) -> None:
    chat_id, message_id = context.job.data
    try:
        await context.bot.delete_message(chat_id, message_id)
    except Exception:
        logger.debug("Could not delete the /rnr reminder %s", message_id)


async def on_audio_reply(update, context) -> None:
    """Someone answered a daily passage with audio: ask them to save it with /rnr."""
    msg = update.message
    if not msg or not msg.from_user or msg.from_user.is_bot or getattr(msg, "forward_origin", None):
        return
    post = msg.reply_to_message
    if (not post or not post.from_user or post.from_user.id != context.bot.id
            or not (post.caption or "").startswith("Read and record activity")):
        return
    try:
        sent = await msg.reply_text(
            f"🎙 {msg.from_user.first_name[:40]}, reply to your audio with /rnr. "
            "It will be saved so you can get it any time, and your streak stays alive.")
    except Exception:
        logger.exception("Could not send the /rnr reminder")
        return
    if context.job_queue is not None:
        context.job_queue.run_once(_delete_reminder, _REMINDER_SECONDS, data=(sent.chat_id, sent.message_id))


def register(application, help_commands: dict | None = None) -> None:
    # Group -2: runs before the DM gate and the admin relay.
    application.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE & filters.Document.ALL, on_epub), group=-2)
    application.add_handler(MessageHandler(
        filters.ChatType.GROUPS & filters.UpdateType.MESSAGE & filters.REPLY
        & (filters.VOICE | filters.AUDIO), on_audio_reply), group=23)
    application.add_handler(CommandHandler("addbook", cmd_addbook))
    if help_commands is not None:
        help_commands.setdefault("addbook", ("botadmin", "/addbook (reply to an .epub)", "Add a book for the daily passage. DM only.", "Bot admin"))
    for name, (usage, about) in _COMMANDS.items():
        application.add_handler(CommandHandler(name, cmd_book))
        if help_commands is not None:
            help_commands.setdefault(name, ("botadmin", usage, about, "Bot admin"))
    application.add_handler(CallbackQueryHandler(on_book_button, pattern=r"^book:"))
    jq = application.job_queue
    if jq is not None:
        jq.run_daily(daily_book_job, time=_daily_time(), name="daily_book")
        jq.run_repeating(daily_book_job, interval=600, first=120, name="daily_book_catchup")
        jq.run_daily(word_preview_job, time=_preview_time(), name="book_word_preview")
        logger.info("Daily book passage scheduled at %s", _daily_time())
