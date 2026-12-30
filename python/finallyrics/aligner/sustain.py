"""Move word ends to where the voice stops.

Both aligners find where a word begins far better than where it ends: Whisper drops the held
part of a line's last word, CTC marks little more than its letters. The separated vocal shows
the rest. The numbers below were tuned against human word timings of the same recordings.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import replace

from finallyrics.models import CanonicalLine, WordSpan

from .tokenizer import tokenize_lyric_line
from .vocal_separator import SAMPLE_RATE

HOP_MS = 10
_DROP_DB = 8  # below the loudness of the word itself
_FLOOR_DB = 30  # below the loud parts of the song: separation residue
_DIP_MS = 40
_JOIN_MS = 300  # singers run words together; a shorter gap inside a line is not a rest
_HELD_MAX_MS = 10_000
_SILENT_DB = -80


def vocal_level(audio):
    """Loudness in dB for every 10 ms of the separated vocal."""
    import numpy as np

    hop = SAMPLE_RATE * HOP_MS // 1000
    count = len(audio) // hop
    power = (np.asarray(audio[:count * hop], dtype="f8").reshape(count, hop) ** 2).mean(1)
    if count:
        power = np.convolve(power, np.ones(5) / 5, "same")[:count]
    return 10 * np.log10(power + 1e-10)


def _release(level, floor: float, begin: int, end: int, limit: int) -> int:
    import numpy as np

    first, start = begin // HOP_MS, end // HOP_MS
    stop = min(limit // HOP_MS, len(level))
    if start >= stop:
        return end
    threshold = max(np.percentile(level[first:max(start, first + 5)], 90) - _DROP_DB, floor)
    voiced = start
    for frame in range(start, stop):
        if level[frame] >= threshold:
            voiced = frame + 1
        elif (frame - voiced) * HOP_MS >= _DIP_MS:
            break
    return max(end, voiced * HOP_MS)


def sustain_words(lines: list[CanonicalLine], level) -> list[CanonicalLine]:
    """Lengthen sung words, never past the next one. Begins and unsplit lines stay as they are."""
    import numpy as np

    if not len(level) or level.max() < _SILENT_DB:
        return lines
    floor = float(np.percentile(level, 95)) - _FLOOR_DB

    def sung(line: CanonicalLine) -> list[WordSpan]:
        return [*line.words, *(line.bg.words if line.bg else [])]

    begins = sorted({word.begin_ms for line in lines for word in sung(line)}
                    | {line.bg.begin_ms for line in lines if line.bg} | {len(level) * HOP_MS})

    def lengthen(words: list[WordSpan], text: str) -> list[WordSpan]:
        if len(words) == 1 and len(tokenize_lyric_line(text)) > 1:
            return words  # A line the aligner missed; its one span is not a word.
        out = []
        for i, word in enumerate(words):
            at = bisect_right(begins, word.begin_ms)
            limit = begins[at] if at < len(begins) else word.end_ms
            if word.end_ms <= word.begin_ms or limit <= word.end_ms:
                out.append(word)
                continue
            if (i + 1 < len(words) and limit == words[i + 1].begin_ms
                    and limit - word.end_ms <= _JOIN_MS):
                end = limit
            else:
                end = _release(level, floor, word.begin_ms, word.end_ms,
                               min(limit, word.begin_ms + _HELD_MAX_MS))
            out.append(replace(word, end_ms=end))
        return out

    result = []
    for line in lines:
        words = lengthen(line.words, line.text)
        bg = line.bg
        if bg and bg.words:
            spans = lengthen(bg.words, bg.text)
            bg = replace(bg, words=spans, end_ms=max(bg.end_ms, spans[-1].end_ms))
        end = max([line.end_ms, *(w.end_ms for w in words), *([bg.end_ms] if bg else [])])
        result.append(replace(line, words=words, bg=bg, end_ms=end))
    return result
