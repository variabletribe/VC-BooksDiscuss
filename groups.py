"""
Where is the bot? A small registry of every group/channel the bot is in, for the master admin.

Commands
    /groups              master admin, private chat: every chat the bot is in
    /dailyword on|off    group admins: switch the daily vocabulary word for this group

The master admin also gets a private message when the bot is added to or removed from a chat
(they must have pressed Start on the bot once, or Telegram won't let it message them).

Environment variables
    MASTER_ADMIN_ID      your numeric Telegram id (comma-separate for more than one).
                         If unset, everyone in ADMIN_USER_IDS counts as master admin.

Telegram offers bots no "list my groups" call, so the registry is filled from: being added,
any message the bot sees in a group, and the groups already in the database (on startup).
"""
from __future__ import annotations

import asyncio
import html
import logging
from datetime import datetime, timezone

from telegram import Update
from telegram.error import BadRequest, Forbidden
from telegram.ext import ChatMemberHandler, CommandHandler, ContextTypes, MessageHandler, filters

import db as dbmod
import state as app_state

logger = logging.getLogger(__name__)

_GONE = ("left", "kicked")
_GROUPS = ("group", "supergroup")
_seen: set[int] = set()  # chats already saved since this process started


def master_ids() -> set[int]:
    import os
    return app_state.parse_admin_user_ids(os.environ.get("MASTER_ADMIN_ID", "")) or app_state.parse_admin_user_ids()


# ---- storage -----------------------------------------------------------------------------
def _coll():
    return dbmod._coll("bot_chats")


def save_chat(chat_id: int, title: str, kind: str, username: str = "", added_by: str = "") -> None:
    fields = {"title": title or str(chat_id), "type": kind, "username": username or "", "active": True}
    if added_by:
        fields["added_by"] = added_by
    _coll().update_one(
        {"_id": chat_id},
        {"$set": fields, "$setOnInsert": {"first_seen": datetime.now(timezone.utc)}},
        upsert=True,
    )


def set_inactive(chat_id: int) -> None:
    _seen.discard(chat_id)
    _coll().update_one({"_id": chat_id}, {"$set": {"active": False}})


def active_chats() -> list[dict]:
    return list(_coll().find({"active": True}).sort("title", 1))


def set_daily_word(chat_id: int, on: bool) -> None:
    _coll().update_one({"_id": chat_id}, {"$set": {"daily_word": on}})


def _ids_already_in_database() -> set[int]:
    ids: set = set(d["_id"] for d in dbmod._coll("chat_settings").find({}, {"_id": 1}))
    for name in ("user_attendance", "vc_sessions", "rnr_records", "known_users"):
        ids.update(dbmod._coll(name).distinct("chat_id"))
    return {int(i) for i in ids if isinstance(i, int) and i < 0}


# ---- tracking ----------------------------------------------------------------------------
async def _tell_master(context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    for uid in master_ids():
        try:
            await context.bot.send_message(uid, text, parse_mode="HTML")
        except Exception:
            logger.info("Could not message master admin %s (have they pressed Start?)", uid)


async def on_my_chat_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """The bot itself was added, removed, promoted or restricted."""
    change = update.my_chat_member
    if not change or change.chat.type == "private":
        return
    chat, by = change.chat, change.from_user
    old, new = change.old_chat_member.status, change.new_chat_member.status
    title = html.escape(chat.title or str(chat.id), quote=False)
    who = f"{by.full_name} ({by.id})" if by else "unknown"
    link = f"\n@{chat.username}" if chat.username else ""
    if new in _GONE:
        await asyncio.to_thread(set_inactive, chat.id)
        await _tell_master(context, f"➖ Removed from <b>{title}</b> (<code>{chat.id}</code>)\n"
                                    f"By: {html.escape(who, quote=False)}")
        return
    added = old in _GONE
    await asyncio.to_thread(save_chat, chat.id, chat.title or "", chat.type, chat.username or "",
                            who if added else "")
    _seen.add(chat.id)
    if added:
        await _tell_master(context, f"➕ Added to <b>{title}</b> ({chat.type}, <code>{chat.id}</code>){link}\n"
                                    f"By: {html.escape(who, quote=False)}")


async def on_group_seen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Passive: remember any group that sends the bot something (covers groups joined earlier)."""
    msg, chat = update.effective_message, update.effective_chat
    if not msg or not chat:
        return
    if msg.migrate_to_chat_id:  # group upgraded to supergroup: the old id is dead
        await asyncio.to_thread(set_inactive, chat.id)
        return
    if msg.left_chat_member and msg.left_chat_member.id == context.bot.id:
        return
    if chat.id in _seen:
        return
    await asyncio.to_thread(save_chat, chat.id, chat.title or "", chat.type, chat.username or "")
    _seen.add(chat.id)


async def discover_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """On startup: register the groups the database already knows that the bot is still in."""
    try:
        known = {d["_id"] for d in await asyncio.to_thread(lambda: list(_coll().find({}, {"_id": 1})))}
        ids = await asyncio.to_thread(_ids_already_in_database)
    except Exception:
        logger.exception("Group discovery could not read the database")
        return
    for chat_id in ids - known:
        try:
            chat = await context.bot.get_chat(chat_id)
            me = await context.bot.get_chat_member(chat_id, context.bot.id)
            if me.status not in _GONE:
                await asyncio.to_thread(save_chat, chat.id, chat.title or "", chat.type, chat.username or "")
        except (BadRequest, Forbidden):
            pass  # no longer in it
        except Exception:
            logger.exception("Group discovery failed for %s", chat_id)
        await asyncio.sleep(0.2)


# ---- commands ----------------------------------------------------------------------------
async def cmd_groups(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Master admin, private chat only."""
    msg, chat, user = update.message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if user.id not in master_ids():
        await msg.reply_text("Only the master admin can use /groups.")
        return
    if chat.type != "private":
        await msg.reply_text("Send /groups to me in a private chat.")
        return
    lines, n = [], 0
    for row in await asyncio.to_thread(active_chats):
        chat_id = row["_id"]
        members = "?"
        try:
            me = await context.bot.get_chat_member(chat_id, context.bot.id)
            if me.status in _GONE:
                await asyncio.to_thread(set_inactive, chat_id)
                continue
            members = await context.bot.get_chat_member_count(chat_id)
        except Forbidden:
            await asyncio.to_thread(set_inactive, chat_id)
            continue
        except Exception as exc:
            logger.info("/groups: could not check %s: %s", chat_id, exc.__class__.__name__)
        n += 1
        entry = (f"{n}. <b>{html.escape(row.get('title', str(chat_id)), quote=False)}</b>\n"
                 f"    <code>{chat_id}</code> · {row.get('type', '?')} · {members} members · {me_status(row)}")
        if row.get("username"):
            entry += f" · @{row['username']}"
        if row.get("added_by"):
            entry += f"\n    added by {html.escape(row['added_by'], quote=False)}"
        lines.append(entry)
    if not lines:
        await msg.reply_text("I haven't recorded any groups yet. They appear as soon as I see a message there.")
        return
    text = f"🤖 <b>I am in {n} chat(s)</b>"
    for entry in lines:
        if len(text) + len(entry) > 3800:
            await msg.reply_text(text, parse_mode="HTML")
            text = ""
        text += "\n\n" + entry
    await msg.reply_text(text, parse_mode="HTML")


def me_status(row: dict) -> str:
    if row.get("type") not in _GROUPS:
        return "no daily word"
    return "daily word " + ("on" if row.get("daily_word", True) else "off")


async def cmd_dailyword(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat, user = update.message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if chat.type not in _GROUPS:
        await msg.reply_text("Use this command in a group.")
        return
    arg = context.args[0].lower() if context.args else ""
    if arg not in ("on", "off"):
        await msg.reply_text("Usage: /dailyword on|off")
        return
    allowed = user.id in master_ids() or (msg.sender_chat is not None and msg.sender_chat.id == chat.id)
    if not allowed:
        member = await context.bot.get_chat_member(chat.id, user.id)
        allowed = member.status in ("creator", "administrator")
    if not allowed:
        await msg.reply_text("Only group admins can change this.")
        return
    await asyncio.to_thread(save_chat, chat.id, chat.title or "", chat.type, chat.username or "")
    await asyncio.to_thread(set_daily_word, chat.id, arg == "on")
    await msg.reply_text(f"Daily vocabulary word turned {arg} for this group.")


# ---- wiring ------------------------------------------------------------------------------
def register(application, help_commands: dict | None = None) -> None:
    application.add_handler(ChatMemberHandler(on_my_chat_member, ChatMemberHandler.MY_CHAT_MEMBER))
    application.add_handler(CommandHandler("groups", cmd_groups))
    application.add_handler(CommandHandler("dailyword", cmd_dailyword))
    application.add_handler(MessageHandler(filters.ChatType.GROUPS, on_group_seen), group=22)
    if application.job_queue is not None:
        application.job_queue.run_once(discover_job, when=40, name="group_discovery")
    if help_commands is not None:
        help_commands.setdefault("groups", ("botadmin", "/groups", "Every group and channel the bot is in. DM only.", "Master admin"))
        help_commands.setdefault("dailyword", ("groupadmin", "/dailyword on|off", "Switch the daily vocabulary word for this group.", "Group admin"))
