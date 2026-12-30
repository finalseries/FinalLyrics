"""Decoupled SQLite3 persistence, FTS5 search, anti-degradation guards, and job queue."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from finallyrics.models import (
    TIMING_TIER_RANKS,
    VALID_OVERLAY_TYPES,
    AgentDef,
    CanonicalLine,
    LanguageOverlayRecord,
    TimingTrackRecord,
    TrackRecord,
    normalize_key,
)

DEFAULT_SCHEMA_PATH = Path(__file__).resolve().parents[2] / "sql" / "schema.sql"


class AntiDegradationError(RuntimeError):
    """Raised when an attempted write violates timing tier or human lock rules."""


class LyricsDatabase:
    """Thread-safe / WAL-enabled SQLite manager for FinalLyrics."""

    def __init__(self, db_path: str | Path, schema_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.schema_path = Path(schema_path) if schema_path else DEFAULT_SCHEMA_PATH
        self._conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure()
        self.init_schema()

    def _configure(self) -> None:
        self._conn.execute("PRAGMA busy_timeout = 30000;")
        self._conn.execute("PRAGMA journal_mode = WAL;")
        self._conn.execute("PRAGMA synchronous = NORMAL;")
        self._conn.execute("PRAGMA foreign_keys = ON;")

    def init_schema(self) -> None:
        sql = self.schema_path.read_text(encoding="utf-8")
        # CREATE TABLE IF NOT EXISTS cannot extend a database made by an older version.
        columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(timing_tracks)")}
        if columns and "lyrics_source" not in columns:
            self._conn.execute("ALTER TABLE timing_tracks ADD COLUMN lyrics_source TEXT")
        self._conn.executescript(sql)
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> LyricsDatabase:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Tracks CRUD & Matching
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_track(row: sqlite3.Row) -> TrackRecord:
        return TrackRecord(
            id=int(row["id"]),
            title=row["title"],
            artist=row["artist"],
            album=row["album"] or "",
            duration_ms=int(row["duration_ms"]),
            isrc=row["isrc"],
            apple_music_id=row["apple_music_id"],
            spotify_id=row["spotify_id"],
            ncm_id=row["ncm_id"],
            qq_id=row["qq_id"],
            lrclib_id=int(row["lrclib_id"]) if row["lrclib_id"] is not None else None,
            musicbrainz_track_id=row["musicbrainz_track_id"],
            audio_path=row["audio_path"],
            audio_mtime_ns=row["audio_mtime_ns"],
            audio_size_bytes=row["audio_size_bytes"],
            sidecar_ttml_path=row["sidecar_ttml_path"],
            instrumental=bool(row["instrumental"]),
            primary_lang=row["primary_lang"],
        )

    def upsert_track(
        self,
        *,
        title: str,
        artist: str,
        album: str = "",
        duration_ms: int,
        audio_path: str | None = None,
        audio_mtime_ns: int | None = None,
        audio_size_bytes: int | None = None,
        sidecar_ttml_path: str | None = None,
        isrc: str | None = None,
        apple_music_id: str | None = None,
        spotify_id: str | None = None,
        ncm_id: str | None = None,
        qq_id: str | None = None,
        lrclib_id: int | None = None,
        musicbrainz_track_id: str | None = None,
        instrumental: bool = False,
        primary_lang: str | None = None,
    ) -> int:
        title_norm = normalize_key(title)
        artist_norm = normalize_key(artist)
        album_norm = normalize_key(album)

        existing_id: int | None = None
        if audio_path:
            row = self._conn.execute(
                "SELECT id FROM tracks WHERE audio_path = ?", (audio_path,)
            ).fetchone()
            if row:
                existing_id = int(row["id"])
        if existing_id is None and isrc:
            # The single and album copies of a recording share an ISRC. Only reuse
            # a row whose own file is unset or gone (moved), never a live copy's.
            for row in self._conn.execute(
                "SELECT id, audio_path FROM tracks WHERE isrc = ? ORDER BY id", (isrc,)
            ).fetchall():
                if not audio_path or not row["audio_path"] or not os.path.exists(row["audio_path"]):
                    existing_id = int(row["id"])
                    break

        if existing_id is not None:
            self._conn.execute(
                """
                UPDATE tracks SET
                    title = ?,
                    title_norm = ?,
                    artist = ?,
                    artist_norm = ?,
                    album = ?,
                    album_norm = ?,
                    duration_ms = ?,
                    isrc = COALESCE(?, isrc),
                    apple_music_id = COALESCE(?, apple_music_id),
                    spotify_id = COALESCE(?, spotify_id),
                    ncm_id = COALESCE(?, ncm_id),
                    qq_id = COALESCE(?, qq_id),
                    lrclib_id = COALESCE(?, lrclib_id),
                    musicbrainz_track_id = COALESCE(?, musicbrainz_track_id),
                    audio_path = COALESCE(?, audio_path),
                    audio_mtime_ns = COALESCE(?, audio_mtime_ns),
                    audio_size_bytes = COALESCE(?, audio_size_bytes),
                    sidecar_ttml_path = COALESCE(?, sidecar_ttml_path),
                    instrumental = ?,
                    primary_lang = COALESCE(?, primary_lang),
                    updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
                WHERE id = ?
                """,
                (
                    title,
                    title_norm,
                    artist,
                    artist_norm,
                    album,
                    album_norm,
                    int(duration_ms),
                    isrc,
                    apple_music_id,
                    spotify_id,
                    ncm_id,
                    qq_id,
                    lrclib_id,
                    musicbrainz_track_id,
                    audio_path,
                    audio_mtime_ns,
                    audio_size_bytes,
                    sidecar_ttml_path,
                    1 if instrumental else 0,
                    primary_lang,
                    existing_id,
                ),
            )
            self._conn.commit()
            return existing_id

        cur = self._conn.execute(
            """
            INSERT INTO tracks (
                title, title_norm, artist, artist_norm, album, album_norm,
                duration_ms, isrc, apple_music_id, spotify_id, ncm_id, qq_id,
                lrclib_id, musicbrainz_track_id, audio_path, audio_mtime_ns,
                audio_size_bytes, sidecar_ttml_path, instrumental, primary_lang
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                title,
                title_norm,
                artist,
                artist_norm,
                album,
                album_norm,
                int(duration_ms),
                isrc,
                apple_music_id,
                spotify_id,
                ncm_id,
                qq_id,
                lrclib_id,
                musicbrainz_track_id,
                audio_path,
                audio_mtime_ns,
                audio_size_bytes,
                sidecar_ttml_path,
                1 if instrumental else 0,
                primary_lang,
            ),
        )
        self._conn.commit()
        return int(cur.lastrowid)

    def get_track(self, track_id: int) -> TrackRecord | None:
        row = self._conn.execute(
            "SELECT * FROM tracks WHERE id = ?", (int(track_id),)
        ).fetchone()
        return self._row_to_track(row) if row else None

    def list_tracks(self, limit: int | None = None, offset: int = 0) -> list[TrackRecord]:
        if limit is not None:
            rows = self._conn.execute(
                "SELECT * FROM tracks ORDER BY id ASC LIMIT ? OFFSET ?",
                (int(limit), int(offset)),
            ).fetchall()
        else:
            rows = self._conn.execute("SELECT * FROM tracks ORDER BY id ASC").fetchall()
        return [self._row_to_track(r) for r in rows]

    def find_track_by_metadata(
        self,
        *,
        title: str,
        artist: str,
        album: str | None = None,
        duration_ms: int | None = None,
        tolerance_ms: int = 2000,
    ) -> TrackRecord | None:
        t_norm = normalize_key(title)
        a_norm = normalize_key(artist)
        alb_norm = normalize_key(album) if album else None

        params: list[Any] = [t_norm, a_norm]
        where = "title_norm = ? AND artist_norm = ?"
        if duration_ms is not None:
            where += " AND duration_ms BETWEEN ? AND ?"
            params.extend([duration_ms - tolerance_ms, duration_ms + tolerance_ms])

        rows = self._conn.execute(
            f"SELECT * FROM tracks WHERE {where}", tuple(params)
        ).fetchall()
        if not rows:
            return None
        if alb_norm:
            exact_album = [r for r in rows if r["album_norm"] == alb_norm]
            if exact_album:
                rows = exact_album
        if duration_ms is not None:
            rows.sort(key=lambda r: abs(int(r["duration_ms"]) - duration_ms))
        return self._row_to_track(rows[0])

    def find_track_by_external_id(
        self,
        *,
        isrc: str | None = None,
        apple_music_id: str | None = None,
        spotify_id: str | None = None,
        ncm_id: str | None = None,
        qq_id: str | None = None,
        lrclib_id: int | None = None,
    ) -> TrackRecord | None:
        checks: list[tuple[str, Any]] = [
            ("isrc", isrc),
            ("apple_music_id", apple_music_id),
            ("spotify_id", spotify_id),
            ("ncm_id", ncm_id),
            ("qq_id", qq_id),
            ("lrclib_id", lrclib_id),
        ]
        for col, val in checks:
            if val is not None and str(val).strip() != "":
                row = self._conn.execute(
                    f"SELECT * FROM tracks WHERE {col} = ? LIMIT 1", (val,)
                ).fetchone()
                if row:
                    return self._row_to_track(row)
        return None

    def search_tracks_fts(self, query: str, limit: int = 20) -> list[TrackRecord]:
        tokens = [
            "".join(ch for ch in tok if ch.isalnum())
            for tok in normalize_key(query).split()
        ]
        tokens = [t for t in tokens if t]
        if not tokens:
            return []
        fts_expr = " AND ".join(f'"{t}"*' for t in tokens)
        rows = self._conn.execute(
            """
            SELECT t.* FROM tracks_fts f
            JOIN tracks t ON t.id = f.rowid
            WHERE tracks_fts MATCH ?
            ORDER BY bm25(tracks_fts)
            LIMIT ?
            """,
            (fts_expr, int(limit)),
        ).fetchall()
        return [self._row_to_track(r) for r in rows]

    # ------------------------------------------------------------------
    # Layer 1: Backbone Timing Layer (timing_tracks)
    # ------------------------------------------------------------------
    def get_timing_track(self, track_id: int) -> TimingTrackRecord | None:
        row = self._conn.execute(
            "SELECT * FROM timing_tracks WHERE track_id = ?", (int(track_id),)
        ).fetchone()
        if not row:
            return None
        raw_skel = [CanonicalLine.from_dict(d) for d in json.loads(row["raw_skeleton_json"])]
        lines = [CanonicalLine.from_dict(d) for d in json.loads(row["lines_json"])]
        agents = [AgentDef.from_dict(d) for d in json.loads(row["agents_json"])]
        return TimingTrackRecord(
            track_id=int(row["track_id"]),
            timing_tier=row["timing_tier"],
            tier_rank=int(row["tier_rank"]),
            timing_source=row["timing_source"],
            has_word_sync=bool(row["has_word_sync"]),
            raw_skeleton=raw_skel,
            lines=lines,
            agents=agents,
            semantic_source=row["semantic_source"],
            alignment_confidence=row["alignment_confidence"],
            is_locked=bool(row["is_locked"]),
            lyrics_source=row["lyrics_source"],
        )

    def upsert_timing_track(
        self,
        *,
        track_id: int,
        timing_tier: str,
        timing_source: str,
        lines: list[CanonicalLine],
        agents: list[AgentDef] | None = None,
        has_word_sync: bool | None = None,
        raw_skeleton: list[CanonicalLine] | None = None,
        semantic_source: str | None = None,
        alignment_confidence: float | None = None,
        is_locked: bool | None = None,
        lyrics_source: str | None = None,
    ) -> bool:
        """Insert or upgrade timing_track respecting anti-degradation rules.

        ``lyrics_source`` defaults to ``timing_source``, except that forced alignment
        only retimes existing words and therefore keeps their recorded origin.
        Returns True if written, False if blocked by higher tier or human lock.
        """
        if timing_tier not in TIMING_TIER_RANKS:
            raise ValueError(f"Invalid timing_tier: {timing_tier!r}")
        new_rank = TIMING_TIER_RANKS[timing_tier]
        if has_word_sync is None:
            has_word_sync = any(bool(line.words) for line in lines)
        if is_locked is None:
            is_locked = timing_tier == "human_verified" and timing_source == "human"

        existing = self.get_timing_track(track_id)
        if existing is not None:
            if existing.is_locked and timing_tier != "human_verified":
                return False
            if new_rank < existing.tier_rank:
                return False

        if lyrics_source is None:
            if not timing_source.startswith("forced_align"):
                lyrics_source = timing_source
            elif existing is not None:
                lyrics_source = existing.lyrics_source

        skel = raw_skeleton if raw_skeleton is not None else lines
        agents_list = agents or (existing.agents if existing else [AgentDef(id="v1", type="person")])
        raw_json = json.dumps([l.to_dict() for l in skel], ensure_ascii=False)
        lines_json = json.dumps([l.to_dict() for l in lines], ensure_ascii=False)
        agents_json = json.dumps([a.to_dict() for a in agents_list], ensure_ascii=False)

        if existing is None:
            self._conn.execute(
                """
                INSERT INTO timing_tracks (
                    track_id, timing_tier, tier_rank, timing_source, has_word_sync,
                    raw_skeleton_json, lines_json, agents_json, semantic_source,
                    alignment_confidence, is_locked, lyrics_source
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(track_id),
                    timing_tier,
                    new_rank,
                    timing_source,
                    1 if has_word_sync else 0,
                    raw_json,
                    lines_json,
                    agents_json,
                    semantic_source,
                    alignment_confidence,
                    1 if is_locked else 0,
                    lyrics_source,
                ),
            )
        else:
            self._conn.execute(
                """
                UPDATE timing_tracks SET
                    timing_tier = ?,
                    tier_rank = ?,
                    timing_source = ?,
                    lyrics_source = ?,
                    has_word_sync = ?,
                    raw_skeleton_json = ?,
                    lines_json = ?,
                    agents_json = ?,
                    semantic_source = COALESCE(?, semantic_source),
                    alignment_confidence = COALESCE(?, alignment_confidence),
                    is_locked = ?,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
                WHERE track_id = ?
                """,
                (
                    timing_tier,
                    new_rank,
                    timing_source,
                    lyrics_source,
                    1 if has_word_sync else 0,
                    raw_json,
                    lines_json,
                    agents_json,
                    semantic_source,
                    alignment_confidence,
                    1 if (is_locked or existing.is_locked) else 0,
                    int(track_id),
                ),
            )
        self._conn.commit()
        return True

    def update_timing_semantics(
        self,
        *,
        track_id: int,
        lines: list[CanonicalLine],
        agents: list[AgentDef],
        semantic_source: str,
        primary_lang: str | None = None,
    ) -> bool:
        """Apply Stage 2/3 semantic enrichment without mutating Stage 1 timestamps."""
        existing = self.get_timing_track(track_id)
        if existing is None:
            raise ValueError(f"No timing_track found for track_id={track_id}")
        if existing.semantic_source == "human" and semantic_source != "human":
            return False
        if len(lines) != len(existing.raw_skeleton):
            raise ValueError(
                f"Line count mismatch: skeleton has {len(existing.raw_skeleton)}, enriched has {len(lines)}"
            )
        for sk_line, new_line in zip(existing.raw_skeleton, lines, strict=True):
            if sk_line.id != new_line.id:
                raise ValueError(f"Line ID mutated: {sk_line.id} != {new_line.id}")
            if sk_line.begin_ms != new_line.begin_ms or sk_line.end_ms != new_line.end_ms:
                raise ValueError(
                    f"Timestamp mutation detected on {sk_line.id}: "
                    f"({sk_line.begin_ms}, {sk_line.end_ms}) -> ({new_line.begin_ms}, {new_line.end_ms})"
                )

        lines_json = json.dumps([l.to_dict() for l in lines], ensure_ascii=False)
        agents_json = json.dumps([a.to_dict() for a in agents], ensure_ascii=False)
        self._conn.execute(
            """
            UPDATE timing_tracks SET
                lines_json = ?,
                agents_json = ?,
                semantic_source = ?,
                updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
            WHERE track_id = ?
            """,
            (lines_json, agents_json, semantic_source, int(track_id)),
        )
        if primary_lang:
            self._conn.execute(
                """
                UPDATE tracks SET
                    primary_lang = ?,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
                WHERE id = ?
                """,
                (primary_lang, int(track_id)),
            )
        self._conn.commit()
        return True

    # ------------------------------------------------------------------
    # Layer 2: Multi-Language Overlay Layer (language_overlays)
    # ------------------------------------------------------------------
    def upsert_language_overlay(
        self,
        *,
        track_id: int,
        lang_code: str,
        overlay_type: str,
        lines_map: dict[str, Any],
        source: str,
        is_locked: bool | None = None,
    ) -> bool:
        """Insert or update a language overlay while enforcing local human locks."""
        if overlay_type not in VALID_OVERLAY_TYPES:
            raise ValueError(f"Invalid overlay_type: {overlay_type!r}")
        if is_locked is None:
            is_locked = source == "human"

        existing = self._conn.execute(
            """
            SELECT id, source, is_locked FROM language_overlays
            WHERE track_id = ? AND lang_code = ? AND overlay_type = ?
            """,
            (int(track_id), lang_code, overlay_type),
        ).fetchone()

        payload = json.dumps(lines_map, ensure_ascii=False)
        if existing is not None:
            if (bool(existing["is_locked"]) or existing["source"] == "human") and source != "human":
                return False
            self._conn.execute(
                """
                UPDATE language_overlays SET
                    lines_map_json = ?,
                    source = ?,
                    is_locked = ?,
                    updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
                WHERE id = ?
                """,
                (payload, source, 1 if is_locked else 0, int(existing["id"])),
            )
        else:
            self._conn.execute(
                """
                INSERT INTO language_overlays (
                    track_id, lang_code, overlay_type, lines_map_json, source, is_locked
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (int(track_id), lang_code, overlay_type, payload, source, 1 if is_locked else 0),
            )
        self._conn.commit()
        return True

    def get_overlays(
        self,
        track_id: int,
        *,
        lang_codes: list[str] | None = None,
        overlay_types: list[str] | None = None,
    ) -> list[LanguageOverlayRecord]:
        sql = "SELECT * FROM language_overlays WHERE track_id = ?"
        params: list[Any] = [int(track_id)]
        if lang_codes:
            placeholders = ",".join("?" for _ in lang_codes)
            sql += f" AND lang_code IN ({placeholders})"
            params.extend(lang_codes)
        if overlay_types:
            placeholders = ",".join("?" for _ in overlay_types)
            sql += f" AND overlay_type IN ({placeholders})"
            params.extend(overlay_types)
        sql += " ORDER BY id ASC"
        rows = self._conn.execute(sql, tuple(params)).fetchall()
        return [
            LanguageOverlayRecord(
                id=int(r["id"]),
                track_id=int(r["track_id"]),
                lang_code=r["lang_code"],
                overlay_type=r["overlay_type"],
                lines_map=json.loads(r["lines_map_json"]),
                source=r["source"],
                is_locked=bool(r["is_locked"]),
            )
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Revision History
    # ------------------------------------------------------------------
    def list_revisions(self, track_id: int) -> list[dict[str, Any]]:
        """Archived versions of a track, newest first."""
        rows = self._conn.execute(
            """
            SELECT id, table_name, lang_code, overlay_type, replaced_at,
                   COALESCE(json_extract(old_row_json, '$.timing_source'),
                            json_extract(old_row_json, '$.source')) AS source
            FROM revision_history WHERE track_id = ? ORDER BY id DESC
            """,
            (int(track_id),),
        ).fetchall()
        return [dict(r) for r in rows]

    def restore_revision(self, revision_id: int) -> int:
        """Bring back an archived version and return its track ID.

        An explicit restore may lower the tier or replace a locked row. The version it
        replaces is archived in turn, so a restore can itself be undone.
        """
        with self._conn:
            rev = self._conn.execute(
                "SELECT * FROM revision_history WHERE id = ?", (int(revision_id),)
            ).fetchone()
            if rev is None:
                raise ValueError(f"No revision {revision_id}")
            if self.get_track(rev["track_id"]) is None:
                raise ValueError(f"Track {rev['track_id']} no longer exists")
            row = {"track_id": rev["track_id"], **json.loads(rev["old_row_json"])}
            where = "track_id = ?"
            params: tuple[Any, ...] = (rev["track_id"],)
            if rev["table_name"] == "language_overlays":
                key = {"lang_code": rev["lang_code"], "overlay_type": rev["overlay_type"]}
                row.update(key)
                where += " AND lang_code = ? AND overlay_type = ?"
                params += tuple(key.values())
            # Delete and insert: the anti-degradation triggers only guard updates.
            self._conn.execute(f"DELETE FROM {rev['table_name']} WHERE {where}", params)
            self._conn.execute(
                f"INSERT INTO {rev['table_name']} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                tuple(row.values()),
            )
        return int(rev["track_id"])

    # ------------------------------------------------------------------
    # Pipeline Job Queue (Resumable Checkpoints)
    # ------------------------------------------------------------------
    def enqueue_job(self, track_id: int, stage: str, target_key: str = "") -> None:
        self._conn.execute(
            """
            INSERT INTO pipeline_jobs (track_id, stage, target_key, status)
            VALUES (?, ?, ?, 'pending')
            ON CONFLICT(track_id, stage, target_key) DO NOTHING
            """,
            (int(track_id), stage, target_key),
        )
        self._conn.commit()

    def enqueue_jobs_bulk(self, items: list[tuple[int, str, str]]) -> int:
        cur = self._conn.executemany(
            """
            INSERT INTO pipeline_jobs (track_id, stage, target_key, status)
            VALUES (?, ?, ?, 'pending')
            ON CONFLICT(track_id, stage, target_key) DO NOTHING
            """,
            items,
        )
        self._conn.commit()
        return cur.rowcount

    def claim_jobs(
        self,
        stage: str,
        limit: int = 20,
        worker_id: str = "local",
        target_key: str | None = None,
    ) -> list[dict[str, Any]]:
        params: list[Any] = [stage]
        key_clause = ""
        if target_key is not None:
            key_clause = "AND target_key = ?"
            params.append(target_key)
        params.append(int(limit))

        rows = self._conn.execute(
            f"""
            SELECT id, track_id, stage, target_key, attempts
            FROM pipeline_jobs
            WHERE stage = ? AND status = 'pending' {key_clause}
            ORDER BY id ASC
            LIMIT ?
            """,
            tuple(params),
        ).fetchall()
        if not rows:
            return []
        ids = [int(r["id"]) for r in rows]
        placeholders = ",".join("?" for _ in ids)
        self._conn.execute(
            f"""
            UPDATE pipeline_jobs SET
                status = 'running',
                worker_id = ?,
                attempts = attempts + 1,
                updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
            WHERE id IN ({placeholders})
            """,
            (worker_id, *ids),
        )
        self._conn.commit()
        return [dict(r) for r in rows]

    def complete_job(
        self,
        job_id: int,
        status: str = "done",
        *,
        provider: str | None = None,
        error_msg: str | None = None,
    ) -> None:
        self._conn.execute(
            """
            UPDATE pipeline_jobs SET
                status = ?,
                provider = COALESCE(?, provider),
                error_msg = ?,
                updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
            WHERE id = ?
            """,
            (status, provider, error_msg, int(job_id)),
        )
        self._conn.commit()

    def reset_running_jobs(self, stage: str | None = None) -> int:
        if stage:
            cur = self._conn.execute(
                "UPDATE pipeline_jobs SET status = 'pending' WHERE status = 'running' AND stage = ?",
                (stage,),
            )
        else:
            cur = self._conn.execute(
                "UPDATE pipeline_jobs SET status = 'pending' WHERE status = 'running'"
            )
        self._conn.commit()
        return cur.rowcount

    def get_stats(self) -> dict[str, Any]:
        total_tracks = self._conn.execute("SELECT COUNT(*) AS c FROM tracks").fetchone()["c"]
        instrumental = self._conn.execute(
            "SELECT COUNT(*) AS c FROM tracks WHERE instrumental = 1"
        ).fetchone()["c"]
        tiers = {
            r["timing_tier"]: r["c"]
            for r in self._conn.execute(
                "SELECT timing_tier, COUNT(*) AS c FROM timing_tracks GROUP BY timing_tier"
            ).fetchall()
        }
        overlays = {
            f"{r['overlay_type']}:{r['lang_code']}": r["c"]
            for r in self._conn.execute(
                "SELECT overlay_type, lang_code, COUNT(*) AS c FROM language_overlays GROUP BY overlay_type, lang_code"
            ).fetchall()
        }
        jobs = {
            f"{r['stage']}:{r['status']}": r["c"]
            for r in self._conn.execute(
                "SELECT stage, status, COUNT(*) AS c FROM pipeline_jobs GROUP BY stage, status"
            ).fetchall()
        }
        return {
            "total_tracks": total_tracks,
            "instrumental_tracks": instrumental,
            "timing_tiers": tiers,
            "language_overlays": overlays,
            "pipeline_jobs": jobs,
        }
