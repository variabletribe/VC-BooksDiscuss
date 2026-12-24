"""
Read & Record milestones: congratulate a member on their 50th, 100th, 150th, 200th and 300th day.

A "day" is any date with at least one recording (they need not be in a row). Each milestone is
celebrated once per member per group. Bot admins can preview one with /testmilestone 200
in a private chat.
"""
from __future__ import annotations

import asyncio
import html
import logging

from pymongo.errors import DuplicateKeyError
from telegram import Update
from telegram.ext import CommandHandler, ContextTypes

import certificates
import db as dbmod
import realnames
import state as app_state

logger = logging.getLogger(__name__)

GOAL = 200
MILESTONES = (50, 100, 150, 200, 300)

_MESSAGES = {
    50: ("🏅 <b>50 days. Congratulations, {name}!</b>\n\n"
         "Your dedication shows, and so does the curiosity that brings you back to the page.\n\n"
         "Keep going: <b>150 more days</b> to 200."),
    100: ("🏅 <b>100 days. Excellent work, {name}!</b>\n\n"
          "This is real dedication, fed by a curious mind. You are halfway there.\n\n"
          "Keep going: <b>100 more days</b> to 200."),
    150: ("🏅 <b>150 days. Outstanding, {name}!</b>\n\n"
          "Very few sustain such dedication and curiosity for this long.\n\n"
          "Just <b>50 more days</b> to 200."),
    200: ("🏆 <b>200 DAYS. Platinum, {name}!</b>\n\n"
          "Two hundred days of dedication and curiosity, built one recording at a time.\n\n"
          "<b>Now see the change in yourself.</b>\n"
          "Send /myrnr to me in a private chat, play your very first recording{since}, then "
          "today's. Listen to your pauses, your pronunciation and your confidence. "
          "That difference is all yours.\n\n"
          "Next: <b>Diamond</b> at 300, just 100 more days.\n\n"
          "Everyone, a big round of applause for {name}! 👏👏👏"),
    300: ("💎 <b>300 DAYS. Diamond, {name}!</b>\n\n"
          "Three hundred days of practice and growth. This is our highest reading award.\n\n"
          "Send /myrnr to me in a private chat, play your very first recording{since}, then "
          "today's, and hear how far you have come.\n\n"
          "Everyone, a standing ovation for {name}! 👏👏👏"),
}


_DESIGN = {
    50: ("Certificate of Dedication", "Devoted Reader"),
    100: ("Certificate of Excellence", "Accomplished Reader"),
    150: ("Certificate of Distinction", "Distinguished Reader"),
    200: ("Platinum Certificate", "Master Reader"),
    300: ("Diamond Certificate", "Grand Master Reader"),
}


_WORDS = {
    50: ('For fifty days of reading aloud and recording yourself,',
         'you worked to speak clearly, pronounce well and read with feeling.',
         'While time slipped by for many, you spent yours growing.'),
    100: ('For one hundred days of recording your reading,',
         'you worked on your articulation, pronunciation and expression.',
         'In a distracted age, you chose your own growth.'),
    150: ('For one hundred and fifty days of recording your reading,',
         'you brought feeling to the words, not just your voice.',
         'Where others passed the time, you used it to grow.'),
    200: ('For two hundred days of recording your reading,',
         'you found a clearer voice and gave every line its feeling.',
         'In a busy world, you made time to grow.'),
    300: ('For three hundred days of recording your reading,',
         'you made a clear, expressive voice part of who you are.',
         'While the world hurried past, you kept on growing.'),
}


def certificate(name: str, days: int, when=None) -> bytes:
    heading, title = _DESIGN[days]
    return certificates.render("rnr", days, name, heading, title, list(_WORDS[days]), when)


def message(user_id: int, name: str, days: int, first_day: str = "") -> str:
    mention = f'<a href="tg://user?id={int(user_id)}">{html.escape(name[:60])}</a>'
    return _MESSAGES[days].format(name=mention, since=f" ({first_day})" if first_day else "")


async def _send(bot, chat_id: int, user_id: int, name: str, days: int, first_day: str) -> None:
    shown = await asyncio.to_thread(realnames.get, user_id, name)
    png = await asyncio.to_thread(certificate, shown, days)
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
        await msg.reply_text("Usage: /testmilestone 50, 100, 150, 200 or 300")
        return
    await _send(context.bot, chat.id, user.id, user.full_name, int(arg), "")


def register(application, help_commands: dict | None = None) -> None:
    application.add_handler(CommandHandler("testmilestone", cmd_testmilestone))
    if help_commands is not None:
        help_commands.setdefault("testmilestone", ("botadmin", "/testmilestone 50|100|150|200|300",
                                                   "Preview a milestone celebration. DM only.", "Bot admin"))
