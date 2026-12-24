"""
Monthly stats, sent by DM on the 1st from 10:00 IST, followed by a delivery report to the bot admins.

Goes to members active in the last 3 months (a shorter note if they were away last month).
Telegram only delivers to people who have started the bot. /recap off opts out.

Monthly XP needs a reading of everyone's XP at the start of each month; one is saved on the
1st, so the first month with this figure is the first full month after installing.

    /myrecap [this]   your report: last month, or this month so far
    /testreport       bot admins: preview your own, and see how many people would get it
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
from datetime import datetime, timedelta, timezone

from telegram import Update
from telegram.error import BadRequest, Forbidden, RetryAfter
from telegram.ext import CommandHandler, ContextTypes

import activity_log
import db as dbmod
import milestones
import state as app_state
import trophies

logger = logging.getLogger(__name__)

_IST = timezone(timedelta(hours=5, minutes=30))
_main_chat = lambda: None
_lock = asyncio.Lock()


def _now() -> datetime:
    return datetime.now(_IST)


def _shift(year: int, month: int, by: int) -> tuple[int, int]:
    index = year * 12 + month - 1 + by
    return index // 12, index % 12 + 1


def _bounds(year: int, month: int) -> tuple[datetime, datetime]:
    ny, nm = _shift(year, month, 1)
    return (datetime(year, month, 1, tzinfo=_IST).astimezone(timezone.utc),
            datetime(ny, nm, 1, tzinfo=_IST).astimezone(timezone.utc))


def _hm(seconds: int) -> str:
    return f"{seconds // 3600} h {seconds % 3600 // 60} m"


def _chats() -> list[int]:
    chats = list(dbmod.list_chats_with_monthly_reports())
    main = _main_chat()
    return chats or ([main] if main is not None else [])


# ---- monthly XP ------------------------------------------------------------------------
def snapshot_xp(year: int, month: int) -> None:
    """Save everyone's total XP as it stands at the start of this month (once)."""
    coll = dbmod._coll("xp_snapshots")
    key = f"{year:04d}-{month:02d}"
    if coll.find_one({"_id": key}):
        return
    xp = {d["_id"]: int(d.get("xp", 0)) for d in dbmod._coll("user_attendance").find({}, {"xp": 1})}
    coll.insert_one({"_id": key, "xp": xp})


def month_xp(chat_id: int, user_id: int, year: int, month: int, total: int) -> int | None:
    coll = dbmod._coll("xp_snapshots")
    start = coll.find_one({"_id": f"{year:04d}-{month:02d}"})
    if not start:
        return None
    ny, nm = _shift(year, month, 1)
    end = coll.find_one({"_id": f"{ny:04d}-{nm:02d}"})
    now = _now()
    if not end and (year, month) != (now.year, now.month):
        return None
    key = f"{chat_id}:{user_id}"
    return max(0, (end["xp"].get(key, 0) if end else total) - start["xp"].get(key, 0))


# ---- the report ----------------------------------------------------------------------------
def stats(chat_id: int, user_id: int, year: int, month: int) -> dict:
    start, end = _bounds(year, month)
    rows = [r for r in dbmod.fetch_vc_stats(chat_id, start, end) if r.user_id > 0]
    rank = next((i + 1 for i, r in enumerate(rows) if r.user_id == user_id), None)
    month_seconds = rows[rank - 1].total_seconds if rank else 0
    month_vcs = rows[rank - 1].vc_count if rank else 0
    present = set()
    query = {"chat_id": chat_id, "participants.user_id": user_id, "ended_at": {"$gte": start, "$lt": end}}
    for s in dbmod._coll("vc_sessions").find(query):
        if sum(p["estimated_seconds"] for p in s["participants"] if p["user_id"] == user_id) > dbmod.present_threshold_sec():
            ended = s["ended_at"] if s["ended_at"].tzinfo else s["ended_at"].replace(tzinfo=timezone.utc)
            present.add(ended.astimezone(_IST).date())
    att = dbmod._coll("user_attendance").find_one({"_id": f"{chat_id}:{user_id}"}) or {}
    prefix = f"{year:04d}-{month:02d}-"
    rnr_query = {"chat_id": chat_id, "user_id": user_id, "deleted": {"$ne": True}}
    rnr_total, rnr_streak, rnr_best = dbmod.rnr_user_progress(chat_id, user_id)
    xp = int(att.get("xp", 0))
    total_vc = dbmod.get_user_vc_stats(chat_id, user_id)
    return {
        "month_vcs": month_vcs, "month_seconds": month_seconds, "rank": rank, "participants": len(rows),
        "month_present": len(present), "total_seconds": total_vc.total_seconds,
        "total_present": int(att.get("present_days", 0)),
        "month_rnr": dbmod._coll("rnr_records").count_documents(
            {**rnr_query, "day": {"$gte": prefix + "01", "$lte": prefix + "31"}}),
        "total_rnr": rnr_total, "rnr_streak": rnr_streak, "rnr_best": rnr_best,
        "rnr_days": len(milestones._record_days(chat_id, user_id)),
        "vc_streak": int(att.get("current_streak", 0)), "vc_best": int(att.get("longest_streak", 0)),
        "vc_freezes": int(att.get("freezes", 0)),
        "rnr_freezes": int(dbmod.rnr_user_summary(chat_id, user_id).get("freezes", 0)),
        "xp": xp, "month_xp": month_xp(chat_id, user_id, year, month, xp), "level": dbmod._level_for_xp(xp)[0],
        "topics": dbmod._coll("topics").count_documents(
            {"chat_id": chat_id, "added_by_id": user_id, "added_at": {"$gte": start, "$lt": end},
             "source": {"$nin": ["vc", "vc_unrecorded"]}}),
        "badges": [f"{b.badge_label} ×{b.count}" if b.count > 1 else b.badge_label
                   for b in dbmod.get_user_badges(chat_id, user_id)],
    }


def _awards_lines(s: dict) -> tuple[list[str], list[str]]:
    """(what they've earned, what is next)"""
    earned, coming = [], []
    for value, kind, levels, label in (
            (s["total_present"], "days", trophies.LEVELS, "voice chat days"),
            (s["total_seconds"] // 3600, "hours", trophies.LEVELS, "voice chat hours"),
            (s["rnr_days"], "rnr", milestones.MILESTONES, "reading days")):
        have = [n for n in levels if value >= n]
        if have and kind == "rnr":
            earned.append(f"📜 {have[-1]}-day reading certificate")
        elif have:
            earned.append(f"🏆 {trophies._METALS[have[-1]]} trophy ({have[-1]} {kind})")
        later = next((n for n in levels if n > value), None)
        if later and value:
            coming.append(f"{later - value} more {label} to reach {later}")
    return earned, coming


def build(chat_id: int, user_id: int, name: str, year: int, month: int) -> str:
    s = stats(chat_id, user_id, year, month)
    when = datetime(year, month, 1).strftime("%B %Y")
    active = s["month_vcs"] or s["month_rnr"] or s["topics"]
    lines = [f"📊 <b>Your {when} at BooksDiscuss</b>", "",
             f"Hi {html.escape(name[:40])}, " + ("thank you for your dedication and curiosity!" if active
                                                else "we missed you this month. Your progress is safe.")]
    if active:
        rank = f" · rank {s['rank']} of {s['participants']}" if s["rank"] else ""
        xp_month = f"{s['month_xp']:,} this month · " if s["month_xp"] is not None else ""
        lines += [
            "", "🎧 <b>Voice chat</b>",
            f"{_hm(s['month_seconds'])} this month · {_hm(s['total_seconds'])} total",
            f"Calls joined: {s['month_vcs']}{rank}",
            f"Present days: {s['month_present']} this month · {s['total_present']} total",
            "", "🎙️ <b>Read &amp; Record</b>",
            f"{s['month_rnr']} this month · {s['total_rnr']} total",
            "", "⭐ <b>XP</b>", f"{xp_month}{s['xp']:,} total · Level {s['level']}",
        ]
        if s["topics"]:
            lines.append(f"💡 Topics suggested: {s['topics']}")
    else:
        lines += ["", f"So far: {_hm(s['total_seconds'])} in calls · {s['total_rnr']} recordings · "
                      f"{s['xp']:,} XP (Level {s['level']})"]
    lines += ["", "🔥 <b>Streaks</b>",
              f"Voice: {s['vc_streak']} (best {s['vc_best']})",
              f"Reading: {s['rnr_streak']} (best {s['rnr_best']})",
              f"🧊 Freezes: {s['vc_freezes']} voice · {s['rnr_freezes']} reading"]
    earned, coming = _awards_lines(s)
    if s["badges"]:
        earned.append(", ".join(s["badges"]))
    if earned:
        lines += ["", "<b>Your awards</b>", *earned]
    if coming:
        lines += ["", "🎯 <b>Next</b>", *coming]
    limit = os.environ.get("DM_AUDIO_LIMIT", "").strip() or "20"
    lines += ["", "📥 <b>Get your awards and audios</b>", "/trophies: voice chat trophies",
              "/certificates: reading certificates",
              f"/myrnr: your recordings (up to {limit} audios in 24 hours)",
              "Need more in 24 hours? Contact SOLDIER.", "",
              "<i>Don't want these? Send /recap off</i>"]
    return "\n".join(lines)


# ---- sending -------------------------------------------------------------------------------
def audience(chat_id: int, year: int, month: int) -> list[int]:
    ids: set[int] = set()
    for back in range(3):
        ids |= set(dbmod.month_active_user_ids(chat_id, *_shift(year, month, -back)))
    return sorted(ids)


def _name(chat_id: int, user_id: int) -> str:
    for coll, query in (("user_attendance", {"_id": f"{chat_id}:{user_id}"}),
                        ("rnr_records", {"chat_id": chat_id, "user_id": user_id})):
        doc = dbmod._coll(coll).find_one(query) or {}
        if doc.get("display_name") or doc.get("name"):
            return str(doc.get("display_name") or doc.get("name"))
    for s in dbmod._coll("vc_sessions").find({"chat_id": chat_id, "participants.user_id": user_id}).limit(1):
        return next(p["display_name"] for p in s["participants"] if p["user_id"] == user_id)
    return "there"


def _sends():
    return dbmod._coll("monthly_dm")


async def _send_one(bot, chat_id: int, user_id: int, year: int, month: int) -> None:
    key = f"{chat_id}:{year}-{month:02d}:{user_id}"
    if await asyncio.to_thread(_sends().find_one, {"_id": key}):
        return
    name = await asyncio.to_thread(_name, chat_id, user_id)
    await asyncio.to_thread(_sends().insert_one, {
        "_id": key, "run": f"{chat_id}:{year}-{month:02d}", "user_id": user_id, "name": name, "status": "unconfirmed"})
    status = "failed"
    try:
        if await asyncio.to_thread(dbmod.recap_opted_out, user_id):
            status = "opted out"
        else:
            text = await asyncio.to_thread(build, chat_id, user_id, name, year, month)
            try:
                await bot.send_message(user_id, text, parse_mode="HTML")
            except RetryAfter as exc:
                wait = getattr(exc.retry_after, "total_seconds", lambda: exc.retry_after)()
                await asyncio.sleep(wait + 1)
                await bot.send_message(user_id, text, parse_mode="HTML")
            status = "sent"
    except (Forbidden, BadRequest):
        status = "not reached"
    except Exception:
        logger.exception("Monthly report failed for %s", user_id)
    await asyncio.to_thread(_sends().update_one, {"_id": key}, {"$set": {"status": status}})


def delivery_report(run: str, year: int, month: int) -> list[str]:
    docs = list(_sends().find({"run": run}))
    lines = [f"📬 Monthly report for {datetime(year, month, 1):%B %Y}"]
    for status, label in (("sent", "Sent"), ("not reached", "Not reached (never pressed Start, or blocked)"),
                          ("opted out", "Opted out"), ("failed", "Failed"), ("unconfirmed", "Unconfirmed")):
        names = sorted((f"{d['name']} ({d['user_id']})" for d in docs if d["status"] == status), key=str.lower)
        if names or status == "sent":
            lines += ["", f"{label}: {len(names)}", *names]
    chunks, current = [], ""
    for line in lines:
        if len(current) + len(line) > 3900:
            chunks.append(current)
            current = ""
        current += line + "\n"
    return chunks + [current]


async def monthly_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    now = _now()
    try:
        if now.day <= 2:
            await asyncio.to_thread(snapshot_xp, now.year, now.month)
        if now.day > 3 or (now.day == 1 and now.hour < 10):
            return
        year, month = _shift(now.year, now.month, -1)
        async with _lock:
            for chat_id in await asyncio.to_thread(_chats):
                run = f"{chat_id}:{year}-{month:02d}"
                done = dbmod._coll("monthly_dm_done")
                if await asyncio.to_thread(done.find_one, {"_id": run}):
                    continue
                for uid in await asyncio.to_thread(audience, chat_id, year, month):
                    await _send_one(context.bot, chat_id, uid, year, month)
                    await asyncio.sleep(0.3)
                chunks = await asyncio.to_thread(delivery_report, run, year, month)
                for admin in app_state.parse_admin_user_ids():
                    try:
                        for chunk in chunks:
                            await context.bot.send_message(admin, chunk)
                    except Exception:
                        logger.info("Could not send the delivery report to %s", admin)
                activity_log.add(f"Monthly reports finished for {year}-{month:02d}")
                await asyncio.to_thread(done.insert_one, {"_id": run})
    except Exception:
        logger.exception("Monthly report job failed")


async def cmd_myrecap(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat, user = update.message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if chat.type != "private":
        await msg.reply_text("Send /myrecap to me in a private chat.")
        return
    chat_id = _main_chat()
    if chat_id is None:
        await msg.reply_text("No main group is configured yet.")
        return
    now = _now()
    this = bool(context.args) and context.args[0].lower() in ("this", "current")
    year, month = (now.year, now.month) if this else _shift(now.year, now.month, -1)
    text = await asyncio.to_thread(build, chat_id, user.id, user.first_name, year, month)
    await msg.reply_text(text, parse_mode="HTML")


async def cmd_testreport(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat, user = update.message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if chat.type != "private":
        await msg.reply_text("Send /testreport to me in a private chat.")
        return
    if user.id not in app_state.parse_admin_user_ids():
        await msg.reply_text(f"Only bot admins can use this. Your id is {user.id}: "
                             "add it to ADMIN_USER_IDS and redeploy.")
        return
    try:
        main = _main_chat()
        if main is None:
            await msg.reply_text("No main group is set. Add BROADCAST_CHAT_ID (your group's numeric id, "
                                 "starting with -100) and redeploy.")
            return
        now = _now()
        text = await asyncio.to_thread(build, main, user.id, user.first_name, now.year, now.month)
        await msg.reply_text(text, parse_mode="HTML")
        count = len(await asyncio.to_thread(audience, main, now.year, now.month))
        await msg.reply_text(f"Preview of this month so far, for group {main}. {count} members are in line "
                             "to receive it (only those who started me will get it). Nothing was sent to them.")
    except Exception as exc:
        logger.exception("/testreport failed")
        await msg.reply_text(f"/testreport failed: {type(exc).__name__}: {exc}"[:1000])


def register(application, main_chat, help_commands: dict | None = None) -> None:
    global _main_chat
    _main_chat = main_chat
    application.add_handler(CommandHandler("myrecap", cmd_myrecap))
    application.add_handler(CommandHandler("testreport", cmd_testreport))
    if help_commands is not None:
        help_commands.setdefault("testreport", ("botadmin", "/testreport", "Preview the monthly report. DM only.", "Bot admin"))
    if application.job_queue is not None:
        application.job_queue.run_repeating(monthly_job, interval=600, first=90, name="monthly_member_reports")
