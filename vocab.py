"""
Variable Tribe vocabulary feature for the BooksDiscuss bot.

Self-contained: bot.py only calls `vocab.register(...)` once from main(). Nothing
else in the bot is changed, and if VT_API_KEY is not set every vocab command just
replies that the feature isn't configured (the rest of the bot is unaffected).

Commands
    /word                    word of the day
    /randomword [a1..c2]     a random word, optionally of one CEFR level
    /define <word>           meaning of a word
    /findword <text>         search words
    /wordcats                word categories
    /testword [post]         bot admins only: preview the daily 8 PM post right here
                             ("post" sends it to the real daily target now)

Environment variables
    VT_API_KEY               key from WordPress > Vocabulary > Telegram Bot API   (required)
    VT_API_BASE              default https://variabletribe.com/wp-json/vtbot/v1
    VOCAB_CHANNEL_ID         optional: group/channel id (or @channelname) that gets the
                             daily post. If unset, falls back to BROADCAST_CHAT_ID, then
                             the first id in ASSISTANT_GROUP_IDS (your main group)
    VOCAB_DAILY_AT           optional: time of the daily post, HH:MM, default 20:00 (8 PM)
    VOCAB_TZ                 optional: default Asia/Kolkata
    VOCAB_AUTODELETE_SECONDS optional: in groups, delete word replies (and the command)
                             after N seconds. Default 0 = keep them.
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from datetime import time as dt_time

import httpx
from telegram import Update
from telegram.error import BadRequest
from telegram.ext import CommandHandler, ContextTypes

import state as app_state

logger = logging.getLogger(__name__)

LEVELS = {"a1", "a2", "b1", "b2", "c1", "c2"}
_TAG_RE = re.compile(r"<[^>]+>")

# ---- help-menu entries (merged into bot.py's HELP_CATEGORIES / HELP_COMMANDS) -------------
HELP_CATEGORY_KEY = "vocab"
HELP_CATEGORY_LABEL = "📖 Vocabulary"
HELP_ENTRIES: dict[str, tuple[str, str, str, str]] = {
    "word": (HELP_CATEGORY_KEY, "/word", "Today's word of the day, with meaning and examples.", "Anyone"),
    "randomword": (HELP_CATEGORY_KEY, "/randomword [a1|a2|b1|b2|c1|c2]", "A random word. Add a level (a1 to c2) to get one of that level.", "Anyone"),
    "define": (HELP_CATEGORY_KEY, "/define <word>", "Meaning, examples and details of any word in the Variable Tribe dictionary. If the word isn't found, similar words are suggested.", "Anyone"),
    "findword": (HELP_CATEGORY_KEY, "/findword <text>", "Search the dictionary. Shows up to 10 matching words with their meanings.", "Anyone"),
    "wordcats": (HELP_CATEGORY_KEY, "/wordcats", "List the word categories and how many words each has.", "Anyone"),
    "testword": (HELP_CATEGORY_KEY, "/testword [post]", "Preview the daily 8 PM word post (meaning, synonyms, antonyms, explanation and the sentence challenge) in this chat. Add 'post' to send it to the real daily group right now.", "Bot admin"),
}


def _api_base() -> str:
    return os.environ.get("VT_API_BASE", "https://variabletribe.com/wp-json/vtbot/v1").strip().rstrip("/")


def _api_key() -> str:
    return os.environ.get("VT_API_KEY", "").strip()


def _autodelete_seconds() -> int:
    try:
        return max(0, int(os.environ.get("VOCAB_AUTODELETE_SECONDS", "0")))
    except ValueError:
        return 0


async def _api(path: str, **params) -> tuple[int, dict]:
    """Call the vocabulary API. Returns (http_status, json). Status 0 = unreachable,
    -1 = API key not configured. Never raises."""
    key = _api_key()
    if not key:
        return -1, {}
    clean = {k: v for k, v in params.items() if v not in (None, "")}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get(_api_base() + path, headers={"X-API-Key": key}, params=clean)
        try:
            data = r.json()
        except ValueError:
            data = {}
        return r.status_code, data if isinstance(data, dict) else {}
    except httpx.HTTPError as exc:
        logger.warning("Vocab API unreachable: %s", exc.__class__.__name__)
        return 0, {}


def _plain(text: str) -> str:
    return html.unescape(_TAG_RE.sub("", text))


async def _send_html(bot, chat_id, text: str, reply_to: int | None = None):
    """Send HTML; if Telegram rejects the markup or length, fall back to plain text."""
    kwargs = {"disable_web_page_preview": True}
    if reply_to:
        kwargs["reply_to_message_id"] = reply_to
        kwargs["allow_sending_without_reply"] = True
    try:
        return await bot.send_message(chat_id, text[:4096], parse_mode="HTML", **kwargs)
    except BadRequest:
        return await bot.send_message(chat_id, _plain(text)[:4096], **kwargs)


async def _send_word(bot, chat_id, word: dict, reply_to: int | None = None) -> list:
    sent = []
    if word.get("image_url"):
        try:
            sent.append(await bot.send_photo(chat_id, word["image_url"], reply_to_message_id=reply_to,
                                             allow_sending_without_reply=True))
        except Exception:
            logger.info("Vocab image could not be sent; continuing with text only")
    sent.append(await _send_html(bot, chat_id, word.get("telegram_html") or html.escape(str(word.get("word", ""))),
                                 reply_to=reply_to))
    return sent


async def _delete_later(context: ContextTypes.DEFAULT_TYPE) -> None:
    d = context.job.data
    for mid in d["message_ids"]:
        try:
            await context.bot.delete_message(d["chat_id"], mid)
        except Exception:
            pass


def _queue_cleanup(update: Update, context: ContextTypes.DEFAULT_TYPE, sent: list) -> None:
    secs = _autodelete_seconds()
    chat = update.effective_chat
    if not secs or not chat or chat.type not in ("group", "supergroup") or context.job_queue is None:
        return
    ids = [update.message.message_id] + [m.message_id for m in sent if m is not None]
    context.job_queue.run_once(_delete_later, when=secs, data={"chat_id": chat.id, "message_ids": ids})


# ---- shared reply logic ------------------------------------------------------------------
async def _reply_word_result(update: Update, context: ContextTypes.DEFAULT_TYPE, status: int, data: dict) -> None:
    msg = update.message
    bot, chat_id = context.bot, update.effective_chat.id
    if status == 200 and data.get("ok") and isinstance(data.get("word"), dict):
        sent = await _send_word(bot, chat_id, data["word"], reply_to=msg.message_id)
        _queue_cleanup(update, context, sent)
        return
    if status == 404:
        sugg = (data.get("data") or {}).get("suggestions") or []
        text = "I could not find that word."
        if sugg:
            text += "\nDid you mean: " + ", ".join(html.escape(str(s)) for s in sugg[:8]) + "?"
        sent = [await _send_html(bot, chat_id, text, reply_to=msg.message_id)]
    else:
        sent = [await _send_html(bot, chat_id, _error_text(status), reply_to=msg.message_id)]
    _queue_cleanup(update, context, sent)


def _error_text(status: int) -> str:
    if status == -1:
        return "The vocabulary feature isn't set up yet (VT_API_KEY is missing)."
    if status == 429:
        return "The dictionary is a little busy right now. Please try again in a minute."
    return "Sorry, the dictionary is not reachable right now. Please try again later."


# ---- commands ----------------------------------------------------------------------------
async def cmd_word(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    await _reply_word_result(update, context, *await _api("/word/today"))


async def cmd_randomword(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    arg = (context.args[0].lower() if context.args else "")
    level = arg if arg in LEVELS else ""
    await _reply_word_result(update, context, *await _api("/word/random", level=level))


async def cmd_define(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    word = " ".join(context.args).strip() if context.args else ""
    if not word and update.message.reply_to_message and update.message.reply_to_message.text:
        word = update.message.reply_to_message.text.strip()
    if not word:
        sent = [await _send_html(context.bot, update.effective_chat.id,
                                 "Usage: /define serendipity", reply_to=update.message.message_id)]
        _queue_cleanup(update, context, sent)
        return
    await _reply_word_result(update, context, *await _api("/lookup", word=word[:100]))


async def cmd_findword(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    q = " ".join(context.args).strip() if context.args else ""
    bot, chat_id, mid = context.bot, update.effective_chat.id, update.message.message_id
    if len(q) < 2:
        sent = [await _send_html(bot, chat_id, "Send it like this: /findword seren", reply_to=mid)]
        _queue_cleanup(update, context, sent)
        return
    status, data = await _api("/search", q=q[:100], limit=10)
    items = data.get("items") or []
    if status == 200 and items:
        lines = ["<b>Matches</b>"]
        for it in items[:10]:
            lines.append("• <b>%s</b> - %s" % (html.escape(str(it.get("word", ""))),
                                               html.escape(str(it.get("meaning", "")))))
        lines.append("\nUse /define word to see one in full.")
        text = "\n".join(lines)
    elif status == 200:
        text = "Nothing found for that."
    else:
        text = _error_text(status)
    _queue_cleanup(update, context, [await _send_html(bot, chat_id, text, reply_to=mid)])


async def cmd_wordcats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    status, data = await _api("/categories")
    items = data.get("items") or []
    if status == 200 and items:
        text = "<b>Categories</b>\n" + "\n".join(
            "• %s (%s)" % (html.escape(str(c.get("name", ""))), html.escape(str(c.get("count", 0)))) for c in items)
    elif status == 200:
        text = "No categories yet."
    else:
        text = _error_text(status)
    _queue_cleanup(update, context, [await _send_html(context.bot, update.effective_chat.id, text,
                                                      reply_to=update.message.message_id)])


# ---- daily post: word + meaning, synonyms, antonyms, explanation + sentence challenge ----
_KEYS = {
    "meaning": ("meaning", "definition", "def"),
    "synonyms": ("synonyms", "synonym"),
    "antonyms": ("antonyms", "antonym"),
    "explanation": ("explanation", "explain", "description", "detail", "details", "usage"),
    "level": ("level", "cefr"),
}


def _field(word: dict, kind: str) -> str:
    """Read a field from the API word, tolerating different key names and list/str values."""
    for key in _KEYS[kind]:
        val = word.get(key)
        if isinstance(val, (list, tuple)):
            val = ", ".join(str(v).strip() for v in val if str(v).strip())
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def build_daily_text(word: dict) -> tuple[str, list[str]]:
    """Returns (html_text, missing_field_names). Uses the word's own fields when the API
    provides them; otherwise falls back to the API's ready-made telegram_html."""
    title = html.escape(str(word.get("word", "")).strip())
    parts = [f"📖 <b>Word of the Day</b>\n\n<b>{title}</b>"]
    lvl = _field(word, "level")
    if lvl:
        parts[0] += f"  <i>({html.escape(lvl.upper())})</i>"
    missing = []
    rows = (("meaning", "📝 <b>Meaning:</b> "), ("synonyms", "🟢 <b>Synonyms:</b> "),
            ("antonyms", "🔴 <b>Antonyms:</b> "), ("explanation", "💡 <b>Explanation:</b> "))
    body = []
    for kind, label in rows:
        val = _field(word, kind)
        if val:
            body.append(label + html.escape(val))
        else:
            missing.append(kind)
    if len(missing) == len(rows) and word.get("telegram_html"):
        body = [str(word["telegram_html"])]  # API gave no separate fields: use its own formatting
    if body:
        parts.append("\n\n".join(body))
    parts.append("✍️ <b>Your turn!</b> Make your own sentence using this word and reply to this message with it. "
                 "Everyone is welcome to try 👇")
    return "\n\n".join(parts)[:4096], missing


def _first_id(raw: str):
    for part in raw.replace(" ", "").split(","):
        if part:
            try:
                return int(part)
            except ValueError:
                return part
    return None


def _channel_id():
    raw = os.environ.get("VOCAB_CHANNEL_ID", "").strip()
    if raw:
        try:
            return int(raw)
        except ValueError:
            return raw  # @channelname
    # fall back to the main group the rest of the bot already uses
    return _first_id(os.environ.get("BROADCAST_CHAT_ID", "")) or _first_id(os.environ.get("ASSISTANT_GROUP_IDS", ""))


def _daily_time() -> dt_time:
    raw = os.environ.get("VOCAB_DAILY_AT", "20:00").strip()
    try:
        hh, mm = (int(x) for x in raw.split(":"))
        tz_name = os.environ.get("VOCAB_TZ", "Asia/Kolkata").strip() or "Asia/Kolkata"
        try:
            from zoneinfo import ZoneInfo
            tz = ZoneInfo(tz_name)
        except Exception:
            # tzdata missing on the host: fall back to a fixed offset for IST, else UTC
            tz = timezone(timedelta(hours=5, minutes=30)) if tz_name == "Asia/Kolkata" else timezone.utc
        return dt_time(hour=hh, minute=mm, tzinfo=tz)
    except Exception:
        logger.warning("Bad VOCAB_DAILY_AT=%r, using 20:00 IST", raw)
        return dt_time(hour=20, minute=0, tzinfo=timezone(timedelta(hours=5, minutes=30)))


async def _post_daily(bot, chat_id) -> tuple[bool, list[str], int, list[str]]:
    """Fetch today's word and post it. Returns (ok, missing_fields, api_status, api_keys)."""
    status, data = await _api("/word/today")
    word = data.get("word") if status == 200 and data.get("ok") else None
    if not isinstance(word, dict):
        return False, [], status, []
    text, missing = build_daily_text(word)
    if word.get("image_url"):
        try:
            await bot.send_photo(chat_id, word["image_url"])
        except Exception:
            logger.info("Vocab image could not be sent; continuing with text only")
    await _send_html(bot, chat_id, text)
    return True, missing, status, sorted(word.keys())


async def daily_word_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = _channel_id()
    if chat_id is None:
        return
    try:
        ok, _missing, status, _keys = await _post_daily(context.bot, chat_id)
        if not ok:
            logger.warning("Daily word not posted: API status %s", status)
    except Exception:
        logger.exception("Could not post the daily word to %s", chat_id)


async def cmd_testword(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Bot admins: preview the daily post here (or '/testword post' to send it for real)."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    if update.effective_user.id not in app_state.parse_admin_user_ids():
        await update.message.reply_text("Only bot admins can use /testword.")
        return
    here = update.effective_chat.id
    real = bool(context.args and context.args[0].lower() == "post")
    target = _channel_id() if real else here
    if target is None:
        await update.message.reply_text("No daily target is set. Set VOCAB_CHANNEL_ID (or BROADCAST_CHAT_ID).")
        return
    try:
        ok, missing, status, keys = await _post_daily(context.bot, target)
    except Exception as exc:
        await update.message.reply_text(f"Could not send to {target}: {exc.__class__.__name__}. "
                                        "Is the bot in that chat and allowed to post?")
        return
    if not ok:
        await update.message.reply_text(_error_text(status))
        return
    note = [f"✅ Sent to {'the daily target (' + str(target) + ')' if real else 'this chat'}.",
            f"Daily post time: {_daily_time().strftime('%H:%M')} ({os.environ.get('VOCAB_TZ', 'Asia/Kolkata')})",
            "Fields the API returned: " + (", ".join(keys) or "none")]
    if missing:
        note.append("Not found in the API data (left out of the post): " + ", ".join(missing))
    await update.message.reply_text("\n".join(note))


def schedule_daily(application) -> None:
    """Needs the job queue. Safe no-op if no key / no target chat."""
    if _channel_id() is None or not _api_key() or application.job_queue is None:
        if _channel_id() is None:
            logger.info("Vocab: no daily target (set VOCAB_CHANNEL_ID or BROADCAST_CHAT_ID); daily post off.")
        return
    application.job_queue.run_daily(daily_word_job, time=_daily_time(), name="vocab_daily_word")
    logger.info("Vocab: daily word scheduled at %s -> %s", _daily_time(), _channel_id())


# ---- wiring ------------------------------------------------------------------------------
def register(application, help_categories: dict | None = None, help_commands: dict | None = None) -> None:
    """Add the vocab commands, the /start menu category, and the daily post.
    Called once from bot.main(); everything here is additive."""
    application.add_handler(CommandHandler("word", cmd_word))
    application.add_handler(CommandHandler("randomword", cmd_randomword))
    application.add_handler(CommandHandler("define", cmd_define))
    application.add_handler(CommandHandler("findword", cmd_findword))
    application.add_handler(CommandHandler("wordcats", cmd_wordcats))
    application.add_handler(CommandHandler("testword", cmd_testword))
    if help_categories is not None:
        help_categories.setdefault(HELP_CATEGORY_KEY, HELP_CATEGORY_LABEL)
    if help_commands is not None:
        for k, v in HELP_ENTRIES.items():
            help_commands.setdefault(k, v)
    schedule_daily(application)
    if not _api_key():
        logger.warning("VT_API_KEY is not set: vocab commands are registered but will say they aren't set up.")
