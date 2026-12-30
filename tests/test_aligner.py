"""Offline tests. Only the acoustic model and native CTC kernel are replaced."""

from __future__ import annotations

import math
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from finallyrics.aligner import (
    ForcedAlignerBackend,
    VocalSeparator,
    align_track_in_db,
    romanize_tokens_for_mms,
    run_batch_alignment,
    tokenize_lyric_line,
)
from finallyrics.aligner import ctc, forced_aligner, stable, tokenizer, vocal_separator
from finallyrics.aligner.ctc import Match
from finallyrics.db import LyricsDatabase
from finallyrics.models import AgentDef, CanonicalLine, WordSpan


@pytest.mark.parametrize(("text", "expected"), [
    ("", []),
    ("  \t", ["  \t"]),
    ("你好，世界！", ["你", "好，", "世", "界！"]),
    ("「走り出す」 カナ", ["「走", "り", "出", "す」 ", "カ", "ナ"]),
    ("か\u3099𠀀", ["か\u3099", "𠀀"]),
    ("White shirt nose", ["White ", "shirt ", "nose"]),
    ("  don't—stop!\t  now", ["  don't—stop!\t  ", "now"]),
    ("저 작은 배를 타고 가요", ["저 ", "작은 ", "배를 ", "타고 ", "가요"]),
    ("Hey 저 작은 배를 타고 가요", ["Hey ", "저 ", "작은 ", "배를 ", "타고 ", "가요"]),
    ("เธอ อยู่ที่ไหน", ["เธอ ", "อยู่ที่ไหน"]),
    ("Sing一起 GO!", ["Sing", "一", "起 ", "GO!"]),
    ("♪ … ！", ["♪ … ！"]),
])
def test_round_trip(text, expected):
    tokens = tokenize_lyric_line(text)
    assert tokens == expected
    assert "".join(tokens) == text


def test_mms_alphabet_and_empty_slots(monkeypatch):
    romanizer = Mock()
    romanizer.romanize_string.return_value = "Nǐ 123!"
    monkeypatch.setattr(tokenizer, "_romanizer", lambda: romanizer)
    tokenizer._spelling.cache_clear()
    try:
        assert romanize_tokens_for_mms(["你", "don't ", "…", "!!!", " "]) == [
            "ni", "don't", "", "", "",
        ]
    finally:
        tokenizer._spelling.cache_clear()


@pytest.fixture
def emissions(monkeypatch):
    # A time x class log-probability matrix with one possible non-blank class
    # on selected frames. Every target has an unambiguous path, even at low p.
    def matrix(peaks, frames=100, p=0.9):
        result = [[0.0, -math.inf, -math.inf] for _ in range(frames)]
        for i, label in peaks.items():
            result[i][0] = math.log1p(-p)
            result[i][label] = math.log(p)
        return result

    def forced_path(window, targets):
        path = [next((i for i in (1, 2) if math.isfinite(row[i])), 0) for row in window]
        return path, [row[label] for row, label in zip(window, path, strict=True)]

    monkeypatch.setattr(ctc, "_forced_path", forced_path)
    return matrix


def test_ctc_repeated_labels_offset_and_blank_confidence(emissions):
    frames = emissions({2: 2, 21: 1, 22: 1, 24: 1, 27: 2, 50: 1})
    words = ctc.align_window(frames, {"a": 1, "b": 2}, ["a", "", "ab"], 400, 600)
    assert words == [Match(420, 460, 0.9), None, Match(480, 560, 0.9)]


def test_short_and_blank_windows_never_call_kernel(monkeypatch):
    kernel = Mock()
    monkeypatch.setattr(ctc, "_forced_path", kernel)
    for spellings in (["a", "a"], [""]):
        with pytest.raises(ValueError):
            ctc.align_window([None, None], {"a": 1}, spellings, 0, 40)
    kernel.assert_not_called()


def test_monotonic_clamping_and_punctuation():
    spans = forced_aligner._word_spans(
        ["a", ", ", "…", "b", "c"], [Match(-20, 60, 1), None, None,
                                      Match(120, 150, 1), Match(130, 240, 1)], 10, 200,
    )
    assert spans == [
        WordSpan(10, 60, "a"), WordSpan(60, 100, ", "), WordSpan(100, 120, "…"),
        WordSpan(120, 150, "b"), WordSpan(150, 200, "c"),
    ]


@pytest.mark.parametrize("length", [28 * 16000, 28 * 16000 + 1, 64 * 16000 + 537])
def test_no_drift_across_overlapping_chunks(length):
    starts = []
    for left, right, keep in ctc._chunks(length):
        assert right - left <= 30 * 16000
        starts.extend(range(left, right - 399, 320)[keep])
    assert starts == list(range(0, length - 399, 320))


@pytest.fixture
def db():
    with LyricsDatabase(":memory:") as database:
        yield database


def seed(db, tier="line_synced", path="song.flac", locked=False, lines=None):
    track_id = db.upsert_track(title="t", artist="a", duration_ms=2000, audio_path=path)
    if lines is None:
        lines = [CanonicalLine("L1", 400, 700, "a, b!"), CanonicalLine("L2", 1300, 1600, "a")]
    if tier == "plain_unsynced":
        for line in lines:
            line.begin_ms = line.end_ms = 0
    db.upsert_timing_track(track_id=track_id, timing_tier=tier, timing_source="seed",
                           lines=lines, is_locked=locked)
    return track_id


def backend_for(frames):
    backend = ForcedAlignerBackend()
    backend.separator.separate = Mock(return_value=[0.0] * 32000)
    backend._mms = SimpleNamespace(dictionary={"a": 1, "b": 2}, emissions=Mock(return_value=frames))
    return backend


def test_windowed_upgrade_preserves_semantics(db, emissions):
    track_id = seed(db)
    enriched = db.get_timing_track(track_id).lines
    enriched[0].song_part = "Chorus"
    enriched[0].agent = "v2"
    db.update_timing_semantics(track_id=track_id, lines=enriched, agents=[AgentDef("v2")],
                               semantic_source="human")
    backend = backend_for(emissions({11: 1, 40: 2, 80: 1}))
    result = align_track_in_db(db, track_id, backend)
    assert result.status == "aligned"
    backend._mms.emissions.assert_called_once()
    saved = db.get_timing_track(track_id)
    assert saved.has_word_sync and saved.tier_rank == 3
    assert saved.timing_source == "forced_align:htdemucs+mms_fa"
    assert saved.alignment_confidence == pytest.approx(0.9)
    assert saved.semantic_source == "human" and saved.agents == [AgentDef("v2")]
    assert saved.lines[0].agent == "v2" and saved.lines[0].song_part == "Chorus"
    assert saved.raw_skeleton[0].agent == "v1"
    assert saved.lines[0].words == [WordSpan(220, 240, "a, "), WordSpan(800, 820, "b!")]
    assert [(line.begin_ms, line.end_ms) for line in saved.lines] == [(220, 820), (1600, 1620)]


@pytest.mark.parametrize("tier", ["plain_unsynced", "line_synced"])
def test_low_confidence_keeps_seed_unchanged(db, emissions, tier):
    track_id = seed(db, tier)
    before = db.get_timing_track(track_id)
    backend = backend_for(emissions({20: 1, 30: 2, 70: 1}, p=0.1))
    backend._stable = Mock()
    backend._stable.align.side_effect = ImportError("optional backend missing")
    result = align_track_in_db(db, track_id, backend)
    assert result.status == "fallback"
    assert result.alignment_confidence == pytest.approx(0.1)
    assert db.get_timing_track(track_id) == before


@pytest.mark.parametrize(("misses", "status"), [(3, "aligned"), (4, "fallback")])
def test_failure_threshold_excludes_nonvocal_lines(db, emissions, misses, status):
    lines = [CanonicalLine(f"L{i+1}", i * 1000, i * 1000 + 300, "a") for i in range(10)]
    lines.extend(CanonicalLine(f"L{i+1}", i * 1000, i * 1000 + 300, "…") for i in range(10, 15))
    track_id = seed(db, lines=lines)
    backend = backend_for(emissions({50 * i + 5: 1 for i in range(misses, 10)}, frames=750))
    backend.separator.separate.return_value = range(15 * 16000)
    result = align_track_in_db(db, track_id, backend)
    assert result.status == status
    if status == "aligned":
        assert result.lines[0].words == [WordSpan(0, 300, "a")]
    else:
        assert db.get_timing_track(track_id).timing_tier == "line_synced"


def test_plain_mms_fallback_uses_global_offsets(db, emissions):
    track_id = seed(db, "plain_unsynced")
    backend = backend_for(emissions({20: 1, 30: 2, 70: 1}))
    backend._stable = Mock()
    backend._stable.align.side_effect = ValueError("word boundaries mismatch")
    backend.enable_separation = False
    result = align_track_in_db(db, track_id, backend)
    assert result.timing_source == "forced_align:bandpass+mms_fa"
    assert [(line.begin_ms, line.end_ms) for line in result.lines] == [(400, 620), (1400, 1420)]


def test_stable_ts_uses_original_text_and_times(db):
    track_id = seed(db, "plain_unsynced")
    backend = backend_for([])
    model = Mock()
    model.align.return_value.all_words.return_value = [
        SimpleNamespace(word=word, probability=0.75, start=start, end=start + 0.2)
        for word, start in [(" A", 0.4), (" b", 0.5), ("a", 1.3)]
    ]
    backend._stable = stable.StableAligner.__new__(stable.StableAligner)
    backend._stable.model = model
    result = align_track_in_db(db, track_id, backend)
    assert result.timing_source == "forced_align:htdemucs+stable_ts"
    assert result.lines[0].words == [WordSpan(400, 600, "a, "), WordSpan(600, 700, "b!")]
    assert result.alignment_confidence == 0.75
    backend._mms.emissions.assert_not_called()
    assert model.align.call_args.args[1] == "a, b!\na"
    with pytest.raises(ValueError):
        stable._project([SimpleNamespace(word="wrong")], ["a"])


def test_batch_filters_protected_tracks_and_isolates_errors(db, monkeypatch, emissions):
    locked = seed(db, locked=True)
    converted = seed(db, "converted_elrc", "already.elrc")
    broken = seed(db, path="missing.mp3")
    good = seed(db, path="ok.wav")
    untouched = seed(db, path="later.m4a")
    backend = backend_for(emissions({20: 1, 30: 2, 70: 1}))
    backend.separator.separate.side_effect = [FileNotFoundError("missing"), range(32000)]
    monkeypatch.setattr(forced_aligner, "ForcedAlignerBackend", lambda *args: backend)
    summary = run_batch_alignment(db, limit=2)
    assert (summary.processed, summary.aligned, summary.failed) == (2, 1, 1)
    assert summary.errors == {broken: "missing"}
    assert db.get_timing_track(good).timing_tier == "forced_aligned"
    assert db.get_timing_track(untouched).timing_tier == "line_synced"
    assert run_batch_alignment(db, track_ids=[locked, converted, good]).skipped == 3
    assert run_batch_alignment(db, track_ids=[]).processed == 0
    assert backend.separator.separate.call_count == 2


def test_concurrent_edit_survives_alignment(db, emissions):
    track_id = seed(db)
    backend = backend_for(emissions({20: 1, 30: 2, 70: 1}))

    def edit_while_running(*args, **kwargs):
        seed(db, tier="converted_elrc")
        return range(32000)

    backend.separator.separate.side_effect = edit_while_running
    assert align_track_in_db(db, track_id, backend).status == "skipped"
    assert db.get_timing_track(track_id).timing_tier == "converted_elrc"
    assert not db._conn.in_transaction


def test_background_annotation_gets_aligned_times(db, emissions):
    from finallyrics.models import BgVocalSpan

    track_id = seed(db, lines=[CanonicalLine("L1", 400, 700, "a (b)")])
    line = CanonicalLine("L1", 400, 700, "a", bg=BgVocalSpan(400, 700, "(b)"))
    db.update_timing_semantics(track_id=track_id, lines=[line], agents=[AgentDef("v1")],
                               semantic_source="human")
    backend = backend_for(emissions({20: 1, 30: 2}))
    assert align_track_in_db(db, track_id, backend).status == "aligned"
    saved = db.get_timing_track(track_id)
    assert saved.raw_skeleton[0].text == "a (b)"
    assert saved.lines[0].text == "a"
    assert saved.lines[0].bg.words == [WordSpan(600, 620, "(b)")]


def test_unsplittable_background_stays_line_level(db, emissions):
    from finallyrics.compiler import compile_ttml, validate_ttml
    from finallyrics.models import BgVocalSpan

    track_id = seed(db, lines=[CanonicalLine("L1", 400, 700, "ab")])
    line = CanonicalLine("L1", 400, 700, "a", bg=BgVocalSpan(400, 700, "b"))
    db.update_timing_semantics(track_id=track_id, lines=[line], agents=[AgentDef("v1")],
                               semantic_source="llm:test")
    assert align_track_in_db(db, track_id, backend_for(emissions({20: 1, 30: 2}))).status == "aligned"
    saved = db.get_timing_track(track_id)
    skeleton, line = saved.raw_skeleton[0], saved.lines[0]
    assert (line.text, line.bg.text, line.bg.words) == ("a", "b", [])
    assert line.words == [WordSpan(skeleton.begin_ms, skeleton.end_ms, "a")]
    xml = compile_ttml(db.get_track(track_id), saved, [])
    assert validate_ttml(xml, expected_skeleton=saved.raw_skeleton).valid


def test_low_quality_line_cannot_hide_behind_high_global_mean(db, emissions):
    track_id = seed(db)
    matrix = emissions({20: 1, 30: 2, 70: 1})
    matrix[70] = [math.log(0.99), math.log(0.01), -math.inf]
    result = align_track_in_db(db, track_id, backend_for(matrix))
    assert result.alignment_confidence > 0.25
    assert result.status == "fallback"
    assert db.get_timing_track(track_id).timing_tier == "line_synced"


def test_unc_staging_before_decode(monkeypatch):
    copied = []
    monkeypatch.setattr(vocal_separator.shutil, "copyfile", lambda src, dst: copied.append(dst))

    def decode(path, separation):
        assert not separation
        assert copied == [path] and path.suffix == ".opus"
        assert path.parent.is_dir()
        return "audio"

    monkeypatch.setattr(vocal_separator, "_decode", decode)
    assert VocalSeparator().separate(r"\\server\share\a.opus", enable_separation=False) == "audio"
    assert not copied[0].parent.exists()


@pytest.mark.parametrize(("second", "expected"), [(100, (420, 2000)), (32, None)])
def test_missed_plain_line_fills_the_gap_between_neighbours(db, emissions, second, expected):
    lines = [CanonicalLine(f"L{i+1}", 0, 0, text) for i, text in enumerate("abab")]
    track_id = seed(db, "plain_unsynced", lines=lines)
    matrix = emissions({20: 1, 30: 2, second: 1, second + 20: 2}, frames=250)
    matrix[30] = [math.log(0.9), -math.inf, math.log(0.1)]
    backend = backend_for(matrix)
    backend.separator.separate.return_value = range(5 * 16000)
    backend._stable = Mock()
    backend._stable.align.side_effect = ValueError("no match")
    result = align_track_in_db(db, track_id, backend)
    if expected is None:  # no room between the neighbours
        assert result.status == "fallback"
        assert db.get_timing_track(track_id).timing_tier == "plain_unsynced"
        return
    assert result.status == "aligned"
    line = result.lines[1]
    assert len(line.words) == 1 and line.words[0].text == "b"
    assert expected[0] <= line.begin_ms < line.end_ms <= expected[1]
    assert all(a.end_ms <= b.begin_ms for a, b in zip(result.lines, result.lines[1:]))


def test_words_stretched_over_a_break_are_trimmed():
    from finallyrics.aligner.forced_aligner import trim_stretched_words

    spans = [WordSpan(0, 20_000, "a "), WordSpan(20_000, 29_000, "b "), WordSpan(29_000, 60_000, "c")]
    assert [(w.begin_ms, w.end_ms) for w in trim_stretched_words(spans)] == [
        (17_000, 20_000), (20_000, 29_000), (29_000, 32_000)]
    alone = [WordSpan(0, 20_000, "whole line")]
    assert trim_stretched_words(alone) == alone


def _vocal(*parts):
    """(milliseconds, loudness) pairs as a 16 kHz tone."""
    import numpy as np

    return np.concatenate([
        level * np.sin(np.arange(ms * 16) * 2 * np.pi * 440 / 16000) for ms, level in parts])


def _sustain(lines, *parts):
    from finallyrics.aligner.sustain import sustain_words, vocal_level

    return sustain_words(lines, vocal_level(_vocal(*parts)))


def test_held_word_ends_with_the_voice():
    words = [WordSpan(500, 700, "a "), WordSpan(800, 1000, "b")]
    line, = _sustain([CanonicalLine("L1", 500, 1000, "a b", words=words)],
                     (500, 0), (2000, .5), (2000, 0))
    assert [w.begin_ms for w in line.words] == [500, 800]
    assert line.words[0].end_ms == 800
    assert abs(line.words[1].end_ms - 2500) <= 30 and line.end_ms == line.words[1].end_ms


def test_held_word_stops_at_the_next_line_and_at_a_rest():
    first = CanonicalLine("L1", 0, 1500, "a b", words=[WordSpan(0, 300, "a "), WordSpan(1200, 1500, "b")])
    second = CanonicalLine("L2", 2000, 2200, "c", words=[WordSpan(2000, 2200, "c")])
    one, two = _sustain([first, second], (500, .5), (700, 0), (2000, .5), (1000, 0))
    assert abs(one.words[0].end_ms - 500) <= 30  # the rest before "b" stays
    assert one.words[1].end_ms == 2000
    assert abs(two.words[0].end_ms - 3200) <= 30


def test_held_word_ignores_missed_lines_and_makes_room_for_backing_vocals():
    from finallyrics.models import BgVocalSpan

    missed = CanonicalLine("L1", 0, 400, "a b", words=[WordSpan(0, 400, "a b")])
    main = CanonicalLine("L2", 1000, 1200, "c", words=[WordSpan(1000, 1200, "c")],
                         bg=BgVocalSpan(1800, 2000, "d", [WordSpan(1800, 2000, "d")]))
    one, two = _sustain([missed, main], (3000, .5), (1000, 0))
    assert one == missed
    assert two.words[0].end_ms == 1800
    assert abs(two.bg.words[0].end_ms - 3000) <= 30 and two.end_ms == two.bg.end_ms == two.bg.words[0].end_ms


def test_aligner_applies_the_vocal_only_when_it_is_separated(db, emissions):
    frames = emissions({21: 1, 28: 2, 66: 1})
    ends = {}
    for separated in (True, False):
        backend = backend_for(frames)
        backend.enable_separation = separated
        backend.separator.separate = Mock(return_value=_vocal((1000, .5), (1000, 0)))
        track_id = seed(db, path=f"{separated}.flac")
        ends[separated] = backend.align(db.get_track(track_id), db.get_timing_track(track_id)).lines
    assert ends[True][0].end_ms > ends[False][0].end_ms
