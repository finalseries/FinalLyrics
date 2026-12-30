"""Conservative sidecar decoding, including short East Asian lyric fragments."""

import codecs
import re

from charset_normalizer import from_bytes


def _legacy_score(text: str, codec: str, detected: str | None) -> float:
    # Short GB and Korean strings often pass each other's strict decoders.
    # Mixed Hanja/Hangul or isolated kana in a GB decode are weaker evidence
    # than a consistent script, especially with no detector coherence.
    chars = [c for c in text if not c.isascii() and c.isalpha()]
    if not chars:
        return float(codec == detected)
    if codec == "cp949":
        score = sum("가" <= c <= "힣" for c in chars) / len(chars)
        # Prefer common Hangul syllables over a chance sequence of rare ones.
        score += 0.2 * sum(c in "이그나너우리내에은는가을를사랑해지다요아어고안하있" for c in chars) / len(chars)
    elif codec == "shift_jis":
        score = float(any("ぁ" <= c <= "ヿ" for c in chars))
    elif codec == "cp874":
        score = 0.8 + 0.25 * (len(re.findall("[ก-ฮ][ัิ-ฺ]", text)) >= 2)
        if re.search(r"(?:^|\s|[ัิ-ฺ])[ัิ-ฺ่-๋]", text):
            score -= 0.4
    else:
        score = sum("\u3400" <= c <= "\u9fff" for c in chars) / len(chars)
        # GB2312 level 1 and the Big5 common block contain frequent characters.
        low, high = (0xA4, 0xC5) if codec == "big5" else (0xB0, 0xD7)
        common = sum(low <= c.encode(codec)[0] <= high for c in chars)
        score -= 0.2 * (1 - common / len(chars))
        score += 0.2 * sum(c in "的了一是在我有人不你他她这這和好来來爱愛心也都到说說" for c in chars) / len(chars)
    return score + 0.08 * (codec == detected)


def decode_text_bytes(raw: bytes) -> str:
    if raw.startswith(codecs.BOM_UTF8):
        return raw.decode("utf-8-sig", errors="replace")
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return raw.decode("utf-16", errors="replace")
    # ASCII UTF-16 also passes strict UTF-8, so check alternating NULs first.
    if b"\0" in raw and len(raw) % 2 == 0:
        even, odd = raw[::2].count(0), raw[1::2].count(0)
        if max(even, odd) >= 2 and max(even, odd) > 3 * min(even, odd):
            return raw.decode("utf-16-le" if odd > even else "utf-16-be", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass

    match = from_bytes(raw, cp_exclusion=["utf_16", "utf_16_le", "utf_16_be",
                                          "utf_32", "utf_32_le", "utf_32_be"]).best()
    detected = match.encoding if match else None
    detected = {"gbk": "gb18030", "gb2312": "gb18030", "cp932": "shift_jis",
                "big5hkscs": "big5", "euc_kr": "cp949"}.get(detected, detected)
    if match and match.coherence >= 0.3:
        return str(match)
    candidates = []
    for codec in ("gb18030", "cp949", "big5", "shift_jis", "cp874"):
        try:
            text = raw.decode(codec)
        except UnicodeDecodeError:
            continue
        candidates.append((_legacy_score(text, codec, detected), text))
    if candidates:
        return max(candidates, key=lambda pair: pair[0])[1]
    return str(match) if match else raw.decode("utf-8", errors="replace")
