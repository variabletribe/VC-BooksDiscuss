"""
Daily quote: every group gets its own quote each morning, as a square image with a caption.

Commands
    /quote               the quote this group got today
    /quote 27            quote number 27
    /dailyquote on|off   group admins: switch the morning quote for this group
    /testquote           bot admins only: preview a random quote here (changes nothing)

Environment variables
    VTQ_API_KEY       key from WordPress > Quotes > Bot API   (required)
    VTQ_API_BASE      default https://variabletribe.com/wp-json/vtquote/v1
    QUOTE_DAILY_AT    default 08:30
    QUOTE_TZ          default Asia/Kolkata

A group never gets the same morning quote twice; with nothing new, nothing is posted. Different groups get different
quotes on the same day as long as there are at least as many quotes as groups.
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import random
from datetime import datetime, timedelta, timezone
from datetime import time as dt_time
from urllib.parse import urlparse

import httpx
from telegram import Update
from telegram.error import ChatMigrated, Forbidden
from telegram.ext import CommandHandler, ContextTypes

import db as dbmod
import groups as groupsmod
import state as app_state

logger = logging.getLogger(__name__)

_CATCH_UP_HOURS = 4          # after a restart, still post until this long after the set time
_MAX_IMAGE_BYTES = 5_000_000
_lock = asyncio.Lock()
_excluded: set = set()


def _api_base() -> str:
    return os.environ.get("VTQ_API_BASE", "https://variabletribe.com/wp-json/vtquote/v1").strip().rstrip("/")


def _api_key() -> str:
    return os.environ.get("VTQ_API_KEY", "").strip()


def _tz():
    name = os.environ.get("QUOTE_TZ", "Asia/Kolkata").strip() or "Asia/Kolkata"
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return timezone(timedelta(hours=5, minutes=30))


def _daily_time() -> dt_time:
    try:
        hh, mm = (int(x) for x in os.environ.get("QUOTE_DAILY_AT", "08:30").split(":"))
        return dt_time(hour=hh, minute=mm, tzinfo=_tz())
    except Exception:
        logger.warning("Bad QUOTE_DAILY_AT, using 08:30")
        return dt_time(hour=8, minute=30, tzinfo=_tz())


def _today() -> str:
    return datetime.now(_tz()).date().isoformat()


# ---- website API -------------------------------------------------------------------------
async def _api(path: str) -> dict | None:
    if not _api_key():
        return None
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.get(_api_base() + path, headers={"X-API-Key": _api_key()})
        data = r.json()
        if r.status_code == 200 and isinstance(data, dict) and data.get("ok"):
            return data
        logger.warning("Quote API %s answered %s", path, r.status_code)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Quote API unreachable: %s", exc.__class__.__name__)
    return None


async def _all_ids() -> list[int]:
    data = await _api("/ids")
    return [int(i) for i in data.get("ids", [])] if data else []


async def _fetch_quote(quote_id: int) -> dict | None:
    data = await _api(f"/quote/{int(quote_id)}")
    q = data.get("quote") if data else None
    return q if isinstance(q, dict) and q.get("text") else None


def _same_site(url: str) -> bool:
    u, base = urlparse(url), urlparse(_api_base())
    return u.scheme == base.scheme and (u.hostname or "").removeprefix("www.") == (base.hostname or "").removeprefix("www.")


async def _download(url: str) -> bytes | None:
    """The image, only from our own website. Uploading the bytes is more reliable than
    asking Telegram to fetch the address itself."""
    if not url or not _same_site(url):
        return None
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.get(url)
        ok = r.status_code == 200 and r.headers.get("content-type", "").startswith("image/")
        return r.content if ok and len(r.content) <= _MAX_IMAGE_BYTES else None
    except httpx.HTTPError:
        return None


def _caption(q: dict) -> str:
    head = f"<b>Quote #{int(q['number'])}</b>\n\n" if q.get("number") else ""
    text = head + f"“{html.escape(str(q['text'])[:600])}”\n\n— <b>{html.escape(str(q.get('writer') or 'Variable')[:80])}</b>"
    url = str(q.get("url") or "")
    if url.startswith("http"):
        label = "Read its meaning" if q.get("has_history") else "Open on the website"
        text += f'\n\n📖 <a href="{html.escape(url)}">{label}</a>'
    return text


async def _send_quote(bot, chat_id: int, q: dict) -> None:
    image = await _download(str(q.get("image") or ""))
    if image:
        await bot.send_photo(chat_id, image, caption=_caption(q), parse_mode="HTML")
    else:  # no picture available: the words still go out
        await bot.send_message(chat_id, _caption(q), parse_mode="HTML")


# ---- which quote -------------------------------------------------------------------------
def pick(ids: list[int], seen: list[int], used_today: list[int]) -> tuple[int | None, list[int]]:
    """(quote id, new 'seen' list). Only a quote this group has never had; among those, the one
    fewest other groups got today. None when there is nothing new."""
    unseen = [i for i in ids if i not in seen]
    if not unseen:
        return None, seen
    least = min(used_today.count(i) for i in unseen)
    choice = random.choice([i for i in unseen if used_today.count(i) == least])
    return choice, seen + [choice]


def _posts():
    return dbmod._coll("quote_posted")


def _state():
    return dbmod._coll("quote_state")


def _targets() -> list[int]:
    skip = _excluded | {app_state.admin_relay_chat_id()}
    return [r["_id"] for r in groupsmod.active_chats()
            if r.get("type") in ("group", "supergroup") and r.get("daily_quote", True) and r["_id"] not in skip]


async def daily_quote_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """At the daily time, then every 10 minutes for a few hours to catch up after a restart
    or a failed send. Each group is posted to once a day."""
    at = _daily_time()
    now = datetime.now(at.tzinfo)
    start = now.replace(hour=at.hour, minute=at.minute, second=0, microsecond=0)
    if not start <= now < start + timedelta(hours=_CATCH_UP_HOURS):
        return
    async with _lock:
        day = now.date().isoformat()
        targets = await asyncio.to_thread(_targets)
        done = {d["chat_id"]: d for d in await asyncio.to_thread(lambda: list(_posts().find({"day": day})))}
        waiting = [c for c in targets if c not in done]
        if not waiting:
            return
        ids = await _all_ids()
        if not ids:
            return
        used = [d["quote_id"] for d in done.values()]
        for chat_id in waiting:
            claim = f"{day}:{chat_id}"
            try:
                row = await asyncio.to_thread(_state().find_one, {"_id": chat_id}) or {}
                # every past post counts too, because 'seen' used to be cleared after a full round
                past = await asyncio.to_thread(
                    lambda: [d["quote_id"] for d in _posts().find({"chat_id": chat_id})])
                quote_id, seen = pick(ids, list(dict.fromkeys(past + row.get("seen", []))), used)
                if quote_id is None:  # nothing new: stay silent until a quote is added
                    continue
                q = await _fetch_quote(quote_id)
                if q is None:
                    continue
                await asyncio.to_thread(_posts().insert_one,
                                        {"_id": claim, "day": day, "chat_id": chat_id, "quote_id": quote_id})
                try:
                    await _send_quote(context.bot, chat_id, q)
                except Forbidden:
                    await asyncio.to_thread(groupsmod.set_inactive, chat_id)
                    continue
                except ChatMigrated as exc:
                    await asyncio.to_thread(groupsmod.set_inactive, chat_id)
                    await asyncio.to_thread(groupsmod.save_chat, exc.new_chat_id, "", "supergroup")
                    continue
                except Exception:
                    await asyncio.to_thread(_posts().delete_one, {"_id": claim})  # try again shortly
                    raise
                used.append(quote_id)
                await asyncio.to_thread(_state().update_one, {"_id": chat_id}, {"$set": {"seen": seen}}, upsert=True)
                await asyncio.sleep(1)
            except Exception:
                logger.exception("Could not post the daily quote to %s", chat_id)


# ---- commands ----------------------------------------------------------------------------
async def cmd_quote(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat = update.message, update.effective_chat
    if not msg or not chat:
        return
    if context.args:
        number = context.args[0].lstrip("#")
        if not (number.isascii() and number.isdigit() and len(number) <= 9):
            await msg.reply_text("Usage: /quote or /quote 27")
            return
        data = await _api(f"/number/{int(number)}")
        if data:
            await _send_quote(context.bot, chat.id, data["quote"])
        else:
            await msg.reply_text(f"I couldn't get quote #{int(number)}. It may not exist.")
        return
    row = await asyncio.to_thread(_posts().find_one, {"_id": f"{_today()}:{chat.id}"})
    q = await _fetch_quote(row["quote_id"]) if row else None
    if q is None:
        data = await _api("/random")
        q = data.get("quote") if data else None
    if not q:
        await msg.reply_text("No quote is available right now. Please try again later.")
        return
    await _send_quote(context.bot, chat.id, q)


async def cmd_testquote(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat, user = update.message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if user.id not in app_state.parse_admin_user_ids():
        await msg.reply_text("Only bot admins can use /testquote.")
        return
    if not _api_key():
        await msg.reply_text("VTQ_API_KEY is not set.")
        return
    data = await _api("/random")
    if not data:
        await msg.reply_text("The quote API did not answer. Check the key, the address and the Render logs.")
        return
    await _send_quote(context.bot, chat.id, data["quote"])
    await msg.reply_text(f"✅ Preview only. Morning quotes go out at {_daily_time().strftime('%H:%M')}.")


async def cmd_dailyquote(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg, chat, user = update.message, update.effective_chat, update.effective_user
    if not msg or not chat or not user:
        return
    if chat.type not in ("group", "supergroup"):
        await msg.reply_text("Use this command in a group.")
        return
    arg = context.args[0].lower() if context.args else ""
    if arg not in ("on", "off"):
        await msg.reply_text("Usage: /dailyquote on|off")
        return
    allowed = user.id in groupsmod.master_ids() or (msg.sender_chat is not None and msg.sender_chat.id == chat.id)
    if not allowed:
        member = await context.bot.get_chat_member(chat.id, user.id)
        allowed = member.status in ("creator", "administrator")
    if not allowed:
        await msg.reply_text("Only group admins can change this.")
        return
    await asyncio.to_thread(groupsmod.save_chat, chat.id, chat.title or "", chat.type, chat.username or "")
    await asyncio.to_thread(dbmod._coll("bot_chats").update_one, {"_id": chat.id},
                            {"$set": {"daily_quote": arg == "on"}})
    await msg.reply_text(f"Daily quote turned {arg} for this group.")


# ---- wiring ------------------------------------------------------------------------------
def register(application, help_commands: dict | None = None, excluded_chats: set | None = None) -> None:
    _excluded.update(excluded_chats or set())
    application.add_handler(CommandHandler("quote", cmd_quote))
    application.add_handler(CommandHandler("testquote", cmd_testquote))
    application.add_handler(CommandHandler("dailyquote", cmd_dailyquote))
    if help_commands is not None:
        help_commands.setdefault("quote", ("everyone", "/quote [number]", "Today's quote for this group, or the quote with that number, e.g. /quote 27.", "Anyone"))
        help_commands.setdefault("dailyquote", ("groupadmin", "/dailyquote on|off", "Switch the morning quote for this group.", "Group admin"))
        help_commands.setdefault("testquote", ("botadmin", "/testquote", "Preview a random quote here.", "Bot admin"))
    jq = application.job_queue
    if jq is not None and _api_key():
        jq.run_daily(daily_quote_job, time=_daily_time(), name="daily_quote")
        jq.run_repeating(daily_quote_job, interval=600, first=90, name="daily_quote_catchup")
        logger.info("Daily quote scheduled at %s", _daily_time())
    elif not _api_key():
        logger.warning("VTQ_API_KEY is not set: the daily quote is off.")
