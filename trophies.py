"""
Voice chat trophies at 50, 100, 150 and 200 present days, and at 50, 100, 150 and 200 hours.

A present day is the bot's existing one (PRESENT_MIN_SECONDS in a call). Every 5 minutes the bot
looks for newly reached trophies and announces them in that group.

The first time it looks at a group, trophies members ALREADY hold are saved silently, so the
group isn't flooded. Members still see them with /trophies.

    /trophies                     your trophies in this group
    /testtrophy days|hours N      bot admins, private chat: preview
"""
from __future__ import annotations

import asyncio
import html
import io
import logging

from PIL import Image, ImageDraw
from pymongo.errors import DuplicateKeyError
from telegram import Update
from telegram.ext import CommandHandler, ContextTypes

import books
import db as dbmod
import milestones
import state as app_state

logger = logging.getLogger(__name__)

LEVELS = (50, 100, 150, 200)
_METALS = {50: ("Bronze", "#cd7f32"), 100: ("Silver", "#d7dde4"),
           150: ("Gold", "#ffcc33"), 200: ("Diamond", "#8fe9ff")}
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


def image(name: str, kind: str, level: int) -> bytes:
    metal, colour = _METALS[level]
    W, H = 1080, 1350
    img = Image.new("RGB", (W, H), "#141824")
    d = ImageDraw.Draw(img)

    def center(y, text, style, size, fill):
        font = books._font(style, size)
        while d.textlength(text, font=font) > W - 160 and size > 24:
            size -= 2
            font = books._font(style, size)
        d.text((W / 2, y), text, font=font, fill=fill, anchor="mm")

    d.rectangle((50, 50, W - 50, H - 50), outline=colour, width=6)
    center(150, f"{metal.upper()} TROPHY", "bold", 68, colour)
    # handles, bowl, stem, base
    d.arc((250, 270, 450, 520), 80, 280, fill=colour, width=28)
    d.arc((630, 270, 830, 520), 260, 100, fill=colour, width=28)
    d.pieslice((330, 30, 750, 660), 0, 180, fill=colour)
    d.rectangle((330, 250, 750, 346), fill=colour)
    d.rectangle((310, 236, 770, 268), fill=colour)
    d.rectangle((505, 650, 575, 750), fill=colour)
    d.polygon([(430, 745), (650, 745), (690, 800), (390, 800)], fill=colour)
    d.rectangle((360, 800, 720, 865), fill=colour)
    center(430, str(level), "bold", 150, "#141824")
    center(545, kind.upper(), "bold", 44, "#141824")
    center(970, milestones._printable(name), "bold", 70, "#ffffff")
    center(1070, _TITLES[kind][level], "italic", 52, colour)
    center(1160, f"{level} {_WHAT[kind]}", "regular", 38, "#c9ced8")
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def caption(user_id: int, name: str, kind: str, level: int) -> str:
    mention = f'<a href="tg://user?id={int(user_id)}">{html.escape(name[:60])}</a>'
    later = [n for n in LEVELS if n > level]
    tail = (f"Next stop: <b>{later[0]} {kind}</b>. Keep showing up! 💪" if later
            else "The highest trophy there is. Take a bow! 👑👏👏👏")
    return (f"🏆 <b>{_METALS[level][0]} Trophy unlocked!</b>\n\n"
            f"Congratulations {mention}! {level} {_WHAT[kind]} earns you the title "
            f"<b>{_TITLES[kind][level]}</b>. 🎉\n\n{tail}")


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


async def cmd_trophies(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat, user = update.message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if chat.type not in ("group", "supergroup"):
        await msg.reply_text("Use /trophies in the group.")
        return
    u = (await asyncio.to_thread(_totals, chat.id)).get(user.id, {"days": 0, "hours": 0})
    lines = [f"🏆 Trophies of {user.full_name}"]
    for kind in ("days", "hours"):
        have = reached(u[kind])
        lines += ["", f"{u[kind]} {_WHAT[kind]}"]
        lines += [f"🏆 {_METALS[n][0]}: {_TITLES[kind][n]} ({n} {kind})" for n in have] or ["No trophy yet."]
        later = [n for n in LEVELS if n > u[kind]]
        if later:
            lines.append(f"Next: {later[0] - u[kind]} more {kind} to {_METALS[later[0]][0]}.")
    await msg.reply_text("\n".join(lines))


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
    application.add_handler(CommandHandler("trophies", cmd_trophies))
    application.add_handler(CommandHandler("testtrophy", cmd_testtrophy))
    if help_commands is not None:
        help_commands.setdefault("trophies", ("everyone", "/trophies", "Your voice chat trophies.", "Anyone"))
        help_commands.setdefault("testtrophy", ("botadmin", "/testtrophy days|hours 50|100|150|200",
                                                "Preview a trophy. DM only.", "Bot admin"))
    if application.job_queue is not None:
        application.job_queue.run_repeating(trophy_job, interval=300, first=150, name="vc_trophies")
