"""Deterministic Apple/AMLL TTML, LRC and plain-text exports."""

import re
from collections.abc import Sequence
from itertools import groupby
from xml.etree import ElementTree as ET

from ..models import (
    BgVocalSpan,
    CanonicalLine,
    LanguageOverlayRecord,
    TimingTrackRecord,
    TrackRecord,
    WordSpan,
    format_lrc_time,
    format_ttml_time,
)
from ._xml import ITUNES, NAMESPACES, TTS

# XML 1.0 excludes these characters even as numeric character references.
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _translations(
    overlays: Sequence[LanguageOverlayRecord], langs: list[str] | None
) -> list[LanguageOverlayRecord]:
    available = {o.lang_code: o for o in overlays if o.overlay_type == "translation"}
    if langs is None:
        return list(available.values())
    return [available[lang] for lang in dict.fromkeys(langs) if lang in available]


def _add_apple(metadata: ET.Element, overlays: list[LanguageOverlayRecord]) -> None:
    apple = ET.SubElement(metadata, "iTunesMetadata", xmlns=ITUNES)
    for kind, tag in (("translation", "translation"), ("roman", "transliteration")):
        selected = [o for o in overlays if o.overlay_type == kind]
        if not selected:
            continue
        container = ET.SubElement(apple, tag + "s")
        for overlay in selected:
            attrs = {"type": "subtitle"} if kind == "translation" else {}
            attrs["xml:lang"] = overlay.lang_code
            entry = ET.SubElement(container, tag, attrs)
            for key, value in overlay.lines_map.items():
                ET.SubElement(entry, "text", {"for": key}).text = value


def _add_metadata(
    metadata: ET.Element,
    track: TrackRecord,
    timing: TimingTrackRecord,
    active: list[LanguageOverlayRecord],
) -> None:
    def meta(key: str, value: str) -> None:
        ET.SubElement(metadata, "amll:meta", key=key, value=str(value))

    for agent in timing.agents:
        node = ET.SubElement(metadata, "ttm:agent", {"type": agent.type, "xml:id": agent.id})
        if agent.name:
            ET.SubElement(node, "ttm:name", type="full").text = agent.name

    meta("musicName", track.title)
    meta("artists", track.artist)
    meta("album", track.album)
    for key, value in (
        ("isrc", track.isrc),
        ("ncmMusicId", track.ncm_id),
        ("qqMusicId", track.qq_id),
        ("spotifyId", track.spotify_id),
        ("appleMusicId", track.apple_music_id),
    ):
        if value:
            meta(key, value)

    meta("timingTier", timing.timing_tier)
    meta("timingSource", timing.timing_source)
    if timing.semantic_source:
        meta("semanticSource", timing.semantic_source)
    for overlay in active:
        meta(f"overlaySource:{overlay.overlay_type}:{overlay.lang_code}", overlay.source)
    if active:
        meta("overlaySource", ",".join(dict.fromkeys(o.source for o in active)))


def _times(start: int, end: int) -> dict[str, str]:
    return {"begin": format_ttml_time(start), "end": format_ttml_time(end)}


def _readings(text: str, tokens: list[dict]) -> list[tuple[int, int, str]]:
    """Locate each reading in the text, or none if the tokens belong to another text."""
    bases = "".join(token["base"] for token in tokens)
    if bases.strip() != text.strip():
        return []
    position = len(bases.lstrip()) - len(bases) + len(text) - len(text.lstrip())
    marks = []
    for token in tokens:
        end = position + len(token["base"])
        if token.get("ruby") and token["base"].strip() and 0 <= position < end <= len(text):
            marks.append((position, end, token["ruby"]))
        position = end
    return marks


def _letter_times(
    text: str, words: list[WordSpan], marks: list[tuple[int, int, str]]
) -> tuple[list[int], list[int]]:
    """Share each word's time among its letters, by the length of what is sung."""
    weights = [0 if c.isspace() else 8 if c.isalnum() else 1 for c in text]
    for start, end, reading in marks:
        weights[start:end] = [8 * len(reading) // (end - start) or 1] * (end - start)
    begins, ends = [], []
    position = 0
    for word in words:
        own = weights[position:position + len(word.text)]
        position += len(own)
        total, done = sum(own) or 1, 0
        for weight in own:
            begins.append(word.begin_ms + (word.end_ms - word.begin_ms) * done // total)
            done += weight
            ends.append(word.begin_ms + (word.end_ms - word.begin_ms) * done // total)
    return begins, ends


def _add_literal(node: ET.Element, text: str) -> None:
    if len(node):
        node[-1].tail = (node[-1].tail or "") + text
    else:
        node.text = (node.text or "") + text


def _add_ruby(
    node: ET.Element, text: str, words: list[WordSpan], marks: list[tuple[int, int, str]]
) -> None:
    # One span for the whole line only repeats the line's time. Sharing it among
    # the pieces would invent word timing.
    if len(words) == 1 and marks[0][:2] != (0, len(text.rstrip())):
        words = []
    begins, ends = _letter_times(text, words, marks)

    def times(start: int, end: int) -> dict[str, str]:
        return _times(begins[start], ends[end - 1]) if words else {}

    # Plain text is cut where a word or a reading begins or ends.
    cuts = {0, len(text)}
    position = 0
    for word in words:
        position += len(word.text)
        cuts.add(position)
    for start, end, _ in marks:
        cuts = {cut for cut in cuts if not start < cut < end} | {start, end}
    readings = {start: reading for start, _, reading in marks}
    edges = sorted(cuts)
    for start, end in zip(edges, edges[1:]):
        piece = text[start:end]
        if reading := readings.get(start):
            container = ET.SubElement(node, "span", {"tts:ruby": "container"})
            ET.SubElement(container, "span", {"tts:ruby": "base"}).text = piece
            above = ET.SubElement(container, "span", {"tts:ruby": "textContainer"})
            attrs = {"tts:ruby": "text", **times(start, end)}
            ET.SubElement(above, "span", attrs).text = reading
        elif words and piece.strip():
            ET.SubElement(node, "span", times(start, end)).text = piece
        else:
            _add_literal(node, piece)


def _add_lyrics(
    node: ET.Element,
    vocal: CanonicalLine | BgVocalSpan,
    word_sync: bool,
    tokens: list[dict] | None = None,
) -> None:
    words = vocal.words if word_sync else []
    text = "".join(word.text for word in words) if words else vocal.text
    if marks := _readings(text, tokens or []):
        _add_ruby(node, text, words, marks)
    elif words:
        for word in words:
            ET.SubElement(node, "span", _times(word.begin_ms, word.end_ms)).text = word.text
    else:
        node.text = vocal.text


def _add_inline(
    node: ET.Element, key: str, overlays: list[LanguageOverlayRecord]
) -> None:
    for overlay in overlays:
        if key in overlay.lines_map:
            attrs = {"ttm:role": f"x-{overlay.overlay_type}", "xml:lang": overlay.lang_code}
            ET.SubElement(node, "span", attrs).text = overlay.lines_map[key]


def compile_ttml(
    track: TrackRecord,
    timing: TimingTrackRecord,
    overlays: Sequence[LanguageOverlayRecord] = (),
    *,
    langs: list[str] | None = None,
    include_roman: bool = True,
    include_ruby: bool = False,
    style: str = "both",
) -> str:
    """Select translations in requested order, independently of roman and ruby."""
    if style not in ("both", "apple", "amll"):
        raise ValueError(f"Unknown TTML style: {style!r}")
    translations = _translations(overlays, langs)
    roman = [o for o in overlays if include_roman and o.overlay_type == "roman"]
    ruby = [o for o in overlays if include_ruby and o.overlay_type == "ruby"]
    inline = roman + translations if style in ("both", "amll") else []

    attrs = {("xmlns:" + p if p else "xmlns"): uri for p, uri in NAMESPACES.items()}
    if ruby:
        attrs["xmlns:tts"] = TTS
    attrs["xml:lang"] = track.primary_lang or "und"
    attrs["itunes:timing"] = "Word" if timing.has_word_sync else "Line"
    root = ET.Element("tt", attrs)
    readings = {key: tokens for o in ruby for key, tokens in o.lines_map.items()}
    metadata = ET.SubElement(ET.SubElement(root, "head"), "metadata")
    _add_metadata(metadata, track, timing, translations + roman + ruby)
    if style in ("both", "apple") and (translations or roman):
        _add_apple(metadata, translations + roman)

    duration = max((line.end_ms for line in timing.lines), default=0)
    body = ET.SubElement(root, "body", dur=format_ttml_time(max(duration, track.duration_ms)))
    for part, group in groupby(timing.lines, key=lambda line: line.song_part):
        lines = list(group)
        bounds = _times(min(line.begin_ms for line in lines), max(line.end_ms for line in lines))
        if part is not None:
            bounds["itunes:song-part"] = part
        div = ET.SubElement(body, "div", bounds)
        for line in lines:
            attrs = _times(line.begin_ms, line.end_ms)
            attrs.update({"ttm:agent": line.agent, "itunes:key": line.id})
            p = ET.SubElement(div, "p", attrs)
            _add_lyrics(p, line, timing.has_word_sync, readings.get(line.id))
            if line.bg is not None:
                bg = line.bg
                attrs = {"ttm:role": "x-bg", **_times(bg.begin_ms, bg.end_ms)}
                span = ET.SubElement(p, "span", attrs)
                _add_lyrics(span, bg, True, readings.get(line.id + "#bg"))
                _add_inline(span, line.id + "#bg", inline)
            _add_inline(p, line.id, inline)

    xml = ET.tostring(root, encoding="unicode").replace("\r", "&#13;")
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + _INVALID_XML.sub("\ufffd", xml)


def compile_plain(timing: TimingTrackRecord) -> str:
    """Return just the lead lines, matching the LRCLIB plainLyrics field."""
    return "\n".join(line.text for line in timing.lines)


def _elrc_time(ms: int) -> str:
    return "<" + format_lrc_time(ms)[1:-1] + ">"


def compile_lrc(
    track: TrackRecord,
    timing: TimingTrackRecord,
    overlays: Sequence[LanguageOverlayRecord] = (),
    *,
    langs: list[str] | None = None,
    word_sync: bool = False,
) -> str:
    """Return LRCLIB-style lines without file headers, optionally enhanced LRC."""
    if timing.timing_tier == "plain_unsynced":
        return ""
    translations = _translations(overlays, langs) if langs else []
    rows = []
    for line in timing.lines:
        stamp = format_lrc_time(line.begin_ms)
        if word_sync and timing.has_word_sync and line.words:
            text = "".join(_elrc_time(w.begin_ms) + w.text for w in line.words)
            text += _elrc_time(line.words[-1].end_ms)
        else:
            text = line.text
        rows.append(f"{stamp} {text}")
        for overlay in translations:
            translation = overlay.lines_map.get(line.id)
            if translation:
                rows.append(f"{stamp} {translation}")
    return "\n".join(rows)
