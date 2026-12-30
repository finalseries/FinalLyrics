"""Offline protocol, SQLite, provider and command-line integration checks."""

import asyncio
import json
from pathlib import Path

import pytest

from finallyrics.cli import main
from finallyrics.db import LyricsDatabase
from finallyrics.llm import providers
from finallyrics.llm.batch_manager import (
    export_batch_shards, import_patch_shards, run_live_enrichment,
)
from finallyrics.llm.prompt_protocol import (
    build_semantic_input, build_semantic_prompts, parse_and_validate_patches,
)
from finallyrics.models import CanonicalLine, WordSpan


@pytest.fixture
def db(tmp_path):
    with LyricsDatabase(tmp_path / "lyrics.db") as database:
        yield database


def seed(db, tier="forced_aligned", *, locked=False, audio=None, instrumental=False):
    tid = db.upsert_track(title="Test", artist="A & B", album="Album", duration_ms=78000,
                          audio_path=str(audio) if audio else None, instrumental=instrumental)
    lines = [
        CanonicalLine("L1", 13001, 14982, "空 (Ah)", words=[
            WordSpan(13001, 14287, "空 "), WordSpan(14287, 14982, "(Ah)"),
        ]),
        CanonicalLine("L2", 16000, 17200, "花", words=[WordSpan(16000, 17200, "花")]),
    ]
    db.upsert_timing_track(track_id=tid, timing_tier=tier, timing_source="test",
                            lines=lines, is_locked=locked)
    return tid


def patch(tid):
    return {
        "track_id": tid, "primary_lang": "ja", "source": "human",
        "agents": [{"id": "v1"}, {"id": "v2", "name": "B"}],
        "sections": [{"part": "Verse", "start_line": "L1", "end_line": "L2"},
                     {"part": "Fake", "start_line": "L1", "end_line": "L2"}],
        "line_agents": {"L2": "v2", "L3": "v1"},
        "bg_spans": {"L1": {"position": "suffix", "text": "(Ah)"},
                     "L2": {"position": "prefix", "text": "(fake)"}},
        "translations": {
            "ja": {"L1": "空"}, "zh-Hant": {"L1": "天空", "L2": "花"},
            "en": {"L1": "sky", "L1#bg": "(Ah)", "L2": "flower", "L2#bg": "fake", "L3": "x"},
        },
        "roman": {"lang": "ja-Latn", "lines": {"L1": "sora", "L2": "hana", "L3": "no"}},
        "ruby": {"L1": [{"base": "空", "ruby": "そら"}], "L2": [{"base": "雪"}],
                 "L3": [{"base": "x"}]},
    }


def test_compact_prompts(db):
    tid = seed(db)
    item = build_semantic_input(db.get_track(tid), db.get_timing_track(tid))
    assert item == {
        "track_id": tid, "title": "Test", "artist": "A & B", "album": "Album",
        "target_translations": ["zh-Hant", "en"], "want_roman": True, "want_ruby": True,
        "lines": [{"id": "L1", "text": "空 (Ah)"}, {"id": "L2", "text": "花"}],
    }
    system, user = build_semantic_prompts([item])
    assert json.loads(user) == item
    for forbidden in ("begin_ms", "end_ms", "words", "13001", "14287", "78000", "<tt"):
        assert forbidden not in system + user
    system, user = build_semantic_prompts([item] * 10)
    assert "patches" in system and len(json.loads(user)["tracks"]) == 10
    for n in (0, 11):
        with pytest.raises(ValueError):
            build_semantic_prompts([item] * n)


@pytest.mark.parametrize("bad", [[None], [{}], [{"base": "雪"}], [{"base": "花", "ruby": []}]])
def test_fenced_patch_guards(db, bad):
    tid = seed(db)
    raw = patch(tid)
    raw["ruby"]["L2"] = bad
    fenced = "\x60\x60\x60json\n" + json.dumps({"patches": [raw, patch(999)]}) + "\n\x60\x60\x60"
    result, = parse_and_validate_patches(fenced, {tid: db.get_timing_track(tid).raw_skeleton},
                                         "llm:test")
    assert result.source == "llm:test"
    assert list(result.ruby) == ["L1"]
    assert result.ruby["L1"][0].ruby == "そら"
    assert set(result.translations) == {"en", "zh-Hant"}
    assert set(result.translations["en"]) == {"L1", "L2", "L1#bg"}
    assert result.roman.lines == {"L1": "sora", "L2": "hana"}
    assert list(result.bg_spans) == ["L1"]
    assert result.line_agents == {"L2": "v2"}
    assert [s.part for s in result.sections] == ["Verse"]


def test_export_import_roundtrip_and_locks(db, tmp_path):
    low = seed(db, "line_synced")
    tid = seed(db)
    seed(db, "plain_unsynced")
    seed(db, instrumental=True)
    db.upsert_language_overlay(track_id=tid, lang_code="en", overlay_type="translation",
                               lines_map={"L1": "manual"}, source="human", is_locked=False)
    db.upsert_language_overlay(track_id=tid, lang_code="zh-Hant", overlay_type="translation",
                               lines_map={"L1": "人工"}, source="local", is_locked=True)
    before = db.get_timing_track(tid)
    paths = export_batch_shards(db, tmp_path, batch_size=1)
    assert [p.name for p in paths] == ["batch_001.json", "batch_002.json"]
    first, second = [json.loads(p.read_text(encoding="utf-8")) for p in paths]
    assert first["tracks"][0]["track_id"] == tid and second["tracks"][0]["track_id"] == low
    assert first["tracks"][0]["target_translations"] == []
    assert "patch_001.json" in first["instructions"]
    (tmp_path / "patch_001.json").write_text(json.dumps({"patches": [patch(tid)]}), encoding="utf-8")
    summary = import_patch_shards(db, tmp_path, default_source="llm:mock")
    assert not summary.errors
    assert (summary.tracks_enriched, summary.overlays_written, summary.locked_preserved) == (1, 2, 2)
    after = db.get_timing_track(tid)
    assert after.raw_skeleton == before.raw_skeleton
    assert after.semantic_source == "llm:mock"
    assert after.lines[1].agent == "v2" and after.lines[0].song_part == "Verse"
    for raw, line in zip(before.raw_skeleton, after.lines, strict=True):
        assert (line.id, line.begin_ms, line.end_ms) == (raw.id, raw.begin_ms, raw.end_ms)
        assert line.words + (line.bg.words if line.bg else []) == raw.words
    overlays = {o.lang_code: o for o in db.get_overlays(tid)}
    assert overlays["en"].lines_map == {"L1": "manual"}
    assert overlays["zh-Hant"].lines_map == {"L1": "人工"}
    assert overlays["ja"].lines_map["L1"][0]["ruby"] == "そら"
    assert db.get_stats()["pipeline_jobs"]["llm_semantic:done"] == 1
    assert not export_batch_shards(db, tmp_path, track_ids=[tid])


def test_jsonl_rollback_is_per_track(db, tmp_path):
    first, second = seed(db), seed(db)
    db._conn.execute(f"""CREATE TRIGGER abort_test BEFORE INSERT ON language_overlays
        WHEN NEW.track_id={first} AND NEW.overlay_type='roman'
        BEGIN SELECT RAISE(ABORT, 'test failure'); END""")
    path = tmp_path / "patch.jsonl"
    path.write_text(json.dumps(patch(first)) + "\ninvalid\n" + json.dumps(patch(second)), encoding="utf-8")
    summary = import_patch_shards(db, path)
    assert len(summary.errors) == 2 and summary.tracks_enriched == 1
    assert not db.get_overlays(first)
    assert db.get_track(first).primary_lang is None
    assert db.get_timing_track(first).semantic_source is None
    assert db.get_timing_track(second).semantic_source == "llm:gpt-6.3-astra"


def test_locked_timing_allows_independent_overlays(db, tmp_path):
    tid = seed(db, locked=True)
    before = db.get_timing_track(tid)
    path = tmp_path / "patch.json"
    path.write_text(json.dumps(patch(tid)), encoding="utf-8")
    summary = import_patch_shards(db, path)
    assert summary.overlays_written >= 2
    assert db.get_timing_track(tid) == before


def test_live_resume_missing_track_and_ignore_unrequested(db):
    first, second, other = seed(db), seed(db), seed(db)

    class FakeProvider:
        name = "mock"
        source_tag = "llm:mock"
        calls = []

        async def generate_patches(self, inputs):
            self.calls.append([item["track_id"] for item in inputs])
            return [patch(inputs[0]["track_id"]), patch(other)]

    provider = FakeProvider()
    for errors in (1, 0, 0):
        result = asyncio.run(run_live_enrichment(db, provider, batch_size=2, track_ids=[first, second]))
        assert len(result.errors) == errors
    assert provider.calls == [[first, second], [second]]
    assert db.get_stats()["pipeline_jobs"] == {"llm_semantic:done": 2}
    assert not db.get_overlays(other)


def test_cli_batch_and_stats(db, tmp_path, capsys):
    tid = seed(db)
    opts = ["--db", str(db.db_path)]
    assert main(["batch-export", *opts, "--out-dir", str(tmp_path), "--track-ids", str(tid)]) == 0
    assert (tmp_path / "batch_001.json").exists()
    path = tmp_path / "patch_001.json"
    path.write_text(json.dumps([patch(tid)]), encoding="utf-8")
    assert main(["batch-import", str(path), *opts, "--source", "llm:custom"]) == 0
    assert db.get_timing_track(tid).semantic_source == "llm:custom"
    capsys.readouterr()
    assert main(["stats", *opts]) == 0
    stats = json.loads(capsys.readouterr().out)
    assert stats["total_tracks"] == 1 and stats["pipeline_jobs"]["llm_semantic:done"] == 1


def test_sidecar_protection_and_export(db, tmp_path):
    audio = tmp_path / "song.flac"
    lrc, side = audio.with_suffix(".lrc"), audio.with_suffix(".ttml")
    for path in (audio, lrc, side):
        path.write_bytes(b"original")
    tid = seed(db, audio=audio)
    out = tmp_path / "out"
    args = ["export-ttml", "--db", str(db.db_path), "--sidecar", "--out-dir", str(out)]
    assert main(args) == 0
    assert side.read_bytes() == b"original" and len(list(out.glob("*.ttml"))) == 1
    assert main([*args, "--overwrite"]) == 0
    generated = side.read_bytes()
    assert b"timingTier" in generated
    assert Path(db.get_track(tid).sidecar_ttml_path) == side
    db._conn.execute("UPDATE tracks SET title='Updated' WHERE id=?", (tid,))
    db._conn.commit()
    assert main(args) == 0
    assert b"Updated" in side.read_bytes()
    side.write_bytes(generated + b"<!-- manual -->")
    assert main(args) == 0
    assert side.read_bytes().endswith(b"<!-- manual -->")
    assert audio.read_bytes() == lrc.read_bytes() == b"original"


def test_http_providers(monkeypatch):
    async def post(url, headers, payload):
        content = json.dumps(patch(1))
        if url.endswith("/chat/completions"):
            assert headers["Authorization"] == "Bearer test"
            return {"choices": [{"message": {"content": content}}]}
        if url.endswith("/v1/messages"):
            assert headers["x-api-key"] == "test"
            return {"content": [{"type": "text", "text": content}]}
        assert url.endswith(":generateContent") and headers["x-goog-api-key"] == "test"
        assert payload["generationConfig"]["responseMimeType"] == "application/json"
        return {"candidates": [{"content": {"parts": [{"text": content}]}}]}

    monkeypatch.setattr(providers, "_post", post)
    for adapter in (providers.OpenAICompatProvider, providers.AnthropicProvider, providers.GeminiProvider):
        provider = adapter("model", api_key="test")
        assert asyncio.run(provider.generate_patches([{"track_id": 1}])) == [patch(1)]
        assert provider.source_tag == "llm:model"


def test_cli_providers(monkeypatch):
    async def run(name, args, prompt, cwd):
        assert "private" in prompt and "private" not in args
        if name == "codex":
            assert args[0] == "exec" and args[-1] == "-"
            Path(args[args.index("--output-last-message") + 1]).write_text(
                json.dumps(patch(1)), encoding="utf-8")
            return "log output"
        assert name == "claude" and "-p" in args
        return json.dumps(patch(1))

    monkeypatch.setattr(providers, "_run_cli", run)
    for provider in (providers.CodexCliProvider(), providers.ClaudeCliProvider()):
        assert asyncio.run(provider.generate_patches([{"title": "private"}])) == [patch(1)]


def test_empty_library_commands(db, tmp_path, capsys):
    music = tmp_path / "music"
    music.mkdir()
    for command, key in [
        (["scan", str(music)], "scanned"),
        (["fetch-seeds", "--cache-dir", str(tmp_path / "cache")], "processed"),
        (["align", "--device", "cpu", "--no-separation"], "processed"),
    ]:
        assert main([*command, "--db", str(db.db_path), "--limit", "1"]) == 0
        assert json.loads(capsys.readouterr().out)[key] == 0


def test_enrich_command(db, monkeypatch):
    tid = seed(db)
    monkeypatch.setenv("OPENAI_API_KEY", "cloud-only")
    monkeypatch.delenv("OPENAI_COMPAT_API_KEY", raising=False)

    async def generate(provider, inputs):
        assert provider.model == "local" and provider.base_url == "http://localhost/v1"
        assert provider.api_key is None
        assert inputs[0]["target_translations"] == ["en"]
        return [patch(tid)]

    monkeypatch.setattr(providers.OpenAICompatProvider, "generate_patches", generate)
    assert main(["enrich", "--provider", "openai", "--model", "local", "--db", str(db.db_path),
                 "--base-url", "http://localhost/v1", "--langs", "en",
                 "--no-roman", "--no-ruby"]) == 0
    assert db.get_timing_track(tid).semantic_source == "llm:local"
    assert [o.lang_code for o in db.get_overlays(tid)] == ["en"]


def test_malformed_shard_member_does_not_block_valid_track(db, tmp_path):
    tid = seed(db)
    path = tmp_path / "patch_001.json"
    path.write_text(json.dumps({"patches": [None, patch(9999), patch(tid)]}), encoding="utf-8")
    result = import_patch_shards(db, path)
    assert len(result.errors) == 2
    assert result.tracks_enriched == 1 and result.overlays_written == 4


def test_generated_higher_tier_is_preserved(db, tmp_path):
    audio = tmp_path / "song.mp3"
    audio.write_bytes(b"audio")
    high, low = seed(db, audio=audio), seed(db, "line_synced", audio=tmp_path / "song.flac")
    args = ["export-ttml", "--sidecar", "--db", str(db.db_path), "--track-ids"]
    assert main([*args, str(high)]) == 0
    previous = audio.with_suffix(".ttml").read_bytes()
    assert main([*args, str(low)]) == 0
    assert audio.with_suffix(".ttml").read_bytes() == previous
    assert db.get_track(low).sidecar_ttml_path is None


def test_invalid_xml_never_saved(db, tmp_path, monkeypatch):
    from finallyrics import compiler

    seed(db)
    monkeypatch.setattr(compiler, "compile_ttml", lambda *args, **kwargs: "<broken>")
    assert main(["export-ttml", "--db", str(db.db_path), "--out-dir", str(tmp_path)]) == 1
    assert not list(tmp_path.glob("*.ttml"))


def test_cantonese_romanization_has_its_own_label():
    from finallyrics.llm.prompt_protocol import _INSTRUCTIONS, ROMAN_LANGS

    assert ROMAN_LANGS["yue"] == "yue-Latn" and "yue-Latn Jyutping" in _INSTRUCTIONS
