"""Project stable-ts word boundaries onto the supplied transcript only."""

from __future__ import annotations

import unicodedata
from statistics import fmean

from .ctc import Match
from .vocal_separator import resolve_device


def _key(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def _language(lang: str | None, text: str) -> str:
    if lang:
        code = lang.lower().replace("_", "-").split("-")[0]
        if code not in {"und", "mul", "unknown"}:
            return {"cmn": "zh", "yue": "zh", "nan": "zh"}.get(code, code)
    for start, end, code in (
        ("ぁ", "ヿ", "ja"), ("가", "힣", "ko"), ("ก", "๛", "th"), ("㐀", "鿿", "zh"),
    ):
        if any(start <= char <= end for char in text):
            return code
    return "en"


def _project(words, tokens: list[str]) -> list[Match | None]:
    """Project Whisper words onto fine-grained lyric tokens (splitting multi-char BPE words cleanly)."""
    word_pairs = [(k, word) for word in words if (k := _key(word.word))]
    token_keys = [_key(token) for token in tokens]
    if "".join(k for k, _ in word_pairs) != "".join(token_keys):
        raise ValueError("Whisper boundaries differ from the supplied lyric units")

    stream: list[tuple[str, float, float, float]] = []
    for k, word in word_pairs:
        w_start = float(word.start)
        w_end = max(w_start, float(word.end))
        w_prob = float(word.probability or 0.0)
        n = len(k)
        for idx, ch in enumerate(k):
            c_start = w_start + (w_end - w_start) * (idx / n)
            c_end = w_start + (w_end - w_start) * ((idx + 1) / n)
            stream.append((ch, c_start, c_end, w_prob))

    pos = 0
    matches: list[Match | None] = []
    for t_key in token_keys:
        if not t_key:
            matches.append(None)
            continue
        slice_chars = stream[pos : pos + len(t_key)]
        pos += len(t_key)
        matches.append(
            Match(
                round(1000 * slice_chars[0][1]),
                round(1000 * slice_chars[-1][2]),
                fmean(c[3] for c in slice_chars),
            )
        )
    return matches


class StableAligner:
    def __init__(self, device: str):
        from stable_whisper import load_faster_whisper

        device = resolve_device(device)
        kind, _, index = device.partition(":")
        self.model = load_faster_whisper(
            "large-v3-turbo", device=kind, device_index=int(index or 0),
            compute_type="float16" if kind == "cuda" else "int8",
        )

    def align(self, audio, tokens: list[list[str]], language: str | None):
        text = "\n".join("".join(line) for line in tokens)
        # stable-ts accepts an in-memory mono float32 waveform at 16 kHz.
        result = self.model.align(audio, text, language=_language(language, text),
                                  original_split=True, verbose=None)
        if result is None:
            raise ValueError("Whisper alignment failed")
        return _project(result.all_words(), [t for line in tokens for t in line])
