# FinalLyrics Architecture & Subagent Interface Specification

## 1. Overview
FinalLyrics is an AI-driven open TTML lyrics factory and LRCLIB-compatible database server:
1. **Stage 1 (Timing Backbone - Zero Hallucination)**:
   - Scans local/NAS audio library (`FLAC`, `MP3`, `M4A`, `WAV`, `OGG`, `OPUS`, `DSF`).
   - **Track A (`human_verified` / `converted_elrc`)**: Matches against `amll-ttml-db` (CC0 index `raw-lyrics-index.jsonl`), local `.ttml` / word-synced `.elrc`, and `LRCLIB` (`hasWordSync: true` via `lyricsfile` YAML `words` or ELRC `<mm:ss.xx>`).
   - **Track B (`forced_aligned`)**: When only plain lyrics or line-synced LRC exist, runs local GPU vocal separation (`htdemucs`) + forced alignment (`torchaudio` `MMS_FA` CTC Forced Aligner + `stable-ts` / `faster-whisper` multilingual fallback) to produce real millisecond word timestamps.
   - **Track C (`line_synced`)**: Honest line-synced fallback when audio alignment is skipped or below confidence threshold. Never allows text-only LLMs to fabricate timestamps.
2. **Stage 2 (Token-Saving JSON Patch Semantic Layer)**:
   - LLM receives ONLY track metadata + compact line skeleton `[{"id": "L1", "text": "..."}]`.
   - LLM outputs a strict JSON Patch (`SemanticPatch`) with `primary_lang`, `agents`, `sections`, `line_annotations` (`agent`, `bg_spans`), `translations` (`zh-Hant`, `en`, ...), `roman` (`ja-Latn`, `ko-Latn`, `zh-Latn`, `yue-Latn`, `th-Latn`, ...), and optional `ruby` (Japanese Kanji -> Hiragana pairs).
3. **Stage 3 (Deterministic TTML Compiler & Validator)**:
   - Combines Stage 1 `TimingSkeleton` + Stage 2 `SemanticPatch` + `language_overlays`.
   - Strictly preserves Stage 1 timestamps (`begin_ms`, `end_ms` immutable).
   - Splits `bg_spans` character ranges into `<span ttm:role="x-bg" begin="..." end="...">` word spans.
   - Emits 100% valid XML supporting **both** Apple Music `<iTunesMetadata>` (`<translations>`, `<transliterations>`, `itunes:timing`, `itunes:song-part`, `itunes:key`) **and** AMLL inline spans (`ttm:role="x-translation"`, `ttm:role="x-roman"`, `ttm:role="x-bg"`, `ttm:agent`, `amll:meta`), plus bloodline provenance tags (`timingTier`, `timingSource`, `overlaySource`).
4. **Decoupled SQLite Storage & Anti-Degradation Governance**:
   - Schema defined in `sql/schema.sql` (`tracks`, `tracks_fts`, `timing_tracks`, `language_overlays`, `pipeline_jobs`).
   - Tier hierarchy: `human_verified` (4) > `forced_aligned` (3) > `converted_elrc` (2) > `line_synced` (1) > `plain_unsynced` (0).
   - Local human lock: `is_locked = 1` or `source = 'human'` in `language_overlays` / `timing_tracks` cannot be overwritten by `llm:*` jobs.
5. **High-Speed Rust (Axum + SQLite FTS5) Distribution API**:
   - Located in `rust-api/`.
   - LRCLIB-compatible endpoints + TTML dynamic multi-language assembly (`GET /api/get`, `GET /api/get/:id`, `GET /api/get-by-id`, `GET /api/search`, `POST /api/overlays/:track_id`, `GET /api/stats`, `GET /api/health`).

---

## 2. Canonical JSON Data Contracts (Shared by Python & Rust)

### 2.1 `raw_skeleton_json` & `lines_json` (Stored in `timing_tracks`)
Both columns store a JSON array of `CanonicalLine` objects:
```json
[
  {
    "id": "L1",
    "begin_ms": 18320,
    "end_ms": 22060,
    "text": "走り出す (Ah ah)",
    "agent": "v1",
    "song_part": "Chorus",
    "words": [
      {"begin_ms": 18320, "end_ms": 19100, "text": "走"},
      {"begin_ms": 19100, "end_ms": 20200, "text": "り出す "}
    ],
    "bg": {
      "begin_ms": 20200,
      "end_ms": 22060,
      "text": "(Ah ah)",
      "words": [
        {"begin_ms": 20200, "end_ms": 21100, "text": "(Ah "},
        {"begin_ms": 21100, "end_ms": 22060, "text": "ah)"}
      ]
    }
  }
]
```
Rules:
- `id`: `"L1"`, `"L2"`, ... (1-indexed).
- `begin_ms`, `end_ms`: non-negative integers (`begin_ms <= end_ms`).
- `words`: empty array `[]` when `has_word_sync == 0`; non-empty array of `{"begin_ms": int, "end_ms": int, "text": str}` when `has_word_sync == 1`. Whitespace between words MUST be preserved (typically trailing space on each word except the last, or matching original text).
- `bg`: `null` (or omitted) if no background vocal on this line; otherwise object `{ "begin_ms": int, "end_ms": int, "text": str, "words": [...] }`.
- `agent`: `"v1"` (default), `"v2"`, `"v3"`, or `"v1000"` (group/chorus).
- `song_part`: optional `"Intro"` | `"Verse"` | `"PreChorus"` | `"Chorus"` | `"Bridge"` | `"Refrain"` | `"Instrumental"` | `"Outro"` | `null`.

### 2.2 `agents_json` (Stored in `timing_tracks`)
```json
[
  {"id": "v1", "type": "person", "name": "Lin"},
  {"id": "v2", "type": "person", "name": "小明"},
  {"id": "v1000", "type": "group", "name": "Chorus"}
]
```
Allowed `type`: `"person"`, `"group"`, `"other"`.

### 2.3 `lines_map_json` (Stored in `language_overlays`)
- For `overlay_type` in `("translation", "roman")`:
  JSON object mapping line ID (`"L1"`, `"L2"`, and optional `"L3#bg"` for background vocal translation/romanization) to string:
  ```json
  {
    "L1": "奔跑起來",
    "L1#bg": "(啊~)"
  }
  ```
- For `overlay_type == "ruby"`:
  JSON object mapping line ID to array of `{"base": str, "ruby": str | null}` segments whose concatenated `base` equals the line's main text:
  ```json
  {
    "L1": [
      {"base": "走", "ruby": "はし"},
      {"base": "り"},
      {"base": "出", "ruby": "だ"},
      {"base": "す"}
    ]
  }
  ```

### 2.4 Stage 2 LLM `SemanticPatch` Schema (Token-Saving JSON Patch)
Input sent to LLM (`SemanticInput`):
```json
{
  "track_id": 42,
  "title": "紙船",
  "artist": "Lin / 小明",
  "album": "河邊",
  "target_translations": ["zh-Hant", "en"],
  "want_roman": true,
  "want_ruby": false,
  "lines": [
    {"id": "L1", "text": "紙船漂過小河"}
  ]
}
```
Output returned by LLM (`SemanticPatch`):
```json
{
  "track_id": 42,
  "primary_lang": "zh-Hant",
  "agents": [
    {"id": "v1", "type": "person", "name": "Lin"},
    {"id": "v2", "type": "person", "name": "小明"}
  ],
  "sections": [
    {"part": "Verse", "start_line": "L1", "end_line": "L8"},
    {"part": "Chorus", "start_line": "L9", "end_line": "L16"}
  ],
  "line_agents": {
    "L1": "v1",
    "L5": "v2"
  },
  "bg_spans": {
    "L12": {"text": "(Oh yeah)", "position": "suffix"}
  },
  "translations": {
    "zh-Hant": {"L1": "紙船漂過小河"},
    "en": {"L1": "A paper boat drifts down the stream"}
  },
  "roman": {
    "lang": "zh-Latn",
    "lines": {"L1": "zhǐ chuán piāo guò xiǎo hé"}
  },
  "ruby": null
}
```

---

## 3. Repository Module Ownership (Strict Disjoint Boundaries)
- `sql/schema.sql`: Canonical SQLite schema (read-only contract for all modules).
- `python/finallyrics/models.py` & `python/finallyrics/db.py`: Core dataclasses, normalization utilities, SQLite connection, anti-degradation upserts, and job queue helpers.
- `python/finallyrics/compiler/`: Deterministic TTML Compiler, XML Validator, LRC/Plain/TTML format converters, and AMLL TTML parser (`amll_parser.py`, `ttml_compiler.py`, `validator.py`).
- `python/finallyrics/scanner/` & `python/finallyrics/sources/`: Local/NAS audio library scanner (`ffprobe`/`mutagen`), encoding-safe LRC/ELRC parser, `amll-ttml-db` index matcher, and `LRCLIB` HTTP client + `lyricsfile` YAML parser.
- `python/finallyrics/aligner/`: Local GPU vocal separation (`demucs`) + Forced Alignment (`torchaudio` `MMS_FA` CTC Forced Aligner + `stable-ts` / `faster-whisper`) + CJK/multilingual syllable & word aligner.
- `python/finallyrics/llm/` & `python/finallyrics/cli.py`: Token-saving JSON Patch prompt builder, Multi-Provider LLM Adapter (`openai_compat`, `anthropic`, `gemini`, `codex_cli`, `claude_cli`, `batch_jsonl`), resumable scheduler, and unified CLI (`finallyrics`).
- `rust-api/`: Standalone Rust Cargo crate (`axum`, `tokio`, `rusqlite` with `bundled` + FTS5, `serde`) providing high-speed LRCLIB-compatible HTTP API with dynamic multi-language TTML assembly, format downgrade (`format=ttml|lrc|plain`), ID lookup (`isrc`, `apple_music_id`, `spotify_id`, `ncm_id`, `qq_id`), human overlay submission endpoint, DB dump utility, and `Dockerfile`.
