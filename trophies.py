"""
Voice chat trophies at 50, 100, 150, 200 and 300 present days, and the same numbers of hours
(Bronze, Silver, Gold, Platinum, Diamond).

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
import realnames
import state as app_state

logger = logging.getLogger(__name__)

LEVELS = (50, 100, 150, 200, 300)
_FIRST_LEVELS = [50, 100, 150, 200]  # what groups seen before 300 was added already track
_METALS = {50: "Bronze", 100: "Silver", 150: "Gold", 200: "Platinum", 300: "Diamond"}
_TITLES = {
    "days": {50: "Regular", 100: "Dedicated", 150: "Unstoppable", 200: "Legend", 300: "Icon"},
    "hours": {50: "Speaker", 100: "Orator", 150: "Voice Master", 200: "Voice Legend", 300: "Grand Voice Legend"},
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
    ('days', 50): ('For fifty days of joining our voice chats,',
         'you practised speaking, listened well and gained confidence.',
         'While time slipped by for many, you spent yours growing.'),
    ('days', 100): ('For one hundred days of joining our voice chats,',
         'you expressed ideas better and learned from other minds.',
         'In a distracted age, you chose your own growth.'),
    ('days', 150): ('For one hundred and fifty days of joining our voice chats,',
         'you sharpened how you speak, listen and think.',
         'Where others passed the time, you used it to grow.'),
    ('days', 200): ('For two hundred days of joining our voice chats,',
         'you became a clearer, braver and more thoughtful speaker.',
         'In a busy world, you made time to grow.'),
    ('days', 300): ('For three hundred days of joining our voice chats,',
         'you grew into a confident speaker and a generous listener.',
         'Your growth is an example to everyone here.'),
    ('hours', 50): ('For fifty hours in our voice chats,',
         'you practised speaking clearly and sharing your thoughts.',
         'You gave your time to your own growth, and it was well spent.'),
    ('hours', 100): ('For one hundred hours in our voice chats,',
         'you built your articulation, fluency and confidence.',
         'In a distracted age, you chose your own growth.'),
    ('hours', 150): ('For one hundred and fifty hours in our voice chats,',
         'you learned to say what you think, clearly and with feeling.',
         'Where others passed the time, you used it to grow.'),
    ('hours', 200): ('For two hundred hours in our voice chats,',
         'you grew as a speaker, a listener and a thinker.',
         'In a busy world, you made time to grow.'),
    ('hours', 300): ('For three hundred hours in our voice chats,',
         'you turned time into fluency, confidence and wisdom.',
         'Few have invested in themselves so deeply.'),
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
    mark = marks.find_one({"_id": chat_id})
    first_look = mark is None
    # A level added later is saved silently for those already past it, like the first look was.
    silent = set() if first_look else set(LEVELS) - set(mark.get("levels", _FIRST_LEVELS))
    out = []
    for uid, u in _totals(chat_id).items():
        for kind in ("days", "hours"):
            new = [n for n in reached(u[kind]) if _claim(chat_id, uid, kind, n)]
            new = [n for n in new if n not in silent]
            if new and not first_look:
                out.append((uid, u["name"], kind, max(new)))  # only the highest
    marks.update_one({"_id": chat_id}, {"$set": {"levels": list(LEVELS)}}, upsert=True)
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
                        shown = await asyncio.to_thread(realnames.get, uid, name)
                        png = await asyncio.to_thread(image, shown, kind, level)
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
        await msg.reply_text("Usage: /testtrophy days 50   or   /testtrophy hours 300   (levels: 50, 100, 150, 200, 300)")
        return
    kind, level = args[0], int(args[1])
    shown = await asyncio.to_thread(realnames.get, user.id, user.full_name)
    png = await asyncio.to_thread(image, shown, kind, level)
    await context.bot.send_photo(chat.id, png, caption=caption(user.id, user.full_name, kind, level),
                                 parse_mode="HTML")


def register(application, help_commands: dict | None = None) -> None:
    application.add_handler(CommandHandler("testtrophy", cmd_testtrophy))
    if help_commands is not None:
        help_commands.setdefault("testtrophy", ("botadmin", "/testtrophy days|hours 50|100|150|200|300",
                                                "Preview a trophy. DM only.", "Bot admin"))
    if application.job_queue is not None:
        application.job_queue.run_repeating(trophy_job, interval=300, first=150, name="vc_trophies")
