"""Offline Stage 1 integration tests using synthetic audio tags and HTTP responses."""

import codecs
import json
import os
import wave
from types import SimpleNamespace

import httpx
import pytest

from finallyrics.db import LyricsDatabase
from finallyrics.models import CanonicalLine, TrackRecord, WordSpan
from finallyrics.scanner import metadata
from finallyrics.scanner.encoding import decode_text_bytes
from finallyrics.scanner.library_scanner import scan_music_library
from finallyrics.sources.amll_index import AmllIndexMatcher
from finallyrics.sources.lrc_parser import parse_lrc_or_elrc, parse_lrclib_lyricsfile
from finallyrics.sources.lrclib_client import LrclibClient
from finallyrics.sources.seed_pipeline import run_seed_acquisition


@pytest.fixture
def db(tmp_path):
    with LyricsDatabase(tmp_path / "test.sqlite") as database:
        yield database


@pytest.mark.parametrize("encoding,text", [
    ("ascii", "abcd"), ("ascii", "[00:01.00] Test!"), ("utf-8", "春の風"),
    ("utf-8-sig", "한국어"), ("utf-16", "中文"), ("utf-16-le", "[00:01] hello"),
    ("utf-16-be", "[00:01] hello"), ("cp949", "안녕하세요 세계"),
    ("cp949", "[00:03.10] 가사 테스트"), ("gb18030", "你好世界"),
    ("gb18030", "[00:03.10] 中文歌词测试"), ("big5", "繁體中文歌詞"),
    ("shift_jis", "こんにちは世界"), ("cp874", "สวัสดีครับ"),
    ("cp949", "사랑해"), ("gb18030", "测试歌词"), ("gb18030", "我爱你"),
    ("gb18030", "你好"), ("gb18030", "世界"), ("big5", "你好世界"),
])
def test_encoding(encoding, text):
    assert decode_text_bytes(text.encode(encoding)) == text


def test_explicit_bom():
    assert decode_text_bytes(codecs.BOM_UTF16_BE + "天".encode("utf-16-be")) == "天"
    assert decode_text_bytes(codecs.BOM_UTF16_LE + "天".encode("utf-16-le")) == "天"


def test_encrypted_metadata(monkeypatch):
    if os.name != "nt":
        pytest.importorskip("cryptography")
    # Synthetic metadata encrypted with a test-only key, bytes 00 through 0f.
    comment = "163 key(Don't modify):QriiFuY6vnaG5bTl9hweF6glioNfc/BbAyaSwYlKbio="
    monkeypatch.delenv("NETEASE_METADATA_KEY_HEX", raising=False)
    assert metadata._netease_id(comment) is None
    monkeypatch.setenv("NETEASE_METADATA_KEY_HEX", bytes(range(16)).hex())
    assert metadata._netease_id(comment) == "12345"
    assert metadata._netease_id(comment[:-4]) is None


def test_lrc_order_spacers_and_offset():
    parsed = parse_lrc_or_elrc(
        "[ar:Test]\n[00:10.02][01:20.125] repeat\n[00:11.14] \n[00:03.999] first\n[offset:+100]",
        duration_ms=83000,
    )
    assert parsed.timing_tier == "line_synced" and not parsed.has_word_sync
    assert parsed.lines == [
        CanonicalLine("L1", 4099, 10120, "first"),
        CanonicalLine("L2", 10120, 11240, "repeat"),
        CanonicalLine("L3", 80225, 83000, "repeat"),
    ]
    assert parsed.plain_text == "first\nrepeat\nrepeat"
    assert parse_lrc_or_elrc("[offset:-200]\n[00:00.01] one").lines[0].begin_ms == 0


@pytest.mark.parametrize("translation,lang", [("这是歌词", "zh-Hans"), ("這是歌詞", "zh-Hant")])
def test_bilingual(translation, lang):
    parsed = parse_lrc_or_elrc(f"[00:01] day\n[00:01.00]{translation}\n[00:02] next")
    assert parsed.translations == {lang: {"L1": translation}}
    assert parsed.lines[0].end_ms == 2000
    assert parsed.lines[1].id == "L2" and parsed.plain_text == "day\nnext"


@pytest.mark.parametrize("prefix", ["[00:01.00]", "<00:01.00>", "[00:01]<00:01>"])
def test_elrc(prefix):
    result = parse_lrc_or_elrc(f"[offset:10]\n{prefix}blue <00:01.234>sky<00:02>\n[00:03]next")
    assert result.has_word_sync and result.timing_tier == "converted_elrc"
    assert result.lines[0].text == "blue sky"
    assert result.lines[0].words == [WordSpan(1010, 1244, "blue "), WordSpan(1244, 2010, "sky")]


def test_plain_and_empty():
    parsed = parse_lrc_or_elrc("[ti:title]\nfirst\n\nsecond\n")
    assert parsed.timing_tier == "plain_unsynced" and not parsed.has_word_sync
    assert parsed.lines == [CanonicalLine("L1", 0, 0, "first"), CanonicalLine("L2", 0, 0, "second")]
    assert not parse_lrc_or_elrc("[00:03]\n[00:05]").lines


def test_elrc_long_final_line():
    line = parse_lrc_or_elrc("[00:01]wind <00:08>rises<00:10>").lines[0]
    assert line.words == [WordSpan(1000, 8000, "wind "), WordSpan(8000, 10000, "rises")]
    assert line.end_ms == 10000


YAML = """lines:
- text: Blue paper kite
  start_ms: 14030
  end_ms: 17670
  words:
  - text: 'Blue '
    start_ms: 14030
    end_ms: 15000
  - text: 'paper '
    start_ms: 15100
  - text: kite
    start_ms: 16703
"""


def test_lyricsfile():
    result = parse_lrclib_lyricsfile(YAML)
    assert result.has_word_sync and result.timing_tier == "converted_elrc"
    assert result.lines[0].words == [WordSpan(14030, 15000, "Blue "), WordSpan(15100, 16703, "paper "),
                                     WordSpan(16703, 17670, "kite")]
    assert parse_lrclib_lyricsfile("lines: [{start_ms: 4, text: demo}]", 50).lines[0].end_ms == 50
    for invalid in ("bad: [", "{}", "lines: [null]", "lines: [{words: []}]"):
        assert parse_lrclib_lyricsfile(invalid) is None


def test_lyricsfile_words_that_yaml_would_convert():
    parsed = parse_lrclib_lyricsfile("""lines:
- text: Oh no, on and on
  start_ms: 1000
  end_ms: null
  words:
  - {text: 'Oh ', start_ms: 1000}
  - {text: no, start_ms: 1200}
  - {text: on, start_ms: 1500.0, end_ms: null}
- text: no
  start_ms: 3000
""")
    assert [word.text for word in parsed.lines[0].words] == ["Oh ", "no", "on"]
    assert (parsed.lines[0].end_ms, parsed.lines[1].text) == (3000, "no")


def test_one_span_per_line_is_line_timing():
    parsed = parse_lrclib_lyricsfile("""lines:
- {text: a whole line, start_ms: 1000, words: [{text: a whole line, start_ms: 1000}]}
- {text: 另一整行, start_ms: 3000, words: [{text: 另一整行, start_ms: 3000}]}
""")
    assert (parsed.timing_tier, parsed.has_word_sync) == ("line_synced", False)
    assert not any(line.words for line in parsed.lines)


def _entry(filename):
    return json.dumps({"metadata": [
        ["musicName", ["Test (Live)"]], ["artists", ["Band", "Guest"]], ["album", ["Demo"]],
        ["ncmMusicId", ["100", "101"]], ["qqMusicId", ["Q"]], ["spotifyId", ["Sp"]],
        ["appleMusicId", ["AM"]], ["isrc", ["DE-123"]]], "rawLyricFile": filename})


def test_index(tmp_path):
    matcher = AmllIndexMatcher(tmp_path / "index")
    assert matcher.load_jsonl(_entry("a") + "\ninvalid\n" + _entry("b")) == 2
    for field, value in {"ncm_id": "101", "qq_id": "Q", "spotify_id": "Sp",
                         "apple_music_id": "AM", "isrc": "de123"}.items():
        assert matcher.match(TrackRecord(1, "", "", "", 10, **{field: value})).raw_lyric_file == "b"
    for title, artist in [("Test (Live)", "Band / Guest"), ("test", "BAND feat. Guest"),
                          ("Band", "test (LIVE)"), ("Ｔｅｓｔ", "Band")]:
        assert matcher.match(TrackRecord(1, title, artist, "", 10)).raw_lyric_file == "b"
    assert matcher.match(TrackRecord(1, "Other", "Band", "", 10)) is None


XML = """<tt xmlns:amll="urn:amll" xmlns:ttm="urn:ttm" xml:lang="en">
<head><metadata><amll:meta key="timingTier" value="converted_elrc"/></metadata></head>
<body><div><p begin="1s" end="3s"><span begin="1s" end="2s">blue</span>
<span ttm:role="x-translation" xml:lang="zh-Hans">蓝</span></p></div></body></tt>"""


def test_scan_and_rescan(tmp_path, db, monkeypatch):
    for folder in ("attachments", "_ROON_BACKUP_", "@eaDir", "#recycle", ".git", ".hidden"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "ignore.mp3").touch()
    (tmp_path / "skip.mp3.downloading").touch()
    root = tmp_path / "album"
    root.mkdir()
    for name in ("Band - Title.FLAC", "ttml.mp3", "plain.wav", "words.opus", "embedded.m4a"):
        (root / name).touch()
    (root / "Band - Title.LRC").write_text("[00:01]demo\n[00:01]这是歌词", encoding="gb18030")
    (root / "ttml.ttml").write_text(XML, encoding="utf-8")
    (root / "ttml.lrc").write_text("unused")
    (root / "words.elrc").write_text("[00:01]blue <00:02>sky")
    (root / "plain.txt").write_text("one\ntwo")
    calls = []

    def audio(path):
        calls.append(path)
        tags = {}
        if path.stem == "embedded":
            tags = {"©nam": ["Meta"], "aART": ["Artist"], "©lyr": ["some words"],
                    "ncmMusicId": ["54"], "MUSICBRAINZ_TRACKID": ["mb"], "cnID": [22]}
        return SimpleNamespace(info=SimpleNamespace(length=30.25), tags=tags)

    monkeypatch.setattr(metadata.mutagen, "File", audio)
    summary = scan_music_library(tmp_path, db)
    assert summary.added == summary.scanned == summary.imported == summary.enqueued == 5
    tracks = {t.title: t for t in db.list_tracks()}
    assert tracks["Title"].artist == "Band" and tracks["Title"].duration_ms == 30250
    assert db.get_overlays(tracks["Title"].id)[0].source == "local_lrc_bilingual"
    assert tracks["Meta"].ncm_id == "54" and tracks["Meta"].musicbrainz_track_id == "mb"
    assert tracks["Meta"].apple_music_id == "22"
    assert tracks["ttml"].sidecar_ttml_path == str(root / "ttml.ttml")
    assert db.get_timing_track(tracks["ttml"].id).timing_source == "local_sidecar:.ttml"
    assert db.get_stats()["timing_tiers"] == {"plain_unsynced": 2, "converted_elrc": 2, "line_synced": 1}
    queries = []
    db._conn.set_trace_callback(queries.append)
    repeat = scan_music_library(tmp_path, db)
    db._conn.set_trace_callback(None)
    assert repeat.unchanged == 5 and repeat.enqueued == 0 and len(calls) == 5
    assert len([query for query in queries if query.startswith("SELECT")]) == 1
    (root / "plain.wav").write_bytes(b"changed")
    assert scan_music_library(tmp_path, db).updated == 1 and len(calls) == 6


def test_actual_wav(tmp_path, db):
    with wave.open(str(tmp_path / "untagged.wav"), "wb") as audio:
        audio.setparams((1, 2, 8000, 0, "NONE", ""))
        audio.writeframes(bytes(16000))
    assert scan_music_library(tmp_path, db, limit=0).scanned == 0
    assert scan_music_library(tmp_path, db, enqueue_fetch=False).enqueued == 0
    assert db.list_tracks()[0].duration_ms == 1000


def test_probe_id3_and_invalid_ttml(tmp_path, db, monkeypatch):
    (tmp_path / "Song - Artist.mp3").touch()
    (tmp_path / "Song - Artist.ttml").write_text("<bad")
    tags = {"TPE1": ["Artist"], "USLT::eng": SimpleNamespace(text="words"),
            "TXXX:spotify_id": ["SP"], "TSRC": ["abc"]}
    monkeypatch.setattr(metadata.mutagen, "File", lambda p: SimpleNamespace(
        info=SimpleNamespace(length=0), tags=tags))
    monkeypatch.setattr(metadata.subprocess, "run", lambda *a, **kw: SimpleNamespace(
        stdout=b'{"format":{"duration":"5.012","tags":{"album":"Demo","qq_id":"qq"}}}'))
    summary = scan_music_library(tmp_path, db)
    assert summary.imported == summary.errors == 1
    track = db.list_tracks()[0]
    assert (track.title, track.artist, track.album, track.duration_ms) == ("Song", "Artist", "Demo", 5012)
    assert (track.isrc, track.spotify_id, track.qq_id) == ("abc", "SP", "qq")
    assert db.get_timing_track(track.id).lines[0].text == "words"


@pytest.mark.asyncio
async def test_search_duration_and_swapped_tags():
    def handle(request):
        params = request.url.params
        if request.url.path == "/api/get":
            assert params["duration"] == "20" and params["album_name"] == "album"
            return httpx.Response(404)
        if params["track_name"] != "song" or params["artist_name"] != "Band":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[
            {"id": 1, "duration": 23.101, "plainLyrics": "wrong"},
            {"id": 2, "duration": 17.1, "syncedLyrics": "[00:01]right", "hasWordSync": True,
             "lyricsfile": "bad: ["},
        ])
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        result = await LrclibClient(client).fetch(TrackRecord(1, "Band", "Song (Live)", "album", 20100))
        assert result.lrclib_id == 2 and result.lyrics.timing_tier == "line_synced"


@pytest.mark.asyncio
async def test_pipeline(db, tmp_path, monkeypatch):
    def add(title):
        return db.upsert_track(title=title, artist="Band", duration_ms=20000)

    amll, upgrade, plain, line, instrumental, missing = map(add, ["Test", "Upgrade", "Plain", "Line", "Inst", "None"])
    db.upsert_timing_track(track_id=upgrade, timing_tier="line_synced", timing_source="local",
                           lines=[CanonicalLine("L1", 0, 1000, "old")])
    requests = []

    def handle(request):
        requests.append(request.url.path)
        if request.url.path.endswith(".jsonl"):
            return httpx.Response(200, text=_entry("track.ttml"))
        if request.url.path.endswith("/raw-lyrics/track.ttml"):
            return httpx.Response(200, text=XML)
        if request.url.path == "/api/search":
            return httpx.Response(200, json=[])
        title = request.url.params["track_name"]
        assert title != "Test"
        payload = {
            "Upgrade": {"id": 10, "hasWordSync": True, "lyricsfile": YAML, "syncedLyrics": "ignored"},
            "Plain": {"id": 11, "plainLyrics": "plain"},
            "Line": {"id": 12, "syncedLyrics": "[00:01]line"},
            "Inst": {"id": 13, "instrumental": True},
        }.get(title)
        return httpx.Response(200, json=payload) if payload else httpx.Response(404)

    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(handle), **kw))
    stats = await run_seed_acquisition(db, cache_dir=tmp_path, concurrency=2, limit=5)
    assert stats.processed == 5 and stats.amll == 1 and stats.lrclib == 3
    assert stats.forced_align == 2 and stats.llm_semantic == 4 and stats.instrumental == 1
    track = db.get_track(amll)
    assert (track.spotify_id, track.ncm_id, track.qq_id, track.apple_music_id, track.isrc) == (
        "Sp", "100", "Q", "AM", "DE-123")
    assert db.get_timing_track(amll).timing_tier == "human_verified"
    assert db.get_overlays(amll)[0].lines_map == {"L1": "蓝"}
    assert db.get_timing_track(upgrade).timing_tier == "converted_elrc"
    assert db.get_track(instrumental).instrumental and db.get_track(instrumental).lrclib_id == 13
    assert db.get_timing_track(plain).timing_tier == "plain_unsynced"
    assert db.get_timing_track(line).timing_tier == "line_synced"
    assert (await run_seed_acquisition(db, cache_dir=tmp_path, track_ids=[missing])).missing == 1
    assert (await run_seed_acquisition(db, cache_dir=tmp_path)).processed == 0
    assert sum(path.endswith(".jsonl") for path in requests) == 1
    assert db.get_stats()["pipeline_jobs"] == {"fetch_seed:done": 6, "forced_align:pending": 2,
                                               "llm_semantic:pending": 4}


@pytest.mark.asyncio
async def test_failed_refresh_keeps_last_good_cache(tmp_path):
    cache = tmp_path / "index.jsonl"
    cache.write_text(_entry("cached.ttml"), encoding="utf-8")
    matcher = AmllIndexMatcher(cache)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text="bad data"))
    async with httpx.AsyncClient(transport=transport) as client:
        await matcher.load(client, refresh=True)
    assert matcher.match(TrackRecord(1, "Test", "Band", "", 10)).raw_lyric_file == "cached.ttml"
    assert cache.read_text(encoding="utf-8") == _entry("cached.ttml")


@pytest.mark.asyncio
async def test_pipeline_failure_isolation_and_locks(tmp_path, db, monkeypatch):
    def add(name):
        return db.upsert_track(title=name, artist="Band", duration_ms=20000)

    protected, failed, weaker, fallback = map(add, ("Protected", "Offline", "Line", "Test"))
    for tid in (protected, failed, weaker):
        db.upsert_timing_track(track_id=tid, timing_tier="line_synced", timing_source="local",
                               lines=[CanonicalLine("L1", 0, 1000, "original")], is_locked=tid == protected)
    db.upsert_language_overlay(track_id=fallback, lang_code="zh-Hans", overlay_type="translation",
                               lines_map={"L1": "human text"}, source="human")

    def handle(request):
        if request.url.path.endswith(".jsonl"):
            return httpx.Response(200, text=_entry("broken.ttml"))
        if request.url.path.endswith(".ttml"):
            return httpx.Response(200, text="<invalid")
        name = request.url.params["track_name"]
        assert name != "Protected"
        if name == "Offline":
            return httpx.Response(503)
        if name == "Line":
            return httpx.Response(200, json={"plainLyrics": "weaker"})
        return httpx.Response(200, json={"syncedLyrics": "[00:01]fallback\n[00:01]这是歌词"})

    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(handle), **kw))
    stats = await run_seed_acquisition(db, cache_dir=tmp_path)
    assert stats.errors == 1 and stats.processed == 4
    assert db.get_stats()["pipeline_jobs"]["fetch_seed:failed"] == 1
    for tid in (protected, failed, weaker):
        assert db.get_timing_track(tid).lines[0].text == "original"
    assert db.get_timing_track(fallback).lines[0].text == "fallback"
    assert db.get_overlays(fallback)[0].lines_map == {"L1": "human text"}


@pytest.mark.parametrize("lang,text,stored", [
    ("und", "so ra", ["ja-Latn"]), ("ja", "sora", ["ja-Latn"]), ("ja-Latn", "sora", ["ja-Latn"]),
    ("ja", "スカイ", []), ("zh-Latn-jyutping", "tin1 hung1", ["yue-Latn"]),
])
def test_imported_romanization_is_labelled_by_script(db, lang, text, stored):
    from finallyrics.sources.import_lyrics import import_ttml

    track_id = db._conn.execute(
        "INSERT INTO tracks(title,title_norm,artist,artist_norm,album,album_norm,duration_ms)"
        " VALUES('a','a','b','b','','',5000)").lastrowid
    db._conn.commit()
    xml = f"""<tt xmlns="http://www.w3.org/ns/ttml" xmlns:ttm="http://www.w3.org/ns/ttml#metadata"
        xml:lang="ja"><body><div><p begin="1.0" end="2.0"><span begin="1.0" end="2.0">空</span><span
        ttm:role="x-roman" xml:lang="{lang}">{text}</span></p></div></body></tt>"""
    assert import_ttml(db, track_id, xml, "amll-ttml-db")
    assert [o.lang_code for o in db.get_overlays(track_id)] == stored
