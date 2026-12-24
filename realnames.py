"""
Real names for certificates and trophies.

The Telegram name is used unless a bot admin has saved a real name for that member.
    /setname <id or @username> Full Name    (or reply to the member: /setname Full Name)
    /delname <id or @username>              (or reply to the member: /delname)
    /realnames                              list saved names (private chat)
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from telegram import Update
from telegram.ext import CommandHandler, ContextTypes

import certificates
import db as dbmod
import state as app_state

logger = logging.getLogger(__name__)

_resolve = None  # bot.py's "id or @username -> (user_id, label)"


def get(user_id: int, default: str) -> str:
    """The name to print. Falls back to the Telegram name, also if the database fails."""
    try:
        doc = dbmod._coll("real_names").find_one({"_id": int(user_id)})
    except Exception:
        logger.exception("Could not read the real name of %s", user_id)
        return default
    return doc["name"] if doc else default


async def _target(update: Update, context: ContextTypes.DEFAULT_TYPE) -> tuple[int | None, list[str]]:
    """(member id, remaining words). An id or @username typed first wins over a reply."""
    args = list(context.args or [])
    if args and (args[0].isdecimal() or args[0].startswith("@")):
        chat = update.effective_chat
        found = await _resolve(context, chat.id, args[0])
        return (found[0] if found else None), args[1:]
    reply = update.message.reply_to_message
    if reply and reply.from_user and not reply.from_user.is_bot:
        return reply.from_user.id, args
    return None, args


def _allowed(update: Update) -> bool:
    return bool(update.message and update.effective_user
                and update.effective_user.id in app_state.parse_admin_user_ids())


async def cmd_setname(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update):
        return
    user_id, words = await _target(update, context)
    name = " ".join(words).strip()
    if user_id is None or not name:
        await update.message.reply_text(
            "Usage: /setname 123456789 Full Name\nOr reply to the member: /setname Full Name\n"
            "(If an @username isn't found, use the numeric id.)")
        return
    if len(name) > 60 or certificates.printable(name) != name:
        await update.message.reply_text(
            "Please type the name in English letters, without emoji, up to 60 characters.")
        return
    await asyncio.to_thread(
        dbmod._coll("real_names").update_one, {"_id": user_id},
        {"$set": {"name": name, "set_by": update.effective_user.id,
                  "set_at": datetime.now(timezone.utc)}}, upsert=True)
    await update.message.reply_text(f"Saved. Certificates and trophies for {user_id} will show: {name}")


async def cmd_delname(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update):
        return
    user_id, _ = await _target(update, context)
    if user_id is None:
        await update.message.reply_text("Usage: /delname 123456789  (or reply to the member with /delname)")
        return
    result = await asyncio.to_thread(dbmod._coll("real_names").delete_one, {"_id": user_id})
    await update.message.reply_text(
        "Removed. Their Telegram name will be used." if result.deleted_count else "No real name was saved for them.")


async def cmd_realnames(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update):
        return
    if update.effective_chat.type != "private":
        await update.message.reply_text("Send /realnames to me in a private chat.")
        return
    docs = await asyncio.to_thread(lambda: list(dbmod._coll("real_names").find().sort("name", 1)))
    if not docs:
        await update.message.reply_text("No real names saved yet.")
        return
    lines = [f"{d['name']}: {d['_id']}" for d in docs]
    for i in range(0, len(lines), 50):
        await update.message.reply_text("\n".join(lines[i:i + 50]))


def register(application, resolve, help_commands: dict | None = None) -> None:
    global _resolve
    _resolve = resolve
    application.add_handler(CommandHandler("setname", cmd_setname))
    application.add_handler(CommandHandler("delname", cmd_delname))
    application.add_handler(CommandHandler("realnames", cmd_realnames))
    if help_commands is not None:
        for key, usage, text in (
                ("setname", "/setname <id> Full Name", "Set the name printed on a member's awards. Or reply to them."),
                ("delname", "/delname <id>", "Go back to the member's Telegram name."),
                ("realnames", "/realnames", "List saved real names. DM only.")):
            help_commands.setdefault(key, ("botadmin", usage, text, "Bot admin"))
