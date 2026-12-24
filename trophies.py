"""
Voice chat trophies at 50, 100, 150 and 200 present days, and at 50, 100, 150 and 200 hours.

A present day is the bot's existing one (PRESENT_MIN_SECONDS in a call). Every 5 minutes the bot
looks for newly reached trophies and announces them in that group.

The first time it looks at a group, trophies members ALREADY hold are saved silently, so the
group isn't flooded. Members still see them with /trophies.

    /trophies                     sends your trophies in private (see awards.py)
    /testtrophy days|hours N      bot admins, private chat: preview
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
import state as app_state

logger = logging.getLogger(__name__)

LEVELS = (50, 100, 150, 200)
_METALS = {50: "Bronze", 100: "Silver", 150: "Gold", 200: "Diamond"}
_TITLES = {
    "days": {50: "Regular", 100: "Dedicated", 150: "Unstoppable", 200: "Legend"},
    "hours": {50: "Speaker", 100: "Orator", 150: "Voice Master", 200: "Voice Legend"},
}
_WHAT = {"days": "days in voice chats", "hours": "hours in voice chats"}
_lock = asyncio.Lock()


def reached(value: int) -> list[int]:
    return [n for n in LEVELS if value >= n]


def _totals(chat_id: int) -> dict[int, dict]:
    """user_id -> {'name', 'days', 'hours'}"""
    users: dict[int, dict] = {}
    for d in dbmod._coll("user_attendance").find({"chat_id": chat_id}):
        users[int(d["user_id"])] = {"name": str(d.get("display_name") or d["user_id"]),
                                    "days": int(d.get("present_days", 0)), "hours": 0}
    for row in dbmod.fetch_vc_stats(chat_id):
        user = users.setdefault(row.user_id, {"name": row.display_name, "days": 0, "hours": 0})
        user["hours"] = row.total_seconds // 3600
    return {uid: u for uid, u in users.items() if uid > 0}


_WORDS = {
    ('days', 50): ('For joining our voice chats on fifty days',
         'to practise speaking, listen closely and grow in confidence.',
         'While time slips by for many, you spent yours growing.'),
    ('days', 100): ('For joining our voice chats on one hundred days',
         'to express your ideas better and learn from other minds.',
         'In a distracted age, you chose your own growth.'),
    ('days', 150): ('For joining our voice chats on one hundred and fifty days',
         'to sharpen how you speak, listen and think.',
         'Where others passed the time, you used it to grow.'),
    ('days', 200): ('For joining our voice chats on two hundred days',
         'to become a clearer, braver and more thoughtful speaker.',
         'In a world busy wasting time, you were busy growing.'),
    ('hours', 50): ('For fifty hours in our voice chats,',
         'practising to speak clearly and share your thoughts.',
         'You gave your time to your own growth, and it was well spent.'),
    ('hours', 100): ('For one hundred hours in our voice chats,',
         'building your articulation, fluency and confidence.',
         'In a distracted age, you chose your own growth.'),
    ('hours', 150): ('For one hundred and fifty hours in our voice chats,',
         'learning to say what you think, clearly and with feeling.',
         'Where others passed the time, you used it to grow.'),
    ('hours', 200): ('For two hundred hours in our voice chats,',
         'growing as a speaker, a listener and a thinker.',
         'In a world busy wasting time, you were busy growing.'),
}


def image(name: str, kind: str, level: int, when=None) -> bytes:
    return certificates.render(kind, level, name, f"{_METALS[level]} Trophy", _TITLES[kind][level],
                               list(_WORDS[(kind, level)]), when)


def caption(user_id: int, name: str, kind: str, level: int) -> str:
    mention = f'<a href="tg://user?id={int(user_id)}">{html.escape(name[:60])}</a>'
    later = [n for n in LEVELS if n > level]
    tail = (f"Next milestone: <b>{later[0]} {kind}</b>." if later
            else "This is our highest trophy. A round of applause! 👏")
    return (f"🏆 <b>{_METALS[level]} Trophy unlocked!</b>\n\n"
            f"Congratulations {mention}! {level} {_WHAT[kind]} earns you the title "
            f"<b>{_TITLES[kind][level]}</b>.\n"
            f"Your dedication and curiosity set a fine example.\n\n{tail}")


def _claim(chat_id: int, user_id: int, kind: str, level: int) -> bool:
    try:
        dbmod._coll("vc_trophies").insert_one({"_id": f"{chat_id}:{user_id}:{kind}:{level}"})
        return True
    except DuplicateKeyError:
        return False


def _unclaim(chat_id: int, user_id: int, kind: str, level: int) -> None:
    dbmod._coll("vc_trophies").delete_one({"_id": f"{chat_id}:{user_id}:{kind}:{level}"})


def _find_new(chat_id: int) -> list[tuple]:
    """(user_id, name, kind, level) still to announce. Claims them as it goes."""
    marks = dbmod._coll("vc_trophy_chats")
    first_look = marks.find_one({"_id": chat_id}) is None
    out = []
    for uid, u in _totals(chat_id).items():
        for kind in ("days", "hours"):
            new = [n for n in reached(u[kind]) if _claim(chat_id, uid, kind, n)]
            if new and not first_look:
                out.append((uid, u["name"], kind, max(new)))  # only the highest
    if first_look:
        marks.insert_one({"_id": chat_id})
    return out


async def trophy_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    async with _lock:
        try:
            chats = await asyncio.to_thread(dbmod._coll("user_attendance").distinct, "chat_id")
        except Exception:
            logger.exception("Trophy check could not read the database")
            return
        for chat_id in chats:
            try:
                for uid, name, kind, level in await asyncio.to_thread(_find_new, chat_id):
                    try:
                        png = await asyncio.to_thread(image, name, kind, level)
                        await context.bot.send_photo(chat_id, png, caption=caption(uid, name, kind, level),
                                                     parse_mode="HTML")
                    except Exception:
                        await asyncio.to_thread(_unclaim, chat_id, uid, kind, level)  # try again later
                        logger.exception("Trophy post failed chat_id=%s user_id=%s", chat_id, uid)
                    await asyncio.sleep(1)
            except Exception:
                logger.exception("Trophy check failed chat_id=%s", chat_id)


async def cmd_testtrophy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat, user = update.message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if user.id not in app_state.parse_admin_user_ids() or chat.type != "private":
        await msg.reply_text("Only bot admins can use this, in a private chat.")
        return
    args = [a.lower() for a in context.args]
    if len(args) != 2 or args[0] not in _TITLES or args[1] not in {str(n) for n in LEVELS}:
        await msg.reply_text("Usage: /testtrophy days 50   or   /testtrophy hours 200")
        return
    kind, level = args[0], int(args[1])
    png = await asyncio.to_thread(image, user.full_name, kind, level)
    await context.bot.send_photo(chat.id, png, caption=caption(user.id, user.full_name, kind, level),
                                 parse_mode="HTML")


def register(application, help_commands: dict | None = None) -> None:
    application.add_handler(CommandHandler("testtrophy", cmd_testtrophy))
    if help_commands is not None:
        help_commands.setdefault("testtrophy", ("botadmin", "/testtrophy days|hours 50|100|150|200",
                                                "Preview a trophy. DM only.", "Bot admin"))
    if application.job_queue is not None:
        application.job_queue.run_repeating(trophy_job, interval=300, first=150, name="vc_trophies")
