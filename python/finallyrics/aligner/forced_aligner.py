"""Track B alignment and guarded upgrades from plain or line-synced lyrics."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, replace
from statistics import fmean

_CREDIT_LINE_RE = re.compile(
    r"^\s*(?:作[詞词曲]|編曲|编曲|製作人|制作人|混音|母帶|母带|錄音|录音|和聲|和声|吉他|弦樂|弦乐|出品|發行|发行|監製|监制|演唱|歌手|詞|词|曲|OP|SP|Lyricist|Composer|Arranger|Producer)\s*[:：/]",
    re.IGNORECASE,
)
from typing import Literal

from finallyrics.db import LyricsDatabase
from finallyrics.models import CanonicalLine, TimingTrackRecord, TrackRecord, WordSpan

from .ctc import MMS, Match, align_window
from .stable import StableAligner
from .sustain import sustain_words, vocal_level
from .tokenizer import romanize_tokens_for_mms, tokenize_lyric_line
from .vocal_separator import SAMPLE_RATE, VocalSeparator

logger = logging.getLogger(__name__)

# Nobody holds one word this long. The aligner stretched it over an instrumental break.
_WORD_MAX_MS = 10_000
_WORD_KEPT_MS = 3_000
_GAP_LINE_MIN_MS = 400
_GAP_LINE_MAX_MS = 8000


@dataclass(slots=True)
class AlignResult:
    track_id: int
    status: Literal["aligned", "fallback", "skipped", "failed"]
    timing_tier: str | None = None
    timing_source: str | None = None
    alignment_confidence: float | None = None
    reason: str | None = None
    lines: list[CanonicalLine] = field(default_factory=list)


@dataclass(slots=True)
class BatchAlignSummary:
    processed: int = 0
    aligned: int = 0
    fallback: int = 0
    skipped: int = 0
    failed: int = 0
    errors: dict[int, str] = field(default_factory=dict)


def _distribute(tokens: list[str], begin: int, end: int) -> list[WordSpan]:
    """Share an existing non-vocal interval proportionally, without acoustic votes."""
    total = sum(map(len, tokens))
    count = 0
    words = []
    cursor = begin
    for token in tokens:
        count += len(token)
        stop = begin + round((end - begin) * count / total)
        words.append(WordSpan(cursor, stop, token))
        cursor = stop
    return words


def _word_spans(
    tokens: list[str], matches: list[Match | None], begin: int, end: int,
) -> list[WordSpan]:
    """Clamp to the audio and previous end. Unvoiced units use only gaps."""
    words = []
    pending = []
    cursor = begin
    for token, match in zip(tokens, matches, strict=True):
        if match is None:
            pending.append(token)
            continue
        start = min(end, max(cursor, match.begin_ms))
        stop = min(end, max(start, match.end_ms))
        if pending:
            words.extend(_distribute(pending, cursor if words else start, start))
            pending.clear()
        words.append(WordSpan(start, stop, token))
        cursor = stop
    if pending:
        words.extend(_distribute(pending, cursor, cursor if words else end))
    return words


def _fill_gaps(lines: list[CanonicalLine], missed: dict[int, int | None], duration: int) -> bool:
    """Place missed lines of an untimed song between their matched neighbours.

    Each becomes one unsplit line-level span inside the silence the neighbours leave,
    begun at its weak acoustic hint when that lies in the gap. No word times are made up.
    Returns False when a gap is too short to hold its lines.
    """
    index = 0
    while index < len(lines):
        if index not in missed:
            index += 1
            continue
        stop = index
        while stop < len(lines) and stop in missed:
            stop += 1
        count = stop - index
        floor = lines[index - 1].end_ms if index else 0
        ceiling = lines[stop].begin_ms if stop < len(lines) else duration
        if index == 0:  # An intro of unknown length: stay next to the first match.
            floor = max(floor, ceiling - count * _GAP_LINE_MAX_MS)
        if ceiling - floor < count * _GAP_LINE_MIN_MS:
            return False
        hint = missed[index]
        if hint is not None and floor < hint <= ceiling - count * _GAP_LINE_MIN_MS:
            floor = hint
        step = min(_GAP_LINE_MAX_MS, (ceiling - floor) // count)
        for offset in range(count):
            line = lines[index + offset]
            begin = floor + offset * step
            lines[index + offset] = replace(line, begin_ms=begin, end_ms=begin + step,
                                            words=[WordSpan(begin, begin + step, line.text)])
        index = stop
    return True


def _split(matches, units):
    if len(matches) != sum(map(len, units)):
        raise ValueError("Alignment token count mismatch")
    pos = 0
    for line in units:
        yield matches[pos:pos + len(line)]
        pos += len(line)


def _eligible(timing: TimingTrackRecord) -> bool:
    return (
        timing.timing_tier in {"plain_unsynced", "line_synced"}
        and not timing.is_locked and not timing.has_word_sync
        and timing.timing_source != "human"
    )


class ForcedAlignerBackend:
    """Reuse one separator and at most one instance of each aligner per batch."""

    def __init__(
        self, device: str = "cuda", enable_separation: bool = True, min_confidence: float = 0.25,
    ):
        if not 0 <= min_confidence <= 1:
            raise ValueError("min_confidence must be in [0, 1]")
        self.device = device
        self.enable_separation = enable_separation
        self.min_confidence = min_confidence
        self.separator = VocalSeparator(device)
        self._mms = None
        self._stable = None

    def _mms_matches(self, audio, lines, units, windowed, duration):
        if self._mms is None:
            self._mms = MMS(self.device)
        emissions = self._mms.emissions(audio)
        dictionary = self._mms.dictionary
        if not windowed:
            targets = romanize_tokens_for_mms([t for tokens in units for t in tokens])
            matches = align_window(emissions, dictionary, targets, 0, duration)
            return list(_split(matches, units))

        rows = []
        for line, tokens in zip(lines, units, strict=True):
            spellings = romanize_tokens_for_mms(tokens)
            matches = [None] * len(tokens)
            if any(spellings) and 0 <= line.begin_ms < line.end_ms and line.begin_ms < duration:
                try:
                    matches = align_window(
                        emissions, dictionary, spellings, max(0, line.begin_ms - 400),
                        min(duration, line.end_ms + 500),
                    )
                except (ValueError, RuntimeError) as exc:
                    logger.debug("MMS window failed on %s: %s", line.id, exc)
            rows.append(matches)
        return rows

    def _evaluate(self, timing, lines, units, rows, duration, strategy):
        windowed = timing.timing_tier == "line_synced"
        output = []
        scores = []
        failed = vocal = cursor = 0
        missed: dict[int, int | None] = {}
        line_floor = min(self.min_confidence, 0.15)
        for line, tokens, row in zip(lines, units, rows, strict=True):
            is_credit = bool(_CREDIT_LINE_RE.match(line.text))
            voiced = (not is_credit) and any(c.isalnum() for c in line.text)
            vocal += int(voiced)
            words = trim_stretched_words(_word_spans(tokens, row, cursor, duration))
            line_scores = [m.probability for m in row if m is not None]
            if not all(0 <= p <= 1 for p in line_scores):
                raise ValueError("Invalid acoustic probability")
            if voiced:
                scores.extend(line_scores)
            fb_start = max(cursor, line.begin_ms)
            if is_credit and windowed and fb_start < line.end_ms <= duration:
                words = _distribute([line.text], fb_start, line.end_ms)
            elif (not line_scores or fmean(line_scores) < line_floor
                    or words[-1].end_ms <= words[0].begin_ms):
                failed += int(voiced)
                if windowed and fb_start < line.end_ms <= duration:
                    # A missed vocal line keeps its original interval as a single
                    # unsplit span. Never manufacture per-word times for it.
                    pieces = [line.text] if voiced else tokens
                    words = _distribute(pieces, fb_start, line.end_ms)
                else:
                    if voiced:
                        missed[len(output)] = min((m.begin_ms for m in row if m), default=None)
                    words = _distribute(tokens, cursor, cursor)
            if words:
                cursor = words[-1].end_ms
                output.append(replace(line, begin_ms=words[0].begin_ms, end_ms=cursor, words=words))
            else:
                output.append(replace(line, begin_ms=cursor, end_ms=cursor, words=[]))

        confidence = fmean(scores) if scores else 0.0
        if (not vocal or failed * 10 > vocal * 3 or confidence < self.min_confidence
                or not _fill_gaps(output, missed, duration)):
            return AlignResult(
                timing.track_id, "fallback", timing.timing_tier, timing.timing_source, confidence,
                f"{failed}/{vocal} vocal lines failed, confidence {confidence:.3f}",
            )
        frontend = self.separator.model_name if self.enable_separation else "bandpass"
        return AlignResult(
            timing.track_id, "aligned", "forced_aligned", f"forced_align:{frontend}+{strategy}",
            confidence, lines=output,
        )

    def align(self, track: TrackRecord, timing: TimingTrackRecord) -> AlignResult:
        """Times from an aligner, with word ends taken from the vocal itself."""
        lines = timing.raw_skeleton or timing.lines
        if not _eligible(timing) or track.instrumental or not track.audio_path or not lines:
            return AlignResult(track.id, "skipped", timing.timing_tier, timing.timing_source,
                               reason="Protected timing, missing lyrics or no vocal audio")
        units = [tokenize_lyric_line(line.text) for line in lines]
        audio = self.separator.separate(track.audio_path, enable_separation=self.enable_separation)
        duration = round(len(audio) * 1000 / SAMPLE_RATE)
        windowed = timing.timing_tier == "line_synced"
        has_kana = any("\u3040" <= ch <= "\u30ff" for line in lines for ch in line.text)
        # For plain_unsynced OR Japanese Kanji+Kana songs (where uroman uses Mandarin readings),
        # prefer Whisper large-v3-turbo alignment first, then fall back to MMS_FA (and vice versa!).
        prefer_stable = (not windowed) or has_kana

        def _sustained(result: AlignResult) -> AlignResult:
            if result.status != "aligned" or not self.enable_separation:
                return result  # The full mix never falls silent between words.
            return replace(result, lines=sustain_words(result.lines, vocal_level(audio)))

        def _try_stable() -> AlignResult | None:
            try:
                if self._stable is None:
                    self._stable = StableAligner(self.device)
                matches = self._stable.align(audio, units, track.primary_lang)
                attempt = self._evaluate(timing, lines, units, _split(matches, units),
                                         duration, "stable_ts")
                if attempt.status == "aligned":
                    return attempt
            except Exception as exc:
                logger.info("Stable-ts fallback on track %s: %s", track.id, exc)
            return None

        def _try_mms() -> AlignResult:
            try:
                rows = self._mms_matches(audio, lines, units, windowed, duration)
                return self._evaluate(timing, lines, units, rows, duration, "mms_fa")
            except ValueError as exc:
                return AlignResult(track.id, "fallback", timing.timing_tier, timing.timing_source,
                                   reason=str(exc))

        if prefer_stable:
            if (res := _try_stable()) is not None:
                return _sustained(res)
            return _sustained(_try_mms())

        mms_res = _try_mms()
        if mms_res.status == "aligned":
            return _sustained(mms_res)
        if (res := _try_stable()) is not None:
            return _sustained(res)
        return mms_res


def trim_stretched_words(words: list[WordSpan]) -> list[WordSpan]:
    """A stretched first word was sung just before the second; any other, right where it begins."""
    if len(words) < 2:
        return words
    out = []
    for i, word in enumerate(words):
        if word.end_ms - word.begin_ms > _WORD_MAX_MS:
            word = (replace(word, begin_ms=word.end_ms - _WORD_KEPT_MS) if i == 0
                    else replace(word, end_ms=word.begin_ms + _WORD_KEPT_MS))
        out.append(word)
    return out


def align_track_in_db(
    db: LyricsDatabase, track_id: int, aligner: ForcedAlignerBackend,
) -> AlignResult:
    track = db.get_track(track_id)
    timing = db.get_timing_track(track_id)
    if not track or not timing:
        return AlignResult(track_id, "skipped", reason="Missing track or timing record")
    if not _eligible(timing):
        return AlignResult(track_id, "skipped", timing.timing_tier, timing.timing_source,
                           reason="Existing timing is protected or already word-synced")
    result = aligner.align(track, timing)
    if result.status != "aligned":
        return result

    enriched = result.lines
    if len(timing.lines) == len(result.lines):
        enriched = [
            replace(line, agent=old.agent, song_part=old.song_part)
            for line, old in zip(result.lines, timing.lines, strict=True)
        ]
        # Stage 2 may already have split backing vocals from the raw text.
        # Reuse the compiler's exact word-boundary rules for their new times.
        if any(old.bg and not new.bg for old, new in zip(timing.lines, enriched)):
            from finallyrics.compiler.patch_applier import apply_semantic_patch
            from finallyrics.models import BgPatchHint, BgVocalSpan, SemanticPatch

            hints = {
                new.id: BgPatchHint(old.bg.text, "suffix" if new.text.strip().endswith(old.bg.text)
                                   else "prefix")
                for old, new in zip(timing.lines, enriched) if old.bg and not new.bg
            }
            enriched, _ = apply_semantic_patch(enriched, SemanticPatch(bg_spans=hints))
            # A line with no usable word boundary (typically a missed line kept as one
            # span) stays line-level, so it cannot cost the song its other word times.
            enriched = [
                replace(line, text=old.text, words=[WordSpan(line.begin_ms, line.end_ms, old.text)],
                        bg=BgVocalSpan(line.begin_ms, line.end_ms, old.bg.text))
                if line.id in hints and not line.bg else line
                for line, old in zip(enriched, timing.lines, strict=True)
            ]
    # Lock only for the final compare and write. Other workers remain free to
    # acquire a better seed or add human edits throughout GPU inference.
    with db._conn:
        db._conn.execute("BEGIN IMMEDIATE")
        if db.get_timing_track(track_id) != timing or db.get_track(track_id) != track:
            return AlignResult(track_id, "skipped", reason="Track changed during alignment")
        written = db.upsert_timing_track(
            track_id=track_id, timing_tier="forced_aligned", timing_source=result.timing_source,
            raw_skeleton=result.lines, lines=enriched, agents=timing.agents,
            semantic_source=timing.semantic_source, alignment_confidence=result.alignment_confidence,
            has_word_sync=True,
        )
    if not written:
        return AlignResult(track_id, "skipped", reason="Timing upgrade blocked")
    return replace(result, lines=enriched)


def run_batch_alignment(
    db: LyricsDatabase, *, track_ids: list[int] | None = None, limit: int | None = None,
    device: str = "cuda", enable_separation: bool = True, min_confidence: float = 0.25,
) -> BatchAlignSummary:
    if limit is not None and limit < 0:
        raise ValueError("limit must be nonnegative")
    if track_ids is None:
        # Apply the limit after filtering, so already processed songs cannot starve later ones.
        rows = db._conn.execute(
            """SELECT t.id FROM tracks t JOIN timing_tracks s ON t.id = s.track_id
               WHERE s.timing_tier IN ('plain_unsynced', 'line_synced') AND s.is_locked = 0
                 AND s.has_word_sync = 0 AND s.timing_source <> 'human'
                 AND t.instrumental = 0 AND COALESCE(t.audio_path, '') <> ''
               ORDER BY t.id LIMIT ?""", (-1 if limit is None else limit,),
        )
        track_ids = [row[0] for row in rows]
    else:
        track_ids = list(dict.fromkeys(track_ids))[:limit]

    backend = ForcedAlignerBackend(device, enable_separation, min_confidence)
    summary = BatchAlignSummary()
    for track_id in track_ids:
        try:
            result = align_track_in_db(db, track_id, backend)
        except Exception as exc:
            logger.exception("Alignment failed on track %s", track_id)
            result = AlignResult(track_id, "failed", reason=str(exc))
        summary.processed += 1
        setattr(summary, result.status, getattr(summary, result.status) + 1)
        if result.status == "failed":
            summary.errors[track_id] = result.reason or "Unknown alignment error"
    return summary
