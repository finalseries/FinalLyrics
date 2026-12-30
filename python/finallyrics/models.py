"""Canonical data models, time formatting, and text normalization for FinalLyrics."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

TIMING_TIER_RANKS: dict[str, int] = {
    "human_verified": 4,
    "forced_aligned": 3,
    "converted_elrc": 2,
    "line_synced": 1,
    "plain_unsynced": 0,
}

VALID_SONG_PARTS: frozenset[str] = frozenset(
    {
        "Intro",
        "Verse",
        "PreChorus",
        "Chorus",
        "Bridge",
        "Refrain",
        "Instrumental",
        "Outro",
    }
)

VALID_AGENT_TYPES: frozenset[str] = frozenset({"person", "group", "other"})
VALID_OVERLAY_TYPES: frozenset[str] = frozenset({"translation", "roman", "ruby"})

_WS_RE = re.compile(r"\s+")
_PAREN_SUFFIX_RE = re.compile(r"\s*[\(\[（【][^)\]）】]*[\)\]）】]\s*")
_FEAT_RE = re.compile(r"\s+(?:feat\.?|ft\.?|featuring)\s+.*$", re.IGNORECASE)
_TIME_COLON_RE = re.compile(
    r"^(?:(?P<h>\d+):)?(?P<m>\d{1,3}):(?P<s>\d{1,2})(?:[.,](?P<f>\d{1,6}))?$"
)
_TIME_SEC_RE = re.compile(r"^(?P<s>\d+)(?:[.,](?P<f>\d{1,6}))?s?$")


def normalize_key(text: str | None) -> str:
    """Normalize metadata strings (NFKC, casefold, collapsed whitespace) for indexing."""
    if not text:
        return ""
    norm = unicodedata.normalize("NFKC", text).casefold().strip()
    return _WS_RE.sub(" ", norm)


def strip_title_qualifiers(title: str | None) -> str:
    """Strip parenthetical suffixes and feat. tags for relaxed fallback matching."""
    if not title:
        return ""
    cleaned = _FEAT_RE.sub("", title)
    cleaned = _PAREN_SUFFIX_RE.sub(" ", cleaned)
    return normalize_key(cleaned)


def format_ttml_time(ms: int) -> str:
    """Format integer milliseconds into deterministic TTML timestamp MM:SS.mmm or HH:MM:SS.mmm."""
    if ms < 0:
        ms = 0
    total_seconds, millis = divmod(int(ms), 1000)
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}.{millis:03d}"
    return f"{minutes:02d}:{seconds:02d}.{millis:03d}"


def format_lrc_time(ms: int) -> str:
    """Format integer milliseconds into standard LRC timestamp [MM:SS.xx]."""
    if ms < 0:
        ms = 0
    total_centis = round(ms / 10.0)
    total_seconds, centis = divmod(total_centis, 100)
    minutes, seconds = divmod(total_seconds, 60)
    return f"[{minutes:02d}:{seconds:02d}.{centis:02d}]"


def parse_ttml_time(value: str | int | float) -> int:
    """Parse TTML/LRC timestamp strings ('01:23.456', '01:23.45', '00:01:23.4', '12.5s') into ms."""
    if isinstance(value, (int, float)):
        return max(0, round(float(value)))
    raw = str(value).strip()
    if not raw:
        raise ValueError("Empty timestamp string")
    if raw.endswith("ms"):
        return max(0, round(float(raw[:-2].strip())))
    m = _TIME_COLON_RE.match(raw)
    if m:
        hours = int(m.group("h") or 0)
        minutes = int(m.group("m"))
        seconds = int(m.group("s"))
        frac = m.group("f") or "0"
        frac_ms = round(int(frac) * (10 ** (3 - len(frac))))
        return max(0, ((hours * 3600 + minutes * 60 + seconds) * 1000) + frac_ms)
    m2 = _TIME_SEC_RE.match(raw)
    if m2:
        seconds = int(m2.group("s"))
        frac = m2.group("f") or "0"
        frac_ms = round(int(frac) * (10 ** (3 - len(frac))))
        return max(0, seconds * 1000 + frac_ms)
    raise ValueError(f"Unrecognized timestamp format: {value!r}")


@dataclass(slots=True)
class WordSpan:
    begin_ms: int
    end_ms: int
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "begin_ms": int(self.begin_ms),
            "end_ms": int(self.end_ms),
            "text": self.text,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WordSpan:
        return cls(
            begin_ms=int(data["begin_ms"]),
            end_ms=int(data["end_ms"]),
            text=str(data["text"]),
        )


@dataclass(slots=True)
class BgVocalSpan:
    begin_ms: int
    end_ms: int
    text: str
    words: list[WordSpan] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "begin_ms": int(self.begin_ms),
            "end_ms": int(self.end_ms),
            "text": self.text,
            "words": [w.to_dict() for w in self.words],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BgVocalSpan:
        return cls(
            begin_ms=int(data["begin_ms"]),
            end_ms=int(data["end_ms"]),
            text=str(data.get("text", "")),
            words=[WordSpan.from_dict(w) for w in data.get("words", [])],
        )


@dataclass(slots=True)
class CanonicalLine:
    id: str
    begin_ms: int
    end_ms: int
    text: str
    agent: str = "v1"
    song_part: str | None = None
    words: list[WordSpan] = field(default_factory=list)
    bg: BgVocalSpan | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id,
            "begin_ms": int(self.begin_ms),
            "end_ms": int(self.end_ms),
            "text": self.text,
            "agent": self.agent or "v1",
            "song_part": self.song_part,
            "words": [w.to_dict() for w in self.words],
            "bg": self.bg.to_dict() if self.bg is not None else None,
        }
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CanonicalLine:
        bg_raw = data.get("bg")
        return cls(
            id=str(data["id"]),
            begin_ms=int(data["begin_ms"]),
            end_ms=int(data["end_ms"]),
            text=str(data.get("text", "")),
            agent=str(data.get("agent") or "v1"),
            song_part=data.get("song_part"),
            words=[WordSpan.from_dict(w) for w in data.get("words", [])],
            bg=BgVocalSpan.from_dict(bg_raw) if isinstance(bg_raw, dict) else None,
        )


@dataclass(slots=True)
class AgentDef:
    id: str
    type: str = "person"
    name: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "id": self.id,
            "type": self.type if self.type in VALID_AGENT_TYPES else "person",
        }
        if self.name:
            d["name"] = self.name
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AgentDef:
        t = str(data.get("type", "person"))
        return cls(
            id=str(data["id"]),
            type=t if t in VALID_AGENT_TYPES else "person",
            name=data.get("name"),
        )


@dataclass(slots=True)
class RubyToken:
    base: str
    ruby: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"base": self.base}
        if self.ruby:
            d["ruby"] = self.ruby
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RubyToken:
        return cls(base=str(data["base"]), ruby=data.get("ruby"))


@dataclass(slots=True)
class SectionSpan:
    part: str
    start_line: str
    end_line: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "part": self.part,
            "start_line": self.start_line,
            "end_line": self.end_line,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SectionSpan:
        return cls(
            part=str(data["part"]),
            start_line=str(data["start_line"]),
            end_line=str(data["end_line"]),
        )


@dataclass(slots=True)
class BgPatchHint:
    text: str
    position: str = "suffix"

    def to_dict(self) -> dict[str, Any]:
        return {"text": self.text, "position": self.position}

    @classmethod
    def from_dict(cls, data: dict[str, Any] | str) -> BgPatchHint:
        if isinstance(data, str):
            return cls(text=data, position="suffix")
        return cls(
            text=str(data["text"]),
            position=str(data.get("position", "suffix")),
        )


@dataclass(slots=True)
class RomanPatch:
    lang: str
    lines: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"lang": self.lang, "lines": dict(self.lines)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RomanPatch:
        return cls(
            lang=str(data["lang"]),
            lines={str(k): str(v) for k, v in (data.get("lines") or {}).items()},
        )


@dataclass(slots=True)
class SemanticPatch:
    track_id: int | None = None
    primary_lang: str | None = None
    agents: list[AgentDef] = field(default_factory=lambda: [AgentDef(id="v1", type="person")])
    sections: list[SectionSpan] = field(default_factory=list)
    line_agents: dict[str, str] = field(default_factory=dict)
    bg_spans: dict[str, BgPatchHint] = field(default_factory=dict)
    translations: dict[str, dict[str, str]] = field(default_factory=dict)
    roman: RomanPatch | None = None
    ruby: dict[str, list[RubyToken]] | None = None
    source: str = "llm:unknown"

    def to_dict(self) -> dict[str, Any]:
        return {
            "track_id": self.track_id,
            "primary_lang": self.primary_lang,
            "agents": [a.to_dict() for a in self.agents],
            "sections": [s.to_dict() for s in self.sections],
            "line_agents": dict(self.line_agents),
            "bg_spans": {k: v.to_dict() for k, v in self.bg_spans.items()},
            "translations": {lang: dict(lines) for lang, lines in self.translations.items()},
            "roman": self.roman.to_dict() if self.roman else None,
            "ruby": (
                {lid: [t.to_dict() for t in toks] for lid, toks in self.ruby.items()}
                if self.ruby
                else None
            ),
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any], default_source: str = "llm:unknown") -> SemanticPatch:
        agents_raw = data.get("agents") or [{"id": "v1", "type": "person"}]
        roman_raw = data.get("roman")
        ruby_raw = data.get("ruby")
        ruby_parsed: dict[str, list[RubyToken]] | None = None
        if isinstance(ruby_raw, dict) and ruby_raw:
            ruby_parsed = {
                str(lid): [RubyToken.from_dict(t) for t in toks]
                for lid, toks in ruby_raw.items()
                if isinstance(toks, list)
            }
        return cls(
            track_id=int(data["track_id"]) if data.get("track_id") is not None else None,
            primary_lang=data.get("primary_lang"),
            agents=[AgentDef.from_dict(a) for a in agents_raw],
            sections=[SectionSpan.from_dict(s) for s in (data.get("sections") or [])],
            line_agents={str(k): str(v) for k, v in (data.get("line_agents") or {}).items()},
            bg_spans={
                str(k): BgPatchHint.from_dict(v)
                for k, v in (data.get("bg_spans") or {}).items()
                if v
            },
            translations={
                str(lang): {str(lid): str(txt) for lid, txt in (lmap or {}).items()}
                for lang, lmap in (data.get("translations") or {}).items()
                if isinstance(lmap, dict)
            },
            roman=RomanPatch.from_dict(roman_raw) if isinstance(roman_raw, dict) and roman_raw.get("lang") else None,
            ruby=ruby_parsed,
            source=str(data.get("source") or default_source),
        )


@dataclass(slots=True)
class TrackRecord:
    id: int
    title: str
    artist: str
    album: str
    duration_ms: int
    isrc: str | None = None
    apple_music_id: str | None = None
    spotify_id: str | None = None
    ncm_id: str | None = None
    qq_id: str | None = None
    lrclib_id: int | None = None
    musicbrainz_track_id: str | None = None
    audio_path: str | None = None
    audio_mtime_ns: int | None = None
    audio_size_bytes: int | None = None
    sidecar_ttml_path: str | None = None
    instrumental: bool = False
    primary_lang: str | None = None


@dataclass(slots=True)
class TimingTrackRecord:
    track_id: int
    timing_tier: str
    tier_rank: int
    timing_source: str
    has_word_sync: bool
    raw_skeleton: list[CanonicalLine]
    lines: list[CanonicalLine]
    agents: list[AgentDef]
    semantic_source: str | None = None
    alignment_confidence: float | None = None
    is_locked: bool = False
    lyrics_source: str | None = None


@dataclass(slots=True)
class LanguageOverlayRecord:
    id: int
    track_id: int
    lang_code: str
    overlay_type: str
    lines_map: dict[str, Any]
    source: str
    is_locked: bool = False
