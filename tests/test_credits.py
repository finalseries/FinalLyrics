"""Production credits are removed; singer cues and real lyrics are not."""

import pytest

from finallyrics.db import LyricsDatabase
from finallyrics.models import CanonicalLine
from finallyrics.sources.credits import credit_line_ids
from finallyrics.sources.import_lyrics import import_lyrics
from finallyrics.sources.lrc_parser import parse_lrc_or_elrc


def _kept(*texts, title="", artist=""):
    lines = [CanonicalLine(f"L{i}", 0, 0, text) for i, text in enumerate(texts, 1)]
    drop = credit_line_ids(lines, title, artist)
    return [line.text for line in lines if line.id not in drop]


def test_head_and_tail_credits():
    assert _kept("紙船 - 某歌手 (Someone)", "詞：某歌手", "编 曲 ： 某歌手", "女声：某人", "紙船漂過小河", "岸邊有人揮手",
                 "混音：某甲", "OP : Some Music", "【未经授权不得翻唱或使用】") == ["紙船漂過小河", "岸邊有人揮手"]
    assert _kept("月光", "作词：某乙", "窗外下著小雨", title="月光") == ["窗外下著小雨"]


def test_credit_block_before_a_site_notice():
    assert _kept("歌詞", "吉他：甲", "贝斯：乙", "鼓：丙", "某網站活動", "加油") == ["歌詞", "某網站活動", "加油"]


@pytest.mark.parametrize("texts", [
    ("男：你好", "女：再見", "合：一起走"),
    ("Jay：開場", "李 小 明：接著", "汪：最後"),
    ("前一句", "和声：啊啊啊", "後一句"),
    ("前一句", "produced by Someone", "後一句"),
    ("未经允许就把灯关了", "下一句"),
    ("太丰富的编曲", "I know: you type"),
    ("月光", "不是名單", "再一句"),
])
def test_lyrics_and_singer_cues_stay(texts):
    assert _kept(*texts) == list(texts)


def test_import_keeps_ids_and_matching_translations(tmp_path):
    with LyricsDatabase(tmp_path / "x.db") as db:
        tid = db.upsert_track(title="Song", artist="A", duration_ms=20000)
        parsed = parse_lrc_or_elrc("[00:01]作词：甲\n[00:01]Lyrics: A\n[00:05]hello\n[00:05]你好\n[00:09]bye\n[00:09]再見")
        assert import_lyrics(db, tid, parsed, "lrclib")
        assert [line.id for line in db.get_timing_track(tid).lines] == ["L2", "L3"]
        [overlay] = db.get_overlays(tid)
        assert overlay.lines_map == {"L2": "你好", "L3": "再見"}
        only_credits = parse_lrc_or_elrc("[00:01]作词：甲\n[00:02]作曲：乙")
        other = db.upsert_track(title="Other", artist="B", duration_ms=20000)
        assert not import_lyrics(db, other, only_credits, "lrclib")


def test_hour_prefixed_timestamps():
    lines = parse_lrc_or_elrc("[0:00:06]first\n[0:03:11]last").lines
    assert [(line.begin_ms, line.text) for line in lines] == [(6000, "first"), (191000, "last")]
