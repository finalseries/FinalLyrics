"""Stage 3 contract tests with synthetic lyrics and exact millisecond boundaries."""

from copy import deepcopy
from xml.etree import ElementTree as ET

import pytest

from finallyrics.compiler import (
    apply_semantic_patch,
    compile_lrc,
    compile_plain,
    compile_ttml,
    parse_ttml_to_canonical,
    validate_ttml,
)
from finallyrics.db import LyricsDatabase
from finallyrics.models import (
    AgentDef,
    BgPatchHint,
    BgVocalSpan,
    CanonicalLine,
    LanguageOverlayRecord,
    SectionSpan,
    SemanticPatch,
    TimingTrackRecord,
    TrackRecord,
    WordSpan,
)

TT = "{http://www.w3.org/ns/ttml}"
IT = "{http://music.apple.com/lyric-ttml-internal}"
TM = "{http://www.w3.org/ns/ttml#metadata}"
LANG = "{http://www.w3.org/XML/1998/namespace}lang"


def test_parse_amll_namespace_resets_and_mixed_content():
    xml = """<tt xmlns="http://www.w3.org/ns/ttml" xml:lang="ja"
        xmlns:ttm="http://www.w3.org/ns/ttml#metadata"
        xmlns:amll="http://www.example.com/ns/amll"
        xmlns:itunes="http://music.apple.com/lyric-ttml-internal">
      <head><metadata xmlns="">
        <ttm:agent xml:id="v2" type="person"><ttm:name type="full">A &amp; B</ttm:name></ttm:agent>
        <amll:meta key="artists" value="A"/><amll:meta key="artists" value="B"/>
        <iTunesMetadata xmlns="http://music.apple.com/lyric-ttml-internal">
          <translations><translation type="subtitle" xml:lang="en">
            <text for="L1">First</text><text for="K9">Second &amp; last</text>
          </translation></translations>
          <transliterations><transliteration xml:lang="ja-Latn">
            <text for="K9"><span>ni</span><span>ban</span></text>
          </transliteration></transliterations>
        </iTunesMetadata>
      </metadata></head>
      <body><div xmlns="" itunes:songPart="Verse">
        <p begin="1.001s" dur="2200ms" ttm:agent="v2">
          <span begin="1001ms" dur="499ms">A</span> <span begin="1.5s" end="2s">B</span>
          <span ttm:role="x-bg">
            <span begin="2.1s" end="2.6s">(C </span><span begin="2.6s" end="3s">D)</span>
            <span role="x-translation" lang="zh-Hant">背景</span>
            <span ttm:role="x-roman" xml:lang="ja-Latn">(bg)</span>
          </span>
          <span ttm:role="x-translation" xml:lang="zh-Hant">主唱</span>
          <span ttm:role="x-roman" xml:lang="ja-Latn">lead</span>
        </p>
        <p itunes:key="K9" itunes:begin="3.201s" end="4s" song-part="Chorus">二番</p>
      </div></body>
    </tt>"""
    result = parse_ttml_to_canonical(xml)
    assert result.primary_lang == "ja" and result.has_word_sync
    assert result.meta == {"artists": ["A", "B"]}
    assert result.agents == [AgentDef("v2", name="A & B"), AgentDef("v1")]
    assert result.lines == [
        CanonicalLine(
            "L1", 1001, 3201, "A B", "v2", "Verse",
            [WordSpan(1001, 1500, "A "), WordSpan(1500, 2000, "B")],
            BgVocalSpan(2100, 3000, "(C D)", [
                WordSpan(2100, 2600, "(C "), WordSpan(2600, 3000, "D)")
            ]),
        ),
        CanonicalLine("K9", 3201, 4000, "二番", song_part="Chorus"),
    ]
    assert result.overlays == {
        ("translation", "en"): {"L1": "First", "K9": "Second & last"},
        ("translation", "zh-Hant"): {"L1": "主唱", "L1#bg": "背景"},
        ("roman", "ja-Latn"): {"L1": "lead", "L1#bg": "(bg)", "K9": "niban"},
    }


def test_anonymous_lines_and_untimed_background():
    xml = """<tt><body><div><p begin="0" end="1">lead<span role="x-bg">bg</span></p>
        <p begin="1" end="2">tail</p></div></body></tt>"""
    result = parse_ttml_to_canonical(xml)
    assert not result.has_word_sync and result.primary_lang is None
    assert result.lines == [
        CanonicalLine("L1", 0, 1000, "lead", bg=BgVocalSpan(0, 1000, "bg")),
        CanonicalLine("L2", 1000, 2000, "tail"),
    ]


@pytest.fixture
def skeleton():
    return [
        CanonicalLine("L1", 101, 2901, "走 (Ah ah)", words=[
            WordSpan(110, 999, "走 "), WordSpan(1023, 1505, "(Ah "), WordSpan(1505, 2789, "ah)")
        ]),
        CanonicalLine("L2", 2880, 3900, 'A & <B> "C"'),
        CanonicalLine("L3", 4000, 4100, "end"),
    ]


@pytest.fixture
def patch():
    return SemanticPatch(
        agents=[AgentDef("v1", name='A & "B"')],
        sections=[SectionSpan("Verse", "L1", "L2"), SectionSpan("Chorus", "L3", "L3")],
        line_agents={"L2": "v2"},
        bg_spans={"L1": BgPatchHint("(Ah ah)")},
    )


def test_semantic_patch_round_trip_through_database(skeleton, patch):
    original = deepcopy(skeleton)
    lines, agents = apply_semantic_patch(skeleton, patch)
    assert skeleton == original
    assert agents == [AgentDef("v1", name='A & "B"'), AgentDef("v2")]
    assert [l.agent for l in lines] == ["v1", "v2", "v1"]
    assert [l.song_part for l in lines] == ["Verse", "Verse", "Chorus"]
    for raw, line in zip(original, lines, strict=True):
        assert (line.id, line.begin_ms, line.end_ms) == (raw.id, raw.begin_ms, raw.end_ms)
    assert lines[0].words == original[0].words[:1]
    assert lines[0].text == "走"
    assert lines[0].bg == BgVocalSpan(1023, 2789, "(Ah ah)", original[0].words[1:])

    with LyricsDatabase(":memory:") as db:
        tid = db.upsert_track(title="Test", artist="A", duration_ms=5000)
        db.upsert_timing_track(
            track_id=tid, timing_tier="forced_aligned", timing_source="test", lines=skeleton
        )
        assert db.update_timing_semantics(
            track_id=tid, lines=lines, agents=agents, semantic_source="llm:test"
        )
        stored = db.get_timing_track(tid)
        assert stored.lines == lines and stored.raw_skeleton == original


@pytest.mark.parametrize(("text", "position", "lead", "indices"), [
    ("（A）", "prefix", "BC", [0]),
    ("(B)", "auto", "AC", [1]),
    ("C", "suffix", "AB", [2]),
    ("ABC", "suffix", "ABC", []),
    ("A", "suffix", "ABC", []),
    ("X", "auto", "ABC", []),
])
def test_split_only_complete_words(text, position, lead, indices):
    words = [WordSpan(i, i + 1, c) for i, c in enumerate("ABC")]
    raw = CanonicalLine("X", 0, 4, "ABC", words=words)
    patch = SemanticPatch(bg_spans={"X": BgPatchHint(text, position)})
    lines, _ = apply_semantic_patch([raw], patch)
    assert lines[0].text == lead
    assert lines[0].words == [w for i, w in enumerate(words) if i not in indices]
    if indices:
        assert lines[0].bg.words == [words[i] for i in indices]
    else:
        assert lines[0].bg is None


def test_line_synced_split_and_invalid_sections():
    old = BgVocalSpan(0, 1, "old")
    raw = [
        CanonicalLine("X", 0, 500, "(bg) lead"),
        CanonicalLine("Y", 500, 900, "lead (bg)"),
        CanonicalLine("Z", 900, 950, "(bg)"),
        CanonicalLine("W", 0, 400, "lead (bg)", bg=old),
    ]
    patch = SemanticPatch(
        bg_spans={l.id: BgPatchHint("(bg)", "prefix" if l.id == "X" else "suffix") for l in raw},
        sections=[SectionSpan("Bogus", "X", "Y"), SectionSpan("Verse", "X", "missing")],
        agents=[], line_agents={"Z": "v1000"},
    )
    lines, agents = apply_semantic_patch(raw, patch)
    assert [l.text for l in lines] == ["lead", "lead", "(bg)", "lead (bg)"]
    assert [l.bg for l in lines] == [
        BgVocalSpan(0, 500, "(bg)"), BgVocalSpan(500, 900, "(bg)"), None, old
    ]
    assert all(l.song_part is None for l in lines)
    assert agents == [AgentDef("v1"), AgentDef("v1000", "group")]


@pytest.fixture
def track():
    return TrackRecord(
        1, 'T & "Y" <Z>', "A & B", "Album", 5000, primary_lang="ja",
        isrc="ID", ncm_id="1", qq_id="2", spotify_id="3", apple_music_id="4",
    )


@pytest.fixture
def timing(skeleton, patch):
    lines, agents = apply_semantic_patch(skeleton, patch)
    return TimingTrackRecord(
        1, "forced_aligned", 3, "align:test", True, skeleton, lines, agents, "llm:test"
    )


@pytest.fixture
def overlays():
    return [
        LanguageOverlayRecord(1, 1, "en", "translation", {"L1": "run & <go>", "L1#bg": "echo"}, "human"),
        LanguageOverlayRecord(2, 1, "zh-Hant", "translation", {"L1": "跑"}, "llm:test"),
        LanguageOverlayRecord(3, 1, "ja-Latn", "roman", {"L1": "sou", "L1#bg": "ah"}, "human"),
        LanguageOverlayRecord(4, 1, "ja", "ruby", {"L1": [{"base": "走", "ruby": "そう"}]}, "ruby:test"),
    ]


@pytest.mark.parametrize("style", ["both", "apple", "amll"])
def test_compile_styles_and_roundtrip(track, timing, overlays, style):
    options = dict(style=style, langs=["zh-Hant", "en"], include_ruby=True)
    xml = compile_ttml(track, timing, overlays, **options)
    assert xml == compile_ttml(track, timing, overlays, **options)
    assert xml.startswith('<?xml version="1.0" encoding="UTF-8"?>')
    assert "T &amp; &quot;Y&quot; &lt;Z&gt;" in xml
    root = ET.fromstring(xml.encode("utf-8"))
    assert root.tag == TT + "tt" and root.get(LANG) == "ja"
    assert root.get(IT + "timing") == "Word"
    body = root.find(TT + "body")
    assert body.get("dur") == "00:05.000"
    assert [d.get(IT + "song-part") for d in body] == ["Verse", "Chorus"]
    assert body[0].get("begin") == "00:00.101" and body[0].get("end") == "00:03.900"
    apple = root.find(".//" + IT + "iTunesMetadata")
    assert (apple is not None) == (style != "amll")
    if apple is not None:
        assert [n.get(LANG) for n in apple[0]] == ["zh-Hant", "en"]
        assert apple[0][0].get("type") == "subtitle"
        assert apple[1][0].tag == IT + "transliteration"
    for node in (body[0][0], body[0][0][1]):
        inline = [c.get(LANG) for c in node if c.get(TM + "role") == "x-translation"]
        expected = ["zh-Hant", "en"] if node is body[0][0] else ["en"]
        assert inline == ([] if style == "apple" else expected)
    parsed = parse_ttml_to_canonical(xml)
    assert parsed.lines == timing.lines and parsed.agents == timing.agents
    assert parsed.overlays == {(o.overlay_type, o.lang_code): o.lines_map for o in overlays}
    assert parsed.meta == {
        "musicName": [track.title], "artists": [track.artist], "album": ["Album"],
        "isrc": ["ID"], "ncmMusicId": ["1"], "qqMusicId": ["2"], "spotifyId": ["3"],
        "appleMusicId": ["4"], "timingTier": ["forced_aligned"], "timingSource": ["align:test"],
        "semanticSource": ["llm:test"], "overlaySource:translation:en": ["human"],
        "overlaySource:translation:zh-Hant": ["llm:test"], "overlaySource:roman:ja-Latn": ["human"],
        "overlaySource:ruby:ja": ["ruby:test"], "overlaySource": ["llm:test,human,ruby:test"],
    }
    result = validate_ttml(xml, timing.raw_skeleton)
    assert result.valid and not result.errors and not result.warnings


def test_overlay_filtering_and_line_sync(track, timing, overlays):
    timing.has_word_sync = False
    timing.lines[0].words.clear()
    timing.lines[0].bg.words.clear()
    track.primary_lang = None
    timing.lines[2].song_part = None
    xml = compile_ttml(track, timing, overlays, langs=["en"], include_roman=False)
    assert 'itunes:timing="Line"' in xml and 'xml:lang="und"' in xml
    assert "ruby" not in xml and "styling" not in xml and "roman" not in xml and "zh-Hant" not in xml
    assert IT + "song-part" not in ET.fromstring(xml).find(TT + "body")[1].attrib
    parsed = parse_ttml_to_canonical(xml)
    assert parsed.lines[0].bg == BgVocalSpan(1023, 2789, "(Ah ah)")
    assert not parsed.has_word_sync and parsed.meta["overlaySource"] == ["human"]
    xml = compile_ttml(track, timing, overlays, langs=[], include_roman=False)
    assert "iTunesMetadata" not in xml and "overlaySource" not in xml
    with pytest.raises(ValueError):
        compile_ttml(track, timing, style="invalid")


RUBY = "{http://www.w3.org/ns/ttml#styling}ruby"


def _ruby_line(track, words, tokens, bg=None):
    text = "".join(w.text for w in words) if words else "".join(t["base"] for t in tokens)
    line = CanonicalLine("L1", 1000, 3000, text.strip(), words=words, bg=bg)
    timing = TimingTrackRecord(1, "forced_aligned", 3, "test", bool(words), [line], [line], [])
    ruby = LanguageOverlayRecord(1, 1, "ja", "ruby", {"L1": tokens}, "test")
    if bg:
        ruby.lines_map["L1#bg"] = [{"base": bg.text, "ruby": "こえ"}]
    xml = compile_ttml(track, timing, [ruby], include_ruby=True)
    assert validate_ttml(xml, [line]).valid
    p = ET.fromstring(xml).find(f".//{TT}p")
    pieces = []
    for node in p:
        if node.get(RUBY) != "container":
            pieces.append((node.text, None, node.get("begin"), node.get("end"), node.tail))
            continue
        base, above = node
        assert (base.get(RUBY), above.get(RUBY)) == ("base", "textContainer")
        text, = above
        assert text.get(RUBY) == "text" and base.get("begin") is None
        pieces.append((base.text, text.text, text.get("begin"), text.get("end"), node.tail))
    return p, pieces, parse_ttml_to_canonical(xml)


def test_ruby_takes_the_time_of_the_words_it_covers(track):
    # The reading spans two words, and the second word also holds plain letters.
    words = [WordSpan(1000, 1400, "今"), WordSpan(1400, 2000, "日は "), WordSpan(2000, 3000, "晴")]
    tokens = [{"base": "今日", "ruby": "きょう"}, {"base": "は "}, {"base": "晴", "ruby": "は"}]
    _, pieces, parsed = _ruby_line(track, words, tokens)
    assert pieces == [
        ("今日", "きょう", "00:01.000", "00:01.760", None),
        ("は ", None, "00:01.760", "00:02.000", None),
        ("晴", "は", "00:02.000", "00:03.000", None),
    ]
    assert parsed.lines[0].text == "今日は 晴"
    assert parsed.overlays[("ruby", "ja")] == {"L1": tokens}


def test_ruby_leaves_punctuation_little_time_and_keeps_blanks(track):
    words = [WordSpan(1000, 1900, "「愛」 "), WordSpan(1900, 3000, "だ")]
    tokens = [{"base": "「"}, {"base": "愛", "ruby": "あ"}, {"base": "」 だ"}]
    _, pieces, parsed = _ruby_line(track, words, tokens)
    assert [p[:2] for p in pieces] == [("「", None), ("愛", "あ"), ("」 ", None), ("だ", None)]
    assert pieces[1][2:4] == ("00:01.090", "00:01.810")
    words = [WordSpan(1000, 2000, "愛 "), WordSpan(2000, 3000, "だ")]
    _, pieces, parsed = _ruby_line(track, words, [{"base": "愛", "ruby": "あい"}, {"base": " だ"}])
    assert pieces[0] == ("愛", "あい", "00:01.000", "00:02.000", " ")
    assert parsed.lines[0].words == words


def test_ruby_without_word_timing_and_on_background(track):
    tokens = [{"base": "あの"}, {"base": "空", "ruby": "そら"}, {"base": "へ"}]
    bg = BgVocalSpan(1500, 2000, "声", [WordSpan(1500, 2000, "声")])
    p, pieces, parsed = _ruby_line(track, [], tokens, bg)
    assert p.text == "あの" and pieces[0] == ("空", "そら", None, None, "へ")
    assert parsed.lines[0].text == "あの空へ" and not parsed.lines[0].words
    assert parsed.lines[0].bg == bg
    assert parsed.overlays[("ruby", "ja")] == {
        "L1": tokens, "L1#bg": [{"base": "声", "ruby": "こえ"}]}


def test_ruby_does_not_invent_word_timing(track):
    words = [WordSpan(1000, 3000, "空を見る")]
    tokens = [{"base": "空", "ruby": "そら"}, {"base": "を"}, {"base": "見", "ruby": "み"}, {"base": "る"}]
    _, pieces, parsed = _ruby_line(track, words, tokens)
    assert pieces == [("空", "そら", None, None, "を"), ("見", "み", None, None, "る")]
    line = parsed.lines[0]
    assert (line.begin_ms, line.end_ms, line.text, line.words) == (1000, 3000, "空を見る", [])
    _, pieces, _ = _ruby_line(track, [WordSpan(1000, 3000, "空")], tokens[:1])
    assert pieces == [("空", "そら", "00:01.000", "00:03.000", None)]


def test_ruby_for_another_text_is_left_out(track):
    line = CanonicalLine("L1", 1000, 3000, "空", words=[WordSpan(1000, 3000, "空")])
    timing = TimingTrackRecord(1, "forced_aligned", 3, "test", True, [line], [line], [])
    ruby = LanguageOverlayRecord(1, 1, "ja", "ruby", {"L1": [{"base": "海", "ruby": "うみ"}]}, "test")
    xml = compile_ttml(track, timing, [ruby], include_ruby=True)
    assert "うみ" not in xml and parse_ttml_to_canonical(xml).lines == [line]


def test_read_ruby_with_several_timed_parts():
    parsed = parse_ttml_to_canonical("""<tt xmlns="http://www.w3.org/ns/ttml"
        xmlns:tts="http://www.w3.org/ns/ttml#styling" xml:lang="ja"><body><div>
        <p begin="12.0" end="14.0"><span tts:ruby="container"><span tts:ruby="base">灯</span><span
        tts:ruby="textContainer"><span tts:ruby="text" begin="12.0" end="12.5">あ</span><span
        tts:ruby="text" begin="12.5" end="13.0">かり</span></span></span><span begin="13.0"
        end="14.0">を</span></p></div></body></tt>""")
    assert parsed.lines[0].text == "灯を"
    assert parsed.lines[0].words == [WordSpan(12000, 13000, "灯"), WordSpan(13000, 14000, "を")]
    assert parsed.overlays == {("ruby", "ja"): {"L1": [{"base": "灯", "ruby": "あかり"}, {"base": "を"}]}}


def test_lrc_and_plain(track, timing, overlays):
    assert compile_plain(timing) == '走\nA & <B> "C"\nend'
    assert compile_lrc(track, timing, overlays) == compile_lrc(track, timing)
    assert compile_lrc(track, timing, overlays, langs=["zh-Hant", "en"]) == (
        "[00:00.10] 走\n[00:00.10] 跑\n[00:00.10] run & <go>\n"
        '[00:02.88] A & <B> "C"\n[00:04.00] end'
    )
    enhanced = compile_lrc(track, timing, word_sync=True)
    assert enhanced.startswith("[00:00.10] <00:00.11>走 <00:01.00>")
    assert '[00:02.88] A & <B> "C"' in enhanced
    timing.timing_tier = "plain_unsynced"
    assert compile_lrc(track, timing, overlays, word_sync=True) == ""


def test_disjoint_parts_long_duration_and_overlaps(track, timing):
    timing.lines[0].song_part = "Chorus"
    timing.lines[-1].end_ms = 3_601_123
    xml = compile_ttml(track, timing)
    body = ET.fromstring(xml).find(TT + "body")
    assert body.get("dur") == "01:00:01.123"
    assert [d.get(IT + "song-part") for d in body] == ["Chorus", "Verse", "Chorus"]
    assert validate_ttml(xml, timing.lines).valid


def test_reordered_ids_and_reversed_line(track, timing):
    xml = compile_ttml(track, timing)
    assert not validate_ttml(xml, timing.raw_skeleton[::-1]).valid
    assert not validate_ttml(xml.replace('end="00:02.901"', 'end="00:00.001"')).valid


@pytest.mark.parametrize(("old", "new", "message"), [
    ("http://www.w3.org/ns/ttml#", "urn:bad#", "namespace"),
    ("timingTier", "other", "timingTier"),
    ('itunes:key="L1"', 'itunes:key="X"', "itunes:key"),
    ('itunes:key="L2"', "", "itunes:key"),
    ('begin="00:00.101"', 'begin="00:00.102"', "timestamp"),
    ('end="00:02.901"', 'end="00:02.902"', "timestamp"),
    ('begin="00:00.110"', 'begin="00:02.000"', "begin exceeds end"),
    ('begin="00:00.110"', "", "missing begin"),
    ('end="00:02.901"', 'end="bad"', "timestamp"),
    ('begin="00:00.110"', 'begin="-1ms"', "negative"),
])
def test_validation_rejects_corruption(track, timing, old, new, message):
    xml = compile_ttml(track, timing)
    result = validate_ttml(xml.replace(old, new), timing.raw_skeleton)
    assert not result.valid and any(message in e for e in result.errors)


def test_malformed_xml_line_counts_and_illegal_controls(track, timing):
    assert not validate_ttml("<tt>").valid
    assert not validate_ttml("<tt/>").valid
    track.album = "one\x00two"
    xml = compile_ttml(track, timing)
    assert validate_ttml(xml).valid
    assert not validate_ttml(xml, []).valid
    assert not validate_ttml(xml, timing.raw_skeleton[:-1]).valid
    timing.lines = []
    empty = compile_ttml(track, timing)
    assert not validate_ttml(empty, timing.raw_skeleton).valid
    assert validate_ttml(empty, []).valid
