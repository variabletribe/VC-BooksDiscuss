"""
Number reactions for Read & Record: the audio saved first today gets "1", the second "2", and so on.

The numbers are a custom emoji pack of 1 to 50 that the bot draws and creates itself.

    /makenumberpack      bot admin, private chat: create the pack (once). You become its owner.
    /testnumber 7        bot admin, in the group, as a reply to any message: try the reaction

After creating the pack, a group admin must allow its emojis in the group's reaction settings.
If Telegram refuses the number, or it is above 50, the bot reacts with a thumbs-up instead.
A day runs midnight to midnight IST (RNR_TZ_OFFSET_MINUTES), counted by when /rnr was sent.
"""
from __future__ import annotations

import asyncio
import io
import logging
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
from telegram import InputSticker, ReactionTypeCustomEmoji, Update
from telegram.error import TelegramError
from telegram.ext import CommandHandler, ContextTypes

import db as dbmod
import state as app_state

logger = logging.getLogger(__name__)

COUNT = 50
_FONT = Path(__file__).resolve().parent / "assets" / "fonts" / "DejaVuSerif-Bold.ttf"
_FALLBACK = "👍"


def draw(number: int) -> bytes:
    """A 100 x 100 gold number on a dark circle (the size Telegram wants for custom emoji)."""
    img = Image.new("RGBA", (400, 400), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((4, 4, 396, 396), fill="#17130c", outline="#d9b869", width=22)
    font = ImageFont.truetype(str(_FONT), 250 if number < 10 else 200)
    d.text((200, 200), str(number), font=font, fill="#ffdc7d", anchor="mm")
    out = io.BytesIO()
    img.resize((100, 100), Image.LANCZOS).save(out, "PNG")
    return out.getvalue()


def _pack() -> dict | None:
    return dbmod._coll("rnr_number_emoji").find_one({"_id": "pack"})


def next_number(chat_id: int, now: datetime | None = None) -> int:
    """This recording's number for today. Call once per saved recording, after it is saved."""
    day = dbmod.rnr_day_of(now or datetime.now(timezone.utc))
    key = f"{chat_id}:{day}"
    counts = dbmod._coll("rnr_day_numbers")
    if counts.find_one({"_id": key}) is None:
        # First use today: count what is already saved (matters on the day this is installed).
        saved = sum(1 for r in dbmod._rnr().find({"chat_id": chat_id}, {"recorded_at": 1})
                    if r.get("recorded_at") and dbmod.rnr_day_of(dbmod._utc(r["recorded_at"])) == day)
        try:
            counts.insert_one({"_id": key, "n": max(saved - 1, 0)})
        except DuplicateKeyError:
            pass
    return counts.find_one_and_update({"_id": key}, {"$inc": {"n": 1}},
                                      return_document=ReturnDocument.AFTER)["n"]


async def _set_number(bot, chat_id: int, message_id: int, number: int) -> str:
    """Reacts with the number. Returns "" on success, otherwise why it could not."""
    pack = await asyncio.to_thread(_pack)
    if not pack:
        return "The number pack isn't created yet. Send me /makenumberpack in private."
    if not 1 <= number <= len(pack["ids"]):
        return f"The pack only has numbers 1 to {len(pack['ids'])}."
    try:
        await bot.set_message_reaction(chat_id, message_id, [ReactionTypeCustomEmoji(pack["ids"][number - 1])])
    except TelegramError as exc:
        return f"Telegram refused: {exc.message}"
    return ""


async def react(bot, chat_id: int, message_id: int) -> int | None:
    """Number a saved recording and return today's number (None if it could not be counted).
    Never raises: /rnr must not fail because of this."""
    number = None
    try:
        number = await asyncio.to_thread(next_number, chat_id)
        problem = await _set_number(bot, chat_id, message_id, number)
    except Exception:
        logger.exception("Could not number the recording in chat_id=%s", chat_id)
        problem = "error"
    if not problem:
        return number
    logger.info("Number reaction not used in chat_id=%s: %s", chat_id, problem)
    try:
        await bot.set_message_reaction(chat_id, message_id, _FALLBACK)
    except Exception:
        logger.debug("Could not react in chat_id=%s (reactions may be off)", chat_id)
    return number


def _allowed(update: Update) -> bool:
    user = update.effective_user
    return bool(update.message and user and user.id in app_state.parse_admin_user_ids())


async def cmd_makenumberpack(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update):
        return
    msg, user = update.message, update.effective_user
    if update.effective_chat.type != "private":
        await msg.reply_text("Send /makenumberpack to me in private.")
        return
    name = f"rnr_numbers_{user.id}_by_{context.bot.username}"
    await msg.reply_text("Making the number emojis…")
    made = ""
    try:
        stickers = await asyncio.to_thread(
            lambda: [InputSticker(draw(n), emoji_list=["🔢"], format="static") for n in range(1, COUNT + 1)])
        await context.bot.create_new_sticker_set(
            user.id, name, "BooksDiscuss RNR numbers", stickers, sticker_type="custom_emoji")
    except TelegramError as exc:
        made = exc.message  # usually "already occupied": the pack is there from an earlier try
    try:
        found = await context.bot.get_sticker_set(name)
    except TelegramError:
        await msg.reply_text(f"Telegram could not make the pack: {made or 'please try again'}")
        return
    ids = [s.custom_emoji_id for s in found.stickers if s.custom_emoji_id]
    if len(ids) != COUNT:
        await msg.reply_text(f"The pack has {len(ids)} emojis instead of {COUNT}, so I haven't saved it.")
        return
    await asyncio.to_thread(dbmod._coll("rnr_number_emoji").update_one,
                            {"_id": "pack"}, {"$set": {"ids": ids, "name": name}}, upsert=True)
    await msg.reply_text(
        f"Done. Your pack: https://t.me/addemoji/{name}\n\n"
        "Next, in the group: open its settings, then Reactions, and allow these emojis.\n"
        "Then reply to any message there with /testnumber 7")


async def cmd_testnumber(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _allowed(update):
        return
    msg, chat = update.message, update.effective_chat
    arg = context.args[0] if context.args else ""
    target = msg.reply_to_message
    if chat.type == "private" or not arg.isdecimal() or not target or target.forum_topic_created:
        await msg.reply_text("In the group, reply to any message with /testnumber 7")
        return
    problem = await _set_number(context.bot, chat.id, target.message_id, int(arg))
    if problem:
        await msg.reply_text(problem)


def register(application, help_commands: dict | None = None) -> None:
    application.add_handler(CommandHandler("makenumberpack", cmd_makenumberpack))
    application.add_handler(CommandHandler("testnumber", cmd_testnumber))
    if help_commands is not None:
        help_commands.setdefault("makenumberpack", ("botadmin", "/makenumberpack",
                                                    "Create the 1-50 number emoji pack for RNR reactions. DM only.",
                                                    "Bot admin"))
        help_commands.setdefault("testnumber", ("botadmin", "/testnumber 1-50 (reply to a message)",
                                                "Try a number reaction.", "Bot admin"))
