"""/trophies and /certificates: sends a member every image they have earned, in private."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, Forbidden
from telegram.ext import CommandHandler, ContextTypes

import db as dbmod
import milestones
import realnames
import state as app_state
import trophies

logger = logging.getLogger(__name__)

_COOLDOWN = 60
_last: dict[tuple[int, str], float] = {}
_main_chat = lambda: None


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _earned_on(chat_id: int, user_id: int, kind: str, level: int) -> datetime | None:
    """The date a voice chat trophy was reached, worked out from the call history."""
    query = {"chat_id": chat_id, "participants.user_id": user_id}
    sessions = sorted(dbmod._coll("vc_sessions").find(query), key=lambda s: _utc(s["ended_at"]))
    seconds, days = 0, set()
    for s in sessions:
        mine = sum(p["estimated_seconds"] for p in s["participants"] if p["user_id"] == user_id)
        seconds += mine
        if mine > dbmod.present_threshold_sec():
            days.add(_utc(s["ended_at"]).date())
        if (seconds if kind == "hours" else len(days)) >= (level * 3600 if kind == "hours" else level):
            return _utc(s["ended_at"])
    return None


def _trophy_list(chat_id: int, user) -> list[tuple]:
    totals = trophies._totals(chat_id).get(user.id, {"days": 0, "hours": 0})
    out = []
    for kind in ("days", "hours"):
        for level in trophies.reached(totals[kind]):
            out.append((kind, level, _earned_on(chat_id, user.id, kind, level)))
    return out


def _certificate_list(chat_id: int, user) -> list[tuple]:
    days = milestones._record_days(chat_id, user.id)
    return [(n, datetime.strptime(days[n - 1], "%Y-%m-%d").replace(tzinfo=timezone.utc))
            for n in milestones.MILESTONES if len(days) >= n]


def _progress(chat_id: int, user, what: str) -> str:
    if what == "certificates":
        n = len(milestones._record_days(chat_id, user.id))
        later = next((m for m in milestones.MILESTONES if m > n), None)
        return (f"You have {n} Read & Record days. "
                + (f"{later - n} more for your {later}-day certificate." if later else "You have them all."))
    totals = trophies._totals(chat_id).get(user.id, {"days": 0, "hours": 0})
    lines = []
    for kind in ("days", "hours"):
        later = next((m for m in trophies.LEVELS if m > totals[kind]), None)
        lines.append(f"{totals[kind]} {trophies._WHAT[kind]}"
                     + (f", {later - totals[kind]} more for the {later}-{kind[:-1]} trophy." if later else "."))
    return "\n".join(lines)


async def cmd_awards(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat, user = update.message, update.effective_chat, update.effective_user
    if not msg or not chat or not user or user.is_bot:
        return
    what = "certificates" if msg.text.split()[0].lower().startswith("/certificate") else "trophies"
    private = chat.type == "private"
    chat_id = _main_chat() if private else chat.id
    if chat_id is None:
        await msg.reply_text("No main group is configured yet.")
        return
    now = time.monotonic()
    if now - _last.get((user.id, what), -_COOLDOWN) < _COOLDOWN:
        await msg.reply_text("I just sent those. Please wait a minute.")
        return
    _last[(user.id, what)] = now
    try:
        items = await asyncio.to_thread(_trophy_list if what == "trophies" else _certificate_list, chat_id, user)
        summary = await asyncio.to_thread(_progress, chat_id, user, what)
        await context.bot.send_message(
            user.id, f"Your {what}: {len(items)}\n\n{summary}")
        name = await asyncio.to_thread(realnames.get, user.id, user.full_name)
        for item in items:
            if what == "trophies":
                kind, level, when = item
                png = await asyncio.to_thread(trophies.image, name, kind, level, when)
                title = f"{level} {trophies._WHAT[kind]}"
            else:
                level, when = item
                png = await asyncio.to_thread(milestones.certificate, name, level, when)
                title = f"{level} days of Read & Record"
            await context.bot.send_photo(user.id, png, caption=title)
            await asyncio.sleep(0.5)
    except (Forbidden, BadRequest):
        _last.pop((user.id, what), None)
        if private:
            logger.exception("Could not send awards to %s", user.id)
            return
        url = f"https://t.me/{context.bot.username}?start=awards"
        await msg.reply_text(
            f"Open a private chat with me and press Start, then send /{what} here again.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Open private chat", url=url)]]))
        return
    if not private:
        await msg.reply_text(f"I've sent your {what} to your private chat. 📩")


async def cmd_resetaudios(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Bot admins: give one member a fresh set of /myrnr audios."""
    msg, chat, user = update.message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if user.id not in app_state.parse_admin_user_ids() or chat.type != "private":
        await msg.reply_text("Only bot admins can use this, in a private chat.")
        return
    arg = context.args[0] if context.args else ""
    if not arg.isdecimal():
        await msg.reply_text("Usage: /resetaudios 123456789 (the member's id, shown in the log channel)")
        return
    result = await asyncio.to_thread(dbmod._coll("dm_usage").update_one, {"_id": int(arg)}, {"$set": {"audios": []}})
    if not result.matched_count:
        await msg.reply_text("That member hasn't used any audios, so there is nothing to reset.")
        return
    await msg.reply_text("Done. They can get audios again now.")
    try:
        await context.bot.send_message(int(arg), "Your audio limit has been reset. Send /myrnr to get more.")
    except (Forbidden, BadRequest):
        pass


def register(application, main_chat, help_commands: dict | None = None) -> None:
    global _main_chat
    _main_chat = main_chat
    application.add_handler(CommandHandler(["trophies", "certificates"], cmd_awards))
    application.add_handler(CommandHandler("resetaudios", cmd_resetaudios))
    if help_commands is not None:
        help_commands.setdefault("resetaudios", ("botadmin", "/resetaudios <member id>",
                                                 "Give a member more /myrnr audios today. DM only.", "Bot admin"))
    if help_commands is not None:
        help_commands.setdefault("trophies", ("everyone", "/trophies", "Get your trophies in private chat.", "Anyone"))
        help_commands.setdefault("certificates", ("everyone", "/certificates",
                                                  "Get your reading certificates in private chat.", "Anyone"))
