"""
Read & Record milestones: congratulate a member on their 50th, 100th, 150th and 200th day.

A "day" is any date with at least one recording (they need not be in a row). Each milestone is
celebrated once per member per group. Bot admins can preview one with /testmilestone 200
in a private chat.
"""
from __future__ import annotations

import asyncio
import html
import io
import logging
import math
import random
import unicodedata

from PIL import Image, ImageDraw, ImageFont
from pymongo.errors import DuplicateKeyError
from telegram import Update
from telegram.ext import CommandHandler, ContextTypes

import books
import db as dbmod
import state as app_state

logger = logging.getLogger(__name__)

GOAL = 200
MILESTONES = (50, 100, 150, 200)

_MESSAGES = {
    50: ("🎉 <b>50 days! Congratulations, {name}!</b> 🎉\n\n"
         "Fifty days of showing up and reading aloud. The habit has taken root. 🌱\n\n"
         "Now keep going for <b>150 more days</b>. We are cheering for you! 💪"),
    100: ("🏅 <b>100 days! Brilliant, {name}!</b> 🏅\n\n"
          "A full century of Read and Record. You are halfway to 200. 🔥\n\n"
          "Do it for <b>100 more days</b>. Your best reading is still ahead! 🚀"),
    150: ("🌟 <b>150 days! Outstanding, {name}!</b> 🌟\n\n"
          "Very few people stay this long with anything. You did. 👏\n\n"
          "Just <b>50 more days</b> to 200. The finish line is in sight! 🏁"),
    200: ("🎊🏆✨ <b>200 DAYS! TAKE A BOW, {name}!</b> ✨🏆🎊\n\n"
          "Two hundred days of reading aloud. This is not luck. This is discipline, patience "
          "and courage, one recording at a time. 👑\n\n"
          "<b>Now see the change in yourself.</b> 🎧\n"
          "Send /myrnr to me in a private chat, play your very first recording{since}, then "
          "play today's. Listen to your pauses, your pronunciation, your confidence. "
          "That difference is all yours. ❤️\n\n"
          "Everyone, please give {name} a huge round of applause! 👏👏👏"),
}


def _printable(name: str) -> str:
    """The part of a name the certificate font can draw (emoji and some scripts can't be)."""
    text = unicodedata.normalize("NFKC", name)
    text = "".join(c for c in text if ord(c) < 0x530 and c.isprintable())
    return " ".join(text.split()) or "Our Reader"


def certificate(name: str, days: int) -> bytes:
    W, H = 1080, 1350
    grand = days >= GOAL
    bg, ink, accent = ("#1b1030", "#fff6da", "#ffcc33") if grand else ("#10233f", "#f7f1e3", "#d9b36c")
    img = Image.new("RGB", (W, H), bg)
    d = ImageDraw.Draw(img)

    def font(style, size):
        return books._font(style, size)

    def center(y, text, style, size, colour):
        f = font(style, size)
        while d.textlength(text, font=f) > W - 180 and size > 24:
            size -= 2
            f = font(style, size)
        d.text((W / 2, y), text, font=f, fill=colour, anchor="mm")

    if grand:  # confetti
        rng = random.Random(name)
        colours = ["#ffcc33", "#ff6b6b", "#4ecdc4", "#a78bfa", "#ffffff"]
        for _ in range(420):
            x, y, r = rng.randrange(W), rng.randrange(H), rng.randrange(3, 10)
            d.ellipse((x - r, y - r, x + r, y + r), fill=rng.choice(colours))
    d.rectangle((60, 60, W - 60, H - 60), fill=bg, outline=accent, width=6)
    d.rectangle((80, 80, W - 80, H - 80), outline=accent, width=2)

    count = 5 if grand else 3
    for i in range(count):  # drawn as shapes: the font has no star character
        cx = W / 2 + (i - (count - 1) / 2) * 90
        points = []
        for k in range(10):
            radius, angle = (34 if k % 2 == 0 else 14), math.radians(-90 + 36 * k)
            points.append((cx + radius * math.cos(angle), 190 + radius * math.sin(angle)))
        d.polygon(points, fill=accent)
    center(290, "LEGEND OF READ & RECORD" if grand else "CONGRATULATIONS", "bold", 56, ink)
    d.ellipse((W / 2 - 230, 370, W / 2 + 230, 830), outline=accent, width=10)
    d.ellipse((W / 2 - 205, 395, W / 2 + 205, 805), outline=accent, width=3)
    center(570, str(days), "bold", 190, accent)
    center(710, "DAYS", "bold", 50, ink)
    center(935, _printable(name), "bold", 72, ink)
    d.line((250, 995, W - 250, 995), fill=accent, width=3)
    center(1060, "has read aloud and recorded on", "italic", 36, ink)
    center(1110, f"{days} different days", "italic", 36, ink)
    center(1210, "See the change in yourself." if grand else f"{GOAL - days} more days to {GOAL}. Keep going!",
           "regular", 36, accent)
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def message(user_id: int, name: str, days: int, first_day: str = "") -> str:
    mention = f'<a href="tg://user?id={int(user_id)}">{html.escape(name[:60])}</a>'
    return _MESSAGES[days].format(name=mention, since=f" ({first_day})" if first_day else "")


async def _send(bot, chat_id: int, user_id: int, name: str, days: int, first_day: str) -> None:
    png = await asyncio.to_thread(certificate, name, days)
    await bot.send_photo(chat_id, png, caption=message(user_id, name, days, first_day), parse_mode="HTML")


def _record_days(chat_id: int, user_id: int) -> list[str]:
    docs = dbmod._rnr().find({"chat_id": chat_id, "user_id": user_id, "deleted": {"$ne": True}}, {"day": 1})
    return sorted({d["day"] for d in docs})


async def celebrate(bot, chat_id: int, user_id: int, name: str) -> None:
    """Call after a recording is saved. Never raises: /rnr must not fail because of this."""
    try:
        days = await asyncio.to_thread(_record_days, chat_id, user_id)
        n = len(days)
        if n not in MILESTONES:
            return
        coll = dbmod._coll("rnr_milestones")
        claim = f"{chat_id}:{user_id}:{n}"
        try:
            await asyncio.to_thread(coll.insert_one, {"_id": claim})
        except DuplicateKeyError:
            return
        try:
            first = "-".join(reversed(days[0].split("-")))  # DD-MM-YYYY
            await _send(bot, chat_id, user_id, name, n, first)
        except Exception:
            await asyncio.to_thread(coll.delete_one, {"_id": claim})
            raise
    except Exception:
        logger.exception("Milestone message failed chat_id=%s user_id=%s", chat_id, user_id)


async def cmd_testmilestone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat, user = update.message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if user.id not in app_state.parse_admin_user_ids() or chat.type != "private":
        await msg.reply_text("Only bot admins can use this, in a private chat.")
        return
    arg = context.args[0] if context.args else ""
    if arg not in {str(m) for m in MILESTONES}:
        await msg.reply_text("Usage: /testmilestone 50, 100, 150 or 200")
        return
    await _send(context.bot, chat.id, user.id, user.full_name, int(arg), "")


def register(application, help_commands: dict | None = None) -> None:
    application.add_handler(CommandHandler("testmilestone", cmd_testmilestone))
    if help_commands is not None:
        help_commands.setdefault("testmilestone", ("botadmin", "/testmilestone 50|100|150|200",
                                                   "Preview a milestone celebration. DM only.", "Bot admin"))
