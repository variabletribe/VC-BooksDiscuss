"""Picks the C1/C2 words of a passage, so the daily post can underline them."""
from __future__ import annotations

import logging
import re
from functools import lru_cache
from pathlib import Path

logger = logging.getLogger(__name__)

_FILE = Path(__file__).resolve().parent / "assets" / "cefr_words.txt"
_WORD = re.compile(r"[A-Za-z]+(?:[-'’][A-Za-z]+)*")
MAX_WORDS = 10


@lru_cache(maxsize=1)
def _levels() -> tuple[frozenset, dict]:
    easy, hard = set(), {}
    try:
        for line in _FILE.read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#"):
                word, level = line.split("\t")
                if level == "e":
                    easy.add(word)
                else:
                    hard[word] = level
    except (OSError, ValueError):
        logger.warning("No word list at %s; the daily post has no underlined words", _FILE)
    return frozenset(easy), hard


def _bases(word: str) -> list[str]:
    """The word and the dictionary forms it could come from ("stopped" -> "stop")."""
    out = [word]
    if word.endswith(("'s", "’s")):
        word = word[:-2]
        out.append(word)
    for end, adds in (("ies", ("y",)), ("ied", ("y",)), ("es", ("", "e")), ("s", ("",)),
                      ("ed", ("", "e")), ("ing", ("", "e"))):
        if word.endswith(end) and len(word) - len(end) >= 2:
            stem = word[: -len(end)]
            out += [stem + add for add in adds]
            if end in ("ed", "ing") and len(stem) > 2 and stem[-1] == stem[-2]:
                out.append(stem[:-1])
    return out


def pick(paragraphs: list[str]) -> dict[str, str]:
    """{word as written, lower case: dictionary form}, at most MAX_WORDS, in reading order.
    C2 words are chosen before C1. Names (capitals inside a sentence) are left alone."""
    easy, hard = _levels()
    found: dict[str, tuple[int, str, str]] = {}           # base -> (position, written, level)
    position = 0
    for para in paragraphs:
        for match in _WORD.finditer(para):
            position += 1
            written = match.group()
            before = para[: match.start()].rstrip(" \"'“”‘’(")
            if written[0].isupper() and before and before[-1] not in ".!?":
                continue
            bases = _bases(written.lower())
            if any(b in easy for b in bases):
                continue
            base = next((b for b in bases if b in hard), None)
            if base and base not in found:
                found[base] = (position, written.lower(), hard[base])
    best = sorted(found.items(), key=lambda kv: (kv[1][2] != "C2", kv[1][0]))[:MAX_WORDS]
    return {written: base for base, (_, written, _) in sorted(best, key=lambda kv: kv[1][0])}


def spans(line: str, words: dict[str, str], done: set) -> list[tuple[int, int]]:
    """Where to underline in one drawn line. `done` collects words already underlined."""
    out = []
    for match in _WORD.finditer(line):
        written = match.group().lower()
        if written in words and written not in done:
            done.add(written)
            out.append(match.span())
    return out
