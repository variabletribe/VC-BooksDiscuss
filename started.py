"""
/started (bot admins, private chat): who has started the bot and can receive messages.

Telegram gives bots no list of these people. So the bot takes everyone it has ever seen and asks
Telegram, one by one, to show "typing…" to them. That sends no message, and it only works for
people who have started the bot and not blocked it.
"""
from __future__ import annotations

import asyncio
import csv
import io
import logging

from telegram import Update
from telegram.constants import ChatAction
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import CommandHandler, ContextTypes

import db as dbmod
import state as app_state

logger = logging.getLogger(__name__)

_running = False


def remember(user) -> None:
    """Note someone who messaged the bot in private."""
    dbmod._coll("dm_users").update_one(
        {"_id": user.id}, {"$set": {"name": user.full_name[:200], "username": user.username or ""}}, upsert=True)


def _everyone() -> dict[int, tuple[str, str]]:
    """user_id -> (name, username), from every place the bot keeps members."""
    people: dict[int, tuple[str, str]] = {}

    def add(uid, name="", username=""):
        if isinstance(uid, int) and uid > 0:
            old = people.get(uid, ("", ""))
            people[uid] = (str(name or old[0]), str(username or old[1]))

    for session in dbmod._coll("vc_sessions").find({}, {"participants": 1}):
        for p in session.get("participants", []):
            add(p.get("user_id"), p.get("display_name"))
    for coll, key in (("user_attendance", "user_id"), ("rnr_records", "user_id"),
                      ("known_users", "user_id"), ("dm_usage", "_id"), ("dm_users", "_id")):
        for d in dbmod._coll(coll).find({}):
            add(d.get(key), d.get("display_name") or d.get("name"), d.get("username"))
    return people


async def _can_message(bot, user_id: int) -> bool | None:
    """None means Telegram didn't give a clear answer."""
    for _ in range(3):
        try:
            await bot.send_chat_action(user_id, ChatAction.TYPING)
            return True
        except (Forbidden, BadRequest):
            return False
        except RetryAfter as exc:
            wait = getattr(exc.retry_after, "total_seconds", lambda: exc.retry_after)()
            await asyncio.sleep(wait + 1)
        except Exception:
            logger.warning("Could not check %s", user_id, exc_info=True)
            break
    return None


async def _check_and_send(bot, admin_chat: int) -> None:
    global _running
    try:
        people = await asyncio.to_thread(_everyone)
        rows, unclear = [], 0
        for uid, (name, username) in people.items():
            result = await _can_message(bot, uid)
            unclear += result is None
            if result:
                rows.append((name or str(uid), f"@{username}" if username else "", uid))
            await asyncio.sleep(0.1)
        rows.sort(key=lambda r: r[0].lower())
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["name", "username", "user_id"])
        for name, username, uid in rows:
            # a name starting with = + - @ would run as a formula in Excel
            writer.writerow(["'" + name if name[:1] in "=+-@" else name, username, uid])
        summary = f"{len(rows)} of {len(people)} known members can get messages from me."
        if unclear:
            summary += f" {unclear} couldn't be checked; try again later."
        await bot.send_document(admin_chat, out.getvalue().encode("utf-8-sig"),
                                filename="started_members.csv", caption=summary)
    except Exception as exc:
        logger.exception("/started failed")
        await bot.send_message(admin_chat, f"/started failed: {type(exc).__name__}: {exc}"[:1000])
    finally:
        _running = False


async def cmd_started(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global _running
    msg, chat, user = update.message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if user.id not in app_state.parse_admin_user_ids() or chat.type != "private":
        await msg.reply_text("Only bot admins can use this, in a private chat.")
        return
    if _running:
        await msg.reply_text("Still checking. The list will arrive shortly.")
        return
    _running = True
    await msg.reply_text("Checking members. This can take a few minutes.")
    context.application.create_task(_check_and_send(context.bot, chat.id))  # the bot stays responsive


def register(application, help_commands: dict | None = None) -> None:
    application.add_handler(CommandHandler("started", cmd_started))
    if help_commands is not None:
        help_commands.setdefault("started", ("botadmin", "/started",
                                             "List members who can receive messages from the bot. DM only.", "Bot admin"))
