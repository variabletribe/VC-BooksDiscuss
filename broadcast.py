"""
Sends a confirmed /broadcast in the background, with a live count.

The bot keeps answering other messages while it runs. When Telegram asks it to slow down it
waits and retries, so those people aren't counted as failed.
"""
from __future__ import annotations

import asyncio
import logging
import time

from telegram.error import BadRequest, Forbidden, RetryAfter

logger = logging.getLogger(__name__)

_lock = asyncio.Lock()  # one broadcast at a time


async def run(bot, query, users: list, source_chat_id: int, source_message_id: int | None,
              text: str | None) -> None:
    async def show(message: str) -> None:
        try:
            await query.edit_message_text(message)
        except Exception:
            logger.debug("Broadcast: could not update the progress message", exc_info=True)

    if _lock.locked():
        await show("⏳ Another broadcast is running. This one will start after it.")
    async with _lock:
        total, sent, unreachable, failed = len(users), 0, 0, 0
        await show(f"📣 Sending… 0 of {total}")
        updated = time.monotonic()
        for n, (uid, _name) in enumerate(users, 1):
            for attempt in range(3):
                try:
                    if source_message_id:
                        await bot.copy_message(chat_id=uid, from_chat_id=source_chat_id,
                                               message_id=source_message_id)
                    else:
                        await bot.send_message(uid, text)
                    sent += 1
                except RetryAfter as exc:
                    wait = int(getattr(exc.retry_after, "total_seconds", lambda: exc.retry_after)())
                    if attempt < 2:
                        await show(f"⏳ Telegram asked me to pause {wait}s. {n - 1} of {total} done.")
                        await asyncio.sleep(wait + 1)
                        continue
                    failed += 1
                except (Forbidden, BadRequest):
                    unreachable += 1
                except Exception:
                    logger.warning("Broadcast to %s failed", uid, exc_info=True)
                    failed += 1
                break
            if n % 10 == 0 or time.monotonic() - updated > 10:  # 10, 20, 30…
                await show(f"📣 Sending… {n} of {total} ({sent} delivered)")
                updated = time.monotonic()
            await asyncio.sleep(0.05)
        summary = (f"📣 Broadcast done.\n✅ Sent: {sent}\n🚫 Not reachable (never pressed Start, or blocked): "
                   f"{unreachable}\n⚠️ Failed: {failed}\nTotal: {total}")
        await show(summary)
