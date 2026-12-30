-- FinalLyrics Decoupled SQLite3 Schema (WAL + FTS5 + Anti-Degradation Triggers)
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS tracks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    title_norm TEXT NOT NULL,
    artist TEXT NOT NULL,
    artist_norm TEXT NOT NULL,
    album TEXT NOT NULL DEFAULT '',
    album_norm TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL,
    isrc TEXT,
    apple_music_id TEXT,
    spotify_id TEXT,
    ncm_id TEXT,
    qq_id TEXT,
    lrclib_id INTEGER,
    musicbrainz_track_id TEXT,
    audio_path TEXT UNIQUE,
    audio_mtime_ns INTEGER,
    audio_size_bytes INTEGER,
    sidecar_ttml_path TEXT,
    instrumental INTEGER NOT NULL DEFAULT 0 CHECK (instrumental IN (0, 1)),
    primary_lang TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_tracks_lookup ON tracks(title_norm, artist_norm, duration_ms);
CREATE INDEX IF NOT EXISTS idx_tracks_artist_norm ON tracks(artist_norm);
CREATE INDEX IF NOT EXISTS idx_tracks_duration ON tracks(duration_ms);
CREATE INDEX IF NOT EXISTS idx_tracks_isrc ON tracks(isrc) WHERE isrc IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tracks_apple_music_id ON tracks(apple_music_id) WHERE apple_music_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tracks_spotify_id ON tracks(spotify_id) WHERE spotify_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tracks_ncm_id ON tracks(ncm_id) WHERE ncm_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tracks_qq_id ON tracks(qq_id) WHERE qq_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_tracks_lrclib_id ON tracks(lrclib_id) WHERE lrclib_id IS NOT NULL;

-- Full-Text Search (FTS5) for fuzzy / keyword search (/api/search)
CREATE VIRTUAL TABLE IF NOT EXISTS tracks_fts USING fts5(
    title,
    artist,
    album,
    content='tracks',
    content_rowid='id',
    tokenize='unicode61'
);

CREATE TRIGGER IF NOT EXISTS trg_tracks_fts_ai AFTER INSERT ON tracks BEGIN
    INSERT INTO tracks_fts(rowid, title, artist, album)
    VALUES (new.id, new.title, new.artist, new.album);
END;

CREATE TRIGGER IF NOT EXISTS trg_tracks_fts_ad AFTER DELETE ON tracks BEGIN
    INSERT INTO tracks_fts(tracks_fts, rowid, title, artist, album)
    VALUES ('delete', old.id, old.title, old.artist, old.album);
END;

CREATE TRIGGER IF NOT EXISTS trg_tracks_fts_au AFTER UPDATE OF title, artist, album ON tracks BEGIN
    INSERT INTO tracks_fts(tracks_fts, rowid, title, artist, album)
    VALUES ('delete', old.id, old.title, old.artist, old.album);
    INSERT INTO tracks_fts(rowid, title, artist, album)
    VALUES (new.id, new.title, new.artist, new.album);
END;

-- Layer 1: Backbone Timing Layer (timing_tracks)
-- timing_tier hierarchy:
--   4 = human_verified
--   3 = forced_aligned
--   2 = converted_elrc
--   1 = line_synced
--   0 = plain_unsynced
CREATE TABLE IF NOT EXISTS timing_tracks (
    track_id INTEGER PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
    timing_tier TEXT NOT NULL CHECK (timing_tier IN (
        'human_verified',
        'forced_aligned',
        'converted_elrc',
        'line_synced',
        'plain_unsynced'
    )),
    tier_rank INTEGER NOT NULL CHECK (tier_rank IN (0, 1, 2, 3, 4)),
    timing_source TEXT NOT NULL,
    lyrics_source TEXT,  -- where the words came from; alignment only replaces timing_source
    has_word_sync INTEGER NOT NULL DEFAULT 0 CHECK (has_word_sync IN (0, 1)),
    raw_skeleton_json TEXT NOT NULL,
    lines_json TEXT NOT NULL,
    agents_json TEXT NOT NULL DEFAULT '[{"id":"v1","type":"person"}]',
    semantic_source TEXT,
    alignment_confidence REAL,
    is_locked INTEGER NOT NULL DEFAULT 0 CHECK (is_locked IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_timing_tracks_tier ON timing_tracks(timing_tier, tier_rank);

-- Anti-degradation governance trigger on timing_tracks:
-- 1. Never downgrade tier_rank unless explicitly forced via human_verified
-- 2. Never overwrite a locked timing_track unless the new source is human_verified
CREATE TRIGGER IF NOT EXISTS trg_timing_anti_degrade
BEFORE UPDATE OF timing_tier, tier_rank, raw_skeleton_json ON timing_tracks
BEGIN
    SELECT CASE
        WHEN OLD.is_locked = 1 AND NEW.timing_tier != 'human_verified' THEN
            RAISE(ABORT, 'ANTI_DEGRADE: timing_track is human-locked and cannot be overwritten by automated tiers')
        WHEN NEW.tier_rank < OLD.tier_rank THEN
            RAISE(ABORT, 'ANTI_DEGRADE: lower timing_tier cannot overwrite higher timing_tier')
    END;
END;

-- Layer 2: Multi-Language Overlay Layer (language_overlays)
-- overlay_type:
--   'translation' : line-ID mapped translated text {"L1": "...", "L1#bg": "..."}
--   'roman'       : line-ID mapped romanization/transliteration {"L1": "...", "L1#bg": "..."}
--   'ruby'        : line-ID mapped furigana/phonetic ruby tokens {"L1": [{"base":"君","ruby":"きみ"},{"base":"と"}]}
CREATE TABLE IF NOT EXISTS language_overlays (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    lang_code TEXT NOT NULL,
    overlay_type TEXT NOT NULL CHECK (overlay_type IN ('translation', 'roman', 'ruby')),
    lines_map_json TEXT NOT NULL,
    source TEXT NOT NULL,
    is_locked INTEGER NOT NULL DEFAULT 0 CHECK (is_locked IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE(track_id, lang_code, overlay_type)
);

CREATE INDEX IF NOT EXISTS idx_overlays_track ON language_overlays(track_id, overlay_type, lang_code);

-- Anti-degradation governance trigger on language_overlays:
-- Human-verified or locked overlays cannot be overwritten by automated LLM jobs
CREATE TRIGGER IF NOT EXISTS trg_overlays_anti_degrade
BEFORE UPDATE ON language_overlays
BEGIN
    SELECT CASE
        WHEN (OLD.is_locked = 1 OR OLD.source = 'human') AND NEW.source != 'human' AND NEW.is_locked = 0 THEN
            RAISE(ABORT, 'ANTI_DEGRADE: human-locked language overlay cannot be overwritten by AI job')
        WHEN (OLD.is_locked = 1 OR OLD.source = 'human') AND NEW.source LIKE 'llm:%' THEN
            RAISE(ABORT, 'ANTI_DEGRADE: human-locked language overlay cannot be overwritten by LLM source')
    END;
END;

-- Every replaced or deleted version is archived, so a bad batch can be undone.
-- No foreign key: history must outlive the row, and even the track, it describes.
CREATE TABLE IF NOT EXISTS revision_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    table_name TEXT NOT NULL CHECK (table_name IN ('timing_tracks', 'language_overlays')),
    track_id INTEGER NOT NULL,
    lang_code TEXT,
    overlay_type TEXT,
    old_row_json TEXT NOT NULL,
    replaced_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_revision_track ON revision_history(track_id, id);

CREATE TRIGGER IF NOT EXISTS trg_timing_history_update
AFTER UPDATE ON timing_tracks
WHEN OLD.lines_json IS NOT NEW.lines_json OR OLD.raw_skeleton_json IS NOT NEW.raw_skeleton_json
    OR OLD.agents_json IS NOT NEW.agents_json
BEGIN
    INSERT INTO revision_history (table_name, track_id, lang_code, overlay_type, old_row_json)
    VALUES ('timing_tracks', OLD.track_id, NULL, NULL, json_object(
        'timing_tier', OLD.timing_tier,
        'tier_rank', OLD.tier_rank,
        'timing_source', OLD.timing_source,
        'lyrics_source', OLD.lyrics_source,
        'has_word_sync', OLD.has_word_sync,
        'raw_skeleton_json', OLD.raw_skeleton_json,
        'lines_json', OLD.lines_json,
        'agents_json', OLD.agents_json,
        'semantic_source', OLD.semantic_source,
        'alignment_confidence', OLD.alignment_confidence,
        'is_locked', OLD.is_locked,
        'created_at', OLD.created_at,
        'updated_at', OLD.updated_at));
END;

CREATE TRIGGER IF NOT EXISTS trg_timing_history_delete
AFTER DELETE ON timing_tracks
BEGIN
    INSERT INTO revision_history (table_name, track_id, lang_code, overlay_type, old_row_json)
    VALUES ('timing_tracks', OLD.track_id, NULL, NULL, json_object(
        'timing_tier', OLD.timing_tier,
        'tier_rank', OLD.tier_rank,
        'timing_source', OLD.timing_source,
        'lyrics_source', OLD.lyrics_source,
        'has_word_sync', OLD.has_word_sync,
        'raw_skeleton_json', OLD.raw_skeleton_json,
        'lines_json', OLD.lines_json,
        'agents_json', OLD.agents_json,
        'semantic_source', OLD.semantic_source,
        'alignment_confidence', OLD.alignment_confidence,
        'is_locked', OLD.is_locked,
        'created_at', OLD.created_at,
        'updated_at', OLD.updated_at));
END;

CREATE TRIGGER IF NOT EXISTS trg_overlays_history_update
AFTER UPDATE ON language_overlays
WHEN OLD.lines_map_json IS NOT NEW.lines_map_json
BEGIN
    INSERT INTO revision_history (table_name, track_id, lang_code, overlay_type, old_row_json)
    VALUES ('language_overlays', OLD.track_id, OLD.lang_code, OLD.overlay_type, json_object(
        'lines_map_json', OLD.lines_map_json,
        'source', OLD.source,
        'is_locked', OLD.is_locked,
        'created_at', OLD.created_at,
        'updated_at', OLD.updated_at));
END;

CREATE TRIGGER IF NOT EXISTS trg_overlays_history_delete
AFTER DELETE ON language_overlays
BEGIN
    INSERT INTO revision_history (table_name, track_id, lang_code, overlay_type, old_row_json)
    VALUES ('language_overlays', OLD.track_id, OLD.lang_code, OLD.overlay_type, json_object(
        'lines_map_json', OLD.lines_map_json,
        'source', OLD.source,
        'is_locked', OLD.is_locked,
        'created_at', OLD.created_at,
        'updated_at', OLD.updated_at));
END;

-- Checkpoint & Resumable Pipeline Job Queue
CREATE TABLE IF NOT EXISTS pipeline_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    track_id INTEGER NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    stage TEXT NOT NULL CHECK (stage IN ('fetch_seed', 'forced_align', 'llm_semantic', 'export_sidecar')),
    target_key TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'running', 'done', 'skipped', 'failed')),
    worker_id TEXT,
    provider TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    error_msg TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),
    UNIQUE(track_id, stage, target_key)
);

CREATE INDEX IF NOT EXISTS idx_jobs_queue ON pipeline_jobs(stage, status, target_key);
