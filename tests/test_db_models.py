"""Unit tests for canonical models, SQLite schema, FTS5 search, and anti-degradation governance."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from finallyrics.db import LyricsDatabase
from finallyrics.models import (
    AgentDef,
    CanonicalLine,
    WordSpan,
    format_ttml_time,
    parse_ttml_time,
)


def test_time_roundtrip() -> None:
    assert format_ttml_time(0) == "00:00.000"
    assert format_ttml_time(18320) == "00:18.320"
    assert format_ttml_time(3661005) == "01:01:01.005"
    assert parse_ttml_time("00:18.320") == 18320
    assert parse_ttml_time("00:18.32") == 18320
    assert parse_ttml_time("01:01:01.005") == 3661005
    assert parse_ttml_time("12.5s") == 12500


def test_anti_degradation_timing_and_overlays(tmp_path: Path) -> None:
    db = LyricsDatabase(tmp_path / "test.db")
    tid = db.upsert_track(
        title="紙船",
        artist="Lin / 小明",
        album="河邊",
        duration_ms=349754,
        isrc="TWUM72400001",
    )

    # 1. Match by metadata with +/-2s tolerance and by ISRC
    matched = db.find_track_by_metadata(
        title="紙船",
        artist="lin / 小明",
        duration_ms=351000,
    )
    assert matched is not None and matched.id == tid
    assert db.find_track_by_external_id(isrc="TWUM72400001") is not None
    assert len(db.search_tracks_fts("紙船")) == 1

    # 2. Insert line_synced (tier 1) -> upgrade to forced_aligned (tier 3) -> block downgrade to converted_elrc (tier 2)
    line_only = [CanonicalLine(id="L1", begin_ms=1000, end_ms=4000, text="Hello world")]
    assert db.upsert_timing_track(
        track_id=tid,
        timing_tier="line_synced",
        timing_source="lrclib:1",
        lines=line_only,
    )

    aligned = [
        CanonicalLine(
            id="L1",
            begin_ms=1000,
            end_ms=4000,
            text="Hello world",
            words=[
                WordSpan(begin_ms=1000, end_ms=2200, text="Hello "),
                WordSpan(begin_ms=2200, end_ms=4000, text="world"),
            ],
        )
    ]
    assert db.upsert_timing_track(
        track_id=tid,
        timing_tier="forced_aligned",
        timing_source="forced_align:mms_fa",
        lines=aligned,
        alignment_confidence=0.95,
    )

    # Attempt downgrade from forced_aligned (3) to converted_elrc (2) or line_synced (1) -> must return False!
    assert not db.upsert_timing_track(
        track_id=tid,
        timing_tier="converted_elrc",
        timing_source="lrclib:word",
        lines=aligned,
    )
    assert not db.upsert_timing_track(
        track_id=tid,
        timing_tier="line_synced",
        timing_source="local_lrc",
        lines=line_only,
    )
    rec = db.get_timing_track(tid)
    assert rec is not None
    assert rec.timing_tier == "forced_aligned"
    assert rec.has_word_sync is True

    # 3. Stage 2/3 semantic update MUST refuse timestamp mutation
    mutated = [
        CanonicalLine(
            id="L1",
            begin_ms=1050,  # illegal timestamp mutation!
            end_ms=4000,
            text="Hello world",
            agent="v2",
            words=aligned[0].words,
        )
    ]
    with pytest.raises(ValueError, match="Timestamp mutation"):
        db.update_timing_semantics(
            track_id=tid,
            lines=mutated,
            agents=[AgentDef(id="v2", type="person")],
            semantic_source="llm:gpt-6.3-astra",
        )

    # Valid semantic update (preserving begin_ms/end_ms) succeeds
    valid_enriched = [
        CanonicalLine(
            id="L1",
            begin_ms=1000,
            end_ms=4000,
            text="Hello world",
            agent="v2",
            song_part="Chorus",
            words=aligned[0].words,
        )
    ]
    assert db.update_timing_semantics(
        track_id=tid,
        lines=valid_enriched,
        agents=[AgentDef(id="v2", type="person", name="小明")],
        semantic_source="llm:gpt-6.3-astra",
        primary_lang="en",
    )

    # 4. Language overlay human lock governance
    assert db.upsert_language_overlay(
        track_id=tid,
        lang_code="zh-Hant",
        overlay_type="translation",
        lines_map={"L1": "你好世界 (AI)"},
        source="llm:gpt-6.3-astra",
    )
    # Human edit overrides AI and locks
    assert db.upsert_language_overlay(
        track_id=tid,
        lang_code="zh-Hant",
        overlay_type="translation",
        lines_map={"L1": "哈囉世界 (人工精校)"},
        source="human",
    )
    # Subsequent AI batch cannot overwrite human-locked overlay!
    assert not db.upsert_language_overlay(
        track_id=tid,
        lang_code="zh-Hant",
        overlay_type="translation",
        lines_map={"L1": "你好世界 (AI v2)"},
        source="llm:gpt-6.3-astra",
    )
    overlays = db.get_overlays(tid, lang_codes=["zh-Hant"])
    assert len(overlays) == 1
    assert overlays[0].lines_map["L1"] == "哈囉世界 (人工精校)"
    assert overlays[0].is_locked is True
    db.close()


def test_same_isrc_keeps_every_live_file(tmp_path: Path) -> None:
    """A single and an album copy share an ISRC but are separate files; a moved file is not."""
    db = LyricsDatabase(tmp_path / "isrc.db")
    single, album, moved = (tmp_path / n for n in ("single.flac", "album.flac", "moved.flac"))
    for path in (single, album, moved):
        path.touch()
    add = lambda path: db.upsert_track(title="Orange", artist="某歌手", duration_ms=255000,
                                       isrc="JPU901800001", audio_path=str(path))
    first, second = add(single), add(album)
    assert first != second
    assert add(single) == first
    single.unlink()
    assert add(moved) == first
    assert db.get_track(second).audio_path == str(album)


def _seeded(path: Path) -> tuple[LyricsDatabase, int]:
    db = LyricsDatabase(path)
    tid = db.upsert_track(title="Song", artist="Singer", duration_ms=9000)
    db.upsert_timing_track(track_id=tid, timing_tier="line_synced", timing_source="lrclib",
                           lines=[CanonicalLine("L1", 0, 900, "first")])
    return db, tid


def test_alignment_keeps_the_origin_of_the_words(tmp_path: Path) -> None:
    db, tid = _seeded(tmp_path / "origin.db")
    db.upsert_timing_track(track_id=tid, timing_tier="forced_aligned", timing_source="forced_align:x",
                           lines=[CanonicalLine("L1", 10, 900, "first")])
    timing = db.get_timing_track(tid)
    assert (timing.timing_source, timing.lyrics_source) == ("forced_align:x", "lrclib")
    db.upsert_timing_track(track_id=tid, timing_tier="human_verified", timing_source="amll-ttml-db",
                           lines=[CanonicalLine("L1", 10, 900, "first")])
    assert db.get_timing_track(tid).lyrics_source == "amll-ttml-db"


def test_revisions_undo_updates_and_deletes(tmp_path: Path) -> None:
    db, tid = _seeded(tmp_path / "history.db")
    before = db.get_timing_track(tid)
    db.upsert_timing_track(track_id=tid, timing_tier="forced_aligned", timing_source="forced_align:x",
                           lines=[CanonicalLine("L1", 10, 900, "wrong")])
    after = db.get_timing_track(tid)
    [update] = db.list_revisions(tid)
    assert update["source"] == "lrclib"

    # Restoring may lower the tier, and archives what it replaces.
    assert db.restore_revision(update["id"]) == tid
    assert db.get_timing_track(tid) == before
    db.restore_revision(db.list_revisions(tid)[0]["id"])
    assert db.get_timing_track(tid) == after

    db.upsert_language_overlay(track_id=tid, lang_code="en", overlay_type="translation",
                               lines_map={"L1": "mine"}, source="human")
    kept = db.get_overlays(tid)[0]
    with db._conn:
        db._conn.execute("DELETE FROM language_overlays")
    db.restore_revision(db.list_revisions(tid)[0]["id"])
    back = db.get_overlays(tid)[0]
    assert (back.lines_map, back.source, back.is_locked) == (kept.lines_map, "human", True)

    count = len(db.list_revisions(tid))
    with db._conn:
        db._conn.execute("UPDATE timing_tracks SET updated_at = 'later'")
    assert len(db.list_revisions(tid)) == count
    with pytest.raises(ValueError):
        db.restore_revision(9999)


def test_older_database_gains_lyrics_source(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    db, tid = _seeded(path)
    db.close()
    conn = sqlite3.connect(path)
    for name, in conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'trg_%_history_%'").fetchall():
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute("ALTER TABLE timing_tracks DROP COLUMN lyrics_source")
    conn.commit()
    conn.close()
    for _ in range(2):
        with LyricsDatabase(path) as db:
            assert db.get_timing_track(tid).lyrics_source is None
