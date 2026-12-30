"""Parse timestamped, enhanced and plain lyrics into the shared timing model."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from itertools import groupby

import yaml

from finallyrics.models import CanonicalLine, WordSpan, parse_ttml_time

# A single leading digit is an hour ("0:03:11"); some taggers write lyrics that way.
_STAMP = r"(?:\d:)?\d{1,3}:\d{1,2}(?:[.,]\d{1,3})?"
_LINE = re.compile(rf"\[({_STAMP})\]\s*")
_WORD = re.compile(rf"<({_STAMP})>")
_OFFSET = re.compile(r"\[offset:\s*([+-]?\d+)\s*\]", re.I)
_METADATA = re.compile(r"\[(?:ar|al|ti|by|au|re|ve|length|tool|la|id):.*?\]", re.I)


class _TextLoader(yaml.SafeLoader):
    """Only null is special. YAML 1.1 would turn the sung words "no" and "on" into booleans."""

    yaml_implicit_resolvers = {
        first: [rule for rule in rules if rule[0] == "tag:yaml.org,2002:null"]
        for first, rules in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }


def _ms(value: str | None) -> int | None:
    return None if value is None else int(float(value))


@dataclass(slots=True)
class ParsedLyrics:
    timing_tier: str
    has_word_sync: bool
    lines: list[CanonicalLine]
    translations: dict[str, dict[str, str]]
    plain_text: str


def _result(lines: list[CanonicalLine], synced: bool) -> ParsedLyrics:
    # Some files call one span per line "word sync". That is still only line timing.
    sung = [line for line in lines if line.text]
    words = bool(sung) and 2 * sum(len(line.words) > 1 for line in sung) >= sum(
        len(re.findall(r"[A-Za-z0-9']+|[^\W\sA-Za-z0-9]", line.text)) > 1 for line in sung) > 0
    if not words:
        lines = [replace(line, words=[]) for line in lines]
    tier = "line_synced" if synced else "plain_unsynced"
    return ParsedLyrics("converted_elrc" if words else tier, words, lines, {},
                        "\n".join(line.text for line in lines))


def parse_plain(text: str) -> ParsedLyrics:
    lines = []
    for row in text.splitlines():
        if row.strip():
            lines.append(CanonicalLine(f"L{len(lines) + 1}", 0, 0, row.strip()))
    return _result(lines, False)


def _language(text: str) -> str:
    if re.search(r"[\u3040-\u30ff]", text):
        return "ja"
    if re.search(r"[가-힣]", text):
        return "ko"
    han = "".join(re.findall(r"[\u3400-\u9fff]", text))
    if han:
        # Prefer a single script for the entire overlay, including ambiguous lines.
        simplified = len(han.encode("gb2312", "ignore"))
        traditional = len(han.encode("big5", "ignore"))
        return "zh-Hant" if traditional > simplified else "zh-Hans"
    return "en" if re.search("[a-z]", text, re.I) else "und"


def _last_end(begin: int, duration: int | None) -> int:
    return min(duration, begin + 5000) if duration and duration > begin else begin + 3000


def _words(body: str, start: int, end: int, shift: int) -> list[WordSpan]:
    parts = _WORD.split(body)
    if len(parts) == 1:
        return []
    # A leading untagged word inherits the line start. Empty final markers
    # close the preceding word without creating an extra token.
    cursor = start
    spans = []
    for index in range(0, len(parts), 2):
        boundary = end
        if index + 1 < len(parts):
            boundary = max(cursor, min(end, parse_ttml_time(parts[index + 1]) + shift))
        if parts[index]:
            spans.append(WordSpan(cursor, boundary, parts[index]))
        cursor = boundary
    return spans


def parse_lrc_or_elrc(text: str, duration_ms: int | None = None) -> ParsedLyrics:
    text = text.lstrip("\ufeff")
    offsets = _OFFSET.findall(text)
    offset = int(offsets[-1]) if offsets else 0
    events: list[tuple[int, str, int]] = []
    plain = []
    for row in _OFFSET.sub("", text).splitlines():
        row = row.strip()
        if not row or _METADATA.fullmatch(row):
            continue
        starts = []
        while match := _LINE.match(row):
            starts.append(parse_ttml_time(match[1]))
            row = row[match.end():]
        if not starts:
            first = _WORD.match(row)
            if not first:
                plain.append(row)
                continue
            starts.append(parse_ttml_time(first[1]))
        for start in starts:
            events.append((start, row, offset + start - starts[0]))
    if not events:
        return parse_plain("\n".join(plain))

    events.sort(key=lambda e: e[0])
    groups = [(max(0, stamp + offset), list(rows))
              for stamp, rows in groupby(events, key=lambda e: e[0])]
    lines = []
    translations = {}
    for i, (begin, rows) in enumerate(groups):
        # Keep empty timestamp groups as boundaries even when they yield no lyric.
        nonempty = [(body, shift) for _, body, shift in rows if _WORD.sub("", body).strip()]
        if not nonempty:
            continue
        body, shift = nonempty[0]
        if i + 1 < len(groups):
            end = groups[i + 1][0]
        else:
            end = _last_end(begin, duration_ms)
            # A final enhanced line may have explicit word times well beyond
            # the usual three-to-five second fallback.
            markers = _WORD.findall(body)
            if markers:
                last = parse_ttml_time(markers[-1]) + shift
                if last >= end:
                    end = last if body.endswith(">") else _last_end(last, duration_ms)
        words = _words(body, begin, end, shift)
        line_id = f"L{len(lines) + 1}"
        lyric = _WORD.sub("", body).strip()
        lines.append(CanonicalLine(line_id, begin, end, lyric, words=words))
        if len(nonempty) > 1:
            translation = _WORD.sub("", nonempty[1][0]).strip()
            if translation != lyric:
                translations[line_id] = translation
    result = _result(lines, True)
    if translations:
        result.translations[_language("".join(translations.values()))] = translations
    return result


def parse_lrclib_lyricsfile(yaml_text: str, duration_ms: int | None = None) -> ParsedLyrics | None:
    """An unusable lyricsfile must not prevent trying syncedLyrics or plainLyrics."""
    if not isinstance(yaml_text, str):
        return None
    try:
        data = yaml.load(yaml_text, Loader=_TextLoader)
        if not isinstance(data, dict) or not isinstance(data.get("lines"), list):
            return None
        rows = data["lines"]
        starts = [max(0, _ms(row["start_ms"])) for row in rows]
        if starts != sorted(starts):
            return None
        lines = []
        for i, row in enumerate(rows):
            begin = starts[i]
            fallback = starts[i + 1] if i + 1 < len(rows) else _last_end(begin, duration_ms)
            end = max(begin, _ms(row.get("end_ms")) or fallback)
            items = row.get("words") or []
            spans = []
            for j, item in enumerate(items):
                start = max(0, _ms(item["start_ms"]))
                next_start = _ms(items[j + 1]["start_ms"]) if j + 1 < len(items) else end
                stop = max(start, _ms(item.get("end_ms")) or next_start)
                if item.get("text") is not None:
                    spans.append(WordSpan(start, stop, str(item["text"])))
            text = str(row.get("text") or "".join(span.text for span in spans)).strip()
            if text:
                lines.append(CanonicalLine(f"L{len(lines) + 1}", begin, end, text, words=spans))
        return _result(lines, True) if lines else None
    except (yaml.YAMLError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        return None
