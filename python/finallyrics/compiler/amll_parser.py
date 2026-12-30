"""Read AMLL and Apple Music TTML, including documents with namespace resets."""

from dataclasses import dataclass, field
from typing import Any
from xml.etree import ElementTree as ET

from ..models import AgentDef, BgVocalSpan, CanonicalLine, WordSpan
from ._xml import attr, interval, local


@dataclass(slots=True)
class ParsedTTML:
    lines: list[CanonicalLine] = field(default_factory=list)
    agents: list[AgentDef] = field(default_factory=list)
    overlays: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    meta: dict[str, list[str]] = field(default_factory=dict)
    primary_lang: str | None = None
    has_word_sync: bool = False


def _content(element: ET.Element) -> str:
    return "".join(element.itertext()).strip()


def _read_metadata(head: ET.Element, result: ParsedTTML) -> None:
    for node in head.iter():
        tag = local(node.tag)
        if tag == "agent" and (agent_id := attr(node, "id")):
            name = next((_content(c) for c in node if local(c.tag) == "name"), None)
            result.agents.append(AgentDef.from_dict({
                "id": agent_id, "type": attr(node, "type") or "person", "name": name
            }))
        elif tag == "meta" and (key := attr(node, "key")):
            result.meta.setdefault(key, []).append(attr(node, "value") or _content(node))
        elif tag in ("translation", "transliteration"):
            kind = "translation" if tag == "translation" else "roman"
            lang = attr(node, "lang") or "und"
            for text in node:
                if local(text.tag) == "text" and (key := attr(text, "for")):
                    result.overlays.setdefault((kind, lang), {})[key] = _content(text)


def _literal(text: str | None) -> str:
    # Preserve actual inter-word spaces, ignoring indentation in pretty-printed XML.
    if not text or ("\n" in text and not text.strip()):
        return ""
    return text


def _read_ruby(node: ET.Element) -> tuple[str, str, tuple[int, int] | None]:
    """Return the base, its reading and when it is sung."""
    parts = [(attr(part, "ruby"), part) for part in node.iter()]
    base = "".join("".join(part.itertext()) for kind, part in parts if kind == "base")
    texts = [part for kind, part in parts if kind == "text"]
    timed = [interval(part) for part in texts if attr(part, "begin") is not None]
    times = (timed[0][0], timed[-1][1]) if timed else None
    return base, "".join("".join(part.itertext()) for part in texts).strip(), times


def _read_vocal(
    node: ET.Element, key: str, result: ParsedTTML, parent_times: tuple[int, int] | None = None
) -> CanonicalLine:
    words: list[WordSpan] = []
    prefix = _literal(node.text)
    readings: list[tuple[int, str, str]] = []
    bg_node = None
    for child in node:
        role = attr(child, "role")
        if role == "x-bg":
            bg_node = child
        elif role in ("x-translation", "x-roman"):
            kind = role.removeprefix("x-")
            lang = attr(child, "lang") or "und"
            result.overlays.setdefault((kind, lang), {})[key] = _content(child)
        elif attr(child, "ruby") == "container":
            base, reading, times = _read_ruby(child)
            if reading:
                position = sum(len(w.text) for w in words) + len(prefix)
                readings.append((position, base, reading))
            if times:
                words.append(WordSpan(*times, prefix + base))
                prefix = ""
            elif words:
                words[-1].text += base
            else:
                prefix += base
        elif local(child.tag) == "span" and attr(child, "begin") is not None:
            start, end = interval(child)
            words.append(WordSpan(start, end, prefix + "".join(child.itertext())))
            prefix = ""
        else:
            literal = "\n" if local(child.tag) == "br" else "".join(child.itertext())
            if words:
                words[-1].text += literal
            else:
                prefix += literal

        tail = _literal(child.tail)
        if words:
            words[-1].text += tail
        else:
            prefix += tail

    # A background span can inherit the enclosing line's interval, or just
    # contain timed words. Never stretch the lead to cover the background.
    begin, end = parent_times or (None, None)
    if words:
        result.has_word_sync = True
        begin, end = words[0].begin_ms, words[-1].end_ms
    times = interval(node, begin, end)
    text = "".join(w.text for w in words) if words else prefix
    line = CanonicalLine(key, *times, text.strip(), words=words)
    if readings:
        tokens = []
        position = len(text) - len(text.lstrip())
        for start, base, reading in readings:
            if start > position:
                tokens.append({"base": text[position:start]})
            tokens.append({"base": base, "ruby": reading})
            position = start + len(base)
        if rest := text[position:].rstrip():
            tokens.append({"base": rest})
        lang = result.primary_lang or "ja"
        result.overlays.setdefault(("ruby", lang), {})[key] = tokens
    if bg_node is not None:
        bg = _read_vocal(bg_node, key + "#bg", result, times)
        line.bg = BgVocalSpan(bg.begin_ms, bg.end_ms, bg.text, bg.words)
    return line


def _read_body(node: ET.Element, result: ParsedTTML, part: str | None = None) -> None:
    part = attr(node, "song-part") or attr(node, "songPart") or part
    for child in node:
        tag = local(child.tag)
        if tag == "div":
            _read_body(child, result, part)
        elif tag == "p":
            key = attr(child, "key") or f"L{len(result.lines) + 1}"
            line = _read_vocal(child, key, result)
            line.agent = attr(child, "agent") or "v1"
            line.song_part = attr(child, "song-part") or attr(child, "songPart") or part
            result.lines.append(line)


def parse_ttml_to_canonical(xml_text: str) -> ParsedTTML:
    root = ET.fromstring(xml_text)
    if local(root.tag) != "tt":
        raise ValueError("Expected a TTML <tt> root")
    result = ParsedTTML(
        primary_lang=attr(root, "lang"),
        has_word_sync=(attr(root, "timing") or "").lower() == "word",
    )
    for child in root:
        if local(child.tag) == "head":
            _read_metadata(child, result)
        elif local(child.tag) == "body":
            _read_body(child, result)

    declared = {a.id for a in result.agents}
    for line in result.lines:
        if line.agent not in declared:
            result.agents.append(AgentDef(line.agent))
            declared.add(line.agent)
    return result
