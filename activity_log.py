"""
A private Telegram channel where the owner sees what people do with the bot.

Set up (bot admin)
    1. Create a private channel and add the bot as an admin that can post.
    2. Send /setlogs to the bot in private. It gives you a one-time line.
    3. Post that line in the channel.
    /setlogs off stops logging.

Logged: who used which command or button, private messages and files (only THAT one was sent),
and who started or blocked the bot. Message text, command arguments and audio are never copied.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
from collections import deque
from datetime import datetime, timedelta, timezone

from telegram import Update
from telegram.ext import CommandHandler, ContextTypes, MessageHandler, TypeHandler, filters

import db as dbmod
import started
import state as app_state

logger = logging.getLogger(__name__)

_IST = timezone(timedelta(hours=5, minutes=30))
_buffer: deque[str] = deque(maxlen=1000)


def _meta():
    return dbmod._coll("activity_log")


def add(text: str) -> None:
    """Queue one line for the log channel."""
    _buffer.append(f"{datetime.now(_IST):%d %b %H:%M} · {text}")


def _who(user) -> str:
    handle = f"@{user.username}, " if user.username else ""
    return f"{user.full_name[:50]} ({handle}id {user.id})"


def describe(update: Update, bot_username: str) -> str | None:
    member = update.my_chat_member
    if member and member.chat.type == "private":
        status = member.new_chat_member.status
        return (f"🚫 {_who(member.from_user)} · blocked the bot" if status == "kicked"
                else f"✅ {_who(member.from_user)} · started the bot")
    query = update.callback_query
    if query:
        return f"{_who(query.from_user)} · tapped a button: {(query.data or '')[:40]}"
    msg, user, chat = update.message, update.effective_user, update.effective_chat
    if not msg or not user or user.is_bot or not chat:
        return None
    where = "private chat" if chat.type == "private" else (chat.title or "group")[:40]
    words = (msg.text or msg.caption or "").split()
    if words and words[0].startswith("/"):
        command, _, target = words[0].partition("@")
        if target and target.lower() != (bot_username or "").lower():
            return None
        if chat.type == "private" and command.lower() == "/start":
            return f"✅ {_who(user)} · pressed Start"
        return f"{_who(user)} · {command[:32]} · {where}"
    if chat.type == "private":
        what = "sent a file" if msg.document else "sent a voice note" if msg.voice else "sent a message"
        return f"{_who(user)} · {what} · private chat"
    return None


async def on_any_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    try:
        if update.message and update.effective_chat.type == "private" and update.effective_user:
            await asyncio.to_thread(started.remember, update.effective_user)  # for /started
        member = update.my_chat_member
        if member and member.chat.type == "private":  # so the daily check doesn't report it twice
            await asyncio.to_thread(started.mark_reach, member.from_user.id,
                                    member.new_chat_member.status != "kicked")
        line = describe(update, context.bot.username)
        if line:
            add(line)
    except Exception:
        logger.debug("Could not log an update", exc_info=True)


async def flush_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Sends queued lines in batches, so a busy group doesn't hit Telegram's rate limit."""
    if not _buffer:
        return
    try:
        target = await asyncio.to_thread(_meta().find_one, {"_id": "channel"})
        if not target:
            _buffer.clear()
            return
        lines, size = [], 0
        while _buffer and size + len(_buffer[0]) < 3900:
            line = _buffer.popleft()
            lines.append(line)
            size += len(line) + 1
        try:
            await context.bot.send_message(target["value"], "\n".join(lines))
        except Exception:
            _buffer.extendleft(reversed(lines))
            raise
    except Exception:
        logger.warning("Could not write to the log channel", exc_info=True)


async def cmd_setlogs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat, user = update.message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if user.id not in app_state.parse_admin_user_ids() or chat.type != "private":
        await msg.reply_text("Only bot admins can use this, in a private chat.")
        return
    if context.args and context.args[0].lower() == "off":
        await asyncio.to_thread(_meta().delete_one, {"_id": "channel"})
        await msg.reply_text("Activity logging is off.")
        return
    code = secrets.token_hex(4)
    await asyncio.to_thread(_meta().update_one, {"_id": "code"}, {"$set": {"value": code}}, True)
    await msg.reply_text("1. Create a private channel.\n2. Add me to it as an admin who can post.\n"
                         f"3. Post this line in the channel:\n\n/setlogs {code}")


async def on_channel_setlogs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    post = update.channel_post
    words = (post.text or "").split() if post else []
    saved = await asyncio.to_thread(_meta().find_one, {"_id": "code"})
    if len(words) != 2 or not saved or words[1] != saved["value"]:
        return
    await asyncio.to_thread(_meta().update_one, {"_id": "channel"}, {"$set": {"value": post.chat.id}}, True)
    await asyncio.to_thread(_meta().delete_one, {"_id": "code"})
    await context.bot.send_message(post.chat.id, "✅ Activity logs will appear here.")


def register(application, help_commands: dict | None = None) -> None:
    application.add_handler(TypeHandler(Update, on_any_update), group=-10)  # sees everything, stops nothing
    application.add_handler(CommandHandler("setlogs", cmd_setlogs))
    application.add_handler(MessageHandler(
        filters.UpdateType.CHANNEL_POST & filters.Regex(r"^/setlogs "), on_channel_setlogs), group=-9)
    if help_commands is not None:
        help_commands.setdefault("setlogs", ("botadmin", "/setlogs [off]",
                                             "Choose the channel that receives activity logs. DM only.", "Bot admin"))
    if application.job_queue is not None:
        application.job_queue.run_repeating(flush_job, interval=20, first=30, name="activity_log")
