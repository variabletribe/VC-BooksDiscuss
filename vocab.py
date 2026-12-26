"""
Variable Tribe vocabulary feature for the BooksDiscuss bot.

Self-contained: bot.py only calls `vocab.register(...)` once from main(). Nothing
else in the bot is changed, and if VT_API_KEY is not set every vocab command just
replies that the feature isn't configured (the rest of the bot is unaffected).

Commands
    /word                    word of the day (same card as the daily post)            kept
    /randomword [b2|c1|c2]   a random word                                            kept
    /define <word>           meaning of a word      (removed after 2 min in groups)
    /findword <text>         search words           (removed after 2 min in groups)
    /wordcats                word categories                                          kept
    /testword [post]         bot admins only: preview the daily post right here
                             ("post" sends it to the real daily target now)

Also
    * Pronunciation: if the website has UK / US recordings for a word they are sent after it.
    * Reactions: replies to the word of the day get a reaction - a thumbs up for any reply, a
      bigger one when the reply uses the word in a sentence.
    * Auto-delete: only /define and /findword answers (and the person's command) are removed;
      the word of the day, /word, /randomword and /wordcats are never removed.

Environment variables
    VT_API_KEY               key from WordPress > Vocabulary > Telegram Bot API   (required)
    VT_API_BASE              default https://variabletribe.com/wp-json/vtbot/v1
    VOCAB_CHANNEL_ID         optional: your main group/channel id (or @channelname). If unset,
                             falls back to BROADCAST_CHAT_ID, then the first id in
                             ASSISTANT_GROUP_IDS. EVERY group the bot is in gets a daily
                             word, and each group gets a different one.
    VOCAB_DAILY_AT           optional: time of the daily post, HH:MM, default 20:00 (8 PM)
    VOCAB_TZ                 optional: default Asia/Kolkata
    VOCAB_LEVELS             optional: levels used for /word, /randomword and the daily post,
                             default b2,c1,c2
    VOCAB_BIG_WORD           optional: 0 = plain bold word instead of the large lettering
    VOCAB_TAG_STYLE          optional: how the small 'idiom · C2' tag is drawn:
                             caps (small capitals, default), sup (superscript) or plain
    VOCAB_DELETE_AFTER_SECONDS    default 120: /define and /findword answers are removed after this
                                  (0 = never remove)
    VOCAB_DELETE_COMMAND_MESSAGE  default 1: also remove the person's /define or /findword message
    VOCAB_AUTO_DELETE_PRIVATE     default 0: 1 = also clean up in private chats, not only groups
    VOCAB_REACTIONS               default 1: 0 = switch the reactions off
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone
from datetime import time as dt_time

import httpx
from urllib.parse import urlparse

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, ChatMigrated, Forbidden, NetworkError, RetryAfter
from telegram.ext import CommandHandler, ContextTypes, MessageHandler, filters

import db as dbmod
import groups as groupsmod
import state as app_state

logger = logging.getLogger(__name__)

LEVELS = {"a1", "a2", "b1", "b2", "c1", "c2"}
_TAG_RE = re.compile(r"<[^>]+>")

# ---- help-menu entries (merged into bot.py's HELP_CATEGORIES / HELP_COMMANDS) -------------
HELP_CATEGORY_KEY = "vocab"
HELP_CATEGORY_LABEL = "📖 Vocabulary"
HELP_ENTRIES: dict[str, tuple[str, str, str, str]] = {
    "word": (HELP_CATEGORY_KEY, "/word", "Today's word of the day (B2, C1 or C2): the same card that is posted at 8 PM (every group has its own word), with UK/US pronunciation audio when available. Reply to it with your own sentence using the word and the bot reacts to it.", "Anyone"),
    "randomword": (HELP_CATEGORY_KEY, "/randomword [b2|c1|c2]", "A random word of level B2, C1 or C2. Add a level, e.g. /randomword c1, to pick one.", "Anyone"),
    "define": (HELP_CATEGORY_KEY, "/define <word>", "Meaning, examples and details of any word in the Variable Tribe dictionary, with UK/US pronunciation audio when available. If the word isn't found, similar words are suggested. In groups, the answer and your command are removed after 2 minutes.", "Anyone"),
    "findword": (HELP_CATEGORY_KEY, "/findword <text>", "Search the dictionary. Shows up to 10 matching words with their meanings. In groups, the answer and your command are removed after 2 minutes.", "Anyone"),
    "wordcats": (HELP_CATEGORY_KEY, "/wordcats", "List the word categories and how many words each has.", "Anyone"),
    "testword": (HELP_CATEGORY_KEY, "/testword [post]", "Preview the daily 8 PM word post (meaning, synonyms, antonyms, explanation and the sentence challenge) in this chat. Add 'post' to send it to the real daily group right now.", "Bot admin"),
}


def _api_base() -> str:
    return os.environ.get("VT_API_BASE", "https://variabletribe.com/wp-json/vtbot/v1").strip().rstrip("/")


def _api_key() -> str:
    return os.environ.get("VT_API_KEY", "").strip()


def _flag(name: str, default: str) -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


def _delete_after() -> int:
    """Seconds before /define and /findword answers are removed (0 = never)."""
    raw = os.environ.get("VOCAB_DELETE_AFTER_SECONDS") or os.environ.get("VOCAB_AUTODELETE_SECONDS") or "120"
    try:
        return max(0, int(raw))
    except ValueError:
        return 120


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


async def _send_html(bot, chat_id, text: str, reply_to: int | None = None, reply_markup=None):
    """Send HTML; if Telegram rejects the markup or length, fall back to plain text."""
    kwargs = {"disable_web_page_preview": True}
    if reply_to:
        kwargs["reply_to_message_id"] = reply_to
        kwargs["allow_sending_without_reply"] = True
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    try:
        return await bot.send_message(chat_id, text[:4096], parse_mode="HTML", **kwargs)
    except BadRequest:
        return await bot.send_message(chat_id, _plain(text)[:4096], **kwargs)


async def _send_audio(bot, chat_id, url: str, title: str):
    """Pronunciation recording; if Telegram won't play the format, send it as a file instead."""
    try:
        return await bot.send_audio(chat_id, url, title=title)
    except Exception:
        try:
            return await bot.send_document(chat_id, url, caption=title)
        except Exception:
            logger.info("Vocab audio could not be sent: %s", title)
            return None


async def _send_audios(bot, chat_id, word: dict) -> list:
    """UK and US recordings, if the website has them."""
    audio = word.get("audio") if isinstance(word.get("audio"), dict) else {}
    name = _clean(word.get("word", "")) or "word"
    sent = []
    for key, label in (("uk", "UK"), ("us", "US")):
        url = str(audio.get(key) or "").strip()
        if urlparse(url).scheme in ("http", "https"):
            m = await _send_audio(bot, chat_id, url, f"{name} - {label} pronunciation")
            if m is not None:
                sent.append(m)
    return sent


async def _send_word(bot, chat_id, word: dict, reply_to: int | None = None) -> list:
    """Picture (if any), the API's own message, then the UK / US recordings. Returns everything sent."""
    sent = []
    if word.get("image_url"):
        try:
            sent.append(await bot.send_photo(chat_id, word["image_url"], reply_to_message_id=reply_to,
                                             allow_sending_without_reply=True))
        except Exception:
            logger.info("Vocab image could not be sent; continuing with text only")
    sent.append(await _send_html(bot, chat_id, word.get("telegram_html") or html.escape(str(word.get("word", ""))),
                                 reply_to=reply_to))
    sent += await _send_audios(bot, chat_id, word)
    return sent


# ---- auto-delete (only /define and /findword), survives restarts via MongoDB --------------
_mem_deletes: list = []  # [due, chat_id, message_id] - used only if MongoDB is unavailable


def _coll_named(name: str):
    try:
        return dbmod._coll(name)
    except Exception:
        return None


def _cleanup_wanted(update: Update) -> bool:
    chat = update.effective_chat
    if not chat or not update.message or _delete_after() <= 0:
        return False
    return chat.type != "private" or _flag("VOCAB_AUTO_DELETE_PRIVATE", "0")


async def _schedule_deletes(chat_id, ids: list) -> None:
    due = time.time() + _delete_after()
    ids = [i for i in ids if i]
    if not ids:
        return
    coll = _coll_named("vocab_deletes")
    if coll is not None:
        try:
            await asyncio.to_thread(coll.insert_many, [{"chat_id": chat_id, "message_id": i, "due": due} for i in ids])
            return
        except Exception:
            logger.exception("Vocab: could not save pending deletions; keeping them in memory")
    _mem_deletes.extend([due, chat_id, i] for i in ids)


async def _cleanup(update: Update, sent: list) -> None:
    """Remove the answer (and the person's command) after VOCAB_DELETE_AFTER_SECONDS."""
    if not _cleanup_wanted(update):
        return
    ids = [m.message_id for m in sent if m is not None]
    if _flag("VOCAB_DELETE_COMMAND_MESSAGE", "1"):
        ids.append(update.message.message_id)
    await _schedule_deletes(update.effective_chat.id, ids)


async def _run_deletions(context: ContextTypes.DEFAULT_TYPE) -> None:
    now = time.time()
    coll = _coll_named("vocab_deletes")
    jobs = []  # (db_id or None, chat_id, message_id)
    if coll is not None:
        try:
            rows = await asyncio.to_thread(lambda: list(coll.find({"due": {"$lte": now}}).limit(100)))
            jobs += [(r["_id"], r["chat_id"], r["message_id"]) for r in rows]
        except Exception:
            logger.exception("Vocab: could not read pending deletions")
    for item in [x for x in _mem_deletes if x[0] <= now]:
        _mem_deletes.remove(item)
        jobs.append((None, item[1], item[2]))
    finished = []
    for db_id, chat_id, message_id in jobs:
        try:
            await context.bot.delete_message(chat_id, message_id)
        except (NetworkError, RetryAfter):          # temporary trouble: try again shortly
            if db_id is None:
                _mem_deletes.append([now + 30, chat_id, message_id])
            elif coll is not None:
                try:
                    await asyncio.to_thread(coll.update_one, {"_id": db_id}, {"$set": {"due": now + 30}})
                except Exception:
                    pass
            continue
        except Exception as exc:                    # already gone / no permission: nothing more to do
            logger.info("Vocab: could not delete %s/%s: %s", chat_id, message_id, exc.__class__.__name__)
        if db_id is not None:
            finished.append(db_id)
    if finished and coll is not None:
        try:
            await asyncio.to_thread(coll.delete_many, {"_id": {"$in": finished}})
        except Exception:
            logger.exception("Vocab: could not clear finished deletions")


# ---- shared reply logic ------------------------------------------------------------------
async def _reply_word_result(update: Update, context: ContextTypes.DEFAULT_TYPE, status: int, data: dict,
                             cleanup: bool = False) -> None:
    msg = update.message
    bot, chat_id = context.bot, update.effective_chat.id
    if status == 200 and data.get("ok") and isinstance(data.get("word"), dict):
        sent = await _send_word(bot, chat_id, data["word"], reply_to=msg.message_id)
    elif status == 404:
        sugg = (data.get("data") or {}).get("suggestions") or []
        text = "I could not find that word."
        if sugg:
            text += "\nDid you mean: " + ", ".join(html.escape(str(s)) for s in sugg[:8]) + "?"
        sent = [await _send_html(bot, chat_id, text, reply_to=msg.message_id)]
    else:
        sent = [await _send_html(bot, chat_id, _error_text(status), reply_to=msg.message_id)]
    if cleanup:
        await _cleanup(update, sent)


def _error_text(status: int) -> str:
    if status == -1:
        return "The vocabulary feature isn't set up yet (VT_API_KEY is missing)."
    if status == 429:
        return "The dictionary is a little busy right now. Please try again in a minute."
    return "Sorry, the dictionary is not reachable right now. Please try again later."


# ---- commands ----------------------------------------------------------------------------
async def cmd_word(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Today's word (levels from VOCAB_LEVELS): identical to what the daily post shows. Kept."""
    if not update.message or not update.effective_chat:
        return
    word, status = await _word_for_chat(context.bot, update.effective_chat)
    if word is None:
        await _send_html(context.bot, update.effective_chat.id, _error_text(status),
                         reply_to=update.message.message_id)
        return
    await _send_card(context.bot, update.effective_chat.id, word, reply_to=update.message.message_id)


async def cmd_randomword(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A random word. Kept (never auto-removed)."""
    if not update.message or not update.effective_chat:
        return
    allowed = _allowed_levels()
    arg = (context.args[0].lower() if context.args else "")
    if arg and arg not in allowed:
        pretty = ", ".join(l.upper() for l in allowed)
        await _send_html(context.bot, update.effective_chat.id,
                         f"Words are available for these levels: {pretty}. Try /randomword {allowed[-1]}",
                         reply_to=update.message.message_id)
        return
    status, data = 0, {}
    for _ in range(4):  # the API should honour the level, but double-check it
        status, data = await _api("/word/random", level=arg or random.choice(allowed))
        w = data.get("word") if status == 200 else None
        if not isinstance(w, dict) or _level_ok(w):
            break
    await _reply_word_result(update, context, status, data)


async def cmd_define(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Meaning of a word. The answer and the command are removed after a while in groups."""
    if not update.message or not update.effective_chat:
        return
    word = " ".join(context.args).strip() if context.args else ""
    if not word and update.message.reply_to_message and update.message.reply_to_message.text:
        word = update.message.reply_to_message.text.strip()
    if not word:
        sent = [await _send_html(context.bot, update.effective_chat.id,
                                 "Send it like this: /define serendipity", reply_to=update.message.message_id)]
        await _cleanup(update, sent)
        return
    status, data = await _api("/lookup", word=word[:100])
    await _reply_word_result(update, context, status, data, cleanup=True)


async def send_definition(update: Update, context: ContextTypes.DEFAULT_TYPE, word: str) -> None:
    """Meaning and recordings for a word link tapped in the daily passage."""
    status, data = await _api("/lookup", word=word[:100])
    await _reply_word_result(update, context, status, data)


async def cmd_findword(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Search the dictionary. The answer and the command are removed after a while in groups."""
    if not update.message or not update.effective_chat:
        return
    q = " ".join(context.args).strip() if context.args else ""
    bot, chat_id, mid = context.bot, update.effective_chat.id, update.message.message_id
    if len(q) < 2:
        await _cleanup(update, [await _send_html(bot, chat_id, "Send it like this: /findword seren", reply_to=mid)])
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
    await _cleanup(update, [await _send_html(bot, chat_id, text, reply_to=mid)])


async def cmd_wordcats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Word categories. Kept (never auto-removed)."""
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
    await _send_html(context.bot, update.effective_chat.id, text, reply_to=update.message.message_id)


# ---- daily post: word + meaning, synonyms, antonyms, explanation + sentence challenge ----
_KEYS = {
    "meaning": ("meaning", "definition", "def"),
    "synonyms": ("synonyms", "synonym"),
    "antonyms": ("antonyms", "antonym"),
    "explanation": ("explanation", "explain", "description", "detail", "details", "usage"),
    "level": ("level", "cefr"),
    "pronunciation": ("pronunciation", "phonetic", "ipa"),
    "pos": ("part_of_speech_text", "part_of_speech", "pos"),
    "examples": ("examples", "example"),
    "categories": ("categories", "category", "tags"),
}
_SPLIT_KINDS = {"synonyms", "antonyms", "categories"}  # "a, b, c" strings become separate items
_EXPLANATION_MAX = 900


def _clean(text: str) -> str:
    """API text often carries HTML (<p>, &nbsp; ...) from the WordPress editor. Turn it into
    plain text so it can be escaped once, correctly, instead of showing '&nbsp;' literally."""
    text = str(text)
    for _ in range(2):  # handles double-encoded entities like &amp;nbsp;
        text = html.unescape(text)
    text = re.sub(r"(?i)<br\s*/?>|</p>", "\n", text)
    text = _TAG_RE.sub("", text).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


def _item_text(v) -> str:
    if isinstance(v, dict):
        for k in ("word", "name", "text", "title", "label", "sentence", "example"):
            if isinstance(v.get(k), str) and v[k].strip():
                return v[k]
        return ""
    return str(v)


def _items(word: dict, kind: str) -> list[str]:
    """Cleaned list of values for a field, tolerating list / string / list-of-objects."""
    for key in _KEYS[kind]:
        val = word.get(key)
        if isinstance(val, (list, tuple)):
            out = [t for t in (_clean(_item_text(v)) for v in val) if t]
        elif isinstance(val, str) and _clean(val):
            text = _clean(val)
            out = [p.strip() for p in re.split(r"[,;]", text) if p.strip()] if kind in _SPLIT_KINDS else [text]
        else:
            out = []
        if out:
            return out
    return []


def _field(word: dict, kind: str) -> str:
    """Single string for a field (list values joined with ', ')."""
    return ", ".join(_items(word, kind))


def _why_missing(word: dict, kind: str) -> str:
    for key in _KEYS[kind]:
        if key in word:
            return f"{kind} (API sent {key}={str(word[key])[:60]!r})"
    return f"{kind} (key not in API data)"


def _word_url(word: dict) -> str:
    url = str(word.get("url") or "").strip()
    return url if urlparse(url).scheme in ("http", "https") and urlparse(url).netloc else ""


_RULE = "─" * 18


def _level_parts(raw: str) -> tuple[str, str]:
    """EASY_A1 -> ('A1', 'Easy'); unknown shapes -> (tidied, '')."""
    m = re.match(r"^(.*?)[_\s-]+([a-cA-C][12])$", raw.strip())
    if m and m.group(1):
        return m.group(2).upper(), m.group(1).replace("_", " ").title()
    return raw.replace("_", " ").upper(), ""


_SUP = dict(zip("abcdefghijklmnopqrstuvwxyz0123456789",
                "ᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐⁿᵒᵖᑫʳˢᵗᵘᵛʷˣʸᶻ⁰¹²³⁴⁵⁶⁷⁸⁹"))


def _sup(text: str) -> str:
    """Tiny superscript lettering (Telegram has no font sizes). Characters with no
    superscript form (spaces, hyphens...) are left as they are."""
    return "".join(_SUP.get(c, c) for c in text.lower())


_SMALLCAPS = dict(zip("abcdefghijklmnopqrstuvwxyz", "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘqʀꜱᴛᴜᴠᴡxʏᴢ"))


def _tag_style() -> str:
    """How the small 'idiom · C2' tag is drawn: caps (default), sup or plain."""
    v = os.environ.get("VOCAB_TAG_STYLE", "caps").strip().lower()
    return v if v in ("caps", "sup", "plain") else "caps"


def _tiny(text: str, keep_case: bool = False) -> str:
    """Small text for the part-of-speech / level tag. Telegram has no font sizes, so this uses
    small capitals (default), superscript, or plain italic-able text (VOCAB_TAG_STYLE)."""
    style = _tag_style()
    if style == "sup":
        return _sup(text)
    if style == "caps":
        return "".join(_SMALLCAPS.get(c, c) for c in text.lower())
    return text if keep_case else text.lower()


def _big(text: str) -> str:
    """Telegram has no font sizes, so make the word stand out: UPPERCASE in the heavy
    'mathematical sans-serif bold' letters, which look noticeably larger than normal bold.
    Set VOCAB_BIG_WORD=0 for plain uppercase (still bold via HTML)."""
    text = text.strip().upper()
    if os.environ.get("VOCAB_BIG_WORD", "1").strip().lower() in ("0", "false", "no", "off"):
        return text
    return "".join(chr(0x1D5D4 + ord(c) - 65) if "A" <= c <= "Z" else c for c in text)


def _hashtag(text: str) -> str:
    words = re.sub(r"[^\w\s]", " ", text).split()
    return "#" + "_".join(words) if words else ""


def _today_label() -> str:
    tz = _daily_time().tzinfo
    return datetime.now(tz).strftime("%A, %d %B %Y").replace(" 0", " ")


def build_daily_text(word: dict) -> tuple[str, list[str]]:
    """Dictionary-style card. Returns (html_text, missing_field_notes).

    Uses the word's own API fields; if none of meaning/synonyms/antonyms/explanation are
    available it falls back to the API's ready-made telegram_html. The word is hyperlinked
    to its page on the website when the API gives a url."""
    plain_word = _clean(word.get("word", ""))

    # header: the word itself is large and bold, on its own line, and is NOT a link
    out = [f"📖 <b>WORD OF THE DAY</b>\n<i>{html.escape(_today_label())}</i>\n{_RULE}",
           f"<b>{html.escape(_big(plain_word))}</b>"]
    info = []
    pron = _field(word, "pronunciation")
    if pron and not pron.lower().startswith("http"):
        info.append(f"<i>{html.escape(pron if '/' in pron or '[' in pron else '/' + pron + '/')}</i>")
    # part of speech and level are shown small, e.g.  ɪᴅɪᴏᴍ · ᴄ2   (see _tiny / VOCAB_TAG_STYLE)
    tiny = []
    pos = _field(word, "pos")
    if pos:
        tiny.append(_tiny(pos))
    lvl = _field(word, "level")
    code = _level_parts(lvl)[0] if lvl else ""
    if code:
        tiny.append(_tiny(code, keep_case=True))
    if tiny:
        joined = html.escape(" · ".join(tiny))
        info.append(f"<i>{joined}</i>" if _tag_style() == "plain" else joined)
    if info:
        out[-1] += "\n" + "  ·  ".join(info)

    # body
    missing = []
    body = []
    meaning = _field(word, "meaning")
    if meaning:
        body.append(f"<b>Meaning</b>\n<blockquote>{html.escape(meaning)}</blockquote>")
    else:
        missing.append(_why_missing(word, "meaning"))
    for kind, label in (("synonyms", "Synonyms"), ("antonyms", "Antonyms")):
        vals = _items(word, kind)
        if vals:
            body.append(f"<b>{label}</b>  " + html.escape("  ·  ".join(vals)))
        else:
            missing.append(_why_missing(word, kind))
    expl = _field(word, "explanation")
    if expl and len(expl) > _EXPLANATION_MAX:
        expl = expl[:_EXPLANATION_MAX].rsplit(" ", 1)[0].rstrip(",;:. ") + "…"
    if expl:
        tag = "blockquote expandable" if len(expl) > 280 else "blockquote"
        body.append(f"<b>Explanation</b>\n<{tag}>{html.escape(expl)}</blockquote>")
    else:
        missing.append(_why_missing(word, "explanation"))
    examples = _items(word, "examples")[:2]
    if examples:
        quoted = ["<i>“" + html.escape(e.strip(" \"“”")) + "”</i>" for e in examples]
        body.append("<b>Example</b>\n<blockquote>" + "\n".join(quoted) + "</blockquote>")
    if not meaning and not expl and not _items(word, "synonyms") and not _items(word, "antonyms") and word.get("telegram_html"):
        body = [str(word["telegram_html"])]  # API gave no separate fields: use its own formatting
    out.extend(body)

    # call to action + hashtags
    focus = f"<b>{html.escape(plain_word.lower())}</b>" if plain_word else "this word"
    out.append(f"{_RULE}\n✍️ <b>Your turn!</b>\nWrite your own sentence using {focus} and reply to this post. Everyone is welcome 👇")
    tags = ["#WordOfTheDay"] + ([f"#{code}"] if code else []) + [h for h in (_hashtag(c) for c in _items(word, "categories")[:2]) if h]
    out.append(" ".join(tags))
    return "\n\n".join(out)[:4096], missing


def _source_keyboard(word: dict):
    url = _word_url(word)
    if not url:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton("🔗 Source", url=url)]])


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


# ---- level filter + stable "word of the day" ----------------------------------------------
_CEFR_RE = re.compile(r"(?<![a-z0-9])([a-c][12])(?![a-z0-9])", re.IGNORECASE)
_day_lock = asyncio.Lock()
_day_cache: dict = {}


def _allowed_levels() -> list[str]:
    raw = os.environ.get("VOCAB_LEVELS", "b2,c1,c2")
    levels = [x.strip().lower() for x in raw.split(",") if x.strip().lower() in LEVELS]
    return levels or ["b2", "c1", "c2"]


def _level_code(word: dict) -> str:
    m = _CEFR_RE.search(_field(word, "level").replace("_", " "))
    return m.group(1).lower() if m else ""


def _level_ok(word: dict) -> bool:
    """True if the word is in an allowed level. A word with no level info is given the benefit
    of the doubt (the request itself already asked the API for an allowed level)."""
    code = _level_code(word)
    return code == "" or code in _allowed_levels()


def _word_key(word: dict) -> str:
    return str(word.get("id") or word.get("word") or "").strip().lower()


def _store():
    """Mongo collection with one small doc per day, or None if the database isn't available."""
    try:
        return dbmod._coll("vocab_daily")
    except Exception:
        return None


def _word_from(status: int, data: dict):
    w = data.get("word") if status == 200 and data.get("ok") else None
    return w if isinstance(w, dict) else None


async def _pick_new_word(avoid: set) -> tuple[dict | None, int]:
    """The site's own word of the day if it is an allowed level, otherwise a random word of
    an allowed level that has not been used recently."""
    status, data = await _api("/word/today")
    if status in (-1, 0, 429):
        return None, status
    w = _word_from(status, data)
    if w and _level_code(w) in _allowed_levels():
        return w, 200
    allowed = _allowed_levels()
    last = status
    for _ in range(10):
        status, data = await _api("/word/random", level=random.choice(allowed))
        last = status
        w = _word_from(status, data)
        if w and _level_ok(w) and _word_key(w) not in avoid:
            return w, 200
    return None, last


async def _todays_word() -> tuple[dict | None, int]:
    """Today's word (in VOCAB_TZ), chosen once and then reused by /word, /testword and the
    8 PM post, so everyone sees the same word. Remembered in MongoDB across restarts."""
    day = datetime.now(_daily_time().tzinfo).date().isoformat()
    async with _day_lock:
        if _day_cache.get("day") == day and _day_cache.get("word"):
            return _day_cache["word"], 200
        coll = _store()
        avoid: set = set()
        if coll is not None:
            try:
                doc = await asyncio.to_thread(coll.find_one, {"_id": day})
                if doc and doc.get("json"):
                    _day_cache.update(day=day, word=json.loads(doc["json"]))
                    return _day_cache["word"], 200
                recent = await asyncio.to_thread(lambda: list(coll.find({"chat_id": None}, {"key": 1}).sort("_id", -1).limit(150)))
                avoid = {d.get("key") for d in recent}
            except Exception:
                logger.exception("Vocab: could not read today's word from the database")
        word, status = await _pick_new_word(avoid)
        if word is None:
            return None, status
        _day_cache.update(day=day, word=word)
        if coll is not None:
            try:
                await asyncio.to_thread(coll.update_one, {"_id": day},
                                        {"$set": {"key": _word_key(word), "json": json.dumps(word)}}, upsert=True)
            except Exception:
                logger.exception("Vocab: could not save today's word to the database")
        return word, 200


# ---- sending the card ---------------------------------------------------------------------
async def _send_card(bot, chat_id, word: dict, reply_to: int | None = None) -> tuple[list, list[str]]:
    """Photo (if any), the card with the 🔗 Source button, then the UK / US recordings (if any).
    Posts in groups/channels are remembered so replies to them can get reactions."""
    text, missing = build_daily_text(word)
    sent = []
    if word.get("image_url"):
        try:
            sent.append(await bot.send_photo(chat_id, word["image_url"], reply_to_message_id=reply_to,
                                             allow_sending_without_reply=True))
        except Exception:
            logger.info("Vocab image could not be sent; continuing with text only")
    sent.append(await _send_html(bot, chat_id, text, reply_to=reply_to, reply_markup=_source_keyboard(word)))
    sent += await _send_audios(bot, chat_id, word)
    if not (isinstance(chat_id, int) and chat_id > 0):  # not a private chat
        await _remember_post(chat_id, [m.message_id for m in sent if m is not None], _clean(word.get("word", "")))
    return sent, missing


# ---- a different word for every group ------------------------------------------------------
_post_lock = asyncio.Lock()


async def _main_chats(bot) -> tuple[object, set]:
    """(where to post the main word, every chat id that shares that word). If the main target
    is a channel, its linked discussion group counts as the same place."""
    target = _channel_id()
    if target is None:
        return None, set()
    try:
        chat = await bot.get_chat(target)
    except Exception:
        return target, {target}
    same = {chat.id}
    if chat.type == "channel" and chat.linked_chat_id:
        same.add(chat.linked_chat_id)
    return chat.id, same


async def _group_word(chat_id: int) -> tuple[dict | None, int]:
    """This group's own word for today: not used by any other group today, and not one this
    group had recently. Chosen once a day and stored."""
    coll = _store()
    if coll is None:
        return None, 0
    main_word, status = await _todays_word()  # fix the main word first so nobody else takes it
    if main_word is None:
        return None, status
    day = datetime.now(_daily_time().tzinfo).date().isoformat()
    async with _day_lock:
        doc_id = f"{day}:{chat_id}"
        doc = await asyncio.to_thread(coll.find_one, {"_id": doc_id})
        if doc and doc.get("json"):
            return json.loads(doc["json"]), 200
        used = await asyncio.to_thread(lambda: list(coll.find({"_id": {"$regex": f"^{day}"}}, {"key": 1})))
        recent = await asyncio.to_thread(
            lambda: list(coll.find({"chat_id": chat_id}, {"key": 1}).sort("_id", -1).limit(150)))
        avoid = {d.get("key") for d in used + recent} | {_word_key(main_word)}
        allowed = _allowed_levels()
        word, status = None, 0
        for _ in range(25):
            status, data = await _api("/word/random", level=random.choice(allowed))
            if status in (-1, 0):
                break
            if status == 429:
                await asyncio.sleep(10)
                continue
            w = _word_from(status, data)
            if w and _level_ok(w) and _word_key(w) not in avoid:
                word = w
                break
        if word is None:
            return None, status
        await asyncio.to_thread(coll.update_one, {"_id": doc_id},
                                {"$set": {"chat_id": chat_id, "key": _word_key(word), "json": json.dumps(word)}},
                                upsert=True)
        return word, 200


async def _word_for_chat(bot, chat) -> tuple[dict | None, int]:
    """The word /word should show here."""
    if chat.type not in ("group", "supergroup"):
        return await _todays_word()
    _, main_ids = await _main_chats(bot)
    if chat.id in main_ids:
        return await _todays_word()
    return await _group_word(chat.id)


_excluded: set = set()  # the bot's own back-office groups (set by register)


def _excluded_chats() -> set:
    return _excluded | {app_state.admin_relay_chat_id()}


async def _post_targets(bot) -> list[tuple]:
    """[(chat_id, is_main)] for everyone who should get today's post."""
    main, main_ids = await _main_chats(bot)
    rows = await asyncio.to_thread(groupsmod.active_chats)
    off = {r["_id"] for r in rows if not r.get("daily_word", True)}
    targets = []
    if main is not None and not (main_ids & off):
        targets.append((main, True))
    skip = _excluded_chats() | main_ids | off
    targets += [(r["_id"], False) for r in rows
                if r.get("type") in ("group", "supergroup") and r["_id"] not in skip]
    return targets


async def daily_word_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs at the daily time and every 10 minutes after it until midnight, so a restart or a
    failed send is caught up. vocab_posted makes sure a group is posted to once a day."""
    at = _daily_time()
    now = datetime.now(at.tzinfo)
    if (now.hour, now.minute) < (at.hour, at.minute):
        return
    posted = _coll_named("vocab_posted")
    if posted is None:
        return
    async with _post_lock:
        day = now.date().isoformat()
        for chat_id, is_main in await _post_targets(context.bot):
            claim = f"{day}:{chat_id}"
            try:
                if await asyncio.to_thread(posted.find_one, {"_id": claim}):
                    continue
                word, status = await (_todays_word() if is_main else _group_word(chat_id))
                if word is None:
                    logger.warning("Daily word for %s not available yet (API status %s)", chat_id, status)
                    continue
                # posted by the previous version of the bot earlier today?
                old = await _react_entry(chat_id)
                if old.get("legacy_day") == day and old.get("word") == _clean(word.get("word", "")):
                    await asyncio.to_thread(posted.insert_one, {"_id": claim})
                    continue
                await asyncio.to_thread(posted.insert_one, {"_id": claim})
                try:
                    await _send_card(context.bot, chat_id, word)
                except Forbidden:
                    await asyncio.to_thread(groupsmod.set_inactive, chat_id)
                except ChatMigrated as exc:
                    await asyncio.to_thread(groupsmod.set_inactive, chat_id)
                    await asyncio.to_thread(groupsmod.save_chat, exc.new_chat_id, "", "supergroup")
                    await asyncio.to_thread(posted.delete_one, {"_id": claim})
                except Exception:
                    await asyncio.to_thread(posted.delete_one, {"_id": claim})  # try again shortly
                    raise
                await asyncio.sleep(1)
            except Exception:
                logger.exception("Could not post the daily word to %s", chat_id)


async def cmd_testword(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Bot admins: preview today's card here (or '/testword post' to send it to the group)."""
    if not update.message or not update.effective_chat or not update.effective_user:
        return
    if update.effective_user.id not in app_state.parse_admin_user_ids():
        await update.message.reply_text("Only bot admins can use /testword.")
        return
    real = bool(context.args and context.args[0].lower() == "post")
    target = _channel_id() if real else update.effective_chat.id
    if target is None:
        await update.message.reply_text("No daily target is set. Set VOCAB_CHANNEL_ID (or BROADCAST_CHAT_ID).")
        return
    if real:
        main, _ = await _main_chats(context.bot)
        target = main
        word, status = await _todays_word()
    else:
        word, status = await _word_for_chat(context.bot, update.effective_chat)
    if word is None:
        levels = "/".join(l.upper() for l in _allowed_levels())
        await update.message.reply_text(_error_text(status) if status != 200
                                        else f"Could not find a {levels} word right now.")
        return
    try:
        _sent, missing = await _send_card(context.bot, target, word)
    except Exception as exc:
        await update.message.reply_text(f"Could not send to {target}: {exc.__class__.__name__}. "
                                        "Is the bot in that chat and allowed to post?")
        return
    posted = _coll_named("vocab_posted")
    if real and posted is not None:  # so the scheduled post doesn't repeat it
        day = datetime.now(_daily_time().tzinfo).date().isoformat()
        await asyncio.to_thread(posted.update_one, {"_id": f"{day}:{target}"}, {"$setOnInsert": {"manual": True}}, upsert=True)
    note = [f"✅ Posted to the daily group ({target})." if real else
            "✅ Preview sent to this chat only. To post it in the group now, send /testword post.",
            f"This is today's word ({_level_code(word).upper() or 'level unknown'}); the 8 PM post will show the same one.",
            f"Daily post time: {_daily_time().strftime('%H:%M')} ({os.environ.get('VOCAB_TZ', 'Asia/Kolkata')}), "
            f"levels: {', '.join(l.upper() for l in _allowed_levels())}",
            "Pronunciation audio: " + ", ".join(
                f"{k.upper()} {'✓' if (word.get('audio') or {}).get(k) else '✗'}" for k in ("uk", "us")),
            "Fields the API returned: " + (", ".join(sorted(word.keys())) or "none")]
    if missing:
        note.append("Left out of the post: " + "; ".join(missing))
    await update.message.reply_text("\n".join(note))


def schedule_daily(application) -> None:
    """Needs the job queue. Safe no-op if there is no API key."""
    if not _api_key() or application.job_queue is None:
        return
    jq = application.job_queue
    jq.run_daily(daily_word_job, time=_daily_time(), name="vocab_daily_word")
    jq.run_repeating(daily_word_job, interval=600, first=75, name="vocab_daily_catchup")
    logger.info("Vocab: daily words scheduled at %s", _daily_time())


# ---- reactions to replies to the word of the day ------------------------------------------
# Telegram only allows its own set of reaction emojis; these are all on the allowed list.
CELEBRATE = ["🎉", "🔥", "💯", "🤩", "👏", "⚡"]
_react: dict = {}  # chat id (str) -> {"word": str, "ids": [message ids]} of its latest post


async def _react_entry(chat_id) -> dict:
    """This chat's latest word post, from memory or MongoDB (survives restarts)."""
    key = str(chat_id)
    if key in _react:
        return _react[key]
    entry: dict = {"word": "", "ids": []}
    coll = _coll_named("vocab_react")
    if coll is not None:
        try:
            doc = await asyncio.to_thread(coll.find_one, {"_id": key})
            if doc:
                entry = {"word": doc.get("word", ""), "ids": list(doc.get("ids", []))}
            else:  # one shared record written by the previous version
                old = await asyncio.to_thread(coll.find_one, {"_id": "latest"})
                data = json.loads(old["json"]) if old and old.get("json") else {}
                if key in data.get("ids", {}):
                    today = datetime.now(_daily_time().tzinfo).date().isoformat()
                    word_doc = await asyncio.to_thread(_store().find_one, {"_id": today})
                    same = bool(word_doc) and _clean(json.loads(word_doc["json"]).get("word", "")) == data.get("word")
                    entry = {"word": data.get("word", ""), "ids": data["ids"][key],
                             "legacy_day": today if same else ""}
        except Exception:
            logger.exception("Vocab: could not load the latest word post")
    _react[key] = entry
    return entry


async def _remember_post(chat_id, message_ids: list, word_text: str) -> None:
    entry = await _react_entry(chat_id)
    if word_text and entry["word"] != word_text:  # a new word: forget the old post
        entry.update(word=word_text, ids=[], legacy_day="")
    entry["ids"] = (entry["ids"] + [i for i in message_ids if i])[-20:]
    coll = _coll_named("vocab_react")
    if coll is not None:
        try:
            await asyncio.to_thread(coll.update_one, {"_id": str(chat_id)},
                                    {"$set": {"word": entry["word"], "ids": entry["ids"]}}, upsert=True)
        except Exception:
            logger.exception("Vocab: could not save the latest word post")


def _uses_word(text: str, word: str) -> bool:
    w = word.lower().strip()
    if not w:
        return False
    return w[:max(4, len(w) - 3)] in text.lower()     # also matches ubiquity / ubiquitously


def _pick_reaction(text: str, word: str) -> str:
    if _uses_word(text, word):
        return random.choice(CELEBRATE) if len(text.split()) >= 4 else random.choice(["🔥", "👏"])
    return "👍"


async def on_vocab_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """React to someone's reply to the word of the day. Never blocks other handlers."""
    msg = update.message
    if not msg or not msg.text or not msg.reply_to_message or not _flag("VOCAB_REACTIONS", "1"):
        return
    if msg.from_user and msg.from_user.is_bot:
        return
    entry = await _react_entry(msg.chat_id)
    if msg.reply_to_message.message_id not in entry["ids"]:
        return
    try:
        await context.bot.set_message_reaction(chat_id=msg.chat_id, message_id=msg.message_id,
                                               reaction=[_pick_reaction(msg.text, entry["word"])])
    except Exception as exc:  # reactions switched off in the group, message gone, ...
        logger.info("Vocab: could not react: %s", exc.__class__.__name__)


def _from_our_channel(msg) -> bool:
    """True when this is the discussion group's automatic copy of a post from our channel."""
    target = _channel_id()
    origin = getattr(msg, "forward_origin", None)
    chat = getattr(origin, "chat", None) or getattr(msg, "forward_from_chat", None) or getattr(msg, "sender_chat", None)
    if target is None or chat is None:
        return False
    if isinstance(target, str) and target.startswith("@"):
        return ("@" + (getattr(chat, "username", "") or "")).lower() == target.lower()
    return str(getattr(chat, "id", "")) == str(target)


async def on_vocab_forward(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """If the daily post goes to a channel, its copy in the linked discussion group is what
    people reply to - remember that copy too."""
    msg = update.message
    if not msg or not (msg.text or "").startswith("📖") or not _from_our_channel(msg):
        return
    channel = await _react_entry(msg.forward_origin.chat.id if getattr(msg, "forward_origin", None) else _channel_id())
    await _remember_post(msg.chat_id, [msg.message_id], channel.get("word", ""))


# ---- wiring ------------------------------------------------------------------------------
def register(application, help_categories: dict | None = None, help_commands: dict | None = None,
             excluded_chats: set | None = None) -> None:
    """Add the vocab commands, the /start menu category, and the daily post.
    Called once from bot.main(); everything here is additive."""
    _excluded.update(excluded_chats or set())
    application.add_handler(CommandHandler("word", cmd_word))
    application.add_handler(CommandHandler("randomword", cmd_randomword))
    application.add_handler(CommandHandler("define", cmd_define))
    application.add_handler(CommandHandler("findword", cmd_findword))
    application.add_handler(CommandHandler("wordcats", cmd_wordcats))
    application.add_handler(CommandHandler("testword", cmd_testword))
    # Reactions to replies to the word of the day. Own handler group (20) so it runs alongside
    # every existing handler and never stops them.
    application.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.TEXT & filters.REPLY & ~filters.COMMAND,
                                           on_vocab_reply), group=20)
    auto_fwd = getattr(filters, "IS_AUTOMATIC_FORWARD", None)
    if auto_fwd is not None:
        application.add_handler(MessageHandler(filters.ChatType.GROUPS & filters.TEXT & auto_fwd, on_vocab_forward),
                                group=21)
    if application.job_queue is not None:  # removes the /define and /findword answers when they are due
        application.job_queue.run_repeating(_run_deletions, interval=15, first=30, name="vocab_deletions")
    if help_categories is not None:
        help_categories.setdefault(HELP_CATEGORY_KEY, HELP_CATEGORY_LABEL)
    if help_commands is not None:
        for k, v in HELP_ENTRIES.items():
            help_commands.setdefault(k, v)
    schedule_daily(application)
    if not _api_key():
        logger.warning("VT_API_KEY is not set: vocab commands are registered but will say they aren't set up.")
