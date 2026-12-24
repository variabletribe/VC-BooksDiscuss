"""
/started (bot admins, private chat): who has started the bot and can receive messages.

Telegram gives bots no list of these people. So the bot takes members with more than 7 voice chat
days or more than 7 Read & Record recordings, and asks
Telegram, one by one, to show "typing…" to them. That sends no message, and it only works for
people who have started the bot and not blocked it.
"""
from __future__ import annotations

import asyncio
import csv
import io
import logging
from collections import Counter
from datetime import datetime, timedelta, timezone
from datetime import time as dt_time

from telegram import Update
from telegram.constants import ChatAction
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import CommandHandler, ContextTypes

import db as dbmod
import state as app_state

logger = logging.getLogger(__name__)

_running = False
_MIN = 7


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


class _Wait(Exception):
    def __init__(self, seconds: int):
        super().__init__(seconds)
        self.seconds = seconds


def _eligible() -> set[int]:
    """Members with more than 7 voice chat days, or more than 7 Read & Record recordings."""
    ids = {d["user_id"] for d in dbmod._coll("user_attendance").find(
        {"present_days": {"$gt": _MIN}}, {"user_id": 1})}
    counts = Counter(d["user_id"] for d in dbmod._coll("rnr_records").find(
        {"deleted": {"$ne": True}}, {"user_id": 1}))
    return ids | {uid for uid, n in counts.items() if n > _MIN}


def _members() -> dict[int, tuple[str, str]]:
    eligible = _eligible()
    return {uid: who for uid, who in _everyone().items() if uid in eligible}


async def _can_message(bot, user_id: int) -> bool | None:
    """None means Telegram didn't give a clear answer. Raises _Wait on a long flood limit."""
    for _ in range(3):
        try:
            await asyncio.wait_for(bot.send_chat_action(user_id, ChatAction.TYPING), 20)
            return True
        except (Forbidden, BadRequest):
            return False
        except RetryAfter as exc:
            wait = int(getattr(exc.retry_after, "total_seconds", lambda: exc.retry_after)())
            if wait > 30:
                raise _Wait(wait) from None  # don't sit silently for minutes
            await asyncio.sleep(wait + 1)
        except Exception:
            logger.warning("Could not check %s", user_id, exc_info=True)
            break
    return None


def _saved() -> dict[int, bool]:
    """Answers from the last 24 hours, so a second /started carries on where it stopped."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    return {d["_id"]: d["ok"] for d in dbmod._coll("started_checks").find({"at": {"$gte": cutoff}})}


def _save(user_id: int, ok: bool) -> None:
    dbmod._coll("started_checks").update_one(
        {"_id": user_id}, {"$set": {"ok": ok, "at": datetime.now(timezone.utc)}}, upsert=True)


def _file(people: dict, answers: dict) -> tuple[bytes, int]:
    rows = sorted(((name or str(uid), f"@{username}" if username else "", uid)
                   for uid, (name, username) in people.items() if answers.get(uid)), key=lambda r: r[0].lower())
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["name", "username", "user_id"])
    for name, username, uid in rows:
        # a name starting with = + - @ would run as a formula in Excel
        writer.writerow(["'" + name if name[:1] in "=+-@" else name, username, uid])
    return out.getvalue().encode("utf-8-sig"), len(rows)


async def _check_and_send(bot, progress) -> None:
    global _running
    chat_id = progress.chat_id
    try:
        people = await asyncio.to_thread(_members)
        answers = await asyncio.to_thread(_saved)
        todo = [uid for uid in people if uid not in answers]
        note = ""
        for n, uid in enumerate(todo, 1):
            try:
                result = await _can_message(bot, uid)
            except _Wait as wait:
                note = (f"\n⏳ Telegram asked me to wait {wait.seconds // 60 + 1} minutes. This list is "
                        "partial. Send /started after that and I'll carry on.")
                break
            if result is not None:
                answers[uid] = result
                await asyncio.to_thread(_save, uid, result)
            if n % 25 == 0:
                try:
                    await progress.edit_text(f"Checked {n} of {len(todo)}…")
                except Exception:
                    logger.debug("Progress update failed", exc_info=True)
            await asyncio.sleep(0.1)
        data, count = await asyncio.to_thread(_file, people, answers)
        unclear = sum(uid not in answers for uid in people)
        summary = f"{count} of {len(people)} members with more than {_MIN} days or recordings can get messages from me."
        if unclear:
            summary += f" {unclear} not checked yet."
        await bot.send_document(chat_id, data, filename="started_members.csv", caption=summary + note)
        if not note:  # finished: the next /started checks everyone afresh
            await asyncio.to_thread(dbmod._coll("started_checks").delete_many, {})
    except Exception as exc:
        logger.exception("/started failed")
        await bot.send_message(chat_id, f"/started failed: {type(exc).__name__}: {exc}"[:1000])
    finally:
        _running = False


def mark_reach(user_id: int, ok: bool) -> None:
    dbmod._coll("reach").update_one(
        {"_id": user_id}, {"$set": {"ok": ok, "at": datetime.now(timezone.utc)}}, upsert=True)


async def _status(bot, user_id: int) -> str | None:
    """'ok', 'blocked', 'deleted', 'unreachable', or None when Telegram gave no clear answer."""
    try:
        await asyncio.wait_for(bot.send_chat_action(user_id, ChatAction.TYPING), 20)
        return "ok"
    except (Forbidden, BadRequest) as exc:
        reason = str(exc).lower()
        return "deleted" if "deactivated" in reason else "blocked" if "blocked" in reason else "unreachable"
    except RetryAfter:
        raise
    except Exception:
        logger.warning("Could not check %s", user_id, exc_info=True)
        return None


def _watch_list() -> list[tuple[int, str, bool | None]]:
    """(user_id, label, could be messaged last time), longest unchecked first."""
    people = _everyone()
    ids = _eligible() | {d["_id"] for d in dbmod._coll("dm_users").find({}, {"_id": 1})}
    seen = {d["_id"]: d for d in dbmod._coll("reach").find({})}
    ids |= {uid for uid, d in seen.items() if d["ok"]}
    never = datetime.min
    ordered = sorted(ids, key=lambda u: seen[u]["at"].replace(tzinfo=None) if u in seen else never)
    out = []
    for uid in ordered:
        name, username = people.get(uid, ("", ""))
        label = f"{name or 'Unknown'} ({'@' + username + ', ' if username else ''}id {uid})"
        out.append((uid, label, seen[uid]["ok"] if uid in seen else None))
    return out


async def reach_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Daily: tell the log channel about members who can no longer be messaged."""
    import activity_log  # imported here because activity_log imports this module

    if _running:
        return
    try:
        for uid, label, was_ok in await asyncio.to_thread(_watch_list):
            status = await _status(context.bot, uid)
            if status is None:
                continue
            if was_ok and status != "ok":  # only changes are reported, each once
                what = {"deleted": "deleted their Telegram account", "blocked": "blocked the bot"}
                activity_log.add(f"🚫 {label} · {what.get(status, 'can no longer be messaged')}")
            await asyncio.to_thread(mark_reach, uid, status == "ok")
            await asyncio.sleep(0.3)
    except RetryAfter:
        logger.info("Reach check paused by Telegram; it continues at the next run")
    except Exception:
        logger.exception("Reach check failed")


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
    try:
        progress = await msg.reply_text("Checking members…")
    except Exception:
        _running = False
        raise
    context.application.create_task(_check_and_send(context.bot, progress))  # the bot stays responsive


def register(application, help_commands: dict | None = None) -> None:
    application.add_handler(CommandHandler("started", cmd_started))
    if application.job_queue is not None:
        application.job_queue.run_once(reach_job, when=600, name="reach_first")
        application.job_queue.run_daily(reach_job, time=dt_time(hour=5, minute=30, tzinfo=timezone.utc),
                                        name="reach_daily")  # 11:00 IST
    if help_commands is not None:
        help_commands.setdefault("started", ("botadmin", "/started",
                                             "List members who can receive messages from the bot. DM only.", "Bot admin"))
