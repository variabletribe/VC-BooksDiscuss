"""
Group voice/video chat tracker for Telegram.

Telegram's Bot API does not expose "everyone who joined the VC" or real per-user
durations. It only offers invite-style participant hints plus total call duration.
This bot uses:
- video_chat_participants_invited (subset of people, not all joiners)
- video_chat_ended.duration (official call length in seconds)

Data is stored in SQLite (local) or PostgreSQL (DATABASE_URL, e.g. Render).

Env: BOT_TOKEN, optional DATABASE_URL, MONTHLY_REPORT_HOUR_UTC (default 9).
On Render Web Services (RENDER_EXTERNAL_URL + PORT), the bot uses a webhook instead of getUpdates,
which avoids Telegram Conflict when only one public URL receives updates. Locally, use polling
(no public URL). Optional: WEBHOOK_URL + USE_WEBHOOK=1 + PORT for tunnels; FORCE_POLLING=1 to
disable webhook on Render. TELEGRAM_WEBHOOK_PATH / TELEGRAM_WEBHOOK_SECRET optional.
If PORT is set but webhook mode is off, a tiny HTTP stub is started for health checks.

If /start never works on free Render (521 / webhook errors), set FORCE_POLLING=1 with exactly
one running service so Telegram uses getUpdates instead of pushing to your URL. WEBHOOK_DEBUG=1
enables verbose telegram.ext logs (incoming webhook POSTs).

On Render free Web services, idle spin-down yields HTTP 521 and Telegram webhook backlog.
While the process runs, a background keep-alive GETs RENDER_EXTERNAL_URL every
KEEP_ALIVE_INTERVAL_SECONDS (default 300). Disable with KEEP_ALIVE_DISABLE=1.
For long cold starts, use an external uptime monitor or a paid instance.

Privacy: @BotFather -> /setprivacy -> Disable if service messages are missing.

--- Admin DM relay + broadcast --------------------------------------------
ADMIN_RELAY_CHAT_ID = chat id of a private admin group (bot must be a member).
    Any private DM sent to the bot gets copied into this group with a small
    header. Admins reply (native Telegram reply, long-press -> Reply) to that
    copied message inside the admin group, and the bot delivers the reply back
    to the original sender. A plain new message in the admin group does NOT
    get routed anywhere — only replies to a relayed message do.
ADMIN_USER_IDS = comma-separated Telegram user ids allowed to use /message,
    /broadcast, and reply-relay in the admin group.
BROADCAST_CHAT_ID (optional) = which tracked group's VC participant list
    /broadcast targets. Defaults to the first id in ASSISTANT_GROUP_IDS.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import io
import logging
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from datetime import time as dt_time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Dict

import httpx
from dotenv import load_dotenv
from telegram import ChatPermissions, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, MessageEntity, Update
from telegram.constants import ChatMemberStatus
from telegram.error import Conflict, InvalidToken
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    JobQueue,
    MessageHandler,
    filters,
)
from telegram.ext.filters import MessageFilter

import db as dbmod
import state as app_state
import groups
import quotes
import books
import broadcast
import milestones
import realnames
import rnr_numbers
import trophies
import activity_log
import awards
import reports
import started
import vocab

load_dotenv()

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    level=logging.INFO,
)
# Avoid logging full Telegram URLs (they embed the bot token).
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


def _configure_debug_loggers() -> None:
    if _env_truthy("WEBHOOK_DEBUG"):
        logging.getLogger("telegram.ext").setLevel(logging.DEBUG)
        logging.getLogger("telegram").setLevel(logging.DEBUG)
        logger.info("WEBHOOK_DEBUG=1: telegram.ext logging at DEBUG")


def _env_truthy(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


def _webhook_public_base() -> str | None:
    base = (os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("WEBHOOK_URL") or "").strip().rstrip("/")
    return base or None


def _webhook_path_segment() -> str:
    custom = (os.environ.get("TELEGRAM_WEBHOOK_PATH") or "").strip().strip("/")
    if custom:
        return custom
    token = (os.environ.get("BOT_TOKEN") or "").encode()
    return hashlib.sha256(token).hexdigest()[:20]


def _use_webhook() -> bool:
    if _env_truthy("FORCE_POLLING"):
        return False
    base = _webhook_public_base()
    port = os.environ.get("PORT")
    if not base or not port:
        return False
    if _env_truthy("USE_WEBHOOK"):
        return True
    # Render web/static sets RENDER_EXTERNAL_URL; workers leave it empty.
    if (os.environ.get("RENDER_EXTERNAL_URL") or "").strip():
        return True
    return False


def _log_webhook_info(token: str) -> None:
    """Log current Bot API webhook state (helps debug Conflict / wrong URL)."""
    try:
        r = httpx.get(
            f"https://api.telegram.org/bot{token}/getWebhookInfo",
            timeout=20.0,
        )
        r.raise_for_status()
        body = r.json()
        res = body.get("result") if isinstance(body, dict) else None
        if not isinstance(res, dict):
            logger.warning("getWebhookInfo: unexpected response shape")
            return
        pending_raw = res.get("pending_update_count")
        last_err = res.get("last_error_message") or ""
        try:
            pending_n = int(pending_raw or 0)
        except (TypeError, ValueError):
            pending_n = 0
        logger.info(
            "getWebhookInfo: url=%r pending_updates=%s last_error_date=%s last_error=%r",
            res.get("url"),
            pending_raw,
            res.get("last_error_date"),
            last_err,
        )
        if pending_n > 0:
            logger.warning(
                "Telegram has %s webhook update(s) still queued—earlier deliveries failed "
                "(often 521 when Render was asleep). After this deploy they should drain; "
                "keep-alive reduces sleep. External ping or paid tier is most reliable.",
                pending_n,
            )
        err_l = str(last_err).lower()
        if "521" in err_l or "503" in err_l or "wrong response" in err_l or "timeout" in err_l:
            logger.warning(
                "Recent webhook error from Telegram: %r — origin unreachable or bad response. "
                "Typical on free Render when idle.",
                (last_err[:240] + "…") if len(str(last_err)) > 240 else last_err,
            )
        if "403" in err_l or "forbidden" in err_l or "secret" in err_l:
            logger.warning(
                "Webhook may be rejecting requests (403/forbidden/secret). If you set "
                "TELEGRAM_WEBHOOK_SECRET in Render, it must match what Telegram has; easiest fix "
                "is to remove TELEGRAM_WEBHOOK_SECRET from the dashboard and redeploy so PTB sets "
                "a clean webhook without a secret, unless you need that header for security."
            )
    except Exception:
        logger.warning("getWebhookInfo failed (non-fatal)", exc_info=True)


def _log_bot_identity(token: str) -> None:
    """Confirm BOT_TOKEN is valid; does not prove webhooks are delivered."""
    try:
        r = httpx.get(f"https://api.telegram.org/bot{token}/getMe", timeout=20.0)
        r.raise_for_status()
        body = r.json()
        res = body.get("result") if isinstance(body, dict) else None
        if not isinstance(res, dict):
            logger.warning("getMe: unexpected response shape")
            return
        uname = res.get("username")
        bid = res.get("id")
        logger.info(
            "getMe OK: bot id=%s @%s — token is valid; silent /start means updates are not "
            "reaching the app (webhook 521/403, wrong URL, or a second process using this token).",
            bid,
            uname,
        )
    except httpx.HTTPStatusError as exc:
        logger.error(
            "getMe HTTP %s: %s",
            exc.response.status_code,
            (exc.response.text or "")[:400],
        )
    except Exception:
        logger.exception("getMe request failed")


def _start_render_keepalive_thread() -> None:
    """GET the public service URL on an interval so Render's idle timer resets (free Web tier)."""
    base = (os.environ.get("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if not base:
        return
    try:
        interval = max(60, int(os.getenv("KEEP_ALIVE_INTERVAL_SECONDS", "300")))
    except ValueError:
        interval = 300
    try:
        start_delay = max(20, int(os.getenv("KEEP_ALIVE_START_DELAY_SECONDS", "90")))
    except ValueError:
        start_delay = 90
    path = (os.getenv("KEEP_ALIVE_PATH") or "/").strip()
    if not path.startswith("/"):
        path = "/" + path
    url = f"{base}{path}"

    def _run() -> None:
        time.sleep(start_delay)
        logger.info(
            "Keep-alive: GET %s every %ss (KEEP_ALIVE_INTERVAL_SECONDS; disable KEEP_ALIVE_DISABLE=1)",
            url,
            interval,
        )
        while True:
            try:
                r = httpx.get(url, timeout=45.0, follow_redirects=True)
                if r.status_code >= 500:
                    logger.warning("Keep-alive GET %s returned HTTP %s", url, r.status_code)
            except Exception as exc:
                logger.warning("Keep-alive request failed: %s", exc)
            time.sleep(interval)

    threading.Thread(target=_run, name="render-keepalive", daemon=True).start()


def _start_http_on_port_for_render() -> None:
    """Render Web Services require a bound PORT; polling bots otherwise fail the port scan."""
    raw = os.environ.get("PORT")
    if not raw:
        return
    try:
        port = int(raw)
    except ValueError:
        logger.warning("PORT is not an integer (%r); skipping HTTP stub", raw)
        return

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"ok")

    def _run():
        HTTPServer(("0.0.0.0", port), _Handler).serve_forever()

    threading.Thread(target=_run, name="http-port", daemon=True).start()
    logger.info("HTTP stub listening on 0.0.0.0:%s (Render PORT check)", port)


def _utc_ts(dt: datetime) -> float:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


@dataclass
class VCSession:
    started_at: datetime | None = None
    participants: dict[int, tuple[str, datetime]] = field(default_factory=dict)


_sessions: Dict[int, VCSession] = {}


def _user_label(user) -> str:
    parts = []
    if user.first_name:
        parts.append(user.first_name)
    if user.last_name:
        parts.append(user.last_name)
    name = " ".join(parts).strip()
    if user.username:
        name = f"{name} (@{user.username})" if name else f"@{user.username}"
    return name or str(user.id)


def _format_duration(seconds: int) -> str:
    if seconds <= 0:
        return "0s"
    h, r = divmod(seconds, 3600)
    m, s = divmod(r, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s" if s else f"{m}m"
    return f"{s}s"


def _month_name(month: int) -> str:
    return datetime(2000, month, 1, tzinfo=timezone.utc).strftime("%B")


def _format_duration_hours(seconds: int) -> str:
    if seconds <= 0:
        return "0h"
    h, r = divmod(seconds, 3600)
    m, s = divmod(r, 60)
    if h:
        return f"{h}h {m}m" if m else f"{h}h"
    if m:
        return f"{m}m {s}s" if s else f"{m}m"
    return f"{s}s"


def _format_date_utc(dt: datetime | None) -> str:
    if dt is None:
        return "—"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.strftime("%d %b %Y")


def _format_vc_stats_html(
    title: str,
    subtitle: str,
    rows: list[dbmod.VCStatsRow],
) -> str:
    lines = [
        f"📊 <b>{html.escape(title)}</b>",
        f"<i>{html.escape(subtitle)}</i>",
        "",
    ]
    for i, row in enumerate(rows, start=1):
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, f"{i}.")
        safe = html.escape(row.display_name, quote=False)
        vc_word = "VC" if row.vc_count == 1 else "VCs"
        lines.append(
            f"{medal} {safe} — <b>{row.vc_count}</b> {vc_word}, "
            f"<b>{_format_duration_hours(row.total_seconds)}</b>"
        )
    lines.append("")
    lines.append("<i>VC count = calls joined · time = total minutes/hours in calls.</i>")
    return "\n".join(lines)


def _format_attendance_html(rows: list[dbmod.AttendanceRow]) -> str:
    threshold_min = dbmod.present_threshold_sec() // 60
    lines = [
        "📋 <b>Present attendance</b>",
        " <i>Counts from 4 August 2026</i>",
        f"<i>More than {threshold_min} minutes in a call = +1 present day (max once per day).</i>",
        "",
    ]
    for i, row in enumerate(rows, start=1):
        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, f"{i}.")
        safe = html.escape(row.display_name, quote=False)
        day_word = "day" if row.present_days == 1 else "days"
        lines.append(f"{medal} {safe} — <b>{row.present_days}</b> {day_word}")
    return "\n".join(lines)


COMMAND_AUTODELETE_SECONDS = 30


async def _delete_messages_later(context: ContextTypes.DEFAULT_TYPE) -> None:
    """job_queue callback: deletes a batch of message ids in one chat.

    Only ever scheduled by _reply_autodelete (i.e. only for command replies). The bot's
    own automatic posts — VC summaries, attendance, badges, AI recap, monthly/weekly
    reports, admin-relay messages — always go straight through reply_text/send_message
    and never touch this function, so they're never auto-deleted.
    """
    data = context.job.data or {}
    chat_id = data.get("chat_id")
    message_ids = data.get("message_ids") or []
    for mid in message_ids:
        try:
            await context.bot.delete_message(chat_id=chat_id, message_id=mid)
        except Exception:
            logger.debug(
                "Autodelete: could not delete message_id=%s in chat_id=%s (already gone, "
                "or the bot isn't a group admin with 'Delete messages' rights)",
                mid,
                chat_id,
            )



# --- Per-user cooldown for heavy (database-aggregating) commands ------------

_COMMAND_COOLDOWNS = {
    "vcreport": 30,
    "monthreport": 30,
    "weekly": 30,
    "attendance": 20,
    "xpleaderboard": 15,
    "ft": 20,
}
_cooldown_last: dict[tuple[int, int, str], float] = {}  # (chat, user, command) -> monotonic time


async def _cooldown_blocked(update: Update, context: ContextTypes.DEFAULT_TYPE, command: str) -> bool:
    """True (after telling the user to wait) if this user ran `command` too recently in
    this chat. Group admins are exempt. Costs nothing on the normal path: the admin lookup
    only happens when someone is actually inside the cooldown window."""
    seconds = _COMMAND_COOLDOWNS.get(command, 0)
    user, chat = update.effective_user, update.effective_chat
    if seconds <= 0 or not user or not chat:
        return False
    now = time.monotonic()
    key = (chat.id, user.id, command)
    last = _cooldown_last.get(key)
    if last is not None and now - last < seconds:
        if not await _is_group_admin(update, context):
            wait = int(seconds - (now - last)) + 1
            await _reply_autodelete(update, context, f"Please wait {wait}s before using /{command} again.")
            return True
    _cooldown_last[key] = now
    if len(_cooldown_last) > 5000:  # keep memory bounded
        for k in [k for k, t in _cooldown_last.items() if now - t > 3600]:
            _cooldown_last.pop(k, None)
    return False


TELEGRAM_SAFE_LEN = 3800


def _split_for_telegram(text: str, limit: int = TELEGRAM_SAFE_LEN) -> list[str]:
    """Telegram rejects messages over 4096 characters. Split on line breaks so each
    leaderboard row stays whole (our HTML tags open and close on a single line)."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    cur = ""
    for line in text.split("\n"):
        if cur and len(cur) + 1 + len(line) > limit:
            chunks.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)
    return chunks


async def _reply_autodelete(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    text: str,
    parse_mode: str | None = None,
):
    """Reply to a command (splitting long text), then — only in groups — schedule the
    command and all reply messages for deletion after COMMAND_AUTODELETE_SECONDS."""
    if not update.message or not update.effective_chat:
        return None
    sent_msgs = []
    for chunk in _split_for_telegram(text):
        sent_msgs.append(await update.message.reply_text(chunk, parse_mode=parse_mode))
    sent = sent_msgs[0]
    if update.effective_chat.type not in ("group", "supergroup"):
        return sent
    jq = context.job_queue
    if jq is None:
        return sent
    jq.run_once(
        _delete_messages_later,
        when=COMMAND_AUTODELETE_SECONDS,
        data={
            "chat_id": update.effective_chat.id,
            "message_ids": [update.message.message_id] + [m.message_id for m in sent_msgs],
        },
        name=f"autodelete-{update.effective_chat.id}-{sent.message_id}",
    )
    return sent


# =============================================================================
# Interactive /start menu: category buttons -> command buttons -> per-command detail.
# Replaces one giant wall of text with a tappable menu, since the old /start had grown
# to 50+ commands worth of text in a single message.
#
# HELP_COMMANDS[key] = (category_key, usage, description, access_note)
# Kept as the single source of truth — the README's command tables are generated
# from (a copy of) this same data, so the two can't drift apart silently.
# =============================================================================

HELP_CATEGORIES: dict[str, str] = {
    "rnr": "🎙️ Read & Record",
    "stats": "📊 Stats & Progress",
    "topics": "🗂️ VC Topics",
    "mod": "🛡️ Moderation",
    "everyone": "🔔 Everyone",
    "groupadmin": "🛠️ Group Admin Tools",
    "botadmin": "👑 Bot Owner Tools",
    "meet": "🎥 Google Meet",
   
}

HELP_COMMANDS: dict[str, tuple[str, str, str, str]] = {
    # --- Stats & Progress (anyone) ---
    "vcreport": ("stats", "/vcreport", "All-time leaderboard: VCs joined and total hours, per user.", "Anyone"),
    "attendance": ("stats", "/attendance", "Present-day leaderboard — people who crossed the attendance threshold.", "Anyone"),
    "monthreport": ("stats", "/monthreport", "Previous calendar month's leaderboard.", "Anyone"),
    "weekly": ("stats", "/weekly", "Last 7 days: top hours and streak leaders.", "Anyone"),
    "vcstatus": ("stats", "/vcstatus", "This group's chat id, and whether the Telethon assistant is actively tracking it.", "Anyone"),
    "mystats": ("stats", "/mystats", "Your full profile: attendance, VCs, hours, join dates, streak, XP, level.", "Anyone"),
    "level": ("stats", "/level", "Your XP and level.", "Anyone"),
    "xpleaderboard": ("stats", "/xpleaderboard", "Top 10 XP earners in the group.", "Anyone"),
    "streak": ("stats", "/streak", "Your current and longest attendance streak.", "Anyone"),
    "badges": ("stats", "/badges", "Your earned badges.", "Anyone"),
    "ft": ("stats", "/ft", "Freeze table: streak freezes for voice chats and Read & Record, with each streak in brackets. Also /freezetable.", "Anyone"),

    # --- VC Topics ---
    "addtopic": ("topics", "/addtopic <topic text>", "Suggest a discussion topic. Gets a permanent serial number that's never reused, even after deletion.", "Anyone"),
    "topics": ("topics", "/topics", "Active topics only, ranked by votes (see /upvote) so the group's real priority shows.", "Anyone"),
    "alltopics": ("topics", "/alltopics", "Every topic ever added, sorted by serial. Done shows ✅, deleted shows struck through.", "Anyone"),
    "deletedtopics": ("topics", "/deletedtopics", "Deleted topics, with their original serial numbers.", "Anyone"),
    "upvote": ("topics", "/upvote <serial>", "Support an active topic so it ranks higher in /topics. One vote per person per topic; +2 XP the first time.", "Anyone"),
    "topicdone": ("topics", "/topicdone <serial>", "Mark an active topic as Done.", "Group admin"),
    "deletetopic": ("topics", "/deletetopic <serial>", "Delete a topic. The serial number is never reused for a future topic.", "Group admin"),

    # --- Moderation ---
    "warn": ("mod", "/warn [reply / id / @user] [reason]", "Warn a user. At the warn limit (default 3), auto-applies the configured punishment (default: kick) and resets the count.", "Group admin"),
    "warns": ("mod", "/warns [reply / id / @user]", "Check a user's warnings — defaults to your own if no target is given.", "Group admin"),
    "resetwarn": ("mod", "/resetwarn [reply / id / @user]", "Clear a user's warnings back to zero.", "Group admin"),
    "warnlimit": ("mod", "/warnlimit [n]", "View, or set, how many warnings trigger auto-punishment (default 3).", "Group admin"),
    "warnmode": ("mod", "/warnmode [ban/mute/kick]", "View, or set, what happens at the warn limit (default kick).", "Group admin"),
    "ban": ("mod", "/ban [reply / id / @user] [reason]", "Permanently ban a user. Shows a confirm/cancel button first — nothing happens until you tap Confirm.", "Group admin"),
    "tban": ("mod", "/tban [reply / id / @user] <time> [reason]", "Temporary ban — time as 30m, 2h, 1d, or 1w. Telegram itself lifts it automatically, even across a bot restart.", "Group admin"),
    "unban": ("mod", "/unban [id / @user]", "Lift a ban early.", "Group admin"),
    "kick": ("mod", "/kick [reply / id / @user] [reason]", "Remove someone from the group — they CAN rejoin (this is a ban immediately followed by an unban).", "Group admin"),
    "mute": ("mod", "/mute [reply / id / @user] [reason]", "Restrict a user from sending anything, indefinitely.", "Group admin"),
    "tmute": ("mod", "/tmute [reply / id / @user] <time> [reason]", "Temporary mute — same time syntax as /tban, also enforced natively by Telegram.", "Group admin"),
    "unmute": ("mod", "/unmute [reply / id / @user]", "Lift a mute early, restoring the group's normal permissions.", "Group admin"),
    "blocklist": ("mod", "/blocklist", "View the current blocklisted words and the action mode.", "Group admin"),
    "addblocklist": ("mod", "/addblocklist word1 word2 ...", "Add one or more words to the blocklist.", "Group admin"),
    "unblocklist": ("mod", "/unblocklist word1 word2 ...", "Remove words from the blocklist.", "Group admin"),
    "blocklistmode": ("mod", "/blocklistmode [delete/warn/mute/kick/ban]", "View, or set, what happens when someone posts a blocklisted word. The message is always deleted; this controls what (if anything) also happens to the sender.", "Group admin"),
    "filter": ("mod", "/filter <keyword> <reply text>  —  or reply to any message with /filter <keyword>", "Save an auto-reply for a keyword. Typed text keeps its exact formatting; replying to a message saves it verbatim (photo, video, sticker, document, etc.).", "Group admin"),
    "filters": ("mod", "/filters", "List every saved filter keyword.", "Group admin"),
    "stop": ("mod", "/stop <keyword>", "Remove a saved filter.", "Group admin"),
    "lock": ("mod", "/lock links", "From now on, delete any non-admin message containing a link.", "Group admin"),
    "unlock": ("mod", "/unlock links", "Turn link-locking back off.", "Group admin"),
    "locks": ("mod", "/locks", "View which content types are currently locked.", "Group admin"),
    "setflood": ("mod", "/setflood <count> [window_seconds]  or  /setflood off", "Auto-punish anyone posting too many messages too fast. Off by default.", "Anyone can view; group admin to change"),
    "floodmode": ("mod", "/floodmode [mute/kick/ban]", "What happens when flood control triggers.", "Anyone can view; group admin to change"),
    "modlog": ("mod", "/modlog [count]", "The last moderation actions in this group: who did what, to whom, when, and why.", "Group admin"),
    "allowlink": ("mod", "/allowlink [reply / id / @user]", "Allow a user to send links even when link lock is on.", "Group admin"),
    "disallowlink": ("mod", "/disallowlink [reply / id / @user]", "Remove a user from the link allowlist.", "Group admin"),
    "allowlist": ("mod", "/allowlist", "View the list of users allowed to send links.", "Group admin"),

    # --- Everyone (no admin needed at all) ---
    "timer": ("everyone", "/timer <N>m", "One-shot reminder timer — minutes only, max 20m, one running per group at a time.", "Anyone"),
    "canceltimer": ("everyone", "/canceltimer", "Cancel the currently running timer early.", "Anyone"),
    "mywarns": ("everyone", "/mywarns", "See your own full warning history — active and cleared, with dates and reasons.", "Anyone"),

    # --- Group Admin Tools (Telegram group admin/owner status) ---
    "streakboard": ("groupadmin", "/streakboard", "Every member's current and best attendance streak, ranked.", "Group admin"),
    "reports": ("groupadmin", "/reports on|off", "Toggle the automatic monthly report for this group.", "Group admin"),
    "finduser": ("groupadmin", "/finduser NAME", "Look up a user's numeric id by name or an old @username.", "Group admin"),

    # --- Bot Owner Tools (ADMIN_USER_IDS — cross-group, not tied to any one group) ---
    "message": ("botadmin", "/message ID [ID2 ID3 ...] text  —  or reply to any message with /message ID [ID2 ...]", "DM one or more users directly by numeric id. Reply to any message (text, photo, audio, video, etc.) to copy it verbatim instead of typing text.", "Bot admin"),
    "broadcast": ("botadmin", "/broadcast text  (or reply to a message with /broadcast)", "Message everyone who has ever joined a tracked VC. Shows the audience size and asks for confirmation before sending.", "Bot admin"),
    "removeuser": ("botadmin", "/removeuser USER_ID [chat_id]", "Permanently ban a user from the group, silently: nothing is posted in the group and they can no longer read it. Use it in a private chat with the bot; it does nothing in a group. Omit chat_id to use the main group.", "Bot admin, DM only"),
    "exportdata": ("botadmin", "/exportdata [chat_id]", "CSV of every user who's joined a VC — hours, present days, streaks, XP, level, join dates. Works only in a DM with the bot.", "Bot admin, DM only"),
    "user": ("botadmin", "/user USER_ID [chat_id]", "Full stats for any one user by id, without needing them to run /mystats themselves. DM only.", "Bot admin, DM only"),
    "health": ("botadmin", "/health", "Checks MongoDB, the Telegram Bot API, the Telethon assistant, and Groq — catches a silent failure before it's noticed the hard way. DM only.", "Bot admin, DM only"),
    "gmeetrec": ("meet", "/gmeetrec abc-defg-hij", "Start tracking a live Google Meet. Attendance is posted after it ends.", "Group admin"),
    "gmeetstatus": ("meet", "/gmeetstatus", "Which Meets are being tracked in this group.", "Group admin"),
    "gmeetstop": ("meet", "/gmeetstop abc-defg-hij", "Stop tracking a Meet without recording it.", "Group admin"),
    "linkcode": ("meet", "/linkcode 321-325", "Link a Meet code to a Telegram code permanently (Meet first, then Telegram).", "Bot admin"),
    "codes": ("meet", "/codes [meet|tg]", "View Meet codes, Telegram codes and who is linked.", "Bot admin"),
    "mycode": ("meet", "/mycode", "Your Telegram code and linked Meet code.", "Anyone"),
    "setstat": ("meet", "/setstat USER_ID_or_CODE field value", "Edit VCs joined, present days, current streak or longest streak for one user. Asks to confirm and is logged in /modlog.", "Bot admin"),
    "addcmd": ("groupadmin", "/addcmd <name> <reply text>  —  or reply to any message with /addcmd <name>", "Create your own command like /rules or /about. Anyone can then type /name to get the saved reply (text, photo, video, ...). Unlike filters, it only answers when someone types the command.", "Group admin"),
    "delcmd": ("groupadmin", "/delcmd <name>", "Delete a custom command.", "Group admin"),
    "cmds": ("everyone", "/cmds", "List this group's custom commands.", "Anyone"),
    "myrecap": ("everyone", "/myrecap [this]  (in a private chat with the bot)", "Your monthly report: calls, Read & Records, XP, streaks and awards. Last month by default, or 'this' for the month so far.", "Anyone"),
    "recap": ("everyone", "/recap on|off  (in a private chat with the bot)", "Switch the monthly recap message I send you on or off.", "Anyone"),
    "givefreeze": ("botadmin", "/givefreeze [reply / id / @user]", "Give a member a streak freeze (covers one missed day), e.g. for an emergency.", "Bot admin"),
    "schedule": ("botadmin", "/schedule 3/10/2026 8am  (reply to a post, in a private chat with the bot)", "Publish that post to the group at the given date and time (day/month/year, group time). Queue as many as you like.", "Bot admin, DM only"),
    "scheduled": ("botadmin", "/scheduled", "List the posts waiting to go out.", "Bot admin, DM only"),
    "unschedule": ("botadmin", "/unschedule <number>", "Cancel a waiting scheduled post.", "Bot admin, DM only"),
    "sethost": ("topics", "/sethost <topic number> <host>", "Fix or set the host of a discussed topic.", "Group admin"),
    "mylimits": ("everyone", "/mylimits  (in a private chat with the bot)", "See how many commands and audio downloads you have left today.", "Anyone"),
    "privacy": ("everyone", "/privacy", "What the bot stores about you, who can see it, and how to get or delete your data.", "Anyone"),
    "mydata": ("everyone", "/mydata  (in a private chat with the bot)", "Get a file with everything the bot has stored about you: stats, voice-chat sessions, recordings, warnings, topics.", "Anyone"),
    "rnr": ("rnr", "/rnr  (reply to your own voice note or audio)", "Record a Read & Record. Your audio (30s to 4 min) is saved with the date it was sent. Each audio counts once, max 3 recordings per 24 hours, forwarded audio doesn't count.", "Anyone"),
    "myrnr": ("rnr", "/myrnr  (in a private chat with the bot)", "List all your recordings with dates. Tap one to get the audio back.", "Anyone"),
    "rnrboard": ("rnr", "/rnrboard", "Read & Record leaderboard with streaks.", "Anyone"),
    "delrnr": ("rnr", "/delrnr <number>", "Remove a wrong record. The saved audio copy is kept.", "Group admin"),
    "rnrreports": ("rnr", "/rnrreports on|off", "Switch the morning post and the Monday weekly list on or off.", "Anyone can view; group admin to change"),
    "setwelcome": ("groupadmin", "/setwelcome <text>  -  or reply to any message with /setwelcome", "Set the message new members get (text, photo, video, sticker, ...). Placeholders: {first} {last} {fullname} {username} {mention} {id} {chatname} {count}. Sends a preview and switches the welcome on.", "Group admin"),
    "welcome": ("groupadmin", "/welcome [on|off]", "Show whether the welcome message is on, or switch it on/off.", "Anyone can view; group admin to change"),
    "resetwelcome": ("groupadmin", "/resetwelcome", "Delete the saved welcome message and switch it off.", "Group admin"),
    "purge": ("groupadmin", "/purge  (reply to the first message to delete)", "Delete everything from the replied-to message down to your command, up to 500 messages. Logged in /modlog.", "Group admin"),
    "pin": ("groupadmin", "/pin [loud]  (reply to a message)", "Pin the replied-to message. Silent by default; add 'loud' to notify members.", "Group admin"),
    "unpin": ("groupadmin", "/unpin  (reply to a message, or alone for the latest pin)", "Unpin the replied-to message, or the most recent pin if you don't reply.", "Group admin"),
    "backup": ("botadmin", "/backup", "Build a full database backup and DM it to every bot admin. It also runs automatically (BACKUP_INTERVAL_DAYS, BACKUP_HOUR_UTC). DM only.", "Bot admin, DM only"),
}


def _help_main_menu_text() -> str:
    return (
        "🎙️ <b>BooksDiscuss VC Tracker Bot</b>\n\n"
        "Tracks VC attendance, XP &amp; levels, VC topic suggestions, and full "
        "group moderation — all in one bot.\n\n"
        "Tap a category below, then tap any command to see exactly what it does "
        "and how to use it."
    )


def _help_main_menu_keyboard() -> InlineKeyboardMarkup:
    items = list(HELP_CATEGORIES.items())
    rows = [
        [InlineKeyboardButton(items[i][1], callback_data=f"menu:cat:{items[i][0]}")]
        + ([InlineKeyboardButton(items[i + 1][1], callback_data=f"menu:cat:{items[i + 1][0]}")] if i + 1 < len(items) else [])
        for i in range(0, len(items), 2)
    ]
    return InlineKeyboardMarkup(rows)


def _help_category_text(cat_key: str) -> str:
    label = html.escape(HELP_CATEGORIES.get(cat_key, cat_key), quote=False)
    return f"{label}\n\nTap a command to see what it does and how to use it."


def _help_category_keyboard(cat_key: str) -> InlineKeyboardMarkup:
    cmd_keys = [k for k, v in HELP_COMMANDS.items() if v[0] == cat_key]
    rows = []
    for i in range(0, len(cmd_keys), 2):
        row = [InlineKeyboardButton(f"/{cmd_keys[i]}", callback_data=f"menu:cmd:{cmd_keys[i]}")]
        if i + 1 < len(cmd_keys):
            row.append(InlineKeyboardButton(f"/{cmd_keys[i + 1]}", callback_data=f"menu:cmd:{cmd_keys[i + 1]}"))
        rows.append(row)
    rows.append([InlineKeyboardButton("🔙 Back to categories", callback_data="menu:main")])
    return InlineKeyboardMarkup(rows)


def _help_command_text(cmd_key: str) -> str | None:
    entry = HELP_COMMANDS.get(cmd_key)
    if entry is None:
        return None
    _cat_key, usage, desc, access = entry
    return (
        f"<b>/{cmd_key}</b>\n\n"
        f"{html.escape(desc, quote=False)}\n\n"
        f"<b>Usage:</b> <code>{html.escape(usage, quote=False)}</code>\n"
        f"<b>Who can use it:</b> {html.escape(access, quote=False)}"
    )


def _help_command_keyboard(cmd_key: str) -> InlineKeyboardMarkup:
    cat_key = HELP_COMMANDS[cmd_key][0]
    cat_label = HELP_CATEGORIES.get(cat_key, cat_key)
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"🔙 Back to {cat_label}", callback_data=f"menu:cat:{cat_key}")],
            [InlineKeyboardButton("🏠 Main menu", callback_data="menu:main")],
        ]
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Shows the tappable category menu. Deliberately NOT sent through
    _reply_autodelete — this is meant to be browsed, not auto-cleaned after 30s
    like a normal command response."""
    if not update.message:
        return
    arg = context.args[0].lower() if context.args else ""
    if update.effective_chat and update.effective_chat.type == "private":
        if arg == "privacy":
            await cmd_privacy(update, context)
            return
        if arg == "mydata":
            await cmd_mydata(update, context)
            return
        if arg.startswith("def_"):
            await vocab.send_definition(update, context, arg[4:])
            return
    await update.message.reply_text(
        _help_main_menu_text(), parse_mode="HTML", reply_markup=_help_main_menu_keyboard()
    )


async def on_help_menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handles every menu:... callback from the /start button tree."""
    query = update.callback_query
    if not query or not query.data:
        return
    _prefix, _, rest = query.data.partition(":")
    action, _, key = rest.partition(":")

    if action == "main":
        await query.answer()
        try:
            await query.edit_message_text(
                _help_main_menu_text(), parse_mode="HTML", reply_markup=_help_main_menu_keyboard()
            )
        except Exception:
            pass
        return

    if action == "cat" and key in HELP_CATEGORIES:
        await query.answer()
        try:
            await query.edit_message_text(
                _help_category_text(key), parse_mode="HTML", reply_markup=_help_category_keyboard(key)
            )
        except Exception:
            pass
        return

    if action == "cmd":
        text = _help_command_text(key)
        if text is None:
            await query.answer("That command's details couldn't be found.", show_alert=True)
            return
        await query.answer()
        try:
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=_help_command_keyboard(key))
        except Exception:
            pass
        return

    await query.answer()


async def _is_group_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if not update.effective_chat:
        return False

    # Anonymous admins ("send as group") show up with sender_chat == the group
    # itself, and update.effective_user is Telegram's GroupAnonymousBot
    # placeholder (state.GROUP_ANONYMOUS_BOT_ID) — not a real member, so
    # get_chat_member() below always fails for them even though they ARE an
    # admin. Telegram only allows group admins to post anonymously in the
    # first place, so this is a safe short-circuit.
    msg = update.message
    if msg and msg.sender_chat and msg.sender_chat.id == update.effective_chat.id:
        return True

    if not update.effective_user:
        return False
    try:
        m = await context.bot.get_chat_member(update.effective_chat.id, update.effective_user.id)
    except Exception:
        return False
    return m.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR)


_ADMIN_CACHE_TTL_SECONDS = 60
_admin_status_cache: dict[tuple[int, int], tuple[float, bool]] = {}  # (chat, user) -> (checked_at, is_admin)


async def _message_sender_is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """True if the actual sender of update.message is a real group owner/admin — covers
    both a normal admin's own account AND an admin posting anonymously ("send as group",
    where update.effective_user/msg.from_user is Telegram's GroupAnonymousBot placeholder,
    not the real admin). Passive message-scanner handlers (link-lock today; blocklist/flood
    can adopt this too) must use this instead of a raw get_chat_member lookup on
    msg.from_user.id — that placeholder id is not itself a member with admin rights, so a
    naive lookup treats a real admin's anonymous post as an ordinary member's and lets
    enforcement fire on it."""
    msg = update.effective_message  # also covers edited messages
    chat = update.effective_chat
    if not msg or not chat:
        return False
    if msg.sender_chat and msg.sender_chat.id == chat.id:
        return True
    if not msg.from_user:
        return False
    key = (chat.id, msg.from_user.id)
    now = time.monotonic()
    cached = _admin_status_cache.get(key)
    if cached is not None and now - cached[0] < _ADMIN_CACHE_TTL_SECONDS:
        return cached[1]
    try:
        member = await context.bot.get_chat_member(chat.id, msg.from_user.id)
    except Exception:
        return False
    is_admin = member.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR)
    if len(_admin_status_cache) > 5000:
        _admin_status_cache.clear()
    _admin_status_cache[key] = (now, is_admin)
    return is_admin


# =============================================================================
# Moderation: warn / ban / tban / kick / mute / tmute / blocklist
# (command names and behavior modeled on Rose bot)
# =============================================================================

WARN_MODES = ("ban", "mute", "kick")
BLOCKLIST_MODES = ("delete", "warn", "mute", "kick", "ban")
FLOOD_MODES = ("mute", "kick", "ban")

# Telegram's ban_chat_member/restrict_chat_member until_date must be at least
# 30s and at most 366 days out, or Telegram treats it as a permanent action.
_MIN_TIMED_ACTION_SECONDS = 30
_MAX_TIMED_ACTION_SECONDS = 366 * 24 * 3600

_DURATION_RE = re.compile(r"^(\d+)([mhdw])$", re.IGNORECASE)


def _parse_duration(text: str) -> timedelta | None:
    """Rose-style duration shorthand: 30m, 2h, 1d, 1w. Returns None if invalid."""
    m = _DURATION_RE.match(text.strip())
    if not m:
        return None
    n = int(m.group(1))
    if n <= 0:
        return None
    unit = m.group(2).lower()
    if unit == "m":
        return timedelta(minutes=n)
    if unit == "h":
        return timedelta(hours=n)
    if unit == "d":
        return timedelta(days=n)
    if unit == "w":
        return timedelta(weeks=n)
    return None


def _clamp_until(delta: timedelta) -> datetime:
    total = max(_MIN_TIMED_ACTION_SECONDS, min(delta.total_seconds(), _MAX_TIMED_ACTION_SECONDS))
    return datetime.now(timezone.utc) + timedelta(seconds=total)


async def _resolve_user_ref(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, ref: str
) -> tuple[int, str] | None:
    """Resolve a bare numeric user id or @username into (user_id, label).
    Falls back to (id, id-as-string) for a numeric id that isn't currently a
    chat member (still lets admins act on someone who already left), but
    returns None for an @username Telegram can't resolve at all."""
    if ref.lstrip("-").isdigit():
        try:
            member = await context.bot.get_chat_member(chat_id, int(ref))
            return member.user.id, _user_label(member.user)
        except Exception:
            return int(ref), ref
    if ref.startswith("@"):
        # Our own username -> id memory first — built passively from every message the
        # bot has seen in this group (see on_track_known_user). Telegram's own getChat
        # only resolves a user's @username if the bot has already been introduced to
        # them some other way (e.g. they DMed the bot), which normally fails for an
        # arbitrary group member, so it's only used as a last-resort fallback here.
        known = await asyncio.to_thread(dbmod.resolve_username, chat_id, ref)
        if known is not None:
            return known
        try:
            chat = await context.bot.get_chat(ref)
            label = f"@{chat.username}" if chat.username else (chat.first_name or ref)
            return chat.id, label
        except Exception:
            return None
    return None


async def _resolve_target_and_reason(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> tuple[int, str, str] | None:
    """(user_id, label, reason) from a reply, or from args[0] (id/@username) +
    the rest of args as the reason. Replies with a usage hint and returns None
    if nothing usable was given."""
    msg = update.message
    args = context.args or []

    if msg.reply_to_message and msg.reply_to_message.from_user:
        u = msg.reply_to_message.from_user
        return u.id, _user_label(u), " ".join(args).strip()

    if not args:
        await msg.reply_text(
            "Reply to a user's message, or give their user id / @username as the first argument."
        )
        return None

    resolved = await _resolve_user_ref(context, update.effective_chat.id, args[0])
    if resolved is None:
        await msg.reply_text(
            f"Couldn't resolve {html.escape(args[0], quote=False)} — try replying to their message instead."
        )
        return None
    uid, label = resolved
    return uid, label, " ".join(args[1:]).strip()


async def _resolve_target_time_reason(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> tuple[int, str, timedelta, str] | None:
    """(user_id, label, duration, reason) for /tban and /tmute. Replies with a
    usage hint and returns None if the target or duration couldn't be parsed."""
    msg = update.message
    args = context.args or []

    if msg.reply_to_message and msg.reply_to_message.from_user:
        u = msg.reply_to_message.from_user
        if not args:
            await msg.reply_text(
                "Usage (replying to a user): <command> <time> [reason]  e.g. 2h spamming"
            )
            return None
        duration = _parse_duration(args[0])
        if duration is None:
            await msg.reply_text("Invalid time — use a number + m/h/d/w, e.g. 30m, 2h, 1d, 1w.")
            return None
        return u.id, _user_label(u), duration, " ".join(args[1:]).strip()

    if len(args) < 2:
        await msg.reply_text(
            "Usage: <command> <user_id or @username> <time> [reason]  e.g. 12345 2h spamming"
        )
        return None

    resolved = await _resolve_user_ref(context, update.effective_chat.id, args[0])
    if resolved is None:
        await msg.reply_text(
            f"Couldn't resolve {html.escape(args[0], quote=False)} — try replying to their message instead."
        )
        return None
    duration = _parse_duration(args[1])
    if duration is None:
        await msg.reply_text("Invalid time — use a number + m/h/d/w, e.g. 30m, 2h, 1d, 1w.")
        return None
    uid, label = resolved
    return uid, label, duration, " ".join(args[2:]).strip()


async def _target_is_protected(update: Update, context: ContextTypes.DEFAULT_TYPE, target_id: int) -> bool:
    """True for the bot itself or any owner/admin — these commands must never act on them,
    so a misfired blocklist word or a mistaken command can't lock mods out of their own group."""
    if target_id == context.bot.id:
        return True
    try:
        m = await context.bot.get_chat_member(update.effective_chat.id, target_id)
    except Exception:
        return False
    return m.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR)


_MUTE_PERMISSIONS = ChatPermissions(
    can_send_messages=False,
    can_send_audios=False,
    can_send_documents=False,
    can_send_photos=False,
    can_send_videos=False,
    can_send_video_notes=False,
    can_send_voice_notes=False,
    can_send_polls=False,
    can_send_other_messages=False,
    can_add_web_page_previews=False,
)

_UNMUTE_FALLBACK_PERMISSIONS = ChatPermissions(
    can_send_messages=True,
    can_send_audios=True,
    can_send_documents=True,
    can_send_photos=True,
    can_send_videos=True,
    can_send_video_notes=True,
    can_send_voice_notes=True,
    can_send_polls=True,
    can_send_other_messages=True,
    can_add_web_page_previews=True,
)


# =============================================================================
# Generic confirmation flow — used by /ban, /removeuser, /broadcast: irreversible or
# broad-blast-radius actions that shouldn't fire from a single fat-fingered command.
# In-memory only (not Mongo): a pending confirmation is meant to be acted on within
# seconds by the same admin who's mid-conversation with the bot, so losing it on a
# redeploy just means re-running the command — not worth the persistence overhead.
# =============================================================================

_PENDING_CONFIRMATION_TTL_SECONDS = 120
_pending_confirmations: dict[str, dict] = {}  # token -> {kind, chat_id, issuer_id, payload, expires_mono}


def _register_pending_confirmation(kind: str, chat_id: int, issuer_id: int, payload: dict) -> str:
    token = uuid.uuid4().hex[:12]
    _pending_confirmations[token] = {
        "kind": kind,
        "chat_id": chat_id,
        "issuer_id": issuer_id,
        "payload": payload,
        "expires_mono": time.monotonic() + _PENDING_CONFIRMATION_TTL_SECONDS,
    }
    return token


def _pop_valid_confirmation(token: str, clicker_id: int) -> dict | None:
    """Returns the pending confirmation dict if the token exists, hasn't expired, and the
    clicker is the same admin who issued the original command — otherwise None. Always
    removes the token (one-shot; a stale/foreign click can't be replayed)."""
    entry = _pending_confirmations.pop(token, None)
    if entry is None:
        return None
    if time.monotonic() > entry["expires_mono"]:
        return None
    if entry["issuer_id"] != clicker_id:
        # Put it back — a different admin clicking shouldn't consume/invalidate it for
        # the person who actually needs to confirm.
        _pending_confirmations[token] = entry
        return "forbidden"
    return entry


def _confirm_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Confirm", callback_data=f"confirm:{token}"),
                InlineKeyboardButton("❌ Cancel", callback_data=f"cancel:{token}"),
            ]
        ]
    )


async def on_confirmation_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data or not query.from_user:
        return
    action, _, token = query.data.partition(":")
    if action not in ("confirm", "cancel") or not token:
        return

    if action == "cancel":
        entry = _pending_confirmations.pop(token, None)
        if entry is None:
            await query.answer("This confirmation has expired.")
            return
        if entry["issuer_id"] != query.from_user.id:
            await query.answer("Only the admin who ran this command can cancel it.", show_alert=True)
            _pending_confirmations[token] = entry
            return
        await query.answer("Cancelled.")
        try:
            await query.edit_message_text("❌ Cancelled — no action taken.")
        except Exception:
            pass
        return

    entry = _pop_valid_confirmation(token, query.from_user.id)
    if entry == "forbidden":
        await query.answer("Only the admin who ran this command can confirm it.", show_alert=True)
        return
    if entry is None:
        await query.answer("This confirmation has expired — please re-run the command.", show_alert=True)
        try:
            await query.edit_message_text("⌛ This confirmation expired. Please re-run the command.")
        except Exception:
            pass
        return

    await query.answer("Working on it…")
    kind = entry["kind"]
    payload = entry["payload"]
    chat_id = entry["chat_id"]
    actor = query.from_user

    if kind == "ban":
        target_id = payload["target_id"]
        target_label = payload["target_label"]
        reason = payload["reason"]
        try:
            await context.bot.ban_chat_member(chat_id, target_id)
        except Exception:
            logger.exception("Confirmed ban failed chat_id=%s target=%s", chat_id, target_id)
            await _safe_edit(query, "❌ Ban failed — check that I'm an admin with ban rights.")
            return
        await asyncio.to_thread(
            dbmod.log_mod_action, chat_id, "ban", target_id, target_label, actor.id, _user_label(actor), reason
        )
        safe = html.escape(target_label, quote=False)
        safe_reason = html.escape(reason, quote=False) if reason else "No reason given"
        await _safe_edit(query, f"🚫 Banned {safe}\nReason: {safe_reason}")

    elif kind == "removeuser":
        target_id = payload["target_id"]
        target_label = payload["target_label"]
        group_id = payload["group_id"]
        group_title = payload.get("group_title") or str(group_id)
        try:
            # No message is sent to the group. A ban also removes the user from the group
            # and blocks them from viewing it or rejoining.
            await context.bot.ban_chat_member(group_id, target_id)
        except Exception:
            logger.exception("Silent ban failed group_id=%s target=%s", group_id, target_id)
            await _safe_edit(query, "❌ Couldn't ban — check that I'm an admin in that group with the 'Ban users' right.")
            return
        await asyncio.to_thread(
            dbmod.log_mod_action, group_id, "ban", target_id, target_label, actor.id, _user_label(actor),
            "removed by bot admin (/removeuser)",
        )
        await _safe_edit(
            query,
            f"🚫 <b>{html.escape(target_label, quote=False)}</b> (<code>{target_id}</code>) is permanently banned "
            f"from {html.escape(group_title, quote=False)}.\nNothing was posted in the group.",
        )

    elif kind == "broadcast":
        # Runs in the background with a live count; see broadcast.py.
        context.application.create_task(broadcast.run(
            context.bot, query, payload["users"], payload["source_chat_id"],
            payload.get("source_message_id"), payload.get("text_arg")))

    elif kind == "linkcode":
        err = await asyncio.to_thread(
            dbmod.link_codes, chat_id, payload["meet_code"], payload["tg_code"], actor.id
        )
        if err:
            await _safe_edit(query, f"❌ {html.escape(err, quote=False)}")
        else:
            await _safe_edit(
                query,
                f"✅ Linked Meet #{payload['meet_code']} ↔ Telegram #{payload['tg_code']}. History merged.",
            )

    elif kind == "setstat":
        err, plan = await asyncio.to_thread(
            dbmod.apply_stat_edit, chat_id, payload["user_id"], payload["field"], payload["value"]
        )
        if err:
            await _safe_edit(query, f"❌ {html.escape(err, quote=False)}")
        else:
            await asyncio.to_thread(
                dbmod.log_mod_action, chat_id, "setstat", payload["user_id"], plan["name"],
                actor.id, _user_label(actor), f"{payload['label']}: {plan['old']} -> {plan['new']}",
            )
            await _safe_edit(
                query,
                f"✅ {payload['label']} for {html.escape(plan['name'], quote=False)}: {plan['old']} → {plan['new']}",
            )


async def _safe_edit(query, text: str) -> None:
    try:
        await query.edit_message_text(text, parse_mode="HTML")
    except Exception:
        logger.debug("Confirmation: couldn't edit message after action")


async def _apply_punishment(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    target_id: int,
    target_label: str,
    mode: str,
    by_id: int | None = None,
    by_name: str = "",
    reason: str = "",
) -> str:
    """Executes ban/mute/kick on target_id and returns a short description for the reply.
    Shared by /warn (once the warn limit is hit) and blocklist enforcement. Records the
    action to the mod log; by_id/by_name default to the bot itself for automatic
    enforcement (blocklist), or should be passed explicitly for admin-triggered actions
    (e.g. /warn hitting its limit) so /modlog attributes it correctly."""
    chat_id = update.effective_chat.id
    safe = html.escape(target_label, quote=False)
    actor_id = by_id if by_id is not None else context.bot.id
    actor_name = by_name or "Bot (automatic)"
    try:
        if mode == "ban":
            await context.bot.ban_chat_member(chat_id, target_id)
            result = f"{safe} banned"
        elif mode == "mute":
            await context.bot.restrict_chat_member(chat_id, target_id, permissions=_MUTE_PERMISSIONS)
            result = f"{safe} muted"
        elif mode == "kick":
            await context.bot.ban_chat_member(chat_id, target_id)
            await context.bot.unban_chat_member(chat_id, target_id)
            result = f"{safe} kicked"
        else:
            return f"no action taken for {safe} (unknown mode {mode})"
    except Exception:
        logger.exception("Punishment action failed mode=%s chat_id=%s target=%s", mode, chat_id, target_id)
        return f"couldn't act on {safe} (check my admin rights)"

    await asyncio.to_thread(
        dbmod.log_mod_action, chat_id, mode, target_id, target_label, actor_id, actor_name, reason
    )
    return result


# --- /warn, /warns, /resetwarn, /warnlimit, /warnmode -----------------------


async def cmd_warn(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can warn users.")
        return

    resolved = await _resolve_target_and_reason(update, context)
    if resolved is None:
        return
    target_id, target_label, reason = resolved
    if await _target_is_protected(update, context, target_id):
        await _reply_autodelete(update, context, "I can't warn an admin.")
        return

    settings = await asyncio.to_thread(dbmod.get_chat_mod_settings, chat.id)

    # Always add the warning first (this increments the total history)
    await asyncio.to_thread(
        dbmod.add_warning,
        chat.id,
        target_id,
        target_label,
        reason,
        update.effective_user.id,
        _user_label(update.effective_user),
    )

    await asyncio.to_thread(
        dbmod.log_mod_action, chat.id, "warn", target_id, target_label,
        update.effective_user.id, _user_label(update.effective_user), reason,
    )

    # Now get the ACTIVE warning count (after the watermark)
    active_count, active_entries, stored_name = await asyncio.to_thread(
        dbmod.get_warnings, chat.id, target_id
    )
    # Use active_count for the limit check
    limit = settings["warn_limit"]

    safe_target = html.escape(target_label, quote=False)
    safe_reason = html.escape(reason, quote=False) if reason else "No reason given"

    if active_count >= limit:
        action_text = await _apply_punishment(
            update, context, target_id, target_label, settings["warn_mode"],
            by_id=update.effective_user.id,
            by_name=_user_label(update.effective_user),
            reason="warn limit reached",
        )
        # Reset the active warnings (sets the watermark to now)
        await asyncio.to_thread(dbmod.reset_warnings, chat.id, target_id)
        lines = [
            f"⚠️ Warned {safe_target} ({active_count}/{limit})",
            f"Reason: {safe_reason}",
            "",
            f"🚫 Warn limit reached — {action_text}. Warnings reset."
        ]
    else:
        mode_word = {"ban": "banned", "mute": "muted", "kick": "kicked"}.get(
            settings["warn_mode"], settings["warn_mode"]
        )
        lines = [
            f"⚠️ Warned {safe_target} ({active_count}/{limit})",
            f"Reason: {safe_reason}",
            "",
            f"<i>Reaching {limit}/{limit} warnings will get you automatically {mode_word}.</i>"
        ]

    await _reply_autodelete(update, context, "\n".join(lines), parse_mode="HTML") 
    

async def cmd_warns(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: check a user's warnings (their own, or any member's)."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can check warnings.")
        return

    args = context.args or []
    if update.message.reply_to_message and update.message.reply_to_message.from_user:
        u = update.message.reply_to_message.from_user
        target_id, target_label = u.id, _user_label(u)
    elif args:
        resolved = await _resolve_user_ref(context, chat.id, args[0])
        if resolved is None:
            await _reply_autodelete(update, context, f"Couldn't resolve {html.escape(args[0], quote=False)}.")
            return
        target_id, target_label = resolved
    elif update.effective_user:
        target_id, target_label = update.effective_user.id, _user_label(update.effective_user)
    else:
        return

    count, entries, stored_name = await asyncio.to_thread(dbmod.get_warnings, chat.id, target_id)
    label = stored_name or target_label
    safe = html.escape(label, quote=False)
    if count == 0:
        await _reply_autodelete(update, context, f"{safe} has no warnings.", parse_mode="HTML")
        return

    settings = await asyncio.to_thread(dbmod.get_chat_mod_settings, chat.id)
    lines = [f"⚠️ <b>{safe}</b> — {count}/{settings['warn_limit']} warning(s)", ""]
    for i, e in enumerate(entries[-10:], start=1):
        reason = html.escape(e.get("reason") or "No reason given", quote=False)
        lines.append(f"{i}. {reason}")
    if count > 10:
        lines.append("")
        lines.append(f"<i>+ {count - 10} more not shown.</i>")
    await _reply_autodelete(update, context, "\n".join(lines), parse_mode="HTML")


async def cmd_resetwarn(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can reset warnings.")
        return

    args = context.args or []
    if update.message.reply_to_message and update.message.reply_to_message.from_user:
        u = update.message.reply_to_message.from_user
        target_id, target_label = u.id, _user_label(u)
    elif args:
        resolved = await _resolve_user_ref(context, chat.id, args[0])
        if resolved is None:
            await _reply_autodelete(update, context, f"Couldn't resolve {html.escape(args[0], quote=False)}.")
            return
        target_id, target_label = resolved
    else:
        await _reply_autodelete(update, context, "Reply to a user, or give their user id / @username.")
        return

    cleared = await asyncio.to_thread(dbmod.reset_warnings, chat.id, target_id)
    if cleared:
        await asyncio.to_thread(
            dbmod.log_mod_action, chat.id, "resetwarn", target_id, target_label,
            update.effective_user.id, _user_label(update.effective_user), "",
        )
    safe = html.escape(target_label, quote=False)
    text = f"Warnings cleared for {safe}." if cleared else f"{safe} had no warnings."
    await _reply_autodelete(update, context, text, parse_mode="HTML")


async def cmd_warnlimit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can view or change this.")
        return
    settings = await asyncio.to_thread(dbmod.get_chat_mod_settings, chat.id)
    if not context.args:
        await _reply_autodelete(update, context, f"Current warn limit: {settings['warn_limit']}")
        return
    try:
        limit = int(context.args[0])
    except ValueError:
        await _reply_autodelete(update, context, "Usage: /warnlimit <number>")
        return
    if limit < 1:
        await _reply_autodelete(update, context, "Warn limit must be at least 1.")
        return
    await asyncio.to_thread(dbmod.set_warn_limit, chat.id, limit)
    await _reply_autodelete(update, context, f"Warn limit set to {limit}.")


async def cmd_warnmode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can view or change this.")
        return
    settings = await asyncio.to_thread(dbmod.get_chat_mod_settings, chat.id)
    if not context.args:
        await _reply_autodelete(
            update, context,
            f"Current warn mode: {settings['warn_mode']}\nOptions: {', '.join(WARN_MODES)}",
        )
        return
    mode = context.args[0].lower()
    if mode not in WARN_MODES:
        await _reply_autodelete(update, context, f"Invalid mode. Options: {', '.join(WARN_MODES)}")
        return
    await asyncio.to_thread(dbmod.set_warn_mode, chat.id, mode)
    await _reply_autodelete(update, context, f"Warn mode set to {mode}.")


# --- /ban, /tban, /unban, /kick ----------------------------------------------


async def cmd_ban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can ban users.")
        return
    resolved = await _resolve_target_and_reason(update, context)
    if resolved is None:
        return
    target_id, target_label, reason = resolved
    if await _target_is_protected(update, context, target_id):
        await _reply_autodelete(update, context, "I can't ban an admin.")
        return

    # Irreversible + broad-impact action: require an inline confirmation before executing,
    # so a fat-fingered id/@username can't permanently ban the wrong person by accident.
    token = _register_pending_confirmation(
        "ban", chat.id, update.effective_user.id,
        {"target_id": target_id, "target_label": target_label, "reason": reason},
    )
    safe_target = html.escape(target_label, quote=False)
    await update.message.reply_text(
        f"⚠️ Permanently ban {safe_target}?",
        parse_mode="HTML",
        reply_markup=_confirm_keyboard(token),
    )


async def cmd_tban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can ban users.")
        return
    resolved = await _resolve_target_time_reason(update, context)
    if resolved is None:
        return
    target_id, target_label, duration, reason = resolved
    if await _target_is_protected(update, context, target_id):
        await _reply_autodelete(update, context, "I can't ban an admin.")
        return
    # Telegram itself lifts the ban at until_date — no scheduler/job needed on our side,
    # and it survives bot restarts/redeploys since Telegram enforces it server-side.
    until = _clamp_until(duration)
    try:
        await context.bot.ban_chat_member(chat.id, target_id, until_date=until)
    except Exception:
        logger.exception("tban failed chat_id=%s target=%s", chat.id, target_id)
        await _reply_autodelete(update, context, "Couldn't ban — check that I'm an admin with ban rights.")
        return
    await asyncio.to_thread(
        dbmod.log_mod_action, chat.id, "tban", target_id, target_label,
        update.effective_user.id, _user_label(update.effective_user), reason,
    )
    safe = html.escape(target_label, quote=False)
    safe_reason = html.escape(reason, quote=False) if reason else "No reason given"
    await _reply_autodelete(
        update, context,
        f"🚫 Banned {safe} for {_format_duration(int(duration.total_seconds()))}\n"
        f"Auto-unbanned at: {until.strftime('%d %b %Y %H:%M UTC')}\n"
        f"Reason: {safe_reason}",
        parse_mode="HTML",
    )


async def cmd_unban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can unban users.")
        return
    args = context.args or []
    if update.message.reply_to_message and update.message.reply_to_message.from_user:
        u = update.message.reply_to_message.from_user
        target_id, target_label = u.id, _user_label(u)
    elif args:
        resolved = await _resolve_user_ref(context, chat.id, args[0])
        if resolved is None:
            await _reply_autodelete(update, context, f"Couldn't resolve {html.escape(args[0], quote=False)}.")
            return
        target_id, target_label = resolved
    else:
        await _reply_autodelete(update, context, "Usage: /unban <user_id or @username>")
        return
    try:
        await context.bot.unban_chat_member(chat.id, target_id, only_if_banned=True)
    except Exception:
        logger.exception("unban failed chat_id=%s target=%s", chat.id, target_id)
        await _reply_autodelete(update, context, "Couldn't unban — check that I'm an admin with ban rights.")
        return
    await asyncio.to_thread(
        dbmod.log_mod_action, chat.id, "unban", target_id, target_label,
        update.effective_user.id, _user_label(update.effective_user), "",
    )
    safe = html.escape(target_label, quote=False)
    await _reply_autodelete(update, context, f"✅ Unbanned {safe}.", parse_mode="HTML")


async def cmd_kick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can kick users.")
        return
    resolved = await _resolve_target_and_reason(update, context)
    if resolved is None:
        return
    target_id, target_label, reason = resolved
    if await _target_is_protected(update, context, target_id):
        await _reply_autodelete(update, context, "I can't kick an admin.")
        return
    try:
        # ban immediately followed by unban = removed from the group but free to rejoin
        await context.bot.ban_chat_member(chat.id, target_id)
        await context.bot.unban_chat_member(chat.id, target_id)
    except Exception:
        logger.exception("kick failed chat_id=%s target=%s", chat.id, target_id)
        await _reply_autodelete(update, context, "Couldn't kick — check that I'm an admin with ban rights.")
        return
    await asyncio.to_thread(
        dbmod.log_mod_action, chat.id, "kick", target_id, target_label,
        update.effective_user.id, _user_label(update.effective_user), reason,
    )
    safe = html.escape(target_label, quote=False)
    safe_reason = html.escape(reason, quote=False) if reason else "No reason given"
    await _reply_autodelete(update, context, f"👢 Kicked {safe}\nReason: {safe_reason}", parse_mode="HTML")


# --- /mute, /tmute, /unmute --------------------------------------------------


async def cmd_mute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can mute users.")
        return
    resolved = await _resolve_target_and_reason(update, context)
    if resolved is None:
        return
    target_id, target_label, reason = resolved
    if await _target_is_protected(update, context, target_id):
        await _reply_autodelete(update, context, "I can't mute an admin.")
        return
    try:
        await context.bot.restrict_chat_member(chat.id, target_id, permissions=_MUTE_PERMISSIONS)
    except Exception:
        logger.exception("mute failed chat_id=%s target=%s", chat.id, target_id)
        await _reply_autodelete(update, context, "Couldn't mute — check that I'm an admin with restrict rights.")
        return
    await asyncio.to_thread(
        dbmod.log_mod_action, chat.id, "mute", target_id, target_label,
        update.effective_user.id, _user_label(update.effective_user), reason,
    )
    safe = html.escape(target_label, quote=False)
    safe_reason = html.escape(reason, quote=False) if reason else "No reason given"
    await _reply_autodelete(update, context, f"🔇 Muted {safe}\nReason: {safe_reason}", parse_mode="HTML")


async def cmd_tmute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can mute users.")
        return
    resolved = await _resolve_target_time_reason(update, context)
    if resolved is None:
        return
    target_id, target_label, duration, reason = resolved
    if await _target_is_protected(update, context, target_id):
        await _reply_autodelete(update, context, "I can't mute an admin.")
        return
    until = _clamp_until(duration)
    try:
        await context.bot.restrict_chat_member(
            chat.id, target_id, permissions=_MUTE_PERMISSIONS, until_date=until
        )
    except Exception:
        logger.exception("tmute failed chat_id=%s target=%s", chat.id, target_id)
        await _reply_autodelete(update, context, "Couldn't mute — check that I'm an admin with restrict rights.")
        return
    await asyncio.to_thread(
        dbmod.log_mod_action, chat.id, "tmute", target_id, target_label,
        update.effective_user.id, _user_label(update.effective_user), reason,
    )
    safe = html.escape(target_label, quote=False)
    safe_reason = html.escape(reason, quote=False) if reason else "No reason given"
    await _reply_autodelete(
        update, context,
        f"🔇 Muted {safe} for {_format_duration(int(duration.total_seconds()))}\n"
        f"Auto-unmuted at: {until.strftime('%d %b %Y %H:%M UTC')}\n"
        f"Reason: {safe_reason}",
        parse_mode="HTML",
    )


async def cmd_unmute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can unmute users.")
        return
    args = context.args or []
    if update.message.reply_to_message and update.message.reply_to_message.from_user:
        u = update.message.reply_to_message.from_user
        target_id, target_label = u.id, _user_label(u)
    elif args:
        resolved = await _resolve_user_ref(context, chat.id, args[0])
        if resolved is None:
            await _reply_autodelete(update, context, f"Couldn't resolve {html.escape(args[0], quote=False)}.")
            return
        target_id, target_label = resolved
    else:
        await _reply_autodelete(update, context, "Reply to a user, or give their user id / @username.")
        return

    try:
        # Restore this group's actual default permissions if we can read them,
        # rather than always granting the maximal permission set.
        restore = _UNMUTE_FALLBACK_PERMISSIONS
        try:
            group_chat = await context.bot.get_chat(chat.id)
            if group_chat.permissions:
                restore = group_chat.permissions
        except Exception:
            pass
        await context.bot.restrict_chat_member(chat.id, target_id, permissions=restore)
    except Exception:
        logger.exception("unmute failed chat_id=%s target=%s", chat.id, target_id)
        await _reply_autodelete(update, context, "Couldn't unmute — check that I'm an admin with restrict rights.")
        return
    await asyncio.to_thread(
        dbmod.log_mod_action, chat.id, "unmute", target_id, target_label,
        update.effective_user.id, _user_label(update.effective_user), "",
    )
    safe = html.escape(target_label, quote=False)
    await _reply_autodelete(update, context, f"🔊 Unmuted {safe}.", parse_mode="HTML")


# --- Blocklist: /blocklist, /addblocklist, /unblocklist, /blocklistmode -----


async def cmd_blocklist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: view the current blocklisted words."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can view the blocklist.")
        return
    words, mode = await asyncio.to_thread(dbmod.get_blocklist, chat.id)
    if not words:
        await _reply_autodelete(
            update, context,
            f"No blocklisted words yet.\nMode: {mode}\n\nAdd some with /addblocklist word1 word2 ...",
        )
        return
    safe_words = "\n".join(f"• {html.escape(w, quote=False)}" for w in words)
    await _reply_autodelete(
        update, context,
        f"🚫 <b>Blocklisted words</b> ({len(words)})\nMode: <b>{html.escape(mode, quote=False)}</b>\n\n{safe_words}",
        parse_mode="HTML",
    )


async def cmd_addblocklist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can edit the blocklist.")
        return
    if not context.args:
        await _reply_autodelete(update, context, "Usage: /addblocklist word1 word2 ...")
        return
    added = await asyncio.to_thread(dbmod.add_blocklist_words, chat.id, context.args)
    if not added:
        await _reply_autodelete(update, context, "Those word(s) are already blocklisted.")
        return
    safe = ", ".join(html.escape(w, quote=False) for w in added)
    await _reply_autodelete(update, context, f"Added to blocklist: {safe}", parse_mode="HTML")


async def cmd_unblocklist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can edit the blocklist.")
        return
    if not context.args:
        await _reply_autodelete(update, context, "Usage: /unblocklist word1 word2 ...")
        return
    removed = await asyncio.to_thread(dbmod.remove_blocklist_words, chat.id, context.args)
    if not removed:
        await _reply_autodelete(update, context, "None of those word(s) were on the blocklist.")
        return
    safe = ", ".join(html.escape(w, quote=False) for w in removed)
    await _reply_autodelete(update, context, f"Removed from blocklist: {safe}", parse_mode="HTML")


async def cmd_blocklistmode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can view or change this.")
        return
    _words, mode = await asyncio.to_thread(dbmod.get_blocklist, chat.id)
    if not context.args:
        await _reply_autodelete(
            update, context,
            f"Current blocklist mode: {mode}\nOptions: {', '.join(BLOCKLIST_MODES)}",
        )
        return
    new_mode = context.args[0].lower()
    if new_mode not in BLOCKLIST_MODES:
        await _reply_autodelete(update, context, f"Invalid mode. Options: {', '.join(BLOCKLIST_MODES)}")
        return
    await asyncio.to_thread(dbmod.set_blocklist_mode, chat.id, new_mode)
    await _reply_autodelete(
        update, context,
        f"Blocklist mode set to {new_mode}.\n"
        f"<i>'delete' just removes the message; 'warn' also posts a notice (auto-deleted after 30s, "
        f"not a formal /warn); 'mute'/'kick'/'ban' further punish the sender.</i>",
        parse_mode="HTML",
    )


async def on_text_check_blocklist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs on every plain-text group message; deletes it (and optionally punishes the
    sender) if it contains a blocklisted word. Registered in a separate handler group
    (group=1) so it always runs alongside whatever fires in the default group (group=0),
    instead of competing with other MessageHandlers for "first match wins"."""
    msg = update.effective_message  # also fires for edited messages
    text = ((msg.text or msg.caption) if msg else None) or ""
    if not msg or not text or not msg.from_user or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        return

    # Never act on admins/owners — a bad blocklist word must not be able to gag the mods.
    # (Checked only after a word matched, so ordinary messages cost no Telegram API call.)
    matched = await asyncio.to_thread(dbmod.find_blocked_word, chat.id, text)
    if not matched:
        return
    if await _message_sender_is_admin(update, context):  # includes anonymous admins
        return

    try:
        await msg.delete()
    except Exception:
        logger.debug(
            "Blocklist: couldn't delete message chat_id=%s (bot may lack delete rights)", chat.id
        )

    _words, mode = await asyncio.to_thread(dbmod.get_blocklist, chat.id)
    if mode == "delete":
        return

    target_id = msg.from_user.id
    target_label = _user_label(msg.from_user)

    if mode == "warn":
        # Just an informational notice — does NOT call dbmod.add_warning, so this never
        # counts toward /warnlimit or triggers /warnmode's auto-punishment. The notice
        # itself is cleaned up automatically after 30s so it doesn't clutter the chat.
        safe = html.escape(target_label, quote=False)
        text = f"⚠️ {safe}, your message was deleted — it contained a blocklisted word."
        try:
            notice = await context.bot.send_message(chat.id, text, parse_mode="HTML")
        except Exception:
            logger.debug("Blocklist warn notice failed chat_id=%s", chat.id)
            return
        jq = context.job_queue
        if jq is not None:
            jq.run_once(
                _delete_messages_later,
                when=30,
                data={"chat_id": chat.id, "message_ids": [notice.message_id]},
                name=f"blocklist-warn-notice-{chat.id}-{notice.message_id}",
            )
        return

    action_text = await _apply_punishment(
        update, context, target_id, target_label, mode, reason=f"blocklisted word ({matched})"
    )
    await context.bot.send_message(
        chat.id,
        f"🚫 Message deleted — it contained a blocklisted word. {action_text}.",
        parse_mode="HTML",
    )


# --- Filters: /filter, /filters, /stop --------------------------------------
#
# Filters store the exact MessageEntity list (bold/italic/spacing/etc.) instead of
# plain joined text, and can save any message type (photo/video/sticker/document/
# animation/voice/audio/video_note), not just text — matching Rose's real /filter,
# which lets you reply to any message with /filter <keyword> to save it verbatim.


def _entity_to_dict(e: MessageEntity) -> dict:
    d: dict = {"type": e.type, "offset": e.offset, "length": e.length}
    if e.url:
        d["url"] = e.url
    if e.language:
        d["language"] = e.language
    if e.custom_emoji_id:
        d["custom_emoji_id"] = e.custom_emoji_id
    # text_mention (entity.user) isn't fully reconstructable without re-fetching the
    # user, so it's intentionally dropped here — the visible text is kept, only the
    # clickable-mention behavior of that one entity type is lost.
    return d


def _dict_to_entity(d: dict) -> MessageEntity:
    return MessageEntity(
        type=d["type"],
        offset=d["offset"],
        length=d["length"],
        url=d.get("url"),
        language=d.get("language"),
        custom_emoji_id=d.get("custom_emoji_id"),
    )


def _filter_data_from_message(msg) -> dict | None:
    """Builds filter storage data from any message type. Caption/text entities are
    kept as-is (already correctly offset for that message)."""
    def _ents(entities) -> list[dict]:
        return [_entity_to_dict(e) for e in (entities or [])]

    if msg.photo:
        return {"type": "photo", "file_id": msg.photo[-1].file_id, "text": msg.caption, "entities": _ents(msg.caption_entities)}
    if msg.video:
        return {"type": "video", "file_id": msg.video.file_id, "text": msg.caption, "entities": _ents(msg.caption_entities)}
    if msg.animation:
        return {"type": "animation", "file_id": msg.animation.file_id, "text": msg.caption, "entities": _ents(msg.caption_entities)}
    if msg.document:
        return {"type": "document", "file_id": msg.document.file_id, "text": msg.caption, "entities": _ents(msg.caption_entities)}
    if msg.sticker:
        return {"type": "sticker", "file_id": msg.sticker.file_id, "text": None, "entities": []}
    if msg.voice:
        return {"type": "voice", "file_id": msg.voice.file_id, "text": msg.caption, "entities": _ents(msg.caption_entities)}
    if msg.audio:
        return {"type": "audio", "file_id": msg.audio.file_id, "text": msg.caption, "entities": _ents(msg.caption_entities)}
    if msg.video_note:
        return {"type": "video_note", "file_id": msg.video_note.file_id, "text": None, "entities": []}
    if msg.text:
        return {"type": "text", "file_id": None, "text": msg.text, "entities": _ents(msg.entities)}
    return None


_FILTER_BODY_RE = re.compile(r"^(\S+)(\s+)(.*)$", re.DOTALL)


def _extract_filter_command_body(msg) -> tuple[str, str, list] | None:
    """(keyword, body_text, body_entities) parsed straight from the raw message text,
    preserving exact whitespace/newlines and formatting in body_text — unlike
    context.args, which collapses runs of whitespace and discards entity offsets
    entirely (that's what made bold/spacing get lost on /filter before this fix).

    Entity offsets are Telegram's own UTF-16 code-unit offsets into msg.text; slicing
    at a purely-ASCII prefix ("/filter <keyword> ") keeps that offset arithmetic exact
    (each ASCII char = 1 UTF-16 unit), which covers the normal case. A keyword itself
    containing astral characters (rare — most emoji are fine, some are astral) could
    shift things very slightly; not worth the extra complexity for that edge case."""
    text = msg.text or ""
    if not text.startswith("/"):
        return None
    parts = text.split(None, 1)
    if len(parts) < 2:
        return None
    command_token_end = len(parts[0])
    idx = command_token_end
    while idx < len(text) and text[idx].isspace():
        idx += 1
    rest = text[idx:]
    rest_start = idx

    m = _FILTER_BODY_RE.match(rest)
    if not m:
        return None
    keyword = m.group(1)
    body_start = rest_start + m.start(3)
    body_text = text[body_start:]

    body_entities = []
    for e in (msg.entities or []):
        if e.offset >= body_start:
            body_entities.append(
                MessageEntity(
                    type=e.type,
                    offset=e.offset - body_start,
                    length=e.length,
                    url=e.url,
                    language=e.language,
                    custom_emoji_id=e.custom_emoji_id,
                )
            )
    return keyword, body_text, body_entities


async def cmd_filter(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only. Two forms:
    - /filter <keyword> <reply text>  — saves formatted text exactly as typed.
    - Reply to any message with /filter <keyword>  — saves that message verbatim
      (photo, video, sticker, document, animation, voice, audio, video note, or text)."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can add filters.")
        return

    reply = update.message.reply_to_message
    if reply is not None:
        if not context.args:
            await _reply_autodelete(update, context, "Usage (replying to a message): /filter <keyword>")
            return
        keyword = context.args[0]
        filter_data = _filter_data_from_message(reply)
        if filter_data is None:
            await _reply_autodelete(update, context, "I can't save that message type as a filter.")
            return
    else:
        parsed = _extract_filter_command_body(update.message)
        if parsed is None:
            await _reply_autodelete(
                update, context,
                "Usage: /filter <keyword> <reply text>\n"
                "Or reply to any message (text, photo, video, sticker, document, ...) with /filter <keyword>",
            )
            return
        keyword, body_text, body_entities = parsed
        filter_data = {
            "type": "text",
            "file_id": None,
            "text": body_text,
            "entities": [_entity_to_dict(e) for e in body_entities],
        }

    if "." in keyword or keyword.startswith("$"):
        await _reply_autodelete(
            update, context,
            "Filter keywords can't contain a dot (.) or start with $. Use a plain word instead.",
        )
        return
    await asyncio.to_thread(dbmod.add_filter, chat.id, keyword, filter_data)
    safe_kw = html.escape(keyword.lower(), quote=False)
    await _reply_autodelete(update, context, f"Filter saved for \"{safe_kw}\".", parse_mode="HTML")


async def cmd_filters(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: list saved filter keywords."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can view filters.")
        return
    filters_map = await asyncio.to_thread(dbmod.get_filters, chat.id)
    if not filters_map:
        await _reply_autodelete(update, context, "No filters saved yet.\n\nAdd one with /filter keyword reply text")
        return
    safe_words = "\n".join(f"• {html.escape(k, quote=False)}" for k in sorted(filters_map))
    await _reply_autodelete(
        update, context,
        f"🔎 <b>Filters</b> ({len(filters_map)})\n\n{safe_words}",
        parse_mode="HTML",
    )


async def cmd_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: /stop <keyword> — removes a saved filter."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can remove filters.")
        return
    if not context.args:
        await _reply_autodelete(update, context, "Usage: /stop <keyword>")
        return
    keyword = context.args[0]
    removed = await asyncio.to_thread(dbmod.remove_filter, chat.id, keyword)
    safe_kw = html.escape(keyword.lower(), quote=False)
    text = f"Filter \"{safe_kw}\" removed." if removed else f"No filter found for \"{safe_kw}\"."
    await _reply_autodelete(update, context, text, parse_mode="HTML")


async def _send_filter_response(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, reply_to_message_id: int, filter_data: dict
) -> None:
    ftype = filter_data.get("type", "text")
    text = filter_data.get("text")
    entities = [
        _dict_to_entity(d) for d in (filter_data.get("entities") or []) if d.get("type") != "text_mention"
    ] or None
    file_id = filter_data.get("file_id")
    try:
        if ftype == "text":
            await context.bot.send_message(
                chat_id, text or "", entities=entities, reply_to_message_id=reply_to_message_id
            )
        elif ftype == "photo":
            await context.bot.send_photo(
                chat_id, photo=file_id, caption=text, caption_entities=entities, reply_to_message_id=reply_to_message_id
            )
        elif ftype == "video":
            await context.bot.send_video(
                chat_id, video=file_id, caption=text, caption_entities=entities, reply_to_message_id=reply_to_message_id
            )
        elif ftype == "animation":
            await context.bot.send_animation(
                chat_id, animation=file_id, caption=text, caption_entities=entities, reply_to_message_id=reply_to_message_id
            )
        elif ftype == "document":
            await context.bot.send_document(
                chat_id, document=file_id, caption=text, caption_entities=entities, reply_to_message_id=reply_to_message_id
            )
        elif ftype == "sticker":
            await context.bot.send_sticker(chat_id, sticker=file_id, reply_to_message_id=reply_to_message_id)
        elif ftype == "voice":
            await context.bot.send_voice(
                chat_id, voice=file_id, caption=text, caption_entities=entities, reply_to_message_id=reply_to_message_id
            )
        elif ftype == "audio":
            await context.bot.send_audio(
                chat_id, audio=file_id, caption=text, caption_entities=entities, reply_to_message_id=reply_to_message_id
            )
        elif ftype == "video_note":
            await context.bot.send_video_note(chat_id, video_note=file_id, reply_to_message_id=reply_to_message_id)
    except Exception:
        logger.exception("Filter response failed chat_id=%s type=%s", chat_id, ftype)


async def on_text_check_filters(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs on every plain-text group message; sends the saved response if the text
    contains a filter keyword. Registered in its own handler group (group=2) so it
    always runs independently of on_text_check_blocklist (group=1) and the default
    command dispatch (group=0)."""
    msg = update.message
    if not msg or not msg.text or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        return
    match = await asyncio.to_thread(dbmod.find_filter_match, chat.id, msg.text)
    if not match:
        return
    _keyword, filter_data = match
    await _send_filter_response(context, chat.id, msg.message_id, filter_data)




# =============================================================================
# Custom slash commands: /addcmd, /delcmd, /cmds + the /name handler
# Unlike filters, these only answer when someone types the command.
# =============================================================================

_CMD_NAME_RE = re.compile(r"^[a-z0-9_]{1,32}$")


def _builtin_command_names() -> set[str]:
    return set(HELP_COMMANDS.keys()) | {"start", "help", "gmeet_rec"}


async def cmd_addcmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group admin: /addcmd <name> <reply text>  — or reply to any message with /addcmd <name>."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can add commands.")
        return

    usage = (
        "Usage: /addcmd <name> <reply text>\n"
        "Or reply to any message (text, photo, video, ...) with /addcmd <name>\n"
        "Example: /addcmd rules Be kind. No spam."
    )
    reply = update.message.reply_to_message
    if reply is not None:
        if not context.args:
            await _reply_autodelete(update, context, usage)
            return
        raw_name = context.args[0]
        data = _filter_data_from_message(reply)
        if data is None:
            await _reply_autodelete(update, context, "I can't save that message type as a command.")
            return
    else:
        parsed = _extract_filter_command_body(update.message)
        if parsed is None:
            await _reply_autodelete(update, context, usage)
            return
        raw_name, body_text, body_entities = parsed
        data = {
            "type": "text",
            "file_id": None,
            "text": body_text,
            "entities": [_entity_to_dict(e) for e in body_entities],
        }

    name = raw_name.lstrip("/").lower()
    if not _CMD_NAME_RE.match(name):
        await _reply_autodelete(
            update, context,
            "Command names can only use letters, numbers and underscores (max 32), e.g. /addcmd rules ...",
        )
        return
    if name in _builtin_command_names():
        await _reply_autodelete(update, context, f"/{name} is a built-in command — pick another name.")
        return

    await asyncio.to_thread(dbmod.add_custom_command, chat.id, name, data)
    await _reply_autodelete(update, context, f"✅ Command /{name} saved. Anyone can now type /{name}.")


async def cmd_delcmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group admin: /delcmd <name>"""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can delete commands.")
        return
    if not context.args:
        await _reply_autodelete(update, context, "Usage: /delcmd <name>")
        return
    name = context.args[0].lstrip("/").lower()
    removed = await asyncio.to_thread(dbmod.remove_custom_command, chat.id, name)
    text = f"🗑️ Command /{name} deleted." if removed else f"No custom command /{name} found."
    await _reply_autodelete(update, context, text)


async def cmd_cmds(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Anyone: list this group's custom commands."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    cmds = await asyncio.to_thread(dbmod.get_custom_commands, chat.id)
    if not cmds:
        await _reply_autodelete(
            update, context,
            "No custom commands yet.\nAdmins can add one with /addcmd <name> <reply text>",
        )
        return
    lines = [f"📌 <b>Custom commands</b> ({len(cmds)})", ""]
    lines.extend(f"• /{n}" for n in sorted(cmds))
    await _reply_autodelete(update, context, "\n".join(lines), parse_mode="HTML")


async def on_custom_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs on every /command in a group (handler group=7, so it never competes with the
    real command handlers). Answers only if the command is a saved custom command."""
    msg = update.message
    if not msg or not msg.text or not update.effective_chat:
        return
    if update.effective_chat.type not in ("group", "supergroup"):
        return
    token = msg.text.split(None, 1)[0]
    if not token.startswith("/"):
        return
    name, _, target_bot = token[1:].partition("@")
    name = name.lower()
    if target_bot and target_bot.lower() != (context.bot.username or "").lower():
        return  # addressed to a different bot
    if not _CMD_NAME_RE.match(name) or name in _builtin_command_names():
        return
    data = await asyncio.to_thread(dbmod.get_custom_command, update.effective_chat.id, name)
    if not data:
        return
    await _send_filter_response(context, update.effective_chat.id, msg.message_id, data)
    


# =============================================================================
# Welcome messages: /setwelcome, /welcome, /resetwelcome
#
# Stored like filters ({"type", "text", "entities", "file_id"}) so bold/italic and
# media survive. Placeholders: {first} {last} {fullname} {username} {mention} {id}
# {chatname} {count}
# =============================================================================

_PLACEHOLDER_RE = re.compile(
    r"\{(first|last|fullname|username|mention|id|chatname|count)\}", re.IGNORECASE
)
_WELCOME_HELP = "Placeholders: {first} {last} {fullname} {username} {mention} {id} {chatname} {count}"


def _utf16_len(s: str) -> int:
    """Telegram entity offsets/lengths count UTF-16 code units, not Python characters."""
    return len(s.encode("utf-16-le")) // 2


def _render_placeholders(
    text: str, entities: list[dict], values: dict[str, str], mention_id: int | None
) -> tuple[str, list[dict]]:
    """Replace {placeholders} in `text` while keeping every formatting entity (bold,
    italic, links...) correctly positioned. {mention} becomes a clickable link to the user.

    Works right-to-left so offsets to the left of the current match are still valid, and
    shifts/stretches each entity by the length difference of the replacement."""
    ents = [dict(e) for e in entities]
    for m in reversed(list(_PLACEHOLDER_RE.finditer(text))):
        key = m.group(1).lower()
        token_len = _utf16_len(m.group(0))
        start = _utf16_len(text[: m.start()])
        end = start + token_len
        replacement = values.get(key, "")
        new_len = _utf16_len(replacement)
        delta = new_len - token_len
        for e in ents:
            if e["offset"] >= end:
                e["offset"] += delta
            elif e["offset"] <= start and e["offset"] + e["length"] >= end:
                e["length"] += delta
        if key == "mention" and mention_id is not None and new_len > 0:
            ents.append(
                {"type": "text_link", "offset": start, "length": new_len,
                 "url": f"tg://user?id={mention_id}"}
            )
        text = text[: m.start()] + replacement + text[m.end():]
    return text, [e for e in ents if e["length"] > 0]


def _extract_command_body(msg) -> tuple[str, list[dict]] | None:
    """(body_text, entity_dicts) for everything after the command token, keeping the
    exact formatting. Same offset logic as _extract_filter_command_body, minus the keyword."""
    text = msg.text or ""
    parts = text.split(None, 1)
    if len(parts) < 2:
        return None
    idx = len(parts[0])
    while idx < len(text) and text[idx].isspace():
        idx += 1
    body = text[idx:]
    if not body.strip():
        return None
    ents: list[dict] = []
    for e in (msg.entities or []):
        if e.offset >= idx:
            d = _entity_to_dict(e)
            d["offset"] = e.offset - idx
            ents.append(d)
    return body, ents


async def _send_welcome(context: ContextTypes.DEFAULT_TYPE, chat_id: int, user, chat_title: str = "") -> None:
    """Post this group's welcome message for `user`, if one is saved and switched on.
    Never raises: a broken welcome must not break joins."""
    try:
        enabled, data = await asyncio.to_thread(dbmod.get_welcome, chat_id)
        if not enabled or not data:
            return
        first = user.first_name or "there"
        last = user.last_name or ""
        values = {
            "first": first,
            "last": last,
            "fullname": f"{first} {last}".strip(),
            "username": f"@{user.username}" if user.username else first,
            "mention": first,
            "id": str(user.id),
            "chatname": chat_title or "this group",
            "count": "",
        }
        text = data.get("text") or ""
        if re.search(r"\{count\}", text, re.IGNORECASE):
            try:
                values["count"] = str(await context.bot.get_chat_member_count(chat_id))
            except Exception:
                values["count"] = ""
        entities = [e for e in (data.get("entities") or []) if e.get("type") != "text_mention"]
        if text:
            text, entities = _render_placeholders(text, entities, values, user.id)
        rendered = {**data, "text": text if text else data.get("text"), "entities": entities}
        await _send_filter_response(context, chat_id, None, rendered)
    except Exception:
        logger.exception("Welcome message failed chat_id=%s", chat_id)


async def on_new_chat_members(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Records when someone joins the group (for /mystats's "Joined group" field) and
    posts the welcome message if one is set.

    Two known limits, both unavoidable without Telegram giving us historical data:
    - No join date exists for anyone who was already in the group before this shipped.
    - If the group has "Hide join/leave messages" turned on, this event never fires for
      them either; /mystats will show "Unknown" in both cases, which is accurate."""
    msg = update.message
    if not msg or not msg.chat or not msg.new_chat_members:
        return
    chat = msg.chat
    if chat.type not in ("group", "supergroup"):
        return
    when = msg.date or datetime.now(timezone.utc)

    welcomed = 0  # cap welcomes per join event so a mass-join can't flood the chat
    for user in msg.new_chat_members:
        if user.is_bot:
            continue
        await asyncio.to_thread(dbmod.record_group_join, chat.id, user.id, _user_label(user), when)
        if welcomed < 5:
            welcomed += 1
            await _send_welcome(context, chat.id, user, chat.title or "")


async def cmd_setwelcome(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group admin: /setwelcome <text>  - or reply to any message with /setwelcome."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can set the welcome message.")
        return

    reply = update.message.reply_to_message
    if reply is not None:
        data = _filter_data_from_message(reply)
        if data is None:
            await _reply_autodelete(update, context, "I can't use that message type as a welcome message.")
            return
    else:
        parsed = _extract_command_body(update.message)
        if parsed is None:
            await _reply_autodelete(
                update, context,
                "Usage: /setwelcome <text>\n"
                "Or reply to any message (text, photo, video, sticker, ...) with /setwelcome\n\n"
                + _WELCOME_HELP,
            )
            return
        body, ents = parsed
        data = {"type": "text", "file_id": None, "text": body, "entities": ents}

    await asyncio.to_thread(dbmod.set_welcome, chat.id, data)
    await _reply_autodelete(update, context, "Welcome message saved and switched on. Preview below:")
    await _send_welcome(context, chat.id, update.effective_user, chat.title or "")


async def cmd_welcome(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Anyone can view the status; group admins can switch it: /welcome [on|off]."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    enabled, data = await asyncio.to_thread(dbmod.get_welcome, chat.id)
    if not context.args:
        if data is None:
            text = "No welcome message set yet.\nSet one with /setwelcome <text>\n\n" + _WELCOME_HELP
        else:
            text = (
                f"Welcome message is {'on' if enabled else 'off'}.\n"
                "Change it with /setwelcome, switch it with /welcome on|off, "
                "or remove it with /resetwelcome."
            )
        await _reply_autodelete(update, context, text)
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can change this.")
        return
    arg = context.args[0].lower()
    if arg not in ("on", "off"):
        await _reply_autodelete(update, context, "Usage: /welcome on|off")
        return
    if arg == "on" and data is None:
        await _reply_autodelete(update, context, "Set a welcome message first with /setwelcome <text>.")
        return
    await asyncio.to_thread(dbmod.set_welcome_enabled, chat.id, arg == "on")
    await _reply_autodelete(update, context, f"Welcome message turned {arg}.")


async def cmd_resetwelcome(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group admin: delete the saved welcome message."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can reset the welcome message.")
        return
    removed = await asyncio.to_thread(dbmod.clear_welcome, chat.id)
    await _reply_autodelete(
        update, context,
        "Welcome message deleted and switched off." if removed else "There was no welcome message to delete.",
    )


# =============================================================================
# /purge, /pin, /unpin
# =============================================================================

_PURGE_MAX_MESSAGES = 500


async def cmd_purge(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group admin: reply to a message with /purge to delete it and everything after it,
    down to the command itself (max 500 messages)."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can purge messages.")
        return
    reply = update.message.reply_to_message
    if reply is None:
        await _reply_autodelete(
            update, context,
            "Reply to the first message you want deleted. Everything from there down to your "
            "/purge command will be removed.",
        )
        return

    first_id, last_id = reply.message_id, update.message.message_id
    count = last_id - first_id + 1
    if count > _PURGE_MAX_MESSAGES:
        await _reply_autodelete(
            update, context,
            f"That would delete {count} messages; the limit is {_PURGE_MAX_MESSAGES} per purge. "
            "Reply to a more recent message.",
        )
        return

    ids = list(range(first_id, last_id + 1))
    chunks = failed = 0
    for i in range(0, len(ids), 100):
        chunks += 1
        try:
            await context.bot.delete_messages(chat.id, ids[i : i + 100])
        except Exception:
            failed += 1
            logger.exception("Purge chunk failed chat_id=%s", chat.id)
    if failed == chunks:
        await _reply_autodelete(
            update, context,
            "Couldn't delete the messages. Make sure I'm an admin with the 'Delete messages' right.",
        )
        return

    actor = update.effective_user
    await asyncio.to_thread(
        dbmod.log_mod_action, chat.id, "purge", 0, "messages", actor.id, _user_label(actor),
        f"{count} message ids ({first_id}-{last_id})",
    )
    try:
        notice = await context.bot.send_message(chat.id, "Purge complete.")
    except Exception:
        return
    jq = context.job_queue
    if jq is not None:
        jq.run_once(
            _delete_messages_later,
            when=5,
            data={"chat_id": chat.id, "message_ids": [notice.message_id]},
            name=f"purge-notice-{chat.id}-{notice.message_id}",
        )


async def cmd_pin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group admin: reply to a message with /pin [loud]. Silent unless 'loud' is given."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can pin messages.")
        return
    reply = update.message.reply_to_message
    if reply is None:
        await _reply_autodelete(update, context, "Reply to the message you want to pin.")
        return
    loud = bool(context.args) and context.args[0].lower() in ("loud", "notify")
    try:
        await context.bot.pin_chat_message(chat.id, reply.message_id, disable_notification=not loud)
    except Exception:
        logger.exception("pin failed chat_id=%s", chat.id)
        await _reply_autodelete(update, context, "Couldn't pin. I need to be an admin with the 'Pin messages' right.")
        return
    author = reply.from_user
    await asyncio.to_thread(
        dbmod.log_mod_action, chat.id, "pin", author.id if author else 0,
        _user_label(author) if author else "message", update.effective_user.id,
        _user_label(update.effective_user), f"message {reply.message_id}",
    )
    await _reply_autodelete(
        update, context,
        "Pinned (members notified)." if loud else "Pinned silently. Add 'loud' to notify members.",
    )


async def cmd_unpin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group admin: /unpin (reply to a message to unpin that one, otherwise the latest pin)."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can unpin messages.")
        return
    reply = update.message.reply_to_message
    try:
        if reply is not None:
            await context.bot.unpin_chat_message(chat.id, message_id=reply.message_id)
        else:
            await context.bot.unpin_chat_message(chat.id)
    except Exception:
        logger.exception("unpin failed chat_id=%s", chat.id)
        await _reply_autodelete(update, context, "Couldn't unpin. I need to be an admin with the 'Pin messages' right.")
        return
    author = reply.from_user if reply is not None else None
    await asyncio.to_thread(
        dbmod.log_mod_action, chat.id, "unpin", author.id if author else 0,
        _user_label(author) if author else "latest pin", update.effective_user.id,
        _user_label(update.effective_user), f"message {reply.message_id}" if reply else "",
    )
    await _reply_autodelete(update, context, "Unpinned.")


# =============================================================================
# Database backup: /backup (bot admins, DM only) + automatic scheduled backups.
# Atlas's free tier (M0) has no automatic backups, so the bot sends a gzipped JSON dump
# to every bot admin. Restore with restore_backup.py.
#   BACKUP_INTERVAL_DAYS (default 7)   BACKUP_HOUR_UTC (default 21)
# =============================================================================

_BACKUP_MAX_BYTES = 49 * 1024 * 1024  # Telegram bots can upload up to 50 MB


def _backup_hour_utc() -> int:
    try:
        return min(23, max(0, int(os.getenv("BACKUP_HOUR_UTC", "21"))))
    except ValueError:
        return 21


def _backup_interval_days() -> int:
    try:
        return max(1, int(os.getenv("BACKUP_INTERVAL_DAYS", "7")))
    except ValueError:
        return 7


async def _deliver_backup(context: ContextTypes.DEFAULT_TYPE) -> tuple[int, str]:
    """Build a backup and DM it to every bot admin (falling back to the admin relay
    group if no DM goes through). Returns (chats_delivered_to, summary)."""
    blob, counts = await asyncio.to_thread(dbmod.build_backup)
    summary = f"{sum(counts.values())} documents in {len(counts)} collections, {len(blob) / 1024:.0f} KB"
    if len(blob) > _BACKUP_MAX_BYTES:
        raise ValueError(f"backup is {len(blob) / 1048576:.1f} MB, over Telegram's 50 MB upload limit")
    filename = f"vc_bot_backup_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.json.gz"
    caption = f"Database backup: {summary}\nRestore with restore_backup.py"

    delivered = 0
    for uid in sorted(app_state.parse_admin_user_ids()):
        try:
            await context.bot.send_document(
                uid, document=InputFile(io.BytesIO(blob), filename=filename), caption=caption
            )
            delivered += 1
        except Exception:
            logger.warning("Backup DM failed for admin %s (they may need to /start the bot)", uid)
    relay = app_state.admin_relay_chat_id()
    if delivered == 0 and relay:
        try:
            await context.bot.send_document(
                relay, document=InputFile(io.BytesIO(blob), filename=filename), caption=caption
            )
            delivered += 1
        except Exception:
            logger.exception("Backup to admin relay chat failed")
    if delivered:
        await asyncio.to_thread(dbmod.set_last_backup_at, datetime.now(timezone.utc))
    return delivered, summary


async def daily_backup_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs daily; actually backs up only when BACKUP_INTERVAL_DAYS have passed since the
    last successful one (state lives in MongoDB, so restarts don't cause repeats or gaps)."""
    try:
        last = await asyncio.to_thread(dbmod.get_last_backup_at)
        if last is not None:
            due_after = last + timedelta(days=_backup_interval_days()) - timedelta(hours=1)
            if datetime.now(timezone.utc) < due_after:
                return
        delivered, summary = await _deliver_backup(context)
        if delivered:
            logger.info("Scheduled backup sent to %s chat(s): %s", delivered, summary)
        else:
            logger.error("Scheduled backup was built but could not be delivered to any admin")
    except Exception as exc:
        logger.exception("Scheduled backup failed")
        for uid in sorted(app_state.parse_admin_user_ids()):
            try:
                await context.bot.send_message(uid, f"Scheduled database backup failed: {str(exc)[:300]}")
            except Exception:
                pass


async def cmd_backup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Bot admin, DM only: /backup - build and send a backup right now."""
    if not update.message or not update.effective_user or not update.effective_chat:
        return
    if update.effective_chat.type != "private":
        await update.message.reply_text("This command only works in a private chat with me.")
        return
    if not _is_admin_user(update.effective_user.id):
        await update.message.reply_text("Admins only.")
        return
    status = await update.message.reply_text("Building backup...")
    try:
        delivered, summary = await _deliver_backup(context)
    except Exception as exc:
        logger.exception("Manual backup failed")
        await status.edit_text(f"Backup failed: {str(exc)[:300]}")
        return
    if delivered:
        await status.edit_text(f"Backup sent to {delivered} chat(s): {summary}")
    else:
        await status.edit_text("Backup built, but I couldn't deliver it. Admins must /start the bot first.")


# =============================================================================
# Read & Record: /rnr, /myrnr, /rnrboard, /delrnr, /rnrreports
#
# A member replies /rnr to THEIR OWN voice note / audio (30s - 4min). The bot copies it
# into the private storage group (RNR_STORAGE_CHAT_ID), numbers it (RNR #n) and records
# who/when. Members fetch their recordings later with /myrnr in a private chat with the bot.
#   RNR_STORAGE_CHAT_ID      private group that stores the audio copies
#   RNR_TZ_OFFSET_MINUTES    day boundary for streaks/reports (default 330 = IST)
#   RNR_MORNING_HOUR         local hour the daily post goes out (default 8)
# =============================================================================

_RNR_STORAGE_DEFAULT = -5469935473
_COMMAND_COOLDOWNS["rnrboard"] = 20
_rnr_lock = asyncio.Lock()  # one /rnr at a time, so a double-tap can't save an audio twice
_RNR_PAGE_SIZE = 8


def _rnr_storage_chat_id() -> int:
    raw = (os.environ.get("RNR_STORAGE_CHAT_ID") or "").strip()
    try:
        return int(raw) if raw else _RNR_STORAGE_DEFAULT
    except ValueError:
        return _RNR_STORAGE_DEFAULT


def _rnr_morning_hour() -> int:
    try:
        return min(17, max(0, int(os.getenv("RNR_MORNING_HOUR", "8"))))
    except ValueError:
        return 8


def _rnr_card(today: int | None, first_name: str, result: dict, days: int) -> str:
    """The one message left under a recorded audio. `days` = different days recorded so far."""
    name = html.escape(first_name[:40], quote=False)
    streak = f"🔥 <b>{result['current_streak']}</b>-day streak"
    if result.get("freezes"):
        streak += f"  ·  🧊 {result['freezes']}"
    total = f"🎧 <b>{result['total']}</b> recording" + ("" if result["total"] == 1 else "s")
    goal = next((m for m in milestones.MILESTONES if m > days), None)
    if days in milestones.MILESTONES:
        progress = f"🏅 <b>{days}</b> days reached!\n{'🟩' * 10}"
        note = "Certificate milestone complete"
    elif goal:
        percent = days * 100 // goal
        filled = percent // 10
        progress = f"🎓 <b>{days}</b> / {goal} days\n{'🟩' * filled}{'⬜' * (10 - filled)}  {percent}%"
        left = goal - days
        note = f"{left} day{'' if left == 1 else 's'} to your next certificate"
    else:
        progress = f"🏆 <b>{days}</b> days"
        note = "Every certificate earned"
    head = f"🎙 <b>Well done, {name}!</b>"
    if today:
        head += f"\nToday's recording <b>#{today}</b>"
    return (f"{head}\n\n<blockquote>{streak}\n{total}\n{progress}</blockquote>\n"
            f"<i>{note}  ·  RNR #{result['serial']}</i>")


async def _rnr_mark_audio(update, context, msg_id, result, storage, storage_msg_id, caption):
    """React to a saved recording and put its card under it. None of this may stop /rnr."""
    chat, user = update.effective_chat, update.effective_user
    today = await rnr_numbers.react(context.bot, chat.id, msg_id)  # number emoji, or a thumbs-up
    # Telegram doesn't let a bot edit a member's message, so the card is a reply under it.
    try:
        days = len(await asyncio.to_thread(milestones._record_days, chat.id, user.id))
        await context.bot.send_message(
            chat.id, _rnr_card(today, user.first_name, result, days), parse_mode="HTML",
            reply_to_message_id=msg_id, disable_notification=True)
    except Exception:
        logger.exception("RNR: could not send the card in chat_id=%s", chat.id)
        await _reply_autodelete(update, context, f"🎙️ Recorded as RNR #{result['serial']}.")
    else:  # the card stays; the /rnr command itself is tidied away as before
        if context.job_queue is not None:
            context.job_queue.run_once(
                _delete_messages_later, when=COMMAND_AUTODELETE_SECONDS,
                data={"chat_id": chat.id, "message_ids": [update.message.message_id]})
    try:  # the storage copy is the bot's own message, so its caption can be edited
        await context.bot.edit_message_caption(
            chat_id=storage, message_id=storage_msg_id, caption=f"RNR #{result['serial']} | {caption}"[:1000])
    except Exception:
        logger.debug("RNR: could not number the storage copy")


async def cmd_rnr(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reply to your own voice note / audio with /rnr to record it."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat, user = update.effective_chat, update.effective_user
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use /rnr in the group, as a reply to your voice note.")
        return
    reply = update.message.reply_to_message
    media = (reply.voice or reply.audio) if reply is not None else None
    if reply is None or media is None:
        await _reply_autodelete(update, context, "Reply to your own voice note or audio with /rnr.")
        return
    if getattr(reply, "forward_origin", None) is not None:
        await _reply_autodelete(update, context, "Forwarded audio can't be recorded. Record it yourself and reply /rnr to it.")
        return
    if not reply.from_user or reply.from_user.id != user.id:
        await _reply_autodelete(update, context, "You can only record your own audio. Reply /rnr to a voice note you sent.")
        return

    duration = int(media.duration or 0)
    if duration < dbmod.RNR_MIN_SECONDS:
        await _reply_autodelete(
            update, context,
            f"Too short ({_format_duration(duration)}). A Read & Record must be at least "
            f"{dbmod.RNR_MIN_SECONDS}s.",
        )
        return
    if duration > dbmod.RNR_MAX_SECONDS:
        await _reply_autodelete(
            update, context,
            f"Too long ({_format_duration(duration)}). A Read & Record can be at most "
            f"{dbmod.RNR_MAX_SECONDS // 60} minutes.",
        )
        return

    kind = "voice" if reply.voice else "audio"
    label = _user_label(user)
    now = datetime.now(timezone.utc)
    audio_at = reply.date or now

    async with _rnr_lock:
        status, info = await asyncio.to_thread(
            dbmod.rnr_precheck, chat.id, user.id, reply.message_id, media.file_unique_id, now
        )
        if status == "duplicate":
            await _reply_autodelete(
                update, context,
                f"Already recorded as RNR #{info['serial']} ({dbmod.rnr_date_label(info.get('audio_at'))}).",
            )
            return
        if status == "limit":
            wait = max(1, int((info["free_at"] - now).total_seconds()))
            await _reply_autodelete(
                update, context,
                f"Limit reached: {dbmod.RNR_DAILY_LIMIT} recordings per 24 hours. "
                f"Try again in {_format_duration(wait)}.",
            )
            return

        storage = _rnr_storage_chat_id()
        caption = (
            f"RNR from {label} (id {user.id}) | sent {audio_at.strftime('%d %b %Y %H:%M')} UTC"
            f" | {chat.title or chat.id}"
        )[:1000]
        try:
            copied = await context.bot.copy_message(storage, chat.id, reply.message_id, caption=caption)
        except Exception:
            logger.exception("RNR: copying to storage chat %s failed", storage)
            await _reply_autodelete(
                update, context,
                "I couldn't save your audio to the storage group, so nothing was recorded. "
                "An admin needs to check that I'm a member of it.",
            )
            return
        result = await asyncio.to_thread(
            dbmod.rnr_insert, chat.id, user.id, label, reply.message_id, media.file_unique_id,
            kind, duration, audio_at, storage, copied.message_id, now,
        )

    await _rnr_mark_audio(update, context, reply.message_id, result, storage, copied.message_id, caption)
    if result["badges"]:
        try:  # badge announcements stay (they are not auto-deleted like command replies)
            await context.bot.send_message(chat.id, _format_badges_earned_html(result["badges"]), parse_mode="HTML")
        except Exception:
            logger.debug("RNR badge announcement failed chat_id=%s", chat.id)
    # 50 / 100 / 150 / 200 day celebrations; see milestones.py.
    await milestones.celebrate(context.bot, chat.id, user.id, user.full_name)


def _rnr_list_view(docs: list[dict], page: int) -> tuple[str, InlineKeyboardMarkup]:
    pages = max(1, (len(docs) + _RNR_PAGE_SIZE - 1) // _RNR_PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    chunk = docs[page * _RNR_PAGE_SIZE : (page + 1) * _RNR_PAGE_SIZE]
    rows = [
        [InlineKeyboardButton(
            f"#{d['serial']} · {dbmod.rnr_date_label(d.get('audio_at'))} · {_format_duration(int(d.get('duration') or 0))}",
            callback_data=f"rnr:get:{d['chat_id']}:{d['serial']}",
        )]
        for d in chunk
    ]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀ Newer", callback_data=f"rnr:pg:{page - 1}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton("Older ▶", callback_data=f"rnr:pg:{page + 1}"))
    if nav:
        rows.append(nav)
    text = (
        f"🎙️ <b>Your Read &amp; Record</b> — {len(docs)} recording(s)\n"
        f"Page {page + 1}/{pages}. Tap one and I'll send you the audio."
    )
    return text, InlineKeyboardMarkup(rows)


async def cmd_myrnr(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """In a private chat with the bot: list your recordings with buttons to fetch each."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    if update.effective_chat.type != "private":
        uname = context.bot.username or "the bot"
        await _reply_autodelete(update, context, f"Send /myrnr to me in a private chat: @{uname}")
        return
    docs = await asyncio.to_thread(dbmod.rnr_list_for_user, update.effective_user.id)
    if not docs:
        await update.message.reply_text(
            "You have no Read & Record yet. In the group, reply /rnr to your voice note."
        )
        return
    text, keyboard = _rnr_list_view(docs, 0)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=keyboard)


async def on_rnr_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.data or not query.from_user:
        return
    parts = query.data.split(":")
    try:
        if len(parts) == 3 and parts[1] == "pg":
            docs = await asyncio.to_thread(dbmod.rnr_list_for_user, query.from_user.id)
            if not docs:
                await query.answer("No recordings found.", show_alert=True)
                return
            text, keyboard = _rnr_list_view(docs, int(parts[2]))
            await query.answer()
            try:
                await query.edit_message_text(text, parse_mode="HTML", reply_markup=keyboard)
            except Exception:
                pass
            return
        if len(parts) == 4 and parts[1] == "get":
            chat_id, serial = int(parts[2]), int(parts[3])
            doc = await asyncio.to_thread(dbmod.rnr_get, chat_id, serial)
            if not doc or (doc["user_id"] != query.from_user.id and not _is_admin_user(query.from_user.id)):
                await query.answer("That recording wasn't found.", show_alert=True)
                return
            is_admin = _is_admin_user(query.from_user.id)
            if not is_admin:
                used, opens_at = await asyncio.to_thread(
                    dbmod.dm_quota_status, query.from_user.id, "audios", datetime.now(timezone.utc)
                )
                if used >= _DM_AUDIO_LIMIT:
                    wait = int((opens_at - datetime.now(timezone.utc)).total_seconds()) if opens_at else 0
                    await query.answer(
                        f"You've had {_DM_AUDIO_LIMIT} audios in 24 hours. Need more? Contact SOLDIER. "
                        f"Next one unlocks in {_format_duration(max(60, wait))}.",
                        show_alert=True,
                    )
                    return
            await context.bot.copy_message(
                chat_id=query.from_user.id,
                from_chat_id=doc["storage_chat_id"],
                message_id=doc["storage_msg_id"],
                caption=f"RNR #{serial} · {dbmod.rnr_date_label(doc.get('audio_at'))}",
            )
            if not is_admin:
                await asyncio.to_thread(
                    dbmod.dm_quota_consume, query.from_user.id, "audios", datetime.now(timezone.utc)
                )
                if used + 1 == _DM_AUDIO_LIMIT:  # that was the last one allowed for now
                    await context.bot.send_message(
                        query.from_user.id,
                        f"You've reached your limit of {_DM_AUDIO_LIMIT} audios in 24 hours. "
                        "Need more in 24 hours? Contact SOLDIER.",
                    )
            await query.answer("Sending your audio...")
            return
    except Exception:
        logger.exception("RNR callback failed data=%s", query.data)
        await query.answer("Couldn't fetch that audio. Please tell an admin.", show_alert=True)
        return
    await query.answer()


def _rnr_row_line(i: int, u: dict, count_label: str, show_total: bool = True) -> str:
    medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, f"{i}.")
    safe = html.escape(u["name"] or str(u["user_id"]), quote=False)
    line = f"{medal} {safe} — <b>{u['count']}</b> {count_label} · 🔥 {u['current_streak']}"
    if u.get("freezes"):
        line += f" (🧊 {u['freezes']})"
    return line + (f" · total {u['total']}" if show_total else "")


async def cmd_rnrboard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """All-time Read & Record leaderboard."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if await _cooldown_blocked(update, context, "rnrboard"):
        return
    rows = await asyncio.to_thread(dbmod.rnr_leaderboard, chat.id, 20)
    if not rows:
        await _reply_autodelete(update, context, "No Read & Record yet. Reply /rnr to your voice note to start.")
        return
    lines = ["🎙️ <b>Read &amp; Record leaderboard</b>", "<i>🔥 = current streak</i>", ""]
    for i, u in enumerate(rows, start=1):
        lines.append(_rnr_row_line(i, {**u, "count": u["total"]}, "recordings", show_total=False))
    await _reply_autodelete(update, context, "\n".join(lines), parse_mode="HTML")


async def cmd_delrnr(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group admin: /delrnr <number> - hide a wrong record (the audio copy is kept)."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can delete a record.")
        return
    try:
        serial = int((context.args or [""])[0].lstrip("#"))
    except ValueError:
        await _reply_autodelete(update, context, "Usage: /delrnr <number>   e.g. /delrnr 12")
        return
    doc = await asyncio.to_thread(dbmod.rnr_soft_delete, chat.id, serial, update.effective_user.id)
    if doc is None:
        await _reply_autodelete(update, context, f"No active record RNR #{serial}.")
        return
    await asyncio.to_thread(
        dbmod.log_mod_action, chat.id, "delrnr", int(doc["user_id"]), str(doc.get("display_name", "")),
        update.effective_user.id, _user_label(update.effective_user), f"RNR #{serial}",
    )
    await _reply_autodelete(
        update, context,
        f"RNR #{serial} removed from the records. The saved audio copy is kept, and the "
        "member can record that audio again.",
    )


async def cmd_rnrreports(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group admin: /rnrreports on|off - the daily/weekly Read & Record posts."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    enabled = await asyncio.to_thread(dbmod.get_rnr_reports_enabled, chat.id)
    if not context.args:
        await _reply_autodelete(
            update, context,
            f"Daily/weekly Read & Record posts are {'on' if enabled else 'off'}.\nUsage: /rnrreports on|off",
        )
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can change this.")
        return
    arg = context.args[0].lower()
    if arg not in ("on", "off"):
        await _reply_autodelete(update, context, "Usage: /rnrreports on|off")
        return
    await asyncio.to_thread(dbmod.set_rnr_reports, chat.id, arg == "on")
    await _reply_autodelete(update, context, f"Daily/weekly Read & Record posts turned {arg}.")


def _format_rnr_daily(day: str, rows: list[dict]) -> str:
    label = datetime.strptime(day, "%Y-%m-%d").strftime("%d %b")
    lines = [
        f"🌅 <b>Read &amp; Record — {label}</b>",
        f"<i>{len(rows)} member(s) recorded · 🔥 = current streak</i>",
        "",
    ]
    for i, u in enumerate(rows, start=1):
        lines.append(_rnr_row_line(i, u, "recording" if u["count"] == 1 else "recordings"))
    lines += ["", "<i>Reply /rnr to your voice note to join today's list.</i>"]
    return "\n".join(lines)


def _format_rnr_weekly(days: list[str], rows: list[dict]) -> str:
    start = datetime.strptime(days[0], "%Y-%m-%d").strftime("%d %b")
    end = datetime.strptime(days[-1], "%Y-%m-%d").strftime("%d %b")
    total = sum(u["count"] for u in rows)
    lines = [
        f"📅 <b>Weekly Read &amp; Record — {start} to {end}</b>",
        f"<i>{len(rows)} member(s) recorded · {total} recording(s) in total</i>",
        "",
    ]
    for i, u in enumerate(rows, start=1):
        lines.append(_rnr_row_line(i, u, "this week"))
    return "\n".join(lines)


async def rnr_morning_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Checked every 30 minutes. Each morning (local time) posts yesterday's recorders with
    streak and total; on Mondays also the full list of everyone who recorded last week.
    Progress is stored in MongoDB, so restarts never double-post, and a late restart still
    catches up the same morning."""
    try:
        local = datetime.now(timezone.utc) + dbmod.rnr_tz_offset()
        start_hour = _rnr_morning_hour()
        if not (start_hour <= local.hour < start_hour + 6):
            return
        today = local.strftime("%Y-%m-%d")
        yesterday = (local - timedelta(days=1)).strftime("%Y-%m-%d")
        week_days = [(local - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7, 0, -1)]
        chat_ids = await asyncio.to_thread(dbmod.rnr_chat_ids)
    except Exception:
        logger.exception("RNR morning job setup failed")
        return

    for chat_id in chat_ids:
        try:
            if not await asyncio.to_thread(dbmod.get_rnr_reports_enabled, chat_id):
                continue
            daily_key = f"rnr_daily:{chat_id}"
            if await asyncio.to_thread(dbmod.rnr_posted, daily_key) != today:
                rows = await asyncio.to_thread(dbmod.rnr_recorders_on_day, chat_id, yesterday)
                if rows:
                    for chunk in _split_for_telegram(_format_rnr_daily(yesterday, rows)):
                        await context.bot.send_message(chat_id, chunk, parse_mode="HTML")
                await asyncio.to_thread(dbmod.rnr_set_posted, daily_key, today)
            weekly_key = f"rnr_weekly:{chat_id}"
            if local.weekday() == 0 and await asyncio.to_thread(dbmod.rnr_posted, weekly_key) != today:
                rows = await asyncio.to_thread(dbmod.rnr_recorders_in_days, chat_id, week_days)
                if rows:
                    for chunk in _split_for_telegram(_format_rnr_weekly(week_days, rows)):
                        await context.bot.send_message(chat_id, chunk, parse_mode="HTML")
                await asyncio.to_thread(dbmod.rnr_set_posted, weekly_key, today)
        except Exception:
            logger.exception("RNR morning post failed chat_id=%s", chat_id)


# =============================================================================
# Privacy: /privacy and /mydata
# /privacy explains what is stored and who can see it. /mydata sends a member a file with
# everything stored about THEM. Both open in a private chat (also via t.me/<bot>?start=...),
# so personal data is never posted in the group.
# =============================================================================

_PRIVACY_TEXT = (
    "🔒 <b>Privacy notice</b>\n\n"
    "<b>What I store about you</b>\n"
    "• Your Telegram ID, name and @username, to show your stats and to find you for admin commands.\n"
    "• Voice-chat activity: when you join calls, estimated minutes, present days, streaks, XP and badges.\n"
    "• The date I first saw you join the group.\n"
    "• Read &amp; Record: a copy of each voice note or audio you record with /rnr (kept in a private "
    "storage group), plus its date and length.\n"
    "• Topics you suggest and vote for, and your member codes.\n"
    "• Moderation: warnings, mutes, bans and kicks given to you, with the reason.\n\n"
    "<b>What I don't store</b>\n"
    "• The text of group messages. I read messages only to apply group rules (blocked words, links, "
    "flooding, filters) and to remember @usernames, then forget the text.\n"
    "• Messages you send me privately are forwarded to the group admins so they can reply.\n"
    "• The bot owner sees a log of who used which command or button (not message text).\n\n"
    "<b>Who can see it</b>\n"
    "• Everyone in the group sees the leaderboards (name, hours, days, streaks).\n"
    "• Bot admins and group admins can look up your stats and warnings.\n"
    "• Everyone in the Read &amp; Record storage group can hear the saved audio.\n"
    "• If AI recaps are switched on, names and call minutes are sent to an AI service (Groq) to write "
    "the post-call summary.\n"
    "• Bot admins receive regular database backups that contain this data.\n\n"
    "<b>How long</b>\n"
    "Until an admin deletes it. Leaving the group does not delete your data.\n\n"
    "<b>Your options</b>\n"
    "• /mydata: get a file with everything stored about you.\n"
    "• /myrnr: get your recordings back.\n"
    "• To have your data corrected or deleted, ask a group admin."
)

_MYDATA_COOLDOWN_SECONDS = 60
_mydata_last: dict[int, float] = {}  # user_id -> monotonic time of last export


async def _redirect_to_private(update: Update, context: ContextTypes.DEFAULT_TYPE, topic: str, text: str) -> None:
    """In a group: point the user to a private chat with a one-tap button; tidy up after 60s."""
    uname = context.bot.username
    keyboard = None
    if uname:
        keyboard = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Open private chat", url=f"https://t.me/{uname}?start={topic}")]]
        )
    sent = await update.message.reply_text(text, reply_markup=keyboard)
    jq = context.job_queue
    if jq is not None and update.effective_chat:
        jq.run_once(
            _delete_messages_later,
            when=60,
            data={"chat_id": update.effective_chat.id, "message_ids": [update.message.message_id, sent.message_id]},
            name=f"{topic}-redirect-{update.effective_chat.id}-{sent.message_id}",
        )


async def cmd_privacy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Anyone: what the bot stores, who can see it, and how to get/delete your data."""
    if not update.message or not update.effective_chat:
        return
    if update.effective_chat.type != "private":
        await _redirect_to_private(
            update, context, "privacy", "The privacy notice is long, so I'll show it in a private chat."
        )
        return
    await update.message.reply_text(_PRIVACY_TEXT, parse_mode="HTML")


async def cmd_mydata(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Anyone, private chat only: send the member a JSON file of everything stored about them."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    if update.effective_chat.type != "private":
        await _redirect_to_private(
            update, context, "mydata", "Your data is personal, so I only send it in a private chat."
        )
        return

    user = update.effective_user
    now = time.monotonic()
    last = _mydata_last.get(user.id)
    if last is not None and now - last < _MYDATA_COOLDOWN_SECONDS:
        wait = int(_MYDATA_COOLDOWN_SECONDS - (now - last)) + 1
        await update.message.reply_text(f"Please wait {wait}s before asking again.")
        return
    _mydata_last[user.id] = now

    try:
        blob, counts = await asyncio.to_thread(dbmod.export_user_data_json, user.id)
    except Exception:
        logger.exception("/mydata export failed user_id=%s", user.id)
        await update.message.reply_text("Sorry, I couldn't prepare your data right now. Please try again later.")
        return

    found = {k: v for k, v in counts.items() if v}
    if not found:
        await update.message.reply_text("I have no data stored about you.")
        return
    names = {
        "stats": "group stats",
        "voice_chat_sessions": "voice-chat sessions",
        "recordings": "Read & Record recordings",
        "warnings": "warning records",
        "moderation_actions": "moderation actions",
        "topics_added": "topics added",
        "topics_voted_for": "topic votes",
        "codes": "codes",
        "seen_as": "name records",
        "allowed_to_post_links_in": "link permissions",
    }
    summary = ", ".join(f"{v} {names.get(k, k)}" for k, v in found.items())
    filename = f"my_data_{user.id}_{datetime.now(timezone.utc).strftime('%Y%m%d')}.json"
    await update.message.reply_document(
        document=InputFile(io.BytesIO(blob), filename=filename),
        caption=f"Everything I have stored about you: {summary}.\nSee /privacy for how it is used."[:1000],
    )


# =============================================================================
# Private-chat limits and overload protection
#
#  * Each member gets DM_COMMAND_LIMIT commands (default 10) and DM_AUDIO_LIMIT audio
#    downloads (default 5) per rolling 24 hours. Stored in MongoDB, so restarts don't reset it.
#    /start, /help and /mylimits are free; menu buttons are not commands. Bot admins are exempt.
#  * Burst guard: too many messages or button taps in a few seconds are ignored for a while.
#  * Relay cap: non-command DMs are forwarded to the admin group, so they are capped per hour.
#  * Global breaker: if far too many DMs arrive per minute, the excess is dropped.
#  * Command-spam guard in groups (admins exempt).
# Every gate fails OPEN: if a check itself breaks, the message goes through.
# =============================================================================

from collections import deque


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default))))
    except ValueError:
        return default


_DM_COMMAND_LIMIT = _env_int("DM_COMMAND_LIMIT", 10)
_DM_AUDIO_LIMIT = _env_int("DM_AUDIO_LIMIT", 20)
_DM_FREE_COMMANDS = {"start", "help", "mylimits"}
_DM_BURST_MESSAGES, _DM_BURST_WINDOW, _DM_BURST_PENALTY = 6, 10, 60      # msgs / seconds / block seconds
_DM_TAP_LIMIT, _DM_TAP_WINDOW, _DM_TAP_PENALTY = 8, 10, 20               # button taps
_DM_RELAY_PER_HOUR = 30
_DM_GLOBAL_PER_MINUTE = _env_int("DM_GLOBAL_PER_MINUTE", 300)
_GRP_CMD_LIMIT, _GRP_CMD_WINDOW, _GRP_CMD_PENALTY = 8, 20, 60

_dm_burst: dict[int, dict] = {}
_dm_taps: dict[int, dict] = {}
_dm_relay: dict[int, dict] = {}
_dm_global: deque = deque()
_dm_global_warned = float("-inf")
_grp_cmd_state: dict[tuple[int, int], dict] = {}
_dm_quota_lock = asyncio.Lock()


def _prune_state(state: dict, now: float, idle_seconds: float) -> None:
    """Keep these in-memory tables from growing forever."""
    if len(state) > 2000:
        for key in [k for k, v in state.items() if now - v.get("last", 0.0) > idle_seconds]:
            state.pop(key, None)


def _burst_blocked(state: dict, key, now: float, limit: int, window: int, penalty: int) -> tuple[bool, bool]:
    """Sliding-window burst check. Returns (blocked, just_started_blocking)."""
    st = state.setdefault(key, {"t": deque(), "until": 0.0, "last": now})
    st["last"] = now
    if now < st["until"]:
        return True, False
    times = st["t"]
    while times and now - times[0] > window:
        times.popleft()
    times.append(now)
    if len(times) > limit:
        st["until"] = now + penalty
        times.clear()
        return True, True
    return False, False


def _global_overloaded(now: float) -> bool:
    global _dm_global_warned
    while _dm_global and now - _dm_global[0] > 60:
        _dm_global.popleft()
    _dm_global.append(now)
    if len(_dm_global) > _DM_GLOBAL_PER_MINUTE:
        if now - _dm_global_warned > 60:
            _dm_global_warned = now
            logger.warning("DM overload: more than %s private updates/minute, dropping the excess", _DM_GLOBAL_PER_MINUTE)
        return True
    return False


async def _dm_check_message(msg, user) -> tuple[bool, str | None]:
    """(blocked, notice_to_send). Silent block = (True, None)."""
    now = time.monotonic()
    if _global_overloaded(now):
        return True, None

    blocked, started = _burst_blocked(_dm_burst, user.id, now, _DM_BURST_MESSAGES, _DM_BURST_WINDOW, _DM_BURST_PENALTY)
    if blocked:
        return True, ("You're sending messages too fast. I'll listen again in a minute." if started else None)
    _prune_state(_dm_burst, now, 3600)

    text = msg.text or ""
    if not text.startswith("/"):
        st = _dm_relay.setdefault(user.id, {"t": deque(), "told": float("-inf"), "last": now})
        st["last"] = now
        while st["t"] and now - st["t"][0] > 3600:
            st["t"].popleft()
        if len(st["t"]) >= _DM_RELAY_PER_HOUR:
            told = now - st["told"] < 3600
            st["told"] = now if not told else st["told"]
            return True, (None if told else "You've sent a lot of messages this hour. Please try again later.")
        st["t"].append(now)
        _prune_state(_dm_relay, now, 7200)
        return False, None

    parts = text.split()
    name = parts[0][1:].split("@")[0].lower()
    word_link = name == "start" and len(parts) > 1 and parts[1].startswith("def_")   # passage word taps
    if name in _DM_FREE_COMMANDS and (word_link or not (name == "start" and len(parts) > 1)):  # "/start privacy" does real work
        return False, None

    async with _dm_quota_lock:
        when = datetime.now(timezone.utc)
        used, opens_at = await asyncio.to_thread(dbmod.dm_quota_status, user.id, "commands", when)
        if used >= _DM_COMMAND_LIMIT:
            wait = max(60, int((opens_at - when).total_seconds())) if opens_at else 60
            return True, (
                f"Your limit is over: {_DM_COMMAND_LIMIT} commands per 24 hours. "
                f"Come back in about {_format_duration(wait)}."
            )
        await asyncio.to_thread(dbmod.dm_quota_consume, user.id, "commands", when)
    return False, None


async def dm_message_gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs before every other handler (group -1) for private messages."""
    from telegram.ext import ApplicationHandlerStop

    msg, user = update.message, update.effective_user
    if not msg or not user or user.is_bot or _is_admin_user(user.id):
        return
    try:
        blocked, notice = await _dm_check_message(msg, user)
    except Exception:
        logger.exception("DM gate failed; letting the message through")
        return
    if blocked:
        if notice:
            try:
                await msg.reply_text(notice)
            except Exception:
                pass
        raise ApplicationHandlerStop


async def dm_callback_gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Button taps: ignore rapid-fire tapping (and shed load if the whole bot is swamped)."""
    from telegram.ext import ApplicationHandlerStop

    query = update.callback_query
    user = query.from_user if query else None
    if not user or user.is_bot or _is_admin_user(user.id):
        return
    try:
        now = time.monotonic()
        overloaded = _global_overloaded(now)
        blocked, started = _burst_blocked(_dm_taps, user.id, now, _DM_TAP_LIMIT, _DM_TAP_WINDOW, _DM_TAP_PENALTY)
        _prune_state(_dm_taps, now, 3600)
    except Exception:
        logger.exception("Callback gate failed; letting the tap through")
        return
    if overloaded or blocked:
        try:
            await query.answer("Slow down a little, then try again." if started else None)
        except Exception:
            pass
        raise ApplicationHandlerStop


async def group_command_gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group command spam guard: more than 8 commands in 20s from one member are ignored
    for a minute. Admins are never throttled."""
    from telegram.ext import ApplicationHandlerStop

    msg, user, chat = update.message, update.effective_user, update.effective_chat
    if not msg or not user or user.is_bot or not chat:
        return
    try:
        now = time.monotonic()
        blocked, started = _burst_blocked(
            _grp_cmd_state, (chat.id, user.id), now, _GRP_CMD_LIMIT, _GRP_CMD_WINDOW, _GRP_CMD_PENALTY
        )
        _prune_state(_grp_cmd_state, now, 3600)
        if not blocked:
            return
        if await _is_group_admin(update, context):
            _grp_cmd_state[(chat.id, user.id)]["until"] = 0.0
            return
    except Exception:
        logger.exception("Group command gate failed; letting the command through")
        return
    if started:
        try:
            await _reply_autodelete(update, context, "Too many commands too quickly. Please wait a minute.")
        except Exception:
            pass
    raise ApplicationHandlerStop


async def cmd_mylimits(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Private chat: how many commands and audio downloads you have left (rolling 24h)."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    if update.effective_chat.type != "private":
        await _reply_autodelete(update, context, "Send /mylimits to me in a private chat.")
        return
    user = update.effective_user
    if _is_admin_user(user.id):
        await update.message.reply_text("Bot admins have no limits.")
        return
    now = datetime.now(timezone.utc)
    lines = ["Your limits (rolling 24 hours)", ""]
    for kind, label, limit in (("commands", "Commands", _DM_COMMAND_LIMIT), ("audios", "Audios", _DM_AUDIO_LIMIT)):
        used, opens_at = await asyncio.to_thread(dbmod.dm_quota_status, user.id, kind, now)
        line = f"{label}: {used} of {limit} used, {max(0, limit - used)} left"
        if used >= limit and opens_at:
            line += f" (next slot in {_format_duration(max(60, int((opens_at - now).total_seconds())))})"
        lines.append(line)
    lines += ["", "/start, /help and /mylimits are free."]
    await update.message.reply_text("\n".join(lines))


# =============================================================================
# VC host/topic question: asked when a call ends, answered by a group admin
#
# Reply format:  (topic name)(host)     e.g.  (Atomic Habits)(Anna)   (also: Atomic Habits | Anna)
# A bare number means an open topic:  (12)(Anna)  marks topic #12 as discussed.
# The question stays open for 1 hour; after that the call is saved as
# "Topic not recorded / Host: Don't know". Everything is stored in MongoDB (see db.py).
# =============================================================================

_VC_QUESTION_DELAY_SECONDS = 25  # let the call summary post first
_VC_QUESTION_OPEN_HOURS = 1
_VC_ANSWER_RE = re.compile(r"^\s*\(([^()]+)\)\s*\(([^()]+)\)\s*$", re.DOTALL)
_vc_pending_ids: set[tuple[int, int]] = set()  # (chat_id, question message id): cheap filter for replies


def _parse_vc_answer(text: str) -> tuple[str, str] | None:
    """(topic, host) from '(topic)(host)' or 'topic | host'; None if it doesn't fit."""
    m = _VC_ANSWER_RE.match(text or "")
    if m:
        topic, host = m.group(1).strip(), m.group(2).strip()
    elif "|" in (text or "") and not text.lstrip().startswith("/"):
        topic, host = [p.strip() for p in text.split("|", 1)]
    else:
        return None
    if not topic or not host:
        return None
    return topic[:1000], host[:100]


async def _schedule_vc_host_question(chat_id: int, ended_msg_id: int, ended_at: datetime, duration: int) -> None:
    """Called when a call ends. Never raises; short calls are skipped."""
    try:
        if duration < dbmod.present_threshold_sec():
            return
        post_at = datetime.now(timezone.utc) + timedelta(seconds=_VC_QUESTION_DELAY_SECONDS)
        await asyncio.to_thread(dbmod.vc_question_schedule, chat_id, ended_msg_id, ended_at, duration, post_at)
    except Exception:
        logger.exception("Could not schedule the VC host question chat_id=%s", chat_id)


def _vc_question_text(duration: int) -> str:
    return (
        f"🎙️ <b>Voice chat ended</b> ({_format_duration(int(duration))}).\n"
        "What was the topic name and who was the host?\n\n"
        "Reply to this message with:\n"
        "<code>(topic name)(host)</code>\n"
        "Example: <code>(Atomic Habits)(Anna)</code>\n\n"
        "<i>Group admins only. This question closes in 1 hour.</i>"
    )


async def vc_question_worker(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Every 30s: post questions that are due, close the ones open for over an hour (saving
    'Topic not recorded / Don't know'), and refresh the set of open question messages."""
    try:
        docs = await asyncio.to_thread(dbmod.vc_questions_open)
    except Exception:
        logger.exception("VC question worker could not read the queue")
        return
    now = datetime.now(timezone.utc)
    open_ids: set[tuple[int, int]] = set()
    for d in docs:
        try:
            chat_id = int(d["chat_id"])
            if d["status"] == "scheduled":
                post_at = dbmod._aware(d.get("post_at")) or now
                if post_at > now:
                    continue
                if await asyncio.to_thread(dbmod.vc_question_claim, d["_id"], "scheduled", "posting") is None:
                    continue
                try:
                    sent = await context.bot.send_message(
                        chat_id, _vc_question_text(d.get("duration", 0)), parse_mode="HTML"
                    )
                except Exception:
                    logger.exception("Could not post the VC host question chat_id=%s", chat_id)
                    await asyncio.to_thread(dbmod.vc_question_claim, d["_id"], "posting", "failed")
                    continue
                expires = now + timedelta(hours=_VC_QUESTION_OPEN_HOURS)
                await asyncio.to_thread(dbmod.vc_question_set_posted, d["_id"], sent.message_id, expires)
                open_ids.add((chat_id, sent.message_id))
            elif d["status"] == "pending":
                expires = dbmod._aware(d.get("expires_at")) or now
                if expires > now:
                    open_ids.add((chat_id, int(d["message_id"])))
                    continue
                if await asyncio.to_thread(dbmod.vc_question_claim, d["_id"], "pending", "expired") is None:
                    continue
                ended_at = dbmod._aware(d.get("ended_at")) or now
                serial = await asyncio.to_thread(dbmod.vc_save_unrecorded, chat_id, ended_at)
                try:
                    await context.bot.edit_message_text(
                        f"Question closed: nobody answered within 1 hour, so this call was saved as "
                        f"topic #{serial} (topic not recorded, host unknown).",
                        chat_id=chat_id, message_id=int(d["message_id"]),
                    )
                except Exception:
                    logger.debug("Could not edit the closed VC question chat_id=%s", chat_id)
        except Exception:
            logger.exception("VC question worker failed on %s", d.get("_id"))
    _vc_pending_ids.clear()
    _vc_pending_ids.update(open_ids)


async def on_vc_question_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A group admin replies to the question with (topic)(host). Runs in its own handler
    group, so it never competes with other reply handlers."""
    msg, chat = update.message, update.effective_chat
    if not msg or not chat or not msg.reply_to_message or not msg.text:
        return
    qid = msg.reply_to_message.message_id
    if (chat.id, qid) not in _vc_pending_ids:
        return
    if not await _message_sender_is_admin(update, context):
        return  # only group admins can answer; everyone else is ignored quietly

    parsed = _parse_vc_answer(msg.text)
    if parsed is None:
        await _reply_autodelete(
            update, context,
            "Please reply in this format: (topic name)(host)\nExample: (Atomic Habits)(Anna)",
        )
        return
    topic_text, host = parsed
    kind, serial, resolved_text = await asyncio.to_thread(dbmod.vc_resolve_topic, chat.id, topic_text)
    if kind == "badnumber":
        await _reply_autodelete(
            update, context, f"Topic #{serial} isn't an open topic. Use its name instead, e.g. (Atomic Habits)(Anna)."
        )
        return

    doc = await asyncio.to_thread(dbmod.vc_question_claim_answer, chat.id, qid)
    if doc is None:
        return  # someone else answered first
    _vc_pending_ids.discard((chat.id, qid))

    by = update.effective_user
    by_name = _user_label(by) if by else "Admin"
    ended_at = dbmod._aware(doc.get("ended_at")) or datetime.now(timezone.utc)
    result = await asyncio.to_thread(
        dbmod.vc_save_discussion, chat.id, serial if kind == "existing" else None,
        resolved_text, host, ended_at, by.id if by else 0, by_name,
    )
    how = "marked as done" if not result["created"] else "added as a new topic"
    await msg.reply_text(
        f"✅ Saved: <b>{html.escape(resolved_text, quote=False)}</b> · {dbmod.topic_date_label(ended_at)} · "
        f"Host: <b>{html.escape(host, quote=False)}</b>\n<i>Topic #{result['serial']} {how}.</i>",
        parse_mode="HTML",
    )


async def cmd_sethost(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Group admin: /sethost <topic number> <host>  - fix the host of a discussed topic."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can set a host.")
        return
    args = context.args or []
    try:
        serial = int(args[0].lstrip("#"))
        host = " ".join(args[1:]).strip()[:100]
        if not host:
            raise ValueError
    except (ValueError, IndexError):
        await _reply_autodelete(update, context, "Usage: /sethost <topic number> <host>   e.g. /sethost 12 Anna")
        return
    ok = await asyncio.to_thread(dbmod.topic_set_host, chat.id, serial, host)
    if not ok:
        await _reply_autodelete(update, context, f"Topic #{serial} isn't a discussed (done) topic.")
        return
    await _reply_autodelete(
        update, context, f"Host of topic #{serial} set to {html.escape(host, quote=False)}.", parse_mode="HTML"
    )


# =============================================================================
# Scheduled posts: a bot admin replies to a post in a PRIVATE chat with the bot:
#     /schedule 3/10/2026 8am          (day/month/year, group time)
# and the bot publishes that post to the group at that moment. Queue as many as you like.
#     /scheduled   lists what is waiting      /unschedule 3   cancels #3
# Group time is RNR_TZ_OFFSET_MINUTES (default 330 = IST). Stored in MongoDB, so restarts
# don't lose anything; a post that came due while the bot was down goes out when it is back.
# =============================================================================

_SCHED_MAX_DAYS = 366
_SCHED_DATE_RE = re.compile(r"(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{4})")
_SCHED_ISO_RE = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})")
_SCHED_TIME_RE = re.compile(r"(?<![\d/\-.])(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)?(?![\d/\-.])", re.IGNORECASE)


def _sched_offset() -> timedelta:
    try:
        return timedelta(minutes=int(os.getenv("RNR_TZ_OFFSET_MINUTES", "330")))
    except ValueError:
        return timedelta(minutes=330)


def _sched_tz_label() -> str:
    minutes = int(_sched_offset().total_seconds() // 60)
    if minutes == 330:
        return "IST"
    sign = "+" if minutes >= 0 else "-"
    return f"UTC{sign}{abs(minutes) // 60:02d}:{abs(minutes) % 60:02d}"


def _parse_schedule_when(text: str, now: datetime) -> tuple[datetime | None, str]:
    """(send_time_in_UTC, error). Accepts '3/10/2026 8am', '03-10-2026 20:30', '2026-10-03 8.30pm',
    'tomorrow 7pm', 'today 9pm'. Dates are day/month/year, times are in group time."""
    t = text.strip().lower()
    local_now = now + _sched_offset()
    day = None
    m = _SCHED_ISO_RE.search(t)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        t = t[: m.start()] + " " + t[m.end():]
    else:
        m = _SCHED_DATE_RE.search(t)
        if m:
            d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
            t = t[: m.start()] + " " + t[m.end():]
        elif "tomorrow" in t:
            day = (local_now + timedelta(days=1)).date()
            t = t.replace("tomorrow", " ")
        elif "today" in t:
            day = local_now.date()
            t = t.replace("today", " ")
        else:
            return None, "I need a date, like 3/10/2026 (day/month/year), or the word tomorrow."
    if day is None:
        try:
            day = datetime(y, mo, d).date()
        except ValueError:
            return None, "That date doesn't exist. Use day/month/year, like 3/10/2026."

    tm = _SCHED_TIME_RE.search(t)
    if not tm:
        return None, "I need a time too, like 8am, 8:30pm or 20:00."
    hour, minute, ampm = int(tm.group(1)), int(tm.group(2) or 0), (tm.group(3) or "").lower()
    if minute > 59 or (ampm and not 1 <= hour <= 12) or (not ampm and hour > 23):
        return None, "That time doesn't look right. Use 8am, 8:30pm or 20:00."
    if ampm == "pm" and hour != 12:
        hour += 12
    if ampm == "am" and hour == 12:
        hour = 0

    local_dt = datetime(day.year, day.month, day.day, hour, minute)
    when = (local_dt - _sched_offset()).replace(tzinfo=timezone.utc)
    if when <= now + timedelta(seconds=30):
        return None, f"That time has already passed (it is {local_now.strftime('%d %b %Y, %H:%M')} {_sched_tz_label()} now)."
    if when > now + timedelta(days=_SCHED_MAX_DAYS):
        return None, "That is more than a year away. Pick a closer date."
    return when, ""


async def _send_data_or_raise(bot, chat_id: int, data: dict):
    """Send stored post content (same shape as filters). Unlike _send_filter_response this
    raises on failure, so the scheduler can tell the admin."""
    ftype = data.get("type", "text")
    text = data.get("text")
    entities = [
        _dict_to_entity(d) for d in (data.get("entities") or []) if d.get("type") != "text_mention"
    ] or None
    file_id = data.get("file_id")
    if ftype == "text":
        return await bot.send_message(chat_id, text or "", entities=entities)
    senders = {
        "photo": ("send_photo", "photo"), "video": ("send_video", "video"),
        "animation": ("send_animation", "animation"), "document": ("send_document", "document"),
        "voice": ("send_voice", "voice"), "audio": ("send_audio", "audio"),
    }
    if ftype in senders:
        method, arg = senders[ftype]
        return await getattr(bot, method)(chat_id, **{arg: file_id}, caption=text, caption_entities=entities)
    if ftype == "sticker":
        return await bot.send_sticker(chat_id, sticker=file_id)
    if ftype == "video_note":
        return await bot.send_video_note(chat_id, video_note=file_id)
    raise ValueError(f"unsupported post type {ftype}")


def _sched_when_label(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return f"{(dt + _sched_offset()).strftime('%d %b %Y, %H:%M')} {_sched_tz_label()}"


def _sched_in_label(seconds: int) -> str:
    """'12 days 14 h', '3 h 20 min', 'under a minute' - friendlier than 302h 30m."""
    days, rem = divmod(max(0, int(seconds)), 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append(f"{days} day{'s' if days != 1 else ''}")
    if hours:
        parts.append(f"{hours} h")
    if minutes and not days:
        parts.append(f"{minutes} min")
    return " ".join(parts) or "under a minute"


def _sched_preview(data: dict) -> str:
    kind = data.get("type", "text")
    text = (data.get("text") or "").strip().replace("\n", " ")
    snippet = (text[:40] + "...") if len(text) > 40 else text
    return f"{kind}: {snippet}" if snippet else kind


async def cmd_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Bot admin, private chat: reply to a post with /schedule <date> <time> [chat_id]."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    if update.effective_chat.type != "private":
        await update.message.reply_text("Schedule posts in a private chat with me.")
        return
    if not _is_admin_user(update.effective_user.id):
        await update.message.reply_text("Only bot admins can schedule posts.")
        return
    usage = (
        "To schedule a post: send (or forward) it to me here, then REPLY to it with\n"
        "/schedule 3/10/2026 8am\n\n"
        "Date is day/month/year, time is in group time. Also works: tomorrow 7pm, 03-10-2026 20:30.\n"
        "By default it goes to the main group; add a chat id at the end to pick another.\n"
        "/scheduled lists waiting posts, /unschedule <number> cancels one."
    )
    reply = update.message.reply_to_message
    if reply is None:
        await update.message.reply_text(usage)
        return
    data = _filter_data_from_message(reply)
    if data is None:
        await update.message.reply_text(
            "I can schedule text, photos, videos, GIFs, documents, stickers, voice notes, audio and "
            "video notes. That kind of message isn't supported."
        )
        return

    args = list(context.args or [])
    target = None
    if args and re.fullmatch(r"-\d{5,}", args[-1]):
        target = int(args.pop())
    when, error = _parse_schedule_when(" ".join(args), datetime.now(timezone.utc))
    if when is None:
        await update.message.reply_text(f"{error}\n\n{usage}")
        return
    if target is None:
        target = _broadcast_target_chat_id()
    if target is None:
        await update.message.reply_text("No main group is configured. Add a chat id: /schedule 3/10/2026 8am -100123456789")
        return
    try:
        chat = await context.bot.get_chat(target)
        title = chat.title or str(target)
    except Exception:
        await update.message.reply_text(f"I can't see chat {target}. Is the bot a member of it?")
        return

    user = update.effective_user
    serial = await asyncio.to_thread(
        dbmod.sched_create, target, title, data, when, user.id, _user_label(user)
    )
    delta = when - datetime.now(timezone.utc)
    await update.message.reply_text(
        f"Scheduled #{serial} for {title}\n"
        f"{_sched_when_label(when)} (in {_sched_in_label(int(delta.total_seconds()))})\n"
        f"{_sched_preview(data)}\n\n"
        f"/scheduled shows the queue, /unschedule {serial} cancels it."
    )


async def cmd_scheduled(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Bot admin, private chat: list posts waiting to go out."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    if update.effective_chat.type != "private" or not _is_admin_user(update.effective_user.id):
        await update.message.reply_text("Bot admins only, in a private chat with me.")
        return
    rows = await asyncio.to_thread(dbmod.sched_pending)
    if not rows:
        await update.message.reply_text("Nothing is scheduled. Reply to a post with /schedule 3/10/2026 8am")
        return
    lines = [f"Scheduled posts ({len(rows)}):", ""]
    for r in rows[:30]:
        lines.append(f"#{r['serial']}  {_sched_when_label(r['send_at'])}")
        lines.append(f"    {_sched_preview(r['data'])} -> {r.get('chat_title') or r['chat_id']} (by {r.get('by_name', '?')})")
    if len(rows) > 30:
        lines.append(f"... and {len(rows) - 30} more")
    for chunk in _split_for_telegram("\n".join(lines)):
        await update.message.reply_text(chunk)


async def cmd_unschedule(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Bot admin, private chat: /unschedule <number>."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    if update.effective_chat.type != "private" or not _is_admin_user(update.effective_user.id):
        await update.message.reply_text("Bot admins only, in a private chat with me.")
        return
    try:
        serial = int((context.args or [""])[0].lstrip("#"))
    except ValueError:
        await update.message.reply_text("Usage: /unschedule <number>   (see /scheduled)")
        return
    doc = await asyncio.to_thread(dbmod.sched_cancel, serial)
    if doc is None:
        await update.message.reply_text(f"No waiting post #{serial}. It may already be sent or cancelled.")
        return
    await update.message.reply_text(f"Cancelled #{serial} ({_sched_preview(doc['data'])}).")


async def scheduled_post_worker(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Every 30s: publish due posts and tell the admin who scheduled each one how it went."""
    try:
        due = await asyncio.to_thread(dbmod.sched_due, datetime.now(timezone.utc))
    except Exception:
        logger.exception("Scheduled-post worker could not read the queue")
        return
    for d in due:
        serial = d["serial"]
        try:
            if not await asyncio.to_thread(dbmod.sched_claim, serial):
                continue
            title = d.get("chat_title") or d["chat_id"]
            try:
                await _send_data_or_raise(context.bot, int(d["chat_id"]), d["data"])
            except Exception as exc:
                logger.exception("Scheduled post #%s failed", serial)
                await asyncio.to_thread(dbmod.sched_finish, serial, "failed", str(exc))
                note = f"Scheduled post #{serial} could NOT be posted to {title}: {str(exc)[:200]}"
            else:
                await asyncio.to_thread(dbmod.sched_finish, serial, "sent")
                note = f"Posted #{serial} to {title}."
            try:
                await context.bot.send_message(int(d["by_id"]), note)
            except Exception:
                logger.debug("Could not notify admin %s about scheduled post #%s", d.get("by_id"), serial)
        except Exception:
            logger.exception("Scheduled-post worker failed on #%s", serial)


# =============================================================================
# Engagement: celebrations, streak reminder + freezes, monthly awards and recaps,
# Read & Record of the week (from member reactions)
#
#   (streak freeze steps are db.FREEZE_TIERS)
#   STREAK_REMINDER_HOUR     group-time hour of the "streaks at risk" post (default 20)
#   RNR_WINNER_MIN_REACTIONS reactions needed to win Read & Record of the week (default 2)
# Reactions only reach the bot if it is an ADMIN of the group.
# =============================================================================

from telegram import ReplyParameters
from telegram.ext import MessageReactionHandler


def _engage_offset() -> timedelta:
    try:
        return timedelta(minutes=int(os.getenv("RNR_TZ_OFFSET_MINUTES", "330")))
    except ValueError:
        return timedelta(minutes=330)


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


async def celebration_worker(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Every 30s: post queued level-up / milestone / freeze announcements, grouped per chat."""
    try:
        docs = await asyncio.to_thread(dbmod.celebrations_due)
    except Exception:
        logger.exception("Celebration worker could not read the queue")
        return
    by_chat: dict[int, list[dict]] = {}
    for d in docs:
        by_chat.setdefault(int(d["chat_id"]), []).append(d)
    for chat_id, items in by_chat.items():
        for i in range(0, len(items), 8):
            chunk = items[i : i + 8]
            text = chunk[0]["text"] if len(chunk) == 1 else "🎉 <b>Celebrations</b>\n\n" + "\n".join(d["text"] for d in chunk)
            status = "sent"
            try:
                await context.bot.send_message(chat_id, text, parse_mode="HTML")
            except Exception:
                logger.exception("Celebration post failed chat_id=%s", chat_id)
                status = "failed"
            await asyncio.to_thread(dbmod.celebrations_mark, [d["_id"] for d in chunk], status)


def _streak_reminder_hour() -> int:
    try:
        return min(21, max(0, int(os.getenv("STREAK_REMINDER_HOUR", "20"))))
    except ValueError:
        return 20


async def streak_reminder_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Evening post naming members whose streak ends if they skip today. Checked every 30
    minutes; stored per chat per day so a restart never double-posts."""
    try:
        local = datetime.now(timezone.utc) + _engage_offset()
        hour = _streak_reminder_hour()
        if not (hour <= local.hour < hour + 3):
            return
        today = local.strftime("%Y-%m-%d")
        chat_ids = await asyncio.to_thread(dbmod.list_chats_with_monthly_reports)
    except Exception:
        logger.exception("Streak reminder setup failed")
        return
    deadline = (datetime(2000, 1, 1) + _engage_offset()).strftime("%H:%M")  # when the attendance day (UTC) ends
    for chat_id in chat_ids:
        try:
            key = f"streak_reminder:{chat_id}"
            if await asyncio.to_thread(dbmod.engage_posted, key) == today:
                continue
            await asyncio.to_thread(dbmod.engage_set_posted, key, today)
            rows = await asyncio.to_thread(dbmod.streaks_at_risk, chat_id)
            if not rows:
                continue
            lines = ["🔥 <b>Streaks at risk today</b>", f"<i>Join today's VC session to keep your streak alive.</i>", ""]
            for r in rows:
                freeze = f" (🧊 {r['freezes']})" if r["freezes"] else ""
                lines.append(f"• {html.escape(r['name'], quote=False)}: {_plural(r['streak'], 'day')}{freeze}")
            if any(r["freezes"] for r in rows):
                lines += ["", "<i>(🧊 n) = freezes held; each covers one missed day.</i>"]
            await context.bot.send_message(chat_id, "\n".join(lines), parse_mode="HTML")
        except Exception:
            logger.exception("Streak reminder failed chat_id=%s", chat_id)


_AWARD_FORMATS = {
    "voice": ("🎧", "Voice Champion", lambda v: _format_duration_hours(int(v))),
    "regular": ("🤝", "Most Regular", lambda v: _plural(int(v), "voice chat")),
    "rnr": ("🎙️", "Storyteller", lambda v: _plural(int(v), "Read &amp; Record")),
    "ideas": ("💡", "Idea Machine", lambda v: _plural(int(v), "topic")),
    "streak": ("🔥", "Streak Keeper", lambda v: f"{int(v)}-day streak"),
}


def _format_awards(year: int, month: int, awards: list[dict]) -> str:
    lines = [f"🏆 <b>Awards: {_month_name(month)} {year}</b>", ""]
    for a in awards:
        icon, title, fmt = _AWARD_FORMATS[a["key"]]
        lines.append(f"{icon} <b>{title}</b>: {html.escape(a['name'] or str(a['user_id']), quote=False)} ({fmt(a['value'])})")
    lines += ["", "<i>Thank you all. See you next month!</i>"]
    return "\n".join(lines)


async def monthly_awards_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """On the 1st (an hour after the monthly report): post last month's awards in the group.
    Members' own monthly reports are sent by reports.py."""
    now = datetime.now(timezone.utc)
    try:
        hour = min(23, int(os.getenv("MONTHLY_REPORT_HOUR_UTC", "9")) + 1)
    except ValueError:
        hour = 10
    if now.day != 1 or now.hour < hour:
        return
    year, month = dbmod.previous_calendar_month(now.year, now.month)
    try:
        chat_ids = await asyncio.to_thread(dbmod.list_chats_with_monthly_reports)
    except Exception:
        logger.exception("Awards job could not list chats")
        return
    for chat_id in chat_ids:
        try:
            key = f"awards:{chat_id}:{year}-{month:02d}"
            if await asyncio.to_thread(dbmod.engage_posted, key):
                continue
            awards = await asyncio.to_thread(dbmod.month_awards, chat_id, year, month)
            await asyncio.to_thread(dbmod.engage_set_posted, key, "started")
            if awards:
                await context.bot.send_message(chat_id, _format_awards(year, month, awards), parse_mode="HTML")
        except Exception:
            logger.exception("Monthly awards failed chat_id=%s", chat_id)


async def cmd_recap(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Private chat: /recap on|off - the monthly recap message I send you."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    if update.effective_chat.type != "private":
        await _reply_autodelete(update, context, "Send /recap to me in a private chat.")
        return
    uid = update.effective_user.id
    if not context.args or context.args[0].lower() not in ("on", "off"):
        off = await asyncio.to_thread(dbmod.recap_opted_out, uid)
        await update.message.reply_text(
            f"Your monthly recap message is {'off' if off else 'on'}.\nUse /recap on or /recap off. "
            "/myrecap shows it any time."
        )
        return
    off = context.args[0].lower() == "off"
    await asyncio.to_thread(dbmod.set_recap_optout, uid, off)
    await update.message.reply_text("Okay, I won't send you a monthly recap." if off else "Okay, you'll get a recap each month.")


async def cmd_givefreeze(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Bot admin, in the group: /givefreeze (reply to a member, or give their id/@username)."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in the group.")
        return
    if not _is_admin_user(update.effective_user.id):
        await _reply_autodelete(update, context, "Bot admins only.")
        return
    args = context.args or []
    reply = update.message.reply_to_message
    if reply is not None and reply.from_user:
        target_id, label = reply.from_user.id, _user_label(reply.from_user)
    elif args:
        resolved = await _resolve_user_ref(context, chat.id, args[0])
        if resolved is None:
            await _reply_autodelete(update, context, f"Couldn't resolve {html.escape(args[0], quote=False)}.", parse_mode="HTML")
            return
        target_id, label = resolved
    else:
        await _reply_autodelete(update, context, "Reply to a member, or give their user id / @username.")
        return
    total = await asyncio.to_thread(dbmod.grant_freeze, chat.id, target_id, label, 1)
    await _reply_autodelete(
        update, context, f"🧊 {html.escape(label, quote=False)} now has {_plural(total, 'streak freeze')}.", parse_mode="HTML"
    )


_FREEZE_RULE = "Freezes by streak: " + ", ".join(f"{d} days = {n}" for d, n in dbmod.FREEZE_TIERS) + "."


async def cmd_freezetable(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/ft (or /freezetable): who holds how many freezes, with their streak in brackets."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if await _cooldown_blocked(update, context, "ft"):
        return
    vc, rnr = await asyncio.to_thread(dbmod.freeze_table, chat.id)
    lines = ["🧊 <b>Freeze table</b>", "<i>Name (current streak) — freezes</i>"]
    for title, rows in (("🎧 Voice chat", vc), ("🎙️ Read &amp; Record", rnr)):
        lines += ["", f"<b>{title}</b>"]
        if not rows:
            lines.append("Nobody yet.")
        for i, r in enumerate(rows, start=1):
            lines.append(f"{i}. {html.escape(r['name'], quote=False)} ({r['streak']}) — 🧊 {r['freezes']}")
    lines += ["", f"<i>{_FREEZE_RULE}</i>"]
    for chunk in _split_for_telegram("\n".join(lines)):
        await _reply_autodelete(update, context, chunk, parse_mode="HTML")


async def cmd_streak(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    user = update.effective_user
    label = _user_label(user)
    info = await asyncio.to_thread(dbmod.get_streak_info, chat.id, user.id, label)
    freezes = await asyncio.to_thread(dbmod.get_freezes, chat.id, user.id)
    rnr_fz = int((await asyncio.to_thread(dbmod.rnr_freeze_doc, chat.id, user.id)).get("freezes", 0))
    safe = html.escape(info.display_name or label, quote=False)
    text = (
        f"🔥 <b>{safe}</b>\n"
        f"Current streak: <b>{info.current_streak}</b> day(s)\n"
        f"Longest streak: <b>{info.longest_streak}</b> day(s)\n"
        f"🧊 Streak freezes: <b>{freezes}</b>\n"
        f"🎙️ Read &amp; Record freezes: <b>{rnr_fz}</b>\n"
        f"<i>{_FREEZE_RULE} Each freeze covers one missed day.</i>"
    )
    await _reply_autodelete(update, context, text, parse_mode="HTML")


async def on_message_reaction(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A member reacted to (or un-reacted from) a message. Counted only for recorded audios."""
    r = update.message_reaction
    if r is None or r.user is None or r.user.is_bot or r.chat.type not in ("group", "supergroup"):
        return
    try:
        await asyncio.to_thread(dbmod.rnr_set_reaction, r.chat.id, r.message_id, r.user.id, bool(r.new_reaction))
    except Exception:
        logger.exception("Reaction tracking failed chat_id=%s", r.chat.id)


async def rnr_week_winner_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Monday, an hour after the morning Read & Record posts: announce last week's most
    appreciated recording (most members reacting), as a reply to the original audio."""
    local = datetime.now(timezone.utc) + _engage_offset()
    start_hour = min(23, _rnr_morning_hour() + 1)
    if local.weekday() != 0 or not (start_hour <= local.hour < start_hour + 6):
        return
    today = local.strftime("%Y-%m-%d")
    days = [(local - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7, 0, -1)]
    try:
        minimum = max(1, int(os.getenv("RNR_WINNER_MIN_REACTIONS", "2")))
        chat_ids = await asyncio.to_thread(dbmod.rnr_chat_ids)
    except Exception:
        logger.exception("R&R winner setup failed")
        return
    for chat_id in chat_ids:
        try:
            key = f"rnr_winner:{chat_id}"
            if await asyncio.to_thread(dbmod.engage_posted, key) == today:
                continue
            winner = await asyncio.to_thread(dbmod.rnr_week_winner, chat_id, days, minimum)
            await asyncio.to_thread(dbmod.engage_set_posted, key, today)
            if not winner:
                continue
            d = winner["doc"]
            text = (
                f"🏆 <b>Read &amp; Record of the week</b>\n"
                f"RNR #{d['serial']} by <b>{html.escape(str(d.get('display_name', '')), quote=False)}</b>: "
                f"{_plural(winner['count'], 'member')} reacted ❤️\n<i>Listen again 👆</i>"
            )
            await context.bot.send_message(
                chat_id, text, parse_mode="HTML",
                reply_parameters=ReplyParameters(message_id=int(d["msg_id"]), allow_sending_without_reply=True),
            )
        except Exception:
            logger.exception("R&R winner post failed chat_id=%s", chat_id)


async def on_track_known_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Passive, silent: remembers username -> user_id for every message seen in a tracked
    group (any message type, not just text/commands), so /warn, /ban, /mute etc. can later
    resolve a bare @username. Registered in its own handler group (group=3) so it always
    runs alongside command dispatch and the other text scanners, never competing for
    "first match" with any of them."""
    msg = update.message
    if not msg or not msg.from_user or msg.from_user.is_bot or not update.effective_chat:
        return
    if update.effective_chat.type not in ("group", "supergroup"):
        return
    await asyncio.to_thread(
        dbmod.record_known_user,
        update.effective_chat.id,
        msg.from_user.id,
        msg.from_user.username,
        _user_label(msg.from_user),
    )
    key = (update.effective_chat.id, msg.from_user.id)
    if key not in _tg_code_seen:
        try:
            await asyncio.to_thread(
                dbmod.get_or_assign_tg_code, key[0], key[1], _user_label(msg.from_user)
            )
        except Exception:
            logger.exception("Telegram code assignment failed chat_id=%s", key[0])
        _tg_code_seen.add(key)



# --- @admin tagging ----------------------------------------------------------

_ADMIN_TAG_RE = re.compile(r"(?<!\w)@admin(?!\w)", re.IGNORECASE)
_ADMIN_TAG_COOLDOWN_SECONDS = 60
_admin_tag_cooldown: dict[int, float] = {}  # chat_id -> monotonic time of last tag


async def on_text_admin_tag(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Whenever someone writes "@admin" in a group message, pings every current admin
    with a clickable mention (tg://user link, so it works even for admins with no
    @username). Rate-limited per chat so it can't be spammed. Registered in its own
    handler group (group=4)."""
    msg = update.message
    if not msg or not msg.text or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        return
    if not _ADMIN_TAG_RE.search(msg.text):
        return

    now = time.monotonic()
    last = _admin_tag_cooldown.get(chat.id, 0.0)
    if now - last < _ADMIN_TAG_COOLDOWN_SECONDS:
        return
    _admin_tag_cooldown[chat.id] = now

    try:
        admins = await context.bot.get_chat_administrators(chat.id)
    except Exception:
        logger.exception("Admin tag: get_chat_administrators failed chat_id=%s", chat.id)
        return

    mentions = []
    for a in admins:
        u = a.user
        # Skip real bots AND the GroupAnonymousBot placeholder explicitly (belt-and-braces
        # alongside is_bot — this placeholder represents "an admin posting anonymously",
        # not a person, so it must never be pinged even if a client library ever reports
        # its is_bot flag inconsistently).
        if u.is_bot or u.id == app_state.GROUP_ANONYMOUS_BOT_ID:
            continue
        label = html.escape(u.first_name or "Admin", quote=False)
        mentions.append(f'<a href="tg://user?id={u.id}">{label}</a>')
    if not mentions:
        return

    try:
        await msg.reply_text("🔔 " + " ".join(mentions) + " — attention needed here.", parse_mode="HTML")
    except Exception:
        logger.debug("Admin tag: reply failed chat_id=%s", chat.id)


# --- Link lock: /lock, /unlock, /locks ---------------------------------------

_LOCK_ALIASES = {"link": "links", "links": "links", "url": "links", "urls": "links"}
_LOCK_TYPE_NAMES = sorted(set(_LOCK_ALIASES.values()))
_URL_RE = re.compile(r"(https?://|www\.\w|t\.me/)", re.IGNORECASE)


async def cmd_lock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: /lock links — non-admin messages containing a link get deleted from
    then on. Only "links" is supported today; the alias table exists so more lock
    types (photos, forwards, etc.) can be added later without changing the command."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can lock content types.")
        return
    if not context.args:
        await _reply_autodelete(update, context, f"Usage: /lock <type>\nSupported: {', '.join(_LOCK_TYPE_NAMES)}")
        return
    lock_name = _LOCK_ALIASES.get(context.args[0].lower())
    if lock_name is None:
        await _reply_autodelete(update, context, f"Unknown lock type. Supported: {', '.join(_LOCK_TYPE_NAMES)}")
        return
    await asyncio.to_thread(dbmod.lock_type, chat.id, lock_name)
    await _reply_autodelete(
        update, context,
        f"🔒 Locked: {lock_name}. Non-admin messages containing a link will now be deleted automatically.",
    )


async def cmd_unlock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can unlock content types.")
        return
    if not context.args:
        await _reply_autodelete(update, context, f"Usage: /unlock <type>\nSupported: {', '.join(_LOCK_TYPE_NAMES)}")
        return
    lock_name = _LOCK_ALIASES.get(context.args[0].lower())
    if lock_name is None:
        await _reply_autodelete(update, context, f"Unknown lock type. Supported: {', '.join(_LOCK_TYPE_NAMES)}")
        return
    removed = await asyncio.to_thread(dbmod.unlock_type, chat.id, lock_name)
    text = f"🔓 Unlocked: {lock_name}." if removed else f"{lock_name} wasn't locked."
    await _reply_autodelete(update, context, text)


async def cmd_locks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: view which content types are currently locked."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can view locks.")
        return
    locked = await asyncio.to_thread(dbmod.get_locked_types, chat.id)
    text = "🔒 Locked: " + ", ".join(locked) if locked else "No content types are locked."
    await _reply_autodelete(update, context, text)


_MODLOG_ACTION_LABELS = {
    "warn": "⚠️ Warn", "setstat": "✏️ Stat edit", "purge": "🧹 Purge",
    "pin": "📌 Pin", "unpin": "📌 Unpin",
    "ban": "🚫 Ban", "tban": "🚫 Temp ban", "unban": "✅ Unban",
    "kick": "👢 Kick", "mute": "🔇 Mute", "tmute": "🔇 Temp mute", "unmute": "🔊 Unmute",
    "resetwarn": "♻️ Reset warnings",
}


async def cmd_modlog(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: /modlog [n] — the last n moderation actions (default 20, max 50) taken
    in this group: who did what, to whom, when, and why. Covers ban/tban/unban/kick/mute/
    tmute/unmute/resetwarn and automatic punishments from /warn's limit or blocklist
    enforcement — everything /ban etc. and _apply_punishment record via dbmod.log_mod_action."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can view the mod log.")
        return

    limit = 20
    if context.args:
        try:
            limit = max(1, min(50, int(context.args[0])))
        except ValueError:
            await _reply_autodelete(update, context, "Usage: /modlog [count]")
            return

    entries = await asyncio.to_thread(dbmod.fetch_mod_log, chat.id, limit)
    if not entries:
        await _reply_autodelete(update, context, "No moderation actions logged yet.")
        return

    lines = ["📜 <b>Mod log</b>", ""]
    for e in entries:
        label = _MODLOG_ACTION_LABELS.get(e.action, e.action)
        target = html.escape(e.target_name or str(e.target_id), quote=False)
        by = html.escape(e.by_name or str(e.by_id), quote=False)
        when = e.at.strftime("%d %b %H:%M UTC") if e.at else "?"
        line = f"{label} — {target} — by {by} — {when}"
        if e.reason:
            line += f"\n   <i>{html.escape(e.reason, quote=False)}</i>"
        lines.append(line)
    await _reply_autodelete(update, context, "\n".join(lines), parse_mode="HTML")


async def on_text_check_links(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Deletes messages containing a link if "links" is locked for this chat and the
    sender isn't an admin or on the link allowlist. Checks both Telegram's own url/text_link
    entities (catches formatted/masked links) and a plain-text regex fallback.
    Registered in its own handler group (group=5). Also runs on edited messages, so a
    link can't be smuggled in by editing a clean message."""
    msg = update.effective_message
    if not msg or not update.effective_chat or not msg.from_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        return

    locked = await asyncio.to_thread(dbmod.get_locked_types, chat.id)
    if "links" not in locked:
        return

    text = msg.text or msg.caption or ""
    entities = list(msg.entities or []) + list(msg.caption_entities or [])
    has_link = any(e.type in ("url", "text_link") for e in entities) or bool(_URL_RE.search(text))
    if not has_link:
        return

    # Check if sender is admin (covers anonymous admins too)
    if await _message_sender_is_admin(update, context):
        return

    # Check if sender is on the link allowlist
    if await asyncio.to_thread(dbmod.is_link_allowed, chat.id, msg.from_user.id):
        return

    try:
        await msg.delete()
    except Exception:
        logger.debug("Link lock: couldn't delete message chat_id=%s (bot may lack delete rights)", chat.id)
        return

    try:
        notice = await context.bot.send_message(chat.id, "🔗 Links aren't allowed here — message deleted.")
        jq = context.job_queue
        if jq is not None:
            jq.run_once(
                _delete_messages_later,
                when=15,
                data={"chat_id": chat.id, "message_ids": [notice.message_id]},
                name=f"link-lock-notice-{chat.id}-{notice.message_id}",
            )
    except Exception:
        logger.debug("Link lock: couldn't send notice chat_id=%s", chat.id) 
        


# =============================================================================
# VC Topic Management: /addtopic, /topics, /deletetopic, /deletedtopics,
# /topicdone, /alltopics
#
# Access model per spec: anyone can add or view topics; only group admins can
# mark done or delete.
# =============================================================================

_MAX_TOPIC_ROWS = 100  # safety cap so a chat with hundreds of topics can't blow past
                        # Telegram's 4096-char message limit (see the /streakboard fix
                        # earlier in this file for the exact failure mode this avoids)


def _raw_command_arg_text(msg) -> str:
    """Everything after the command token, preserving exact whitespace/newlines —
    unlike ' '.join(context.args), which collapses runs of spaces and strips them."""
    text = msg.text or ""
    parts = text.split(None, 1)
    return parts[1] if len(parts) > 1 else ""


async def cmd_addtopic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Anyone: /addtopic <topic text> — assigns the next permanent serial number.
    Blocks exact-duplicate submissions against currently-Active topics (case/whitespace
    insensitive) and points the person at /upvote instead of letting the same topic pile
    up under multiple serials."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    topic_text = _raw_command_arg_text(update.message).strip()
    if not topic_text:
        await _reply_autodelete(update, context, "Usage: /addtopic <topic>")
        return

    dup = await asyncio.to_thread(dbmod.find_active_topic_by_text, chat.id, topic_text)
    if dup is not None:
        safe = html.escape(dup.text, quote=False)
        await _reply_autodelete(
            update, context,
            f"This topic already exists as #{dup.serial}: {safe}\n"
            f"Use /upvote {dup.serial} to support it instead of adding a duplicate.",
            parse_mode="HTML",
        )
        return

    serial = await asyncio.to_thread(
        dbmod.add_topic, chat.id, topic_text, update.effective_user.id, _user_label(update.effective_user)
    )
    safe = html.escape(topic_text, quote=False)
    await _reply_autodelete(update, context, f"✅ Topic #{serial} added: {safe}", parse_mode="HTML")


async def cmd_topics(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Anyone: open topics ranked by votes (with who added them and when), then the most
    recently discussed topics with their date and host."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    rows = await asyncio.to_thread(dbmod.get_active_topics, chat.id)
    recent = await asyncio.to_thread(dbmod.get_recent_discussed, chat.id, 5)
    if not rows and not recent:
        await _reply_autodelete(update, context, "No active topics yet.\n\nAdd one with /addtopic <topic>")
        return
    lines = ["📋 <b>Active Topics</b>", ""]
    if not rows:
        lines.append("<i>No open topics right now.</i>")
    for r in rows[:_MAX_TOPIC_ROWS]:
        safe = html.escape(r.text, quote=False)
        vote_badge = f" — 👍 {r.votes}" if r.votes else ""
        lines.append(f"{r.serial}. {safe}{vote_badge}")
        if r.added_by_name:
            lines.append(
                f"    <i>added by {html.escape(r.added_by_name, quote=False)} · {dbmod.topic_date_label(r.added_at)}</i>"
            )
    if len(rows) > _MAX_TOPIC_ROWS:
        lines.append("")
        lines.append(f"<i>+ {len(rows) - _MAX_TOPIC_ROWS} more not shown.</i>")
    if recent:
        lines += ["", "✅ <b>Recently discussed</b>"]
        for r in recent:
            lines.append(
                f"{r.serial}. {html.escape(r.text, quote=False)} · {dbmod.topic_date_label(r.discussed_at)}"
                f" · Host: {html.escape(r.host or '-', quote=False)}"
            )
    lines.append("")
    lines.append("<i>Use the number shown with /topicdone, /deletetopic, or /upvote.</i>")
    await _reply_autodelete(update, context, "\n".join(lines), parse_mode="HTML")


async def cmd_upvote(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Anyone: /upvote <serial> — supports an active topic so it ranks higher in /topics.
    One vote per person per topic; the first time you vote on a given topic, you get a
    small XP grant (feeds the same XP/level system VC time does)."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not context.args:
        await _reply_autodelete(update, context, "Usage: /upvote <serial_number>")
        return
    try:
        serial = int(context.args[0])
    except ValueError:
        await _reply_autodelete(update, context, "Serial number must be a number.")
        return

    topic = await asyncio.to_thread(dbmod.get_topic, chat.id, serial)
    if topic is None or topic.get("state") != "active":
        await _reply_autodelete(update, context, f"Topic #{serial} isn't active (or doesn't exist).")
        return

    is_new, votes = await asyncio.to_thread(dbmod.upvote_topic, chat.id, serial, update.effective_user.id)
    safe = html.escape(str(topic.get("text", "")), quote=False)
    if not is_new:
        await _reply_autodelete(
            update, context, f"You've already upvoted #{serial}: {safe} ({votes} 👍 total).", parse_mode="HTML"
        )
        return

    await asyncio.to_thread(
        dbmod.award_engagement_xp, chat.id, update.effective_user.id, _user_label(update.effective_user), 2
    )
    await _reply_autodelete(
        update, context, f"👍 Upvoted #{serial}: {safe} ({votes} total) — +2 XP", parse_mode="HTML"
    )


async def cmd_deletetopic(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: /deletetopic <serial_number> — moves a topic to Deleted. The serial
    is never reused (see db._next_topic_serial)."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can delete topics.")
        return
    if not context.args:
        await _reply_autodelete(update, context, "Usage: /deletetopic <serial_number>")
        return
    try:
        serial = int(context.args[0])
    except ValueError:
        await _reply_autodelete(update, context, "Serial number must be a number.")
        return

    topic = await asyncio.to_thread(dbmod.get_topic, chat.id, serial)
    if topic is None:
        await _reply_autodelete(update, context, f"No topic #{serial} found.")
        return
    ok = await asyncio.to_thread(
        dbmod.delete_topic, chat.id, serial, update.effective_user.id, _user_label(update.effective_user)
    )
    if not ok:
        await _reply_autodelete(update, context, f"Topic #{serial} is already deleted.")
        return
    safe = html.escape(str(topic.get("text", "")), quote=False)
    await _reply_autodelete(update, context, f"🗑️ Topic #{serial} deleted: {safe}", parse_mode="HTML")


async def cmd_deletedtopics(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Anyone: shows all deleted topics with their original serial numbers."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    rows = await asyncio.to_thread(dbmod.get_deleted_topics, chat.id)
    if not rows:
        await _reply_autodelete(update, context, "No deleted topics.")
        return
    shown = rows[:_MAX_TOPIC_ROWS]
    lines = ["🗑️ <b>Deleted Topics</b>", ""]
    lines.extend(f"{r.serial}. {html.escape(r.text, quote=False)}" for r in shown)
    if len(rows) > _MAX_TOPIC_ROWS:
        lines.append("")
        lines.append(f"<i>+ {len(rows) - _MAX_TOPIC_ROWS} more not shown.</i>")
    await _reply_autodelete(update, context, "\n".join(lines), parse_mode="HTML")


async def cmd_topicdone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: /topicdone <serial_number> — marks an Active topic Done. Fails
    cleanly (no state change) if the topic isn't currently active."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can mark topics done.")
        return
    if not context.args:
        await _reply_autodelete(update, context, "Usage: /topicdone <serial_number>")
        return
    try:
        serial = int(context.args[0])
    except ValueError:
        await _reply_autodelete(update, context, "Serial number must be a number.")
        return

    topic = await asyncio.to_thread(dbmod.get_topic, chat.id, serial)
    if topic is None:
        await _reply_autodelete(update, context, f"No topic #{serial} found.")
        return
    ok = await asyncio.to_thread(
        dbmod.mark_topic_done, chat.id, serial, update.effective_user.id, _user_label(update.effective_user)
    )
    if not ok:
        state = topic.get("state")
        await _reply_autodelete(update, context, f"Topic #{serial} is already {state}, not active.")
        return
    safe = html.escape(str(topic.get("text", "")), quote=False)
    await _reply_autodelete(update, context, f"✅ Topic #{serial} marked done: {safe}", parse_mode="HTML")


async def cmd_alltopics(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Anyone: every topic ever added, sorted by number. Open = plain, discussed = ✅ with the
    date it was discussed and its host, deleted = struck through. Each shows who added it."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    rows = await asyncio.to_thread(dbmod.get_all_topics, chat.id)
    if not rows:
        await _reply_autodelete(update, context, "No topics yet.\n\nAdd one with /addtopic <topic>")
        return
    shown = rows[:_MAX_TOPIC_ROWS]
    lines = ["📚 <b>All Topics</b>", ""]
    for r in shown:
        safe = html.escape(r.text, quote=False)
        if r.state == "done":
            lines.append(
                f"{r.serial}. {safe} ✅ · {dbmod.topic_date_label(r.discussed_at)}"
                f" · Host: {html.escape(r.host or '-', quote=False)}"
            )
        elif r.state == "deleted":
            lines.append(f"<s>{r.serial}. {safe}</s>")
        else:
            lines.append(f"{r.serial}. {safe}")
        if r.added_by_name:
            lines.append(
                f"    <i>added by {html.escape(r.added_by_name, quote=False)} · {dbmod.topic_date_label(r.added_at)}</i>"
            )
    if len(rows) > _MAX_TOPIC_ROWS:
        lines.append("")
        lines.append(f"<i>+ {len(rows) - _MAX_TOPIC_ROWS} more not shown.</i>")
    await _reply_autodelete(update, context, "\n".join(lines), parse_mode="HTML")


# =============================================================================
# Timer: /timer <Nm>, /canceltimer — minutes only, max 20m, one active timer per chat.
# In-memory only (like the flood tracker and link-lock notices elsewhere in this file):
# losing a running timer on a redeploy is an acceptable tradeoff for a max-20-minute
# utility feature, not worth persisting to Mongo.
# =============================================================================

TIMER_MAX_MINUTES = 20
_TIMER_RE = re.compile(r"^(\d{1,2})m$", re.IGNORECASE)
_active_timers: dict[int, dict] = {}  # chat_id -> {end_at, minutes, started_by, started_at}


_TIMER_BAR_CELLS = 12


def _timer_tick_seconds() -> int:
    """How often the live countdown message is edited. Telegram allows only about 20 messages
    per minute per group (edits count), so never go below 5s; default 10s = 6 edits/minute."""
    try:
        return max(5, int(os.getenv("TIMER_TICK_SECONDS", "5")))
    except ValueError:
        return 5


def _timer_render(remaining: int, total: int, minutes: int, started_by: str, frame: int, state: str = "running") -> str:
    """The live timer message: hourglass that flips every update, a progress bar and mm:ss."""
    remaining = max(0, min(remaining, total))
    elapsed = 1 - (remaining / total if total else 0)
    filled = round(elapsed * _TIMER_BAR_CELLS)
    bar = "▰" * filled + "▱" * (_TIMER_BAR_CELLS - filled)
    mm, ss = divmod(remaining, 60)
    if state == "done":
        title = "⏰ <b>Time's up!</b>"
        bar, pct = "▰" * _TIMER_BAR_CELLS, 100
    elif state == "cancelled":
        title = "⏹️ <b>Timer cancelled</b>"
        pct = round(elapsed * 100)
    else:
        title = f"{'⏳' if frame % 2 == 0 else '⌛'} <b>{mm:02d}:{ss:02d}</b> left"
        pct = round(elapsed * 100)
    return f"{title}\n{bar} {pct}%\n<i>{minutes} min timer · started by {html.escape(started_by, quote=False)}</i>"


async def _timer_tick(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Repeating job: edit the live timer message. Never raises; backs off if Telegram asks."""
    from telegram.error import BadRequest, RetryAfter

    chat_id = (context.job.data or {}).get("chat_id")
    entry = _active_timers.get(chat_id)
    if entry is None or entry.get("message_id") is None:
        context.job.schedule_removal()
        return
    if time.monotonic() < entry.get("pause_until", 0.0):
        return
    total = entry["minutes"] * 60
    remaining = int((entry["end_at"] - datetime.now(timezone.utc)).total_seconds())
    if remaining <= 0:
        return  # _timer_fire finishes it
    entry["frame"] += 1
    try:
        await context.bot.edit_message_text(
            _timer_render(remaining, total, entry["minutes"], entry["started_by"], entry["frame"]),
            chat_id=chat_id, message_id=entry["message_id"], parse_mode="HTML",
        )
    except RetryAfter as exc:
        wait = exc.retry_after.total_seconds() if hasattr(exc.retry_after, "total_seconds") else float(exc.retry_after)
        entry["pause_until"] = time.monotonic() + wait + 1
        logger.warning("Timer: Telegram asked to slow down, pausing updates for %ss chat_id=%s", wait, chat_id)
    except BadRequest as exc:
        if "not modified" in str(exc).lower():
            return
        logger.info("Timer: live message can't be edited any more (%s); stopping updates chat_id=%s", exc, chat_id)
        entry["message_id"] = None
        context.job.schedule_removal()
    except Exception:
        logger.debug("Timer tick failed chat_id=%s", chat_id)


async def _timer_finish_live_message(context: ContextTypes.DEFAULT_TYPE, chat_id: int, entry: dict, state: str) -> None:
    """Turn the live message into its final 'Time's up' / 'cancelled' form."""
    if entry.get("message_id") is None:
        return
    total = entry["minutes"] * 60
    remaining = int((entry["end_at"] - datetime.now(timezone.utc)).total_seconds())
    try:
        await context.bot.edit_message_text(
            _timer_render(remaining, total, entry["minutes"], entry["started_by"], entry.get("frame", 0), state),
            chat_id=chat_id, message_id=entry["message_id"], parse_mode="HTML",
        )
    except Exception:
        logger.debug("Timer: couldn't finalise the live message chat_id=%s", chat_id)


async def cmd_timer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Anyone: /timer <Nm> - e.g. /timer 5m. Minutes only, max 20m, one timer per chat. The bot
    posts a live countdown (progress bar + mm:ss) that it edits every few seconds, then pings
    the chat when time is up."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not context.args:
        await _reply_autodelete(
            update, context,
            f"Usage: /timer &lt;Nm&gt; (minutes only, max {TIMER_MAX_MINUTES}m)\nExample: /timer 5m",
            parse_mode="HTML",
        )
        return
    m = _TIMER_RE.match(context.args[0].strip())
    if not m:
        await _reply_autodelete(
            update, context,
            f"Invalid format - minutes only, e.g. /timer 5m (max {TIMER_MAX_MINUTES}m).",
        )
        return
    minutes = int(m.group(1))
    if minutes < 1 or minutes > TIMER_MAX_MINUTES:
        await _reply_autodelete(update, context, f"Timer must be between 1m and {TIMER_MAX_MINUTES}m.")
        return

    existing = _active_timers.get(chat.id)
    if existing is not None:
        remaining = existing["end_at"] - datetime.now(timezone.utc)
        remaining_min = max(0, int(remaining.total_seconds() // 60) + 1)
        safe_by = html.escape(existing["started_by"], quote=False)
        await _reply_autodelete(
            update, context,
            f"A timer is already running (~{remaining_min}m left, started by {safe_by}).\n"
            f"Use /canceltimer to cancel it first.",
            parse_mode="HTML",
        )
        return

    jq = context.job_queue
    if jq is None:
        await _reply_autodelete(update, context, "Timers aren't available right now.")
        return

    started_at = datetime.now(timezone.utc)
    end_at = started_at + timedelta(minutes=minutes)
    started_by = _user_label(update.effective_user)
    entry = {
        "end_at": end_at, "minutes": minutes, "started_by": started_by, "started_at": started_at,
        "message_id": None, "frame": 0, "pause_until": 0.0,
    }
    _active_timers[chat.id] = entry
    jq.run_once(_timer_fire, when=minutes * 60, data={"chat_id": chat.id}, name=f"timer-{chat.id}")

    try:
        live = await update.message.reply_text(
            _timer_render(minutes * 60, minutes * 60, minutes, started_by, 0), parse_mode="HTML"
        )
        entry["message_id"] = live.message_id
    except Exception:
        logger.exception("Timer: couldn't post the live message chat_id=%s", chat.id)

    if entry["message_id"] is not None:
        tick = _timer_tick_seconds()
        jq.run_repeating(_timer_tick, interval=tick, first=tick, data={"chat_id": chat.id}, name=f"timer-tick-{chat.id}")
        # keep the chat tidy: the live message stays, the command message goes
        jq.run_once(
            _delete_messages_later, when=30,
            data={"chat_id": chat.id, "message_ids": [update.message.message_id]},
            name=f"timer-cmd-{chat.id}-{update.message.message_id}",
        )
    else:
        await _reply_autodelete(
            update, context, f"⏳ Timer set for {minutes}m - I'll ping this chat at {end_at.strftime('%H:%M UTC')}."
        )


async def _timer_fire(context: ContextTypes.DEFAULT_TYPE) -> None:
    """job_queue callback: fires once when a /timer's duration elapses."""
    data = context.job.data or {}
    chat_id = data.get("chat_id")
    entry = _active_timers.pop(chat_id, None)
    if entry is None:
        return  # cancelled before firing
    if context.job_queue is not None:
        for job in context.job_queue.get_jobs_by_name(f"timer-tick-{chat_id}"):
            job.schedule_removal()
    await _timer_finish_live_message(context, chat_id, entry, "done")
    start_str = entry["started_at"].strftime("%H:%M")
    end_str = entry["end_at"].strftime("%H:%M")
    minutes = entry["minutes"]
    safe_by = html.escape(entry["started_by"], quote=False)
    try:
        # a new message (not an edit) so members actually get a notification
        await context.bot.send_message(
            chat_id,
            f"⏰ <b>Time's up!</b> {minutes} minute(s) are up.\n"
            f"<i>{start_str} → {end_str} UTC · started by {safe_by}</i>",
            parse_mode="HTML",
        )
    except Exception:
        logger.debug("Timer fire: send failed chat_id=%s", chat_id)


async def cmd_canceltimer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Anyone: /canceltimer - cancels the chat's active timer, if any."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    entry = _active_timers.get(chat.id)
    if entry is None:
        await _reply_autodelete(update, context, "No timer is running.")
        return
    jq = context.job_queue
    if jq is not None:
        for name in (f"timer-{chat.id}", f"timer-tick-{chat.id}"):
            for job in jq.get_jobs_by_name(name):
                job.schedule_removal()
    _active_timers.pop(chat.id, None)
    await _timer_finish_live_message(context, chat.id, entry, "cancelled")
    await _reply_autodelete(update, context, "⏹️ Timer cancelled.")


async def cmd_vcreport(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if await _cooldown_blocked(update, context, "vcreport"):
        return

    try:
        rows, start, end = await asyncio.to_thread(dbmod.fetch_alltime_vc_stats, chat.id)
        if not rows:
            await _reply_autodelete(update, context, "No recorded VC data in this group yet.")
            return

        # Cap the number of rows to avoid Telegram's 4096-character limit
        MAX_ROWS = 50
        total_rows = len(rows)
        truncated = total_rows > MAX_ROWS
        if truncated:
            rows = rows[:MAX_ROWS]

        subtitle = f"{_format_date_utc(start)} → {_format_date_utc(end)} (UTC)"
        text = _format_vc_stats_html("All-time VC report", subtitle, rows)

        if truncated:
            text += f"\n\n<i>+ {total_rows - MAX_ROWS} more users not shown.</i>"

        await _reply_autodelete(update, context, text, parse_mode="HTML")
    except Exception as e:
        logger.exception("vcreport failed for chat_id=%s", chat.id)
        await _reply_autodelete(update, context, f"⚠️ Error generating report: {html.escape(str(e), quote=False)}")
 
async def cmd_attendance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if await _cooldown_blocked(update, context, "attendance"):
        return

    rows = await asyncio.to_thread(dbmod.fetch_all_attendance, chat.id)
    if not rows:
        threshold_min = dbmod.present_threshold_sec() // 60
        await _reply_autodelete(
            update,
            context,
            f"No present attendance recorded in this group yet.\n\n"
            f"Stay more than {threshold_min} minutes in a voice/video call to earn +1 present day.",
        )
        return

    await _reply_autodelete(update, context, _format_attendance_html(rows), parse_mode="HTML")



async def cmd_monthreport(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if await _cooldown_blocked(update, context, "monthreport"):
        return
    try:
        now = datetime.now(timezone.utc)
        arg = (context.args[0].lower() if context.args else "")
        if arg in ("this", "current"):
            y, m = now.year, now.month
        else:
            y, m = dbmod.previous_calendar_month(now.year, now.month)
        rows, start, end = await asyncio.to_thread(dbmod.fetch_month_vc_stats, chat.id, y, m)
        if not rows:
            await _reply_autodelete(
                update, context, f"No recorded VC data for {_month_name(m)} {y} in this group."
            )
            return
        if start and end:
            subtitle = f"{_month_name(m)} {y}: {_format_date_utc(start)} → {_format_date_utc(end)} (UTC)"
        else:
            subtitle = f"{_month_name(m)} {y} (UTC)"
        text = _format_vc_stats_html(f"Monthly VC report — {_month_name(m)} {y}", subtitle, rows)
        await _reply_autodelete(update, context, text, parse_mode="HTML")
    except Exception as exc:
        logger.exception("monthreport failed chat_id=%s", chat.id)
        await _reply_autodelete(
            update, context, f"⚠️ Error generating report: {html.escape(str(exc), quote=False)}"
        )

async def cmd_vcstatus(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return

    configured = app_state.configured_assistant_groups()
    in_config = chat.id in configured
    in_runtime = chat.id in app_state.assistant_chat_ids
    has_session = bool((os.environ.get("TELEGRAM_SESSION_STRING") or "").strip())
    has_api = bool(
        (os.environ.get("TELEGRAM_API_ID") or "").strip()
        and (os.environ.get("TELEGRAM_API_HASH") or "").strip()
    )

    if app_state.assistant_running and in_runtime:
        tracking = "✅ Assistant is running and tracking this group."
    elif in_config and not app_state.assistant_running:
        tracking = (
            "⚠️ This group is in ASSISTANT_GROUP_IDS but the assistant is NOT running. "
            "Re-run session_login.py and update TELEGRAM_SESSION_STRING on Render."
        )
    elif not in_config and configured:
        tracking = (
            f"⚠️ This group is NOT in ASSISTANT_GROUP_IDS.\n"
            f"Configured ids: {sorted(configured)}\n"
            f"Add this group: <code>{chat.id}</code>"
        )
    elif not configured:
        tracking = (
            "⚠️ ASSISTANT_GROUP_IDS is not set — only limited Bot API tracking (often no names)."
        )
    else:
        tracking = "⚠️ Assistant not active for this group."

    lines = [
        "🔧 <b>VC tracking status</b>",
        "",
        f"<b>This group chat id:</b> <code>{chat.id}</code>",
        f"<b>Title:</b> {html.escape(chat.title or '—', quote=False)}",
        "",
        tracking,
        "",
        f"TELEGRAM_SESSION_STRING set: {'yes' if has_session else 'no'}",
        f"TELEGRAM_API_ID/HASH set: {'yes' if has_api else 'no'}",
        f"ASSISTANT_GROUP_IDS: <code>{html.escape(os.environ.get('ASSISTANT_GROUP_IDS', '') or '(not set)', quote=False)}</code>",
    ]
    await _reply_autodelete(update, context, "\n".join(lines), parse_mode="HTML")


async def cmd_finduser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can search the database.")
        return

    query = " ".join(context.args).strip().lstrip("@")
    if not query:
        await _reply_autodelete(
            update,
            context,
            "Usage: /finduser NAME_OR_USERNAME\n\n"
            "Examples:\n"
            "/finduser udvega\n"
            "/finduser Palxp1\n"
            "/finduser Kumar",
        )
        return

    rows = await asyncio.to_thread(dbmod.find_users_in_chat, chat.id, query)
    if not rows:
        await _reply_autodelete(
            update,
            context,
            f"No database records match <code>{html.escape(query, quote=False)}</code> in this group.",
            parse_mode="HTML",
        )
        return

    lines = [f"Found <b>{len(rows)}</b> match(es) for <code>{html.escape(query, quote=False)}</code>:", ""]
    for i, row in enumerate(rows, start=1):
        safe_name = html.escape(row.display_name, quote=False)
        lines.append(f"{i}. <code>{row.user_id}</code> — {safe_name}")
        lines.append(
            f"   {row.vc_count} VC(s), {_format_duration(row.total_seconds)}"
            + (f" | {row.present_days} present day(s)" if row.present_days else "")
        )
    lines.append("")

    await _reply_autodelete(update, context, "\n".join(lines), parse_mode="HTML")


async def cmd_removeuser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Bot admin, private chat only: /removeuser USER_ID [chat_id]

    Permanently bans the user from the group without posting anything there. In a group
    this command does nothing visible (the command message is just deleted if possible)."""
    msg, chat, user = update.message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if chat.type != "private":
        # Silent in groups: no reply. Tidy away the command text so it doesn't linger.
        try:
            await msg.delete()
        except Exception:
            pass
        return
    if not _is_admin_user(user.id):
        await msg.reply_text("Admins only.")
        return

    args = context.args or []
    if not args:
        await msg.reply_text(
            "Usage: /removeuser USER_ID [chat_id]\n\n"
            "Permanently bans the user from the group. Nothing is posted in the group.\n"
            "Omit chat_id to use the main group. Find ids with /finduser NAME in the group."
        )
        return
    try:
        target_id = int(args[0])
    except ValueError:
        await msg.reply_text("User id must be a number, e.g. /removeuser 1087968824")
        return
    if target_id <= 0:
        await msg.reply_text("User id must be a positive Telegram user id.")
        return

    if len(args) >= 2:
        try:
            group_id = int(args[1])
        except ValueError:
            await msg.reply_text("chat_id must be a number.")
            return
    else:
        group_id = _broadcast_target_chat_id()
        if group_id is None:
            await msg.reply_text(
                "No default group configured (set BROADCAST_CHAT_ID or ASSISTANT_GROUP_IDS). "
                "Usage: /removeuser USER_ID chat_id"
            )
            return

    if target_id == context.bot.id or _is_admin_user(target_id):
        await msg.reply_text("I won't ban the bot or a bot admin.")
        return

    try:
        group = await context.bot.get_chat(group_id)
        group_title = group.title or str(group_id)
    except Exception:
        await msg.reply_text(f"I can't see chat {group_id}. Is the bot a member of it?")
        return

    target_label = str(target_id)
    try:
        member = await context.bot.get_chat_member(group_id, target_id)
        target_label = _user_label(member.user)
        if member.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR):
            await msg.reply_text("That user is a group admin. Remove their admin rights first.")
            return
        if member.status == ChatMemberStatus.BANNED:
            await msg.reply_text(f"{target_label} is already banned from {group_title}.")
            return
    except Exception:
        # Not a current member (already left, or never joined): banning still stops a rejoin.
        known = await asyncio.to_thread(dbmod.get_my_stats, group_id, target_id)
        target_label = known.display_name or target_label

    token = _register_pending_confirmation(
        "removeuser", chat.id, user.id,
        {
            "target_id": target_id,
            "target_label": target_label,
            "group_id": group_id,
            "group_title": group_title,
        },
    )
    await msg.reply_text(
        f"⚠️ Permanently ban <b>{html.escape(target_label, quote=False)}</b> (<code>{target_id}</code>) "
        f"from <b>{html.escape(group_title, quote=False)}</b>?\n"
        "<i>Nothing will be posted in the group.</i>",
        parse_mode="HTML",
        reply_markup=_confirm_keyboard(token),
    )


async def cmd_reports(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can change this setting.")
        return

    arg = (context.args[0].lower() if context.args else "").strip()
    if arg not in ("on", "off"):
        await _reply_autodelete(update, context, "Usage: /reports on  or  /reports off")
        return
    enabled = arg == "on"
    await asyncio.to_thread(dbmod.set_monthly_reports, chat.id, enabled)
    await _reply_autodelete(
        update,
        context,
        "Monthly auto-reports are now " + ("enabled" if enabled else "disabled") + " for this group.",
    )




# --- Flood control -------------------------------------------------------

# In-memory sliding window per (chat_id, user_id) -> list of monotonic timestamps.
# Not persisted: flood detection is about the last few seconds, so losing this on a
# redeploy is a non-issue (worst case: one burst right after restart goes unflagged).
_flood_tracker: dict[tuple[int, int], list[float]] = {}


async def on_text_check_flood(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Auto-mutes (default)/kicks/bans anyone who posts too many messages too fast.
    This is the other half of the anti-spam gap: /captcha stops bot accounts from being
    able to post at all; this stops a human (or an already-verified bot) from flooding
    the chat, without needing an admin to notice and act manually. Off by default
    (flood_limit=0) — opt-in via /setflood so it can't surprise an already-chatty group."""
    msg = update.message
    if not msg or not update.effective_chat or not msg.from_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        return

    settings = await asyncio.to_thread(dbmod.get_antispam_settings, chat.id)
    limit = settings["flood_limit"]
    if limit <= 0:
        return

    # Exempt admins/owners, including anonymous "send as group" admins (cached for a minute).
    if await _message_sender_is_admin(update, context):
        return

    window = settings["flood_window_seconds"]
    key = (chat.id, msg.from_user.id)
    now = time.monotonic()
    times = _flood_tracker.setdefault(key, [])
    times.append(now)
    cutoff = now - window
    while times and times[0] < cutoff:
        times.pop(0)

    if len(times) < limit:
        return

    _flood_tracker.pop(key, None)
    target_label = _user_label(msg.from_user)
    action_text = await _apply_punishment(
        update, context, msg.from_user.id, target_label, settings["flood_mode"],
        reason=f"flood: {limit}+ messages in {window}s",
    )
    try:
        await context.bot.send_message(chat.id, f"🌊 Flood detected — {action_text}.")
    except Exception:
        logger.debug("Flood notice failed chat_id=%s", chat.id)


async def cmd_setflood(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: /setflood <count> [window_seconds]  or  /setflood off."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    settings = await asyncio.to_thread(dbmod.get_antispam_settings, chat.id)
    if not context.args:
        state = (
            f"{settings['flood_limit']} messages / {settings['flood_window_seconds']}s"
            if settings["flood_limit"] > 0 else "off"
        )
        await _reply_autodelete(
            update, context,
            f"Current flood limit: {state}\nUsage: /setflood <count> [window_seconds]  or  /setflood off",
        )
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can change this.")
        return
    arg0 = context.args[0].lower()
    if arg0 == "off":
        await asyncio.to_thread(dbmod.set_flood_limit, chat.id, 0, settings["flood_window_seconds"])
        await _reply_autodelete(update, context, "Flood control turned off.")
        return
    try:
        count = int(arg0)
    except ValueError:
        await _reply_autodelete(update, context, "Usage: /setflood <count> [window_seconds]  or  /setflood off")
        return
    if count < 2:
        await _reply_autodelete(update, context, "Flood count must be at least 2.")
        return
    window = settings["flood_window_seconds"]
    if len(context.args) >= 2:
        try:
            window = max(2, int(context.args[1]))
        except ValueError:
            pass
    await asyncio.to_thread(dbmod.set_flood_limit, chat.id, count, window)
    await _reply_autodelete(update, context, f"Flood limit set: {count} messages / {window}s.")


async def cmd_floodmode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    settings = await asyncio.to_thread(dbmod.get_antispam_settings, chat.id)
    if not context.args:
        await _reply_autodelete(
            update, context,
            f"Current flood mode: {settings['flood_mode']}\nOptions: {', '.join(FLOOD_MODES)}",
        )
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can change this.")
        return
    mode = context.args[0].lower()
    if mode not in FLOOD_MODES:
        await _reply_autodelete(update, context, f"Invalid mode. Options: {', '.join(FLOOD_MODES)}")
        return
    await asyncio.to_thread(dbmod.set_flood_mode, chat.id, mode)
    await _reply_autodelete(update, context, f"Flood mode set to {mode}.")


# --- Admin DM relay + direct message + broadcast ----------------------------


def _is_admin_user(user_id: int) -> bool:
    return user_id in app_state.parse_admin_user_ids()


async def on_private_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Any non-command DM sent to the bot gets copied into the private admin relay group.

    Does NOT go to the bot's Saved Messages or anywhere else — only into
    ADMIN_RELAY_CHAT_ID, exactly as configured.
    """
    msg = update.message
    if not msg or not update.effective_user:
        return

    relay_chat_id = app_state.admin_relay_chat_id()
    if not relay_chat_id:
        logger.warning("Got a DM but ADMIN_RELAY_CHAT_ID is not set; nothing to relay to.")
        return

    user = update.effective_user
    label = _user_label(user)
    header = f"📩 <b>New message</b> from {html.escape(label, quote=False)} (<code>{user.id}</code>)"

    try:
        info_msg = await context.bot.send_message(relay_chat_id, header, parse_mode="HTML")
        copied = await context.bot.copy_message(
            chat_id=relay_chat_id,
            from_chat_id=user.id,
            message_id=msg.message_id,
        )
        # Map both the header line and the copied content — replying to either
        # one in the admin group will correctly route back to this user.
        await asyncio.to_thread(dbmod.save_relay_mapping, info_msg.message_id, user.id, label)
        await asyncio.to_thread(dbmod.save_relay_mapping, copied.message_id, user.id, label)
    except Exception:
        logger.exception("Failed to relay DM from user_id=%s", user.id)


async def on_admin_relay_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A reply inside the admin relay group gets delivered back to the original DM sender.

    Only fires for messages that are (a) inside the configured admin relay group,
    (b) sent by an allow-listed admin, and (c) an actual Telegram reply to a
    previously relayed message. A fresh, non-reply message in the admin group is
    left alone (so normal chat there doesn't get misrouted).
    """
    msg = update.message
    if not msg or not msg.reply_to_message or not update.effective_user or not update.effective_chat:
        return

    relay_chat_id = app_state.admin_relay_chat_id()
    if not relay_chat_id or update.effective_chat.id != relay_chat_id:
        return
    if not _is_admin_user(update.effective_user.id):
        return

    mapping = await asyncio.to_thread(dbmod.get_relay_mapping, msg.reply_to_message.message_id)
    if not mapping:
        await msg.reply_text(
            "⚠️ Can't find who this belongs to — reply directly to the forwarded "
            "message (long-press → Reply), not a fresh message."
        )
        return

    target_user_id = mapping["user_chat_id"]
    try:
        await context.bot.copy_message(
            chat_id=target_user_id,
            from_chat_id=relay_chat_id,
            message_id=msg.message_id,
        )
        await msg.reply_text(f"✅ Delivered to {mapping.get('display_name') or target_user_id}")
    except Exception:
        logger.exception("Failed to deliver relay reply to user_id=%s", target_user_id)
        await msg.reply_text("❌ Failed to deliver — the user may have blocked the bot.")


async def cmd_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only. Two forms, both supporting multiple recipient ids:
    - /message ID [ID2 ID3 ...] text here  — sends the given text to each id.
    - Reply to any message (text, photo, audio, video, sticker, document, etc.) with
      /message ID [ID2 ID3 ...]  — copies that message verbatim to each id.

    Recipient ids are parsed as consecutive numeric tokens at the start of the args:
    in the reply form every arg must be a numeric id; in the text form, leading numeric
    tokens are ids and everything after the first non-numeric token is the message text.
    This means a text message that is itself entirely digits can't be sent this way —
    use the reply form instead for that edge case."""
    if not update.message or not update.effective_user or not update.effective_chat:
        return
    if not _is_admin_user(update.effective_user.id):
        await _reply_autodelete(update, context, "Admins only.")
        return

    args = context.args or []
    reply = update.message.reply_to_message

    if reply is not None:
        if not args:
            await _reply_autodelete(
                update, context, "Usage (replying to a message): /message ID [ID2 ID3 ...]"
            )
            return
        ids_raw = args
        text = None
    else:
        i = 0
        while i < len(args) and args[i].lstrip("-").isdigit():
            i += 1
        if i == 0 or i >= len(args):
            await _reply_autodelete(
                update, context,
                "Usage: /message ID [ID2 ID3 ...] your text here\n"
                "Or reply to any message (text, photo, audio, video, etc.) with "
                "/message ID [ID2 ID3 ...]",
            )
            return
        ids_raw = args[:i]
        text = " ".join(args[i:])

    target_ids: list[int] = []
    for raw in ids_raw:
        try:
            target_ids.append(int(raw))
        except ValueError:
            await _reply_autodelete(update, context, f"Invalid user id: {html.escape(raw, quote=False)}")
            return

    sent, failed = 0, 0
    for target_id in target_ids:
        try:
            if reply is not None:
                await context.bot.copy_message(
                    chat_id=target_id,
                    from_chat_id=update.effective_chat.id,
                    message_id=reply.message_id,
                )
            else:
                await context.bot.send_message(target_id, text)
            sent += 1
        except Exception:
            logger.exception("cmd_message failed target=%s", target_id)
            failed += 1

    if len(target_ids) == 1:
        text_result = (
            "✅ Sent."
            if failed == 0
            else "❌ Failed to send — user may have blocked the bot or never messaged it before."
        )
        await _reply_autodelete(update, context, text_result)
    else:
        summary = f"📨 Sent to {sent}/{len(target_ids)} user(s)."
        if failed:
            summary += f" {failed} failed (blocked the bot, or never messaged it before)."
        await _reply_autodelete(update, context, summary)


def _broadcast_target_chat_id() -> int | None:
    raw = (os.environ.get("BROADCAST_CHAT_ID") or "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    configured = app_state.configured_assistant_groups()
    return sorted(configured)[0] if configured else None


async def cmd_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only: /broadcast text — or reply to any message with /broadcast to
    resend that exact content (photo, poll, text, whatever) to everyone who has
    ever joined a tracked VC in the target group. Shows a confirmation with the
    audience size before actually sending — a fat-fingered /broadcast can otherwise
    message hundreds of people instantly with no undo."""
    if not update.message or not update.effective_user or not update.effective_chat:
        return
    if not _is_admin_user(update.effective_user.id):
        await _reply_autodelete(update, context, "Admins only.")
        return

    target_chat_id = _broadcast_target_chat_id()
    if target_chat_id is None:
        await _reply_autodelete(
            update,
            context,
            "No target group configured. Set BROADCAST_CHAT_ID, or make sure ASSISTANT_GROUP_IDS is set.",
        )
        return

    users = await asyncio.to_thread(dbmod.fetch_all_known_user_ids, target_chat_id)
    if not users:
        await _reply_autodelete(update, context, "No VC participants recorded yet to broadcast to.")
        return

    source_msg = update.message.reply_to_message
    text_arg = " ".join(context.args) if context.args else None
    if not source_msg and not text_arg:
        await _reply_autodelete(
            update, context, "Usage: /broadcast your text  — or reply to a message with /broadcast"
        )
        return

    token = _register_pending_confirmation(
        "broadcast",
        update.effective_chat.id,
        update.effective_user.id,
        {
            "users": users,
            "source_chat_id": update.effective_chat.id,
            "source_message_id": source_msg.message_id if source_msg else None,
            "text_arg": text_arg,
        },
    )
    await update.message.reply_text(
        f"⚠️ This will message <b>{len(users)}</b> people. Send it?",
        parse_mode="HTML",
        reply_markup=_confirm_keyboard(token),
    )


async def cmd_exportdata(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only, DM-only: /exportdata [chat_id] — CSV of every user who has
    joined at least one VC in the given group (or the default tracked group
    if chat_id is omitted). Sent as a document, not posted to any group."""
    if not update.message or not update.effective_user or not update.effective_chat:
        return
    if update.effective_chat.type != "private":
        await update.message.reply_text("This command only works in a private chat with me.")
        return
    if not _is_admin_user(update.effective_user.id):
        await update.message.reply_text("Admins only.")
        return

    if context.args:
        try:
            chat_id = int(context.args[0])
        except ValueError:
            await update.message.reply_text("chat_id must be a number.\nUsage: /exportdata [chat_id]")
            return
    else:
        chat_id = _broadcast_target_chat_id()
        if chat_id is None:
            await update.message.reply_text(
                "No chat_id given and no default group configured "
                "(set BROADCAST_CHAT_ID or ASSISTANT_GROUP_IDS).\nUsage: /exportdata <chat_id>"
            )
            return

    rows = await asyncio.to_thread(dbmod.fetch_export_data, chat_id)
    if not rows:
        await update.message.reply_text(f"No VC data found for chat_id <code>{chat_id}</code>.", parse_mode="HTML")
        return

    csv_bytes = await asyncio.to_thread(dbmod.export_rows_to_csv, rows)
    filename = f"vc_export_{chat_id}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.csv"
    await context.bot.send_document(
        chat_id=update.effective_chat.id,
        document=InputFile(io.BytesIO(csv_bytes), filename=filename),
        caption=f"📊 VC data export for chat_id <code>{chat_id}</code> — {len(rows)} user(s).",
        parse_mode="HTML",
    )


async def cmd_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only, DM-only: /user <user_id> [chat_id] — full stats for one user
    in the given group (or the default tracked group if chat_id is omitted).
    Use /finduser NAME in the group first if you don't know their numeric id."""
    if not update.message or not update.effective_user or not update.effective_chat:
        return
    if update.effective_chat.type != "private":
        await update.message.reply_text("This command only works in a private chat with me.")
        return
    if not _is_admin_user(update.effective_user.id):
        await update.message.reply_text("Admins only.")
        return

    if not context.args:
        await update.message.reply_text(
            "Usage: /user <user_id> [chat_id]\n\n"
            "Omit chat_id to use the default tracked group.\n"
            "Don't know their id? Run /finduser NAME in the group first."
        )
        return
    try:
        user_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("user_id must be a number.")
        return

    if len(context.args) >= 2:
        try:
            chat_id = int(context.args[1])
        except ValueError:
            await update.message.reply_text("chat_id must be a number.")
            return
    else:
        chat_id = _broadcast_target_chat_id()
        if chat_id is None:
            await update.message.reply_text(
                "No chat_id given and no default group configured "
                "(set BROADCAST_CHAT_ID or ASSISTANT_GROUP_IDS).\nUsage: /user <user_id> <chat_id>"
            )
            return

    exists = await asyncio.to_thread(dbmod.has_any_data, chat_id, user_id)
    if not exists:
        await update.message.reply_text(
            f"No data found for user_id <code>{user_id}</code> in chat_id <code>{chat_id}</code>.",
            parse_mode="HTML",
        )
        return

    stats = await asyncio.to_thread(dbmod.get_my_stats, chat_id, user_id)
    history, stored_name = await asyncio.to_thread(dbmod.get_warning_history, chat_id, user_id)
    label = stored_name or stats.display_name or str(user_id)

    text = (
        dbmod.format_my_stats_message(stats)
        + f"\n\n<code>user_id: {user_id}</code>\n<code>chat_id: {chat_id}</code>"
    )
    if history:
        text += "\n\n" + dbmod.format_warning_history_html(label, history)

    await update.message.reply_text(text, parse_mode="HTML")


async def cmd_mywarns(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Anyone: /mywarns — your own full warning history in this group, including warnings
    cleared by a past /resetwarn (shown, but marked "Cleared" rather than counted). Unlike
    /warns (admin-only, active count toward the warn limit), this is always scoped to the
    caller's own record and always shows the complete history, active and cleared alike."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return

    user = update.effective_user
    history, stored_name = await asyncio.to_thread(dbmod.get_warning_history, chat.id, user.id)
    label = stored_name or _user_label(user)

    note = ""
    if len(history) > 30:
        history = history[-30:]
        note = f"\n<i>Showing the 30 most recent.</i>"

    text = dbmod.format_warning_history_html(label, history) + note
    await _reply_autodelete(update, context, text, parse_mode="HTML")


async def cmd_health(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Admin-only, DM-only: /health — checks MongoDB, the Telegram Bot API, the Telethon
    assistant, and Groq (if configured), so a silent failure (dead assistant session,
    dropped Mongo connection) surfaces on demand instead of only being noticed once a
    feature has quietly stopped working."""
    if not update.message or not update.effective_user or not update.effective_chat:
        return
    if update.effective_chat.type != "private":
        await update.message.reply_text("This command only works in a private chat with me.")
        return
    if not _is_admin_user(update.effective_user.id):
        await update.message.reply_text("Admins only.")
        return

    lines = ["🩺 <b>Bot health check</b>", ""]

    try:
        ok = await asyncio.to_thread(dbmod.ping)
        lines.append("✅ MongoDB: reachable" if ok else "❌ MongoDB: ping failed")
    except Exception as exc:
        lines.append(f"❌ MongoDB: {html.escape(str(exc)[:200], quote=False)}")

    try:
        me = await context.bot.get_me()
        lines.append(f"✅ Telegram Bot API: OK (@{me.username})")
    except Exception as exc:
        lines.append(f"❌ Telegram Bot API: {html.escape(str(exc)[:200], quote=False)}")

    if app_state.assistant_running:
        tracked = sorted(app_state.assistant_chat_ids)
        lines.append(f"✅ Telethon assistant: running, tracking {len(tracked)} group(s)")
    else:
        configured = app_state.configured_assistant_groups()
        if configured:
            lines.append(
                "❌ Telethon assistant: configured but NOT running — "
                "check TELEGRAM_SESSION_STRING and Render logs"
            )
        else:
            lines.append("⚠️ Telethon assistant: not configured (ASSISTANT_GROUP_IDS unset)")

    try:
        last_backup = await asyncio.to_thread(dbmod.get_last_backup_at)
        if last_backup:
            hours = int((datetime.now(timezone.utc) - last_backup).total_seconds() // 3600)
            lines.append(f"✅ Backup: last sent {hours}h ago")
        else:
            lines.append("⚠️ Backup: none sent yet (automatic, or run /backup)")
    except Exception as exc:
        lines.append(f"❌ Backup status: {html.escape(str(exc)[:200], quote=False)}")

    groq_key = (os.environ.get("GROQ_API_KEY") or "").strip()
    if not groq_key:
        lines.append("⚠️ Groq (AI recap): not configured")
    else:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.get(
                    "https://api.groq.com/openai/v1/models",
                    headers={"Authorization": f"Bearer {groq_key}"},
                )
            if r.status_code != 200:
                lines.append(f"❌ Groq: HTTP {r.status_code}")
            else:
                try:
                    available = {m.get("id") for m in r.json().get("data", [])}
                except Exception:
                    available = set()
                usable = [m for m in _groq_models() if m in available]
                if usable:
                    lines.append(f"✅ Groq: reachable, recap model {usable[0]} is available")
                elif available:
                    lines.append("❌ Groq: key works but none of the recap models exist any more. Set GROQ_MODEL on Render."
                                 )
                else:
                    lines.append("✅ Groq: reachable")
        except Exception as exc:
            lines.append(f"❌ Groq: {html.escape(str(exc)[:200], quote=False)}")

    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_allowlink(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Add a user to the link allowlist."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can manage link permissions.")
        return

    args = context.args or []
    if update.message.reply_to_message and update.message.reply_to_message.from_user:
        u = update.message.reply_to_message.from_user
        target_id, target_label = u.id, _user_label(u)
    elif args:
        resolved = await _resolve_user_ref(context, chat.id, args[0])
        if resolved is None:
            await _reply_autodelete(update, context, f"Couldn't resolve {html.escape(args[0], quote=False)}.")
            return
        target_id, target_label = resolved
    else:
        await _reply_autodelete(update, context, "Reply to a user, or give their user id / @username.")
        return

    added = await asyncio.to_thread(dbmod.add_link_allow, chat.id, target_id)
    if added:
        safe = html.escape(target_label, quote=False)
        await _reply_autodelete(update, context, f"✅ {safe} can now send links even when link lock is on.", parse_mode="HTML")
    else:
        await _reply_autodelete(update, context, "That user is already on the allowlist.")


async def cmd_disallowlink(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Remove a user from the link allowlist."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can manage link permissions.")
        return

    args = context.args or []
    if update.message.reply_to_message and update.message.reply_to_message.from_user:
        u = update.message.reply_to_message.from_user
        target_id, target_label = u.id, _user_label(u)
    elif args:
        resolved = await _resolve_user_ref(context, chat.id, args[0])
        if resolved is None:
            await _reply_autodelete(update, context, f"Couldn't resolve {html.escape(args[0], quote=False)}.")
            return
        target_id, target_label = resolved
    else:
        await _reply_autodelete(update, context, "Reply to a user, or give their user id / @username.")
        return

    removed = await asyncio.to_thread(dbmod.remove_link_allow, chat.id, target_id)
    if removed:
        safe = html.escape(target_label, quote=False)
        await _reply_autodelete(update, context, f"✅ {safe} removed from link allowlist.", parse_mode="HTML")
    else:
        await _reply_autodelete(update, context, "That user is not on the allowlist.")


async def cmd_allowlist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    
    
    """Show the list of users allowed to send links."""
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can view the link allowlist.")
        return

    allowlist = await asyncio.to_thread(dbmod.get_link_allowlist, chat.id)
    if not allowlist:
        await _reply_autodelete(update, context, "No users are on the link allowlist.")
        return

    lines = ["🔗 <b>Link Allowlist</b>", ""]
    for uid in allowlist:
        try:
            member = await context.bot.get_chat_member(chat.id, uid)
            label = _user_label(member.user)
        except Exception:
            label = str(uid)
        lines.append(f"• {html.escape(label, quote=False)} (<code>{uid}</code>)")
    await _reply_autodelete(update, context, "\n".join(lines), parse_mode="HTML")


# =============================================================================
# Google Meet: /gmeetrec, /gmeetstatus, /gmeetstop, /linkcode, /codes, /mycode
# =============================================================================

_LINK_RE = re.compile(r"^(\d{3})-(\d{3})$")
_tg_code_seen: set[tuple[int, int]] = set()


async def cmd_gmeetrec(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can start Meet tracking.")
        return
    try:
        import meet_tracker
    except ImportError:
        await _reply_autodelete(update, context, "Meet tracking isn't installed (missing google-apps-meet).")
        return
    code = meet_tracker.normalize_meet_code(context.args[0] if context.args else "")
    if not code:
        await _reply_autodelete(update, context, "Usage: /gmeetrec abc-defg-hij (or the full Meet link)")
        return
    status = await asyncio.to_thread(meet_tracker.find_live_conference, code)
    if status == "error":
        await _reply_autodelete(
            update, context,
            "Couldn't read that meeting from the Meet API. Check the Google credentials, "
            "and that the meeting belongs to the authorized Google account.",
        )
        return
    if status is None:
        await _reply_autodelete(update, context, "No live meeting found for that code. Start the meeting first, then retry.")
        return
    added = await asyncio.to_thread(
        dbmod.add_meet_watch, chat.id, code, update.effective_user.id, _user_label(update.effective_user)
    )
    await _reply_autodelete(
        update, context,
        f"🎥 Tracking Meet {code}. Attendance will be posted after it ends." if added
        else f"Already tracking {code}.",
    )


async def cmd_gmeetstatus(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can view this.")
        return
    watches = await asyncio.to_thread(dbmod.list_meet_watches, chat.id)
    if not watches:
        await _reply_autodelete(update, context, "No Meets are being tracked in this group.")
        return
    lines = ["🎥 <b>Tracked Meets</b>", ""]
    for w in watches:
        lines.append(f"• {html.escape(w['code'], quote=False)} — started by {html.escape(w.get('by_name', '?'), quote=False)}")
    await _reply_autodelete(update, context, "\n".join(lines), parse_mode="HTML")


async def cmd_gmeetstop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can stop tracking.")
        return
    try:
        import meet_tracker
    except ImportError:
        return
    code = meet_tracker.normalize_meet_code(context.args[0] if context.args else "")
    if not code:
        await _reply_autodelete(update, context, "Usage: /gmeetstop abc-defg-hij")
        return
    removed = await asyncio.to_thread(dbmod.remove_meet_watch, f"{chat.id}:{code}")
    await _reply_autodelete(
        update, context,
        f"⏹️ Stopped tracking {code}. Nothing will be recorded for it." if removed
        else f"{code} wasn't being tracked.",
    )


async def cmd_linkcode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Bot admin only: /linkcode <meetcode>-<tgcode>, e.g. /linkcode 321-325"""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in the group.")
        return
    if not _is_admin_user(update.effective_user.id):
        await _reply_autodelete(update, context, "Bot admins only.")
        return
    m = _LINK_RE.match((context.args[0] if context.args else "").strip())
    if not m:
        await _reply_autodelete(update, context, "Usage: /linkcode MEET-TG, e.g. /linkcode 321-325")
        return
    meet_code, tg_code = int(m.group(1)), int(m.group(2))
    err, mdoc, tdoc = await asyncio.to_thread(dbmod.preview_link_codes, chat.id, meet_code, tg_code)
    if err:
        await _reply_autodelete(update, context, err)
        return
    token = _register_pending_confirmation(
        "linkcode", chat.id, update.effective_user.id,
        {"meet_code": meet_code, "tg_code": tg_code},
    )
    await update.message.reply_text(
        f"🔗 Link Meet <b>#{meet_code}</b> ({html.escape(mdoc['name'], quote=False)}) "
        f"→ Telegram <b>#{tg_code}</b> ({html.escape(tdoc['name'], quote=False)})?\n"
        f"<i>This is permanent. Their Meet history will be merged into the Telegram account.</i>",
        parse_mode="HTML", reply_markup=_confirm_keyboard(token),
    )


async def cmd_codes(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/codes [meet|tg|linked] — bot admin only."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in the group.")
        return
    if not _is_admin_user(update.effective_user.id):
        await _reply_autodelete(update, context, "Bot admins only.")
        return
    which = context.args[0].lower() if context.args else "linked"
    meet, tg = await asyncio.to_thread(dbmod.list_codes, chat.id)
    tg_by_user = {int(t["user_id"]): t for t in tg}
    meet_by_user = {int(d["linked_tg_user_id"]): d for d in meet if d.get("linked_tg_user_id")}
    CAP = 60
    if which == "meet":
        lines = [f"🎥 <b>Meet codes</b> ({len(meet)})", ""]
        for d in meet[:CAP]:
            t = tg_by_user.get(int(d["linked_tg_user_id"])) if d.get("linked_tg_user_id") else None
            link = f" → TG #{t['code']}" if t else ""
            lines.append(f"#{d['code']} {html.escape(d['name'], quote=False)}{link}")
        if len(meet) > CAP:
            lines.append(f"<i>+ {len(meet) - CAP} more not shown.</i>")
    elif which == "tg":
        lines = [f"💬 <b>Telegram codes</b> ({len(tg)})", ""]
        for t in tg[:CAP]:
            d = meet_by_user.get(int(t["user_id"]))
            link = f" → Meet #{d['code']}" if d else ""
            lines.append(f"#{t['code']} {html.escape(t['name'], quote=False)}{link}")
        if len(tg) > CAP:
            lines.append(f"<i>+ {len(tg) - CAP} more not shown.</i>")
    else:
        linked = [d for d in meet if d.get("linked_tg_user_id")]
        lines = [f"🔗 <b>Linked</b> ({len(linked)})", ""]
        for d in linked[:CAP]:
            t = tg_by_user.get(int(d["linked_tg_user_id"]))
            lines.append(f"Meet #{d['code']} ↔ TG #{t['code'] if t else '?'} — {html.escape(d['name'], quote=False)}")
        if len(linked) > CAP:
            lines.append(f"<i>+ {len(linked) - CAP} more not shown.</i>")
        lines += ["", f"Unlinked Meet codes: {len(meet) - len(linked)} · Telegram codes: {len(tg)}",
                  "<i>Use /codes meet or /codes tg for the full lists.</i>"]
    await _reply_autodelete(update, context, "\n".join(lines), parse_mode="HTML")


async def cmd_mycode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    user = update.effective_user
    await asyncio.to_thread(dbmod.get_or_assign_tg_code, chat.id, user.id, _user_label(user))
    tg_code, meet_code = await asyncio.to_thread(dbmod.get_my_codes, chat.id, user.id)
    meet_text = f"Meet code: <b>#{meet_code}</b> (linked)" if meet_code else "Meet: not linked yet"
    await _reply_autodelete(
        update, context, f"🔢 Telegram code: <b>#{tg_code}</b>\n{meet_text}", parse_mode="HTML"
    )

_STAT_LABELS = {
    "vcs": "VCs joined", "present_days": "Present days",
    "current_streak": "Current streak", "longest_streak": "Longest streak",
}


async def cmd_setstat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Bot admin only: /setstat USER_ID_or_TG_CODE FIELD VALUE"""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in the group.")
        return
    if not _is_admin_user(update.effective_user.id):
        await _reply_autodelete(update, context, "Bot admins only.")
        return
    usage = ("Usage: /setstat USER_ID_or_TG_CODE FIELD VALUE\n"
             "Fields: vcs, days, streak, longest\nExample: /setstat 105 streak 40")
    args = context.args or []
    if len(args) != 3:
        await _reply_autodelete(update, context, usage)
        return
    target_raw, field_raw, value_raw = args
    field = dbmod.EDITABLE_STATS.get(field_raw.lower())
    if field is None or not target_raw.isdigit() or not value_raw.isdigit():
        await _reply_autodelete(update, context, usage)
        return
    value = int(value_raw)
    if value > 100000:
        await _reply_autodelete(update, context, "VALUE is too large.")
        return

    if len(target_raw) <= 3:
        found = await asyncio.to_thread(dbmod.find_user_by_tg_code, chat.id, int(target_raw))
        if not found:
            await _reply_autodelete(update, context, f"No Telegram code {target_raw} in this group.")
            return
        user_id = found[0]
    else:
        user_id = int(target_raw)

    err, plan = await asyncio.to_thread(dbmod.preview_stat_edit, chat.id, user_id, field, value)
    if err:
        await _reply_autodelete(update, context, err)
        return
    label = _STAT_LABELS[field]
    token = _register_pending_confirmation(
        "setstat", chat.id, update.effective_user.id,
        {"user_id": user_id, "field": field, "value": value, "label": label},
    )
    await update.message.reply_text(
        f"✏️ Change <b>{label}</b> for <b>{html.escape(plan['name'], quote=False)}</b> "
        f"(<code>{user_id}</code>): {plan['old']} → <b>{plan['new']}</b>?",
        parse_mode="HTML", reply_markup=_confirm_keyboard(token),
    )
    
async def _http_bot_send_message(chat_id: int, text: str) -> bool:
    """Direct Bot API HTTP (works even when python-telegram-bot polling hits Conflict)."""
    token = (os.environ.get("BOT_TOKEN") or "").strip()
    if not token:
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            r = await client.post(
                url,
                data={"chat_id": str(chat_id), "text": text, "parse_mode": "HTML"},
            )
        if r.status_code != 200:
            logger.error("HTTP sendMessage failed: %s %s", r.status_code, r.text[:400])
            return False
        return True
    except Exception:
        logger.exception("HTTP sendMessage exception chat_id=%s", chat_id)
        return False


async def _assistant_vc_fallback_report(
    chat_id: int,
    duration_sec: int,
) -> None:
    """If assistant never saw the call (short VC between polls), still post Telegram duration.

    Uses app_state.try_claim_vc_finalize() so this fallback and the assistant's own
    _finalize_call (assistant.py) never both record the same VC end to the database.
    Whichever path calls try_claim_vc_finalize() first for this chat_id wins and
    proceeds; the other silently skips. This must stay a claim taken up-front (not a
    timestamp comparison after the fact) or a slow assistant post (e.g. resolving many
    usernames) can lose the race and get double-recorded.
    """
    wait = float(os.getenv("ASSISTANT_FALLBACK_WAIT_SECONDS", "8"))
    await asyncio.sleep(wait)
    if not app_state.try_claim_vc_finalize(chat_id):
        logger.info(
            "Fallback: VC end for chat_id=%s already claimed (assistant got there first); skipping duplicate record",
            chat_id,
        )
        return
    ended = datetime.now(timezone.utc)
    hint = app_state.take_bot_vc_hint(chat_id)
    end_ts = _utc_ts(ended)

    parts: list[tuple[int, str, int]] = []
    started_at = hint.started_at if hint else None
    if hint and hint.participants:
        for uid, (label, first_seen) in hint.participants.items():
            span = max(0.0, end_ts - _utc_ts(first_seen))
            est_sec = int(min(span, float(duration_sec)))
            parts.append((uid, label, est_sec))

    await asyncio.to_thread(
        dbmod.record_vc_session,
        chat_id,
        ended,
        duration_sec,
        started_at,
        parts,
    )
    await asyncio.to_thread(dbmod.ensure_chat, chat_id, None)

    lines = [
        "📞 <b>Voice/video chat ended</b>",
        "",
        f"<b>Call length (tracked):</b> {duration_sec // 60} min {duration_sec % 60} s",
        "",
    ]
    if parts:
        rows = sorted(parts, key=lambda x: -x[2])
        lines.append(f"<b>People in VC:</b> {len(rows)}")
        lines.append("")
        for rank, (_uid, label, est_sec) in enumerate(rows, start=1):
            mp, sp = est_sec // 60, est_sec % 60
            safe = html.escape(label, quote=False)
            lines.append(f"{rank}. {safe}: <b>{mp} min {sp} s</b>")
        lines.append("")
        lines.append(
            "<i>Names from Bot API hints (assistant poll missed this short call). "
            "For full tracking, keep the assistant session active.</i>"
        )
    else:
        lines.append(
            "<i>No per-person breakdown: the assistant never saw an active group call in "
            "Telegram's channel state, and the Bot API did not report who joined. "
            "Check TELEGRAM_SESSION_STRING, ASSISTANT_GROUP_IDS, and that the assistant "
            "user is in this supergroup. Add ASSISTANT_DEBUG=1 and check Render logs.</i>"
        )
    text = "\n".join(lines)
    if not await _http_bot_send_message(chat_id, text):
        logger.error("Assistant fallback could not send chat_id=%s", chat_id)
        return

    earned = await asyncio.to_thread(dbmod.record_present_attendance, chat_id, parts)
    attendance_text = dbmod.format_attendance_message(earned)
    await _http_bot_send_message(chat_id, attendance_text)

    badges = await asyncio.to_thread(dbmod.check_and_award_session_badges, chat_id, parts)
    if badges:
        badge_text = _format_badges_earned_html(badges)
        await _http_bot_send_message(chat_id, badge_text)

    ai_summary = await generate_ai_vc_summary("this group", duration_sec, parts)
    if ai_summary:
        safe_summary = html.escape(ai_summary, quote=False)
        await _http_bot_send_message(chat_id, f"🤖 <i>{safe_summary}</i>")


class VideoChatServiceFilter(MessageFilter):
    def filter(self, message) -> bool:
        return bool(
            message.video_chat_started
            or message.video_chat_ended
            or message.video_chat_participants_invited
        )


def _vc_starter_from_message(msg) -> tuple[int | None, str | None]:
    """Best-effort who started the VC from a Bot API service message."""
    if msg.from_user:
        return msg.from_user.id, _user_label(msg.from_user)
    sender = getattr(msg, "sender_chat", None)
    if sender is not None and getattr(sender, "type", None) == "channel":
        title = getattr(sender, "title", None) or str(sender.id)
        return None, title
    return None, None


async def on_video_chat_service(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    if not msg or not msg.chat:
        return

    chat = msg.chat
    if chat.type not in ("group", "supergroup"):
        return

    chat_id = chat.id
    now = msg.date
    if msg.video_chat_ended:
        await _schedule_vc_host_question(chat_id, msg.message_id, now, msg.video_chat_ended.duration)
    configured = app_state.configured_assistant_groups()
    assistant_group = chat_id in configured
    use_assistant = app_state.assistant_running and chat_id in app_state.assistant_chat_ids

    if assistant_group:
        if msg.video_chat_started:
            starter_id, starter_label = _vc_starter_from_message(msg)
            app_state.note_bot_vc_started(chat_id, now, starter_id, starter_label)
            logger.info(
                "VC started chat_id=%s starter=%s assistant_running=%s",
                chat_id,
                starter_id,
                app_state.assistant_running,
            )
            if use_assistant:
                return
        if msg.video_chat_participants_invited and msg.video_chat_participants_invited.users:
            invited = [
                (u.id, _user_label(u)) for u in msg.video_chat_participants_invited.users
            ]
            app_state.note_bot_vc_invited(chat_id, now, invited)
            logger.info("VC invited chat_id=%s count=%s", chat_id, len(invited))
            if use_assistant:
                return
        if msg.video_chat_ended:
            _sessions.pop(chat_id, None)
            duration_sec = msg.video_chat_ended.duration
            if not app_state.assistant_running:
                logger.warning(
                    "VC ended chat_id=%s — assistant configured but not running; using hint fallback",
                    chat_id,
                )
            asyncio.create_task(
                _assistant_vc_fallback_report(chat_id, duration_sec),
                name=f"vc-fallback-{chat_id}",
            )
            return

    if msg.video_chat_ended:
        logger.warning(
            "VC ended chat_id=%s — not in ASSISTANT_GROUP_IDS (%s); limited Bot API tracking. "
            "Run /vcstatus in the group to get the correct chat id.",
            chat_id,
            sorted(configured) if configured else "none configured",
        )

    await asyncio.to_thread(dbmod.ensure_chat, chat_id, chat.title or None)

    # Any other group: ask the assistant to watch this call. If it is in the group it posts
    # the names and times; otherwise the Bot API report below is used.
    if not assistant_group:
        if msg.video_chat_started and app_state.assistant_running:
            starter_id, starter_label = _vc_starter_from_message(msg)
            app_state.note_bot_vc_started(chat_id, now, starter_id, starter_label)
            app_state.live_calls[chat_id] = {"status": "pending", "ended": None}
        elif msg.video_chat_participants_invited and chat_id in app_state.live_calls:
            app_state.note_bot_vc_invited(
                chat_id, now, [(u.id, _user_label(u)) for u in msg.video_chat_participants_invited.users])
        elif msg.video_chat_ended:
            entry = app_state.live_calls.get(chat_id)
            if entry and entry["status"] == "watching":
                entry["ended"] = now
                _sessions.pop(chat_id, None)
                return
            app_state.live_calls.pop(chat_id, None)

    if msg.video_chat_started:
        session = VCSession(started_at=now, participants={})
        starter_id, starter_label = _vc_starter_from_message(msg)
        if starter_id is not None and starter_label and app_state.is_vc_participant(starter_id):
            session.participants[starter_id] = (starter_label, now)
        hint = app_state.peek_bot_vc_hint(chat_id)
        if hint:
            for uid, (label, first_seen) in hint.participants.items():
                if app_state.is_vc_participant(uid) and uid not in session.participants:
                    session.participants[uid] = (label, first_seen)
        _sessions[chat_id] = session
        logger.info("VC started chat_id=%s starter=%s", chat_id, starter_id)
        return

    if msg.video_chat_participants_invited and msg.video_chat_participants_invited.users:
        logger.info(
            "VC participants invited chat_id=%s count=%s (not counted until they join)",
            chat_id,
            len(msg.video_chat_participants_invited.users),
        )
        return

    if msg.video_chat_ended:
        duration_sec = msg.video_chat_ended.duration
        session = _sessions.pop(chat_id, None)
        end_ts = _utc_ts(now)

        parts: list[tuple[int, str, int]] = []
        if session and session.participants:
            for uid, (label, first_seen) in session.participants.items():
                span = max(0.0, end_ts - _utc_ts(first_seen))
                est_sec = int(min(span, float(duration_sec)))
                parts.append((uid, label, est_sec))
        if not parts:
            hint = app_state.take_bot_vc_hint(chat_id)
            if hint and hint.participants:
                for uid, (label, first_seen) in hint.participants.items():
                    span = max(0.0, end_ts - _utc_ts(first_seen))
                    est_sec = int(min(span, float(duration_sec)))
                    parts.append((uid, label, est_sec))
        else:
            app_state.take_bot_vc_hint(chat_id)

        await asyncio.to_thread(
            dbmod.record_vc_session,
            chat_id,
            now,
            duration_sec,
            session.started_at if session else None,
            parts,
        )

        lines = [
            "📞 <b>Voice/video chat ended</b>",
            "",
            f"<b>Call length:</b> {duration_sec // 60} min {duration_sec % 60} s "
            f"({duration_sec} s total)",
        ]

        if not parts:
            lines.append("")
            who = f"@{app_state.assistant_username}" if app_state.assistant_username else "the assistant account"
            lines.append(
                f"<i>No names recorded. To see who joined and how long they stayed, add "
                f"{html.escape(who)} to this group before the next call.</i>"
            )
        else:
            rows = sorted(parts, key=lambda x: -x[2])
            lines.append("")
            lines.append(
                f"<b>People listed (Telegram invite updates only):</b> {len(rows)} "
                f"<i>— not everyone who joined</i>"
            )
            lines.append("")
            for rank, (_uid, label, est_sec) in enumerate(rows, start=1):
                m_part = est_sec // 60
                s_part = est_sec % 60
                safe = html.escape(label, quote=False)
                lines.append(f"{rank}. {safe}: ~{m_part} min {s_part} s")

        if parts:
            lines.append("")
            lines.append(
                "<i>Telegram does not expose real per-person VC time for bots. "
                "These minutes are rough estimates from invite events, capped by call length.</i>"
            )

        text = "\n".join(lines)
        await msg.reply_text(text, parse_mode="HTML")
        if not parts:
            return

        earned = await asyncio.to_thread(dbmod.record_present_attendance, chat_id, parts)
        attendance_text = dbmod.format_attendance_message(earned)
        await msg.reply_text(attendance_text, parse_mode="HTML")

        badges = await asyncio.to_thread(dbmod.check_and_award_session_badges, chat_id, parts)
        if badges:
            badge_text = _format_badges_earned_html(badges)
            await msg.reply_text(badge_text, parse_mode="HTML")

        logger.info(
            "VC ended chat_id=%s duration=%s participants=%s",
            chat_id,
            duration_sec,
            len(session.participants) if session else 0,
        )


def _format_badges_earned_html(badges: list) -> str:
    lines = ["🏅 <b>New badge(s) unlocked!</b>", ""]
    by_user: dict[int, list] = {}
    for b in badges:
        by_user.setdefault(b.user_id, []).append(b)
    for uid, blist in by_user.items():
        safe = html.escape(blist[0].display_name, quote=False)
        badge_labels = ", ".join(b.badge_label for b in blist)
        lines.append(f"{safe}: {badge_labels}")
    return "\n".join(lines)


# --- Groq (AI recap) --------------------------------------------------------
# Groq retires models regularly (llama-3.3-70b-versatile was shut down on 16 Aug 2026), so
# the model is configurable (GROQ_MODEL on Render) and the bot falls back to the next one
# in this list if a model no longer exists. gpt-oss models "think" first, and those tokens
# count against the limit, so they get a low reasoning effort and a roomy token budget.

_GROQ_MODEL_FALLBACKS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]


def _groq_models() -> list[str]:
    custom = (os.environ.get("GROQ_MODEL") or "").strip()
    models: list[str] = []
    for m in ([custom] if custom else []) + _GROQ_MODEL_FALLBACKS:
        if m not in models:
            models.append(m)
    return models


async def _groq_recap_text(api_key: str, prompt: str) -> str | None:
    """Ask Groq for the recap, trying each model in turn. Every failure is logged with
    the model name and Groq's own error message, so Render's logs show what went wrong."""
    async with httpx.AsyncClient(timeout=30.0) as client:
        for model in _groq_models():
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": prompt}],
                "max_completion_tokens": 1024,
                "temperature": 0.8,
            }
            if model.startswith("openai/gpt-oss"):
                payload["reasoning_effort"] = "low"
            try:
                r = await client.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    json=payload,
                )
            except Exception:
                logger.exception("Groq summary request failed (model=%s)", model)
                continue
            if r.status_code != 200:
                logger.warning("Groq summary failed: model=%s HTTP %s %s", model, r.status_code, r.text[:300])
                if r.status_code in (401, 403):
                    return None  # bad/revoked key: other models won't help
                continue
            try:
                choice = r.json()["choices"][0]
                text = (choice["message"].get("content") or "").strip()
            except (KeyError, IndexError, ValueError, AttributeError):
                logger.warning("Groq summary: unexpected response shape from %s: %s", model, r.text[:300])
                continue
            if text:
                return text
            logger.warning("Groq summary: %s returned no text (finish_reason=%s)", model, choice.get("finish_reason"))
    return None


async def generate_ai_vc_summary(
    chat_title: str,
    duration_sec: int,
    parts: list[tuple[int, str, int]],
    vc_topic: str | None = None,
) -> str | None:
    """Ask Groq (free tier, Llama 3.3 70B) for a short natural-language VC recap.
    Returns None if GROQ_API_KEY is missing or the call fails — caller should skip silently.

    vc_topic: the voice chat's title/topic, if one was set (e.g. renamed via Telegram's
    "Set chat title" option on the group call). Only the Telethon assistant path can supply
    this today (it comes from phone.GetGroupCallRequest, which needs a user account, not a
    bot). Bot-API-only fallback paths pass None, and the recap simply omits it."""
    api_key = (os.environ.get("GROQ_API_KEY") or "").strip()
    if not api_key:
        return None
    if not parts:
        return None

    rows = sorted(parts, key=lambda x: -x[2])
    roster_lines = []
    for _uid, label, sec in rows:
        m = sec // 60
        roster_lines.append(f"- {label}: {m} min")
    roster_text = "\n".join(roster_lines)
    total_min = duration_sec // 60

    topic_line = f' The voice chat was titled "{vc_topic}".' if vc_topic else ""
    topic_instruction = (
        " and naturally mention the chat's topic/title in the recap" if vc_topic else ""
    )

    prompt = (
        f"Write a short, upbeat 2-3 sentence recap of a voice chat that just ended in the "
        f"Telegram group \"{chat_title}\".{topic_line} The call lasted {total_min} minutes total. "
        f"Participants and their approximate time in the call:\n{roster_text}\n\n"
        f"Mention who stayed longest and roughly how many people joined{topic_instruction}. "
        f"Keep it casual and friendly, like a group chat bot, not formal. Do not use markdown "
        f"formatting, just plain text. Keep it under 400 characters."
    )

    return await _groq_recap_text(api_key, prompt)


async def cmd_level(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    user = update.effective_user
    label = _user_label(user)
    info = await asyncio.to_thread(dbmod.get_level_info, chat.id, user.id, label)
    await _reply_autodelete(update, context, dbmod.format_level_message(info), parse_mode="HTML")


async def cmd_xpleaderboard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if await _cooldown_blocked(update, context, "xpleaderboard"):
        return
    rows = await asyncio.to_thread(dbmod.fetch_xp_leaderboard, chat.id, 10)
    if not rows:
        await _reply_autodelete(update, context, "No XP recorded in this group yet.")
        return
    lines = ["🎖️ <b>XP Leaderboard</b>", ""]
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    for i, row in enumerate(rows, start=1):
        medal = medals.get(i, f"{i}.")
        safe = html.escape(row.display_name, quote=False)
        lines.append(f"{medal} {safe} — Level {row.level} ({row.xp} XP)")
    await _reply_autodelete(update, context, "\n".join(lines), parse_mode="HTML")


async def cmd_mystats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    user = update.effective_user
    label = _user_label(user)
    stats = await asyncio.to_thread(dbmod.get_my_stats, chat.id, user.id, label)
    text = dbmod.format_my_stats_message(stats)
    try:
        rnr = await asyncio.to_thread(dbmod.rnr_user_summary, chat.id, user.id)
        text += "\n\n" + dbmod.format_rnr_stats_lines(rnr)
    except Exception:
        logger.exception("R&R stats failed for /mystats chat_id=%s", chat.id)
    await _reply_autodelete(update, context, text, parse_mode="HTML")


async def cmd_streakboard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if not await _is_group_admin(update, context):
        await _reply_autodelete(update, context, "Only group admins can view the streakboard.")
        return
    try:
        rows = await asyncio.to_thread(dbmod.fetch_full_streakboard, chat.id)
        if not rows:
            await _reply_autodelete(update, context, "No streak data recorded in this group yet.")
            return
        text = dbmod.format_streakboard_html(rows)
        await _reply_autodelete(update, context, text, parse_mode="HTML")
    except Exception as exc:
        logger.exception("cmd_streakboard failed chat_id=%s", chat.id)
        await _reply_autodelete(
            update,
            context,
            f"⚠️ /streakboard failed: <code>{html.escape(repr(exc)[:500], quote=False)}</code>",
            parse_mode="HTML",
        )


async def cmd_badges(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    user = update.effective_user
    rows = await asyncio.to_thread(dbmod.get_user_badges, chat.id, user.id)
    if not rows:
        await _reply_autodelete(update, context, "No badges earned yet — keep showing up to VCs!")
        return
    lines = ["🏅 <b>Your badges</b>", ""]
    for b in rows:
        lines.append(b.badge_label)
    await _reply_autodelete(update, context, "\n".join(lines), parse_mode="HTML")


async def cmd_weekly(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await _reply_autodelete(update, context, "Use this command in a group.")
        return
    if await _cooldown_blocked(update, context, "weekly"):
        return
    digest = await asyncio.to_thread(dbmod.fetch_weekly_digest, chat.id)
    text = dbmod.format_weekly_digest_message(chat.title or "This group", digest)
    await _reply_autodelete(update, context, text, parse_mode="HTML")


async def hourly_monthly_gate(context: ContextTypes.DEFAULT_TYPE) -> None:
    """On the 1st from MONTHLY_REPORT_HOUR_UTC onward, post last month's leaderboard (retries if send fails)."""
    hour = int(os.getenv("MONTHLY_REPORT_HOUR_UTC", "9"))
    now = datetime.now(timezone.utc)
    if now.day != 1 or now.hour < hour:
        return

    report_y, report_m = dbmod.previous_calendar_month(now.year, now.month)
    chat_ids = await asyncio.to_thread(dbmod.list_chats_with_monthly_reports)
    bot = context.bot

    for chat_id in chat_ids:
        if await asyncio.to_thread(dbmod.monthly_report_already_sent, chat_id, report_y, report_m):
            continue
        rows, start, end = await asyncio.to_thread(dbmod.fetch_month_vc_stats, chat_id, report_y, report_m)
        if not rows:
            continue
        if start and end:
            subtitle = f"{_month_name(report_m)} {report_y}: {_format_date_utc(start)} → {_format_date_utc(end)} (UTC)"
        else:
            subtitle = f"{_month_name(report_m)} {report_y} (UTC)"
        text = _format_vc_stats_html(
            f"Monthly VC report — {_month_name(report_m)} {report_y}",
            subtitle,
            rows,
        )
        try:
            for chunk in _split_for_telegram(text):
                await bot.send_message(chat_id, chunk, parse_mode="HTML")
            await asyncio.to_thread(dbmod.mark_monthly_report_sent, chat_id, report_y, report_m)
        except Exception:
            logger.exception("Failed monthly report chat_id=%s", chat_id)


async def daily_streak_reset_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs once daily, just after UTC midnight: zeroes current_streak for anyone who didn't
    cross the present threshold (20+ min in a call) on any day now more than 1 day in the past.
    This is what makes a broken streak show 0 the next day, instead of staying stale until
    the person's next VC (which would recompute it) or the weekly digest (which only ran
    weekly and could leave a dead streak visible for up to 6 extra days)."""
    try:
        reset_count = await asyncio.to_thread(dbmod.reset_expired_streaks_all)
        if reset_count:
            logger.info("Daily streak reset: cleared %s expired streak(s)", reset_count)
    except Exception:
        logger.exception("Daily streak reset job failed")


async def freeze_upkeep_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Hourly (and right after a restart): use freezes for missed days, then hand out any
    freezes that running streaks have earned. Safe to repeat."""
    for step in (dbmod.reset_expired_streaks_all, dbmod.rnr_settle_all, dbmod.sync_freeze_awards):
        try:
            await asyncio.to_thread(step)
        except Exception:
            logger.exception("Freeze upkeep step %s failed", step.__name__)


async def weekly_digest_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Every Monday from MONTHLY_REPORT_HOUR_UTC onward, post the weekly digest to all opted-in chats."""
    hour = int(os.getenv("MONTHLY_REPORT_HOUR_UTC", "9"))
    now = datetime.now(timezone.utc)
    if now.weekday() != 0 or now.hour != hour:
        # Only fire once, in the top-of-hour window matching hour setting, on Monday.
        return

    chat_ids = await asyncio.to_thread(dbmod.list_chats_with_monthly_reports)
    bot = context.bot
    for chat_id in chat_ids:
        try:
            digest = await asyncio.to_thread(dbmod.fetch_weekly_digest, chat_id)
            if digest.total_sessions == 0:
                continue
            try:
                chat = await bot.get_chat(chat_id)
                title = chat.title or "This group"
            except Exception:
                title = "This group"
            text = dbmod.format_weekly_digest_message(title, digest)
            await bot.send_message(chat_id, text, parse_mode="HTML")
            await asyncio.to_thread(dbmod.reset_expired_streaks, chat_id)
        except Exception:
            logger.exception("Failed weekly digest chat_id=%s", chat_id)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    err = context.error
    if isinstance(err, Conflict):
        msg = str(err).strip()
        logger.error("Telegram Conflict: %s", msg)
        if "webhook is active" in msg.lower() or "deletewebhook" in msg.lower():
            logger.error(
                "This usually means something is still calling getUpdates with this BOT_TOKEN "
                "(e.g. an old Render Worker, a second Web service, or python bot.py on your PC) "
                "while this app uses a webhook. Suspend/delete every other service and stop local "
                "bots; only one receiver may use this token."
            )
        else:
            logger.error(
                "If the message mentions another getUpdates request: only one long-poll client "
                "may run per token. Stop duplicate Render services and any local bot process."
            )
        return
    logger.error(
        "Unhandled exception: %s",
        err,
        exc_info=(type(err), err, err.__traceback__) if err and getattr(err, "__traceback__", None) else None,
    )


async def _webhook_post_register_check(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Re-log getWebhookInfo after run_webhook has called setWebhook (first log is often stale)."""
    if not _use_webhook():
        return
    logger.info("Webhook health check ~20s after boot (state should reflect this deploy's setWebhook)")
    _log_webhook_info(context.application.bot.token.strip())


async def post_init(application: Application) -> None:
    if (
        os.getenv("RENDER", "").strip().lower() == "true"
        and _use_webhook()
        and not _env_truthy("KEEP_ALIVE_DISABLE")
    ):
        _start_render_keepalive_thread()

    jq = application.job_queue
    if jq is None:
        return
    if _use_webhook():
        jq.run_once(_webhook_post_register_check, when=20, name="webhook_post_register_check")
    jq.run_repeating(
        hourly_monthly_gate,
        interval=3600,
        first=20,
        name="hourly_monthly_gate",
    )
    jq.run_repeating(
        weekly_digest_job,
        interval=3600,
        first=25,
        name="weekly_digest_job",
    )
    jq.run_daily(
        daily_streak_reset_job,
        time=dt_time(hour=0, minute=5, tzinfo=timezone.utc),
        name="daily_streak_reset_job",
    )
    jq.run_repeating(freeze_upkeep_job, interval=3600, first=15, name="freeze_upkeep_job")
    jq.run_repeating(celebration_worker, interval=30, first=55, name="celebration_worker")
    jq.run_repeating(streak_reminder_job, interval=1800, first=100, name="streak_reminder_job")
    jq.run_repeating(monthly_awards_job, interval=3600, first=120, name="monthly_awards_job")
    jq.run_repeating(rnr_week_winner_job, interval=1800, first=140, name="rnr_week_winner_job")
    jq.run_repeating(scheduled_post_worker, interval=30, first=50, name="scheduled_post_worker")
    jq.run_repeating(vc_question_worker, interval=30, first=45, name="vc_question_worker")
    jq.run_daily(
        daily_backup_job,
        time=dt_time(hour=_backup_hour_utc(), minute=30, tzinfo=timezone.utc),
        name="daily_backup_job",
    )
    jq.run_repeating(rnr_morning_job, interval=1800, first=90, name="rnr_morning_job")
    logger.info(
        "Scheduled database backup check daily at %02d:30 UTC (every %s day(s))",
        _backup_hour_utc(), _backup_interval_days(),
    )
    try:
        import meet_tracker
        jq.run_repeating(meet_tracker.meet_watch_job, interval=60, first=30, name="meet_watch_job")
        logger.info("Scheduled Google Meet watch job (every 60s)")
    except ImportError:
        logger.warning("google-apps-meet not installed; Meet tracking disabled")
        
    logger.info("Scheduled hourly check for monthly VC reports (UTC hour=%s)", os.getenv("MONTHLY_REPORT_HOUR_UTC", "9"))
    logger.info("Scheduled hourly check for weekly digest (Mondays, UTC hour=%s)", os.getenv("MONTHLY_REPORT_HOUR_UTC", "9"))
    logger.info("Scheduled daily streak reset job (00:05 UTC)")


def main() -> None:
    _configure_debug_loggers()
    token = (os.environ.get("BOT_TOKEN") or "").strip()
    if not token:
        raise SystemExit("Set BOT_TOKEN in environment or .env file")

    _log_bot_identity(token)

    dbmod.init_db()

    if not app_state.admin_relay_chat_id():
        logger.warning(
            "ADMIN_RELAY_CHAT_ID is not set — DM relay is disabled (private messages to the "
            "bot will just be ignored)."
        )
    if not app_state.parse_admin_user_ids():
        logger.warning(
            "ADMIN_USER_IDS is not set — /message, /broadcast, and admin-group reply relay are disabled."
        )

    app = (
        Application.builder()
        .token(token)
        .job_queue(JobQueue())
        .post_init(post_init)
        .build()
    )
    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("vcreport", cmd_vcreport))
    app.add_handler(CommandHandler("attendance", cmd_attendance))
    app.add_handler(CommandHandler("monthreport", cmd_monthreport))
    app.add_handler(CommandHandler("vcstatus", cmd_vcstatus))
    app.add_handler(CommandHandler("reports", cmd_reports))
    app.add_handler(CommandHandler("removeuser", cmd_removeuser))
    app.add_handler(CommandHandler("finduser", cmd_finduser))
    app.add_handler(CommandHandler("level", cmd_level))
    app.add_handler(CommandHandler("xpleaderboard", cmd_xpleaderboard))
    app.add_handler(CommandHandler("streak", cmd_streak))
    app.add_handler(CommandHandler(["ft", "freezetable"], cmd_freezetable))
    app.add_handler(CommandHandler("badges", cmd_badges))
    app.add_handler(CommandHandler("weekly", cmd_weekly))
    app.add_handler(CommandHandler("mystats", cmd_mystats))
    app.add_handler(CommandHandler("streakboard", cmd_streakboard))
    app.add_handler(CommandHandler("message", cmd_message))
    app.add_handler(CommandHandler("broadcast", cmd_broadcast))
    app.add_handler(CommandHandler("exportdata", cmd_exportdata))
    app.add_handler(CommandHandler("user", cmd_user))
    app.add_handler(CommandHandler("mywarns", cmd_mywarns))

    # --- Moderation (Rose-style names) ---
    app.add_handler(CommandHandler("warn", cmd_warn))
    app.add_handler(CommandHandler("warns", cmd_warns))
    app.add_handler(CommandHandler("resetwarn", cmd_resetwarn))
    app.add_handler(CommandHandler("warnlimit", cmd_warnlimit))
    app.add_handler(CommandHandler("warnmode", cmd_warnmode))
    app.add_handler(CommandHandler("ban", cmd_ban))
    app.add_handler(CommandHandler("tban", cmd_tban))
    app.add_handler(CommandHandler("unban", cmd_unban))
    app.add_handler(CommandHandler("kick", cmd_kick))
    app.add_handler(CommandHandler("mute", cmd_mute))
    app.add_handler(CommandHandler("tmute", cmd_tmute))
    app.add_handler(CommandHandler("unmute", cmd_unmute))
    app.add_handler(CommandHandler("blocklist", cmd_blocklist))
    app.add_handler(CommandHandler("addblocklist", cmd_addblocklist))
    app.add_handler(CommandHandler("unblocklist", cmd_unblocklist))
    app.add_handler(CommandHandler("blocklistmode", cmd_blocklistmode))
    app.add_handler(CommandHandler("filter", cmd_filter))
    app.add_handler(CommandHandler("filters", cmd_filters))
    app.add_handler(CommandHandler("stop", cmd_stop))
    app.add_handler(CommandHandler("lock", cmd_lock))
    app.add_handler(CommandHandler("unlock", cmd_unlock))
    app.add_handler(CommandHandler("locks", cmd_locks))
    app.add_handler(CommandHandler("allowlink", cmd_allowlink))
    app.add_handler(CommandHandler("disallowlink", cmd_disallowlink))
    app.add_handler(CommandHandler("allowlist", cmd_allowlist))
    app.add_handler(CommandHandler("addtopic", cmd_addtopic))
    app.add_handler(CommandHandler("topics", cmd_topics))
    app.add_handler(CommandHandler("deletetopic", cmd_deletetopic))
    app.add_handler(CommandHandler("deletedtopics", cmd_deletedtopics))
    app.add_handler(CommandHandler("topicdone", cmd_topicdone))
    app.add_handler(CommandHandler("alltopics", cmd_alltopics))
    app.add_handler(CommandHandler("upvote", cmd_upvote))
    app.add_handler(CommandHandler("modlog", cmd_modlog))
    app.add_handler(CommandHandler("health", cmd_health))
    app.add_handler(CommandHandler("setflood", cmd_setflood))
    app.add_handler(CommandHandler("floodmode", cmd_floodmode))
    app.add_handler(CommandHandler("timer", cmd_timer))
    app.add_handler(CommandHandler("canceltimer", cmd_canceltimer))
    app.add_handler(CommandHandler(["gmeetrec", "gmeet_rec"], cmd_gmeetrec))
    app.add_handler(CommandHandler("gmeetstatus", cmd_gmeetstatus))
    app.add_handler(CommandHandler("gmeetstop", cmd_gmeetstop))
    app.add_handler(CommandHandler("linkcode", cmd_linkcode))
    app.add_handler(CommandHandler("codes", cmd_codes))
    app.add_handler(CommandHandler("mycode", cmd_mycode))
    app.add_handler(CommandHandler("setstat", cmd_setstat))
    app.add_handler(CommandHandler("addcmd", cmd_addcmd))
    app.add_handler(CommandHandler("delcmd", cmd_delcmd))
    app.add_handler(CommandHandler("cmds", cmd_cmds))
    app.add_handler(CommandHandler("recap", cmd_recap))
    app.add_handler(CommandHandler("givefreeze", cmd_givefreeze))
    app.add_handler(MessageReactionHandler(on_message_reaction))
    app.add_handler(CommandHandler("schedule", cmd_schedule))
    app.add_handler(CommandHandler("scheduled", cmd_scheduled))
    app.add_handler(CommandHandler("unschedule", cmd_unschedule))
    app.add_handler(CommandHandler("sethost", cmd_sethost))
    # Answers to the "who was the host?" question; own handler group so it never shadows other reply handlers.
    app.add_handler(
        MessageHandler(
            filters.REPLY & filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND & filters.UpdateType.MESSAGE,
            on_vc_question_reply,
        ),
        group=8,
    )
    app.add_handler(CommandHandler("mylimits", cmd_mylimits))
    # Gates run first (group -1) and stop the update when a limit is hit.
    app.add_handler(
        MessageHandler(filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE, dm_message_gate), group=-1
    )
    app.add_handler(
        MessageHandler(filters.ChatType.GROUPS & filters.COMMAND & filters.UpdateType.MESSAGE, group_command_gate),
        group=-1,
    )
    app.add_handler(CallbackQueryHandler(dm_callback_gate), group=-1)
    app.add_handler(CommandHandler("privacy", cmd_privacy))
    app.add_handler(CommandHandler("mydata", cmd_mydata))
    app.add_handler(CommandHandler("rnr", cmd_rnr))
    app.add_handler(CommandHandler("myrnr", cmd_myrnr))
    app.add_handler(CommandHandler("rnrboard", cmd_rnrboard))
    app.add_handler(CommandHandler("delrnr", cmd_delrnr))
    app.add_handler(CommandHandler("rnrreports", cmd_rnrreports))
    app.add_handler(CallbackQueryHandler(on_rnr_callback, pattern=r"^rnr:"))
    app.add_handler(CommandHandler("setwelcome", cmd_setwelcome))
    app.add_handler(CommandHandler("welcome", cmd_welcome))
    app.add_handler(CommandHandler("resetwelcome", cmd_resetwelcome))
    app.add_handler(CommandHandler("purge", cmd_purge))
    app.add_handler(CommandHandler("pin", cmd_pin))
    app.add_handler(CommandHandler("unpin", cmd_unpin))
    app.add_handler(CommandHandler("backup", cmd_backup))
    # Variable Tribe vocabulary (/word, /randomword, /define, /findword, /wordcats). Additive; see vocab.py.
    vocab.register(app, HELP_CATEGORIES, HELP_COMMANDS, excluded_chats={_rnr_storage_chat_id()})
    groups.register(app, HELP_COMMANDS)
    quotes.register(app, HELP_COMMANDS, excluded_chats={_rnr_storage_chat_id()})
    # Daily Read & Record passage from an uploaded EPUB; see books.py.
    books.register(app, HELP_COMMANDS)
    milestones.register(app, HELP_COMMANDS)
    trophies.register(app, HELP_COMMANDS)
    realnames.register(app, _resolve_user_ref, HELP_COMMANDS)
    rnr_numbers.register(app, HELP_COMMANDS)
    # /trophies, /certificates, monthly member reports and the owner's activity log channel.
    awards.register(app, _broadcast_target_chat_id, HELP_COMMANDS)
    reports.register(app, _broadcast_target_chat_id, HELP_COMMANDS)
    activity_log.register(app, HELP_COMMANDS)
    started.register(app, HELP_COMMANDS)
    # Inline-button callbacks: generic confirm/cancel (ban, removeuser, broadcast) and the
    # /start help menu. Matched by callback_data prefix via `pattern`.
    app.add_handler(CallbackQueryHandler(on_confirmation_callback, pattern=r"^(confirm|cancel):"))
    app.add_handler(CallbackQueryHandler(on_help_menu_callback, pattern=r"^menu:"))
    # Auto-enforcement on plain text messages — separate handler groups (1, 2, 4, 5, 6) so
    # all always run alongside command dispatch in the default group (0); PTB only runs
    # the first matching handler *within* a group, not across groups.
    app.add_handler(
        MessageHandler(filters.ChatType.GROUPS & (filters.TEXT | filters.CAPTION) & ~filters.COMMAND, on_text_check_blocklist),
        group=1,
    )
    app.add_handler(
        MessageHandler(filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND, on_text_check_filters),
        group=2,
    )
    # Passive: remembers username -> id for every group message, regardless of type,
    # so moderation commands can resolve @username later. See on_track_known_user.
    app.add_handler(MessageHandler(filters.ChatType.GROUPS, on_track_known_user), group=3)
    app.add_handler(
        MessageHandler(filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND, on_text_admin_tag),
        group=4,
    )
    app.add_handler(
        MessageHandler(filters.ChatType.GROUPS & (filters.TEXT | filters.CAPTION), on_text_check_links),
        group=5,
    )
    # Flood control: counts every group message (including commands — a burst of
    # commands is still a flood), so no filters.TEXT/~COMMAND restriction here.
    app.add_handler(MessageHandler(filters.ChatType.GROUPS, on_text_check_flood), group=6)
    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & VideoChatServiceFilter(),
            on_video_chat_service,
        )
    )
    app.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.COMMAND, on_custom_command), group=7)
    # Records "joined the group" timestamps for /mystats (going forward only — see
    # on_new_chat_members's docstring for what this can't recover historically).
    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & filters.StatusUpdate.NEW_CHAT_MEMBERS,
            on_new_chat_members,
        )
    )
    # Admin relay: any non-command private DM to the bot -> copied into admin group.
    app.add_handler(
        MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, on_private_message)
    )
    # Admin relay: a reply inside a group chat (checked against ADMIN_RELAY_CHAT_ID
    # inside the handler itself) -> routed back to the DM sender.
    app.add_handler(
        MessageHandler(filters.REPLY & filters.ChatType.GROUPS, on_admin_relay_reply)
    )
    app.add_error_handler(error_handler)

    use_webhook = _use_webhook()
    if not use_webhook:
        _start_http_on_port_for_render()

    try:
        from assistant import start_assistant_background

        start_assistant_background()
    except Exception:
        logger.exception("Could not start VC assistant thread")

    logger.info("Bot starting (group VC tracker)")
    try:
        if use_webhook:
            raw_port = os.environ["PORT"]
            port = int(raw_port)
            base = _webhook_public_base()
            if not base:
                raise SystemExit("Webhook mode needs RENDER_EXTERNAL_URL or WEBHOOK_URL")
            path = _webhook_path_segment()
            webhook_url = f"{base}/{path}"
            secret = (os.environ.get("TELEGRAM_WEBHOOK_SECRET") or "").strip() or None
            logger.info(
                "Webhook mode (no getUpdates): public URL ends with /%s — stop any other bot "
                "process using this token to avoid stealing updates.",
                path,
            )
            logger.info(
                "Telegram webhook status below may still show 521/pending from the *previous* "
                "deploy; setWebhook runs when the app finishes starting. Check the ~20s "
                "follow-up log line webhook_post_register_check."
            )
            _log_webhook_info(token)
            webhook_kwargs: dict = {
                "listen": "0.0.0.0",
                "port": port,
                "url_path": path,
                "webhook_url": webhook_url,
                "allowed_updates": Update.ALL_TYPES,
                "drop_pending_updates": True,
                "secret_token": secret,
                "bootstrap_retries": 5,
            }
            # Render sends SIGTERM; avoid signal-handler edge cases on some runtimes.
            if os.getenv("RENDER", "").strip().lower() == "true":
                webhook_kwargs["stop_signals"] = None
                logger.info(
                    "Render: free tier often breaks inbound webhooks (521). If /start does nothing, "
                    "set FORCE_POLLING=1 (one instance only) or use uptime ping + paid tier."
                )
            app.run_webhook(**webhook_kwargs)
        else:
            logger.info("Polling mode: bot will use getUpdates (needs exactly one poller for this token).")
            app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)
    except InvalidToken:
        logger.error(
            "Telegram rejected BOT_TOKEN. In @BotFather use /token or /mybots → API Token, "
            "copy the full value, paste into Render → Environment → BOT_TOKEN (no quotes or spaces), "
            "save, then redeploy. If the token was ever leaked, use /revoke first."
        )
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
