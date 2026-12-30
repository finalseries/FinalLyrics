"""Lossless karaoke units and their independent MMS spellings."""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache


def _is_cjk(char: str) -> bool:
    return (
        "\u3400" <= char <= "\u9fff"
        or "\uf900" <= char <= "\ufaff"
        or "\U00020000" <= char <= "\U000323af"
        or "\u3041" <= char <= "\u30ff"
        or "\u31f0" <= char <= "\u31ff"
        or "\uff66" <= char <= "\uff9d"
        or char in "々〇〆"
    )


def tokenize_lyric_line(text: str) -> list[str]:
    """Split before each new vocal unit. Leave separators and marks intact."""
    tokens = []
    start = 0
    vocal = previous_cjk = space = False
    for i, char in enumerate(text):
        if char.isspace():
            space = True
        elif vocal and (space or previous_cjk) and unicodedata.category(char) in {"Ps", "Pi"}:
            tokens.append(text[start:i])
            start = i
            vocal = False
        elif char.isalnum() and char not in "ﾞﾟ":
            cjk = _is_cjk(char)
            if vocal and (space or previous_cjk or cjk):
                tokens.append(text[start:i])
                start = i
            vocal, previous_cjk, space = True, cjk, False
    if text:
        tokens.append(text[start:])
    return tokens


@lru_cache(maxsize=1)
def _romanizer():
    from uroman import Uroman

    return Uroman()


@lru_cache(maxsize=8192)
def _spelling(token: str) -> str:
    if not any(c.isalnum() for c in token):
        return ""
    text = unicodedata.normalize("NFKC", token).replace("’", "'")
    if not text.isascii():
        text = _romanizer().romanize_string(text)
    text = unicodedata.normalize("NFKD", text.casefold())
    return re.sub("[^a-z']", "", text).strip("'")


def romanize_tokens_for_mms(tokens: list[str]) -> list[str]:
    """Empty spellings keep their position but never become CTC targets."""
    return [_spelling(token.strip()) for token in tokens]
