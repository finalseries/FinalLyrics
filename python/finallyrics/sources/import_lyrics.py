"""Store overlays only when their corresponding timing skeleton was accepted."""

from __future__ import annotations

import re
from types import SimpleNamespace
from xml.etree import ElementTree as ET

from finallyrics.db import LyricsDatabase
from finallyrics.models import TIMING_TIER_RANKS, CanonicalLine, WordSpan, parse_ttml_time
from finallyrics.sources.credits import credit_line_ids
from finallyrics.sources.lrc_parser import ParsedLyrics


def _fallback_ttml(xml_text: str) -> SimpleNamespace:
    """Minimal AMLL reader for installations without the compiler package."""
    root = ET.fromstring(xml_text)
    lines = []
    overlays = {}
    meta = {}
    for node in root.iter():
        name = node.tag.split("}")[-1]
        if name == "meta" and node.get("key"):
            meta.setdefault(node.get("key"), []).append(node.get("value") or node.text or "")
        if name != "p":
            continue
        key = f"L{len(lines) + 1}"
        text = node.text or ""
        words = []
        for child in node:
            attrs = {k.split("}")[-1]: v for k, v in child.attrib.items()}
            role = attrs.get("role")
            content = "".join(child.itertext())
            if role in ("x-translation", "x-roman"):
                overlay = (role[2:], attrs.get("lang", "und"))
                overlays.setdefault(overlay, {})[key] = content
            elif role != "x-bg":
                text += content
                if "begin" in attrs and "end" in attrs:
                    words.append(WordSpan(parse_ttml_time(attrs["begin"]),
                                          parse_ttml_time(attrs["end"]), content + (child.tail or "")))
            text += child.tail or ""
        start = parse_ttml_time(node.get("begin", words[0].begin_ms if words else 0))
        end = parse_ttml_time(node.get("end", words[-1].end_ms if words else start))
        lines.append(CanonicalLine(key, start, max(start, end), text.strip(), words=words))
    return SimpleNamespace(lines=lines, meta=meta, agents=[], overlays=overlays,
                           primary_lang=None, has_word_sync=any(line.words for line in lines))


def _drop_credits(db: LyricsDatabase, track_id: int, lines: list[CanonicalLine]) -> list[CanonicalLine]:
    """Remaining lines keep their IDs, so overlay keys stay valid."""
    track = db.get_track(track_id)
    drop = credit_line_ids(lines, track.title, track.artist) if track else set()
    return [line for line in lines if line.id not in drop]


def _only(lines_map: dict, lines: list[CanonicalLine]) -> dict:
    kept = {line.id for line in lines}
    return {key: value for key, value in lines_map.items() if key.removesuffix("#bg") in kept}


def _roman_lang(lang: str, primary: str | None, lines_map: dict) -> str | None:
    """Name the script of an unlabelled romanization, or None for kana readings."""
    text = "".join(lines_map.values())
    if len(re.findall("[A-Za-z]", text)) <= len(re.findall("[\u3040-\u30ff]", text)):
        return None
    if lang.endswith("-jyutping"):
        return "yue-Latn"
    if lang == "und" or "-" not in lang:
        base = (primary or lang).split("-")[0]
        return "und" if base == "und" else f"{base}-Latn"
    return lang


def import_ttml(db: LyricsDatabase, track_id: int, xml_text: str, source: str) -> bool:
    try:
        from finallyrics.compiler.amll_parser import parse_ttml_to_canonical
    except ImportError:
        parse_ttml_to_canonical = _fallback_ttml

    parsed = parse_ttml_to_canonical(xml_text)
    timed = _drop_credits(db, track_id, parsed.lines)
    if not any(line.text for line in timed):
        raise ValueError("TTML has no lyrics")
    tier = "human_verified"
    if source.startswith("local_sidecar:"):
        declared = parsed.meta.get("timingTier", [""])[0]
        if declared in TIMING_TIER_RANKS:
            tier = declared
    current = db.get_timing_track(track_id)
    if current and (current.is_locked or current.timing_source == "human"):
        return False
    if not db.upsert_timing_track(track_id=track_id, timing_tier=tier, timing_source=source,
                                  lines=timed, agents=parsed.agents,
                                  has_word_sync=parsed.has_word_sync):
        return False
    track = db.get_track(track_id)
    primary = parsed.primary_lang or (track.primary_lang if track else None)
    for (kind, lang), lines in parsed.overlays.items():
        if kind == "roman" and (lang := _roman_lang(lang, primary, lines)) is None:
            continue
        db.upsert_language_overlay(track_id=track_id, lang_code=lang, overlay_type=kind,
                                   lines_map=_only(lines, timed), source=source)
    if parsed.primary_lang:
        with db._conn:
            db._conn.execute("UPDATE tracks SET primary_lang = COALESCE(primary_lang, ?) WHERE id = ?",
                             (parsed.primary_lang, track_id))
    return True


def import_lyrics(db: LyricsDatabase, track_id: int, parsed: ParsedLyrics, source: str) -> bool:
    timed = _drop_credits(db, track_id, parsed.lines)
    if not timed or not db.upsert_timing_track(
        track_id=track_id, timing_tier=parsed.timing_tier, timing_source=source,
        lines=timed, has_word_sync=parsed.has_word_sync,
    ):
        return False
    for lang, lines in parsed.translations.items():
        db.upsert_language_overlay(track_id=track_id, lang_code=lang, overlay_type="translation",
                                   lines_map=_only(lines, timed), source="local_lrc_bilingual" if source.startswith("local") else source)
    return True
