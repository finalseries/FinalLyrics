"""Shard I/O and checkpointed enrichment with one SQLite transaction per track."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import contextmanager
from copy import copy, deepcopy
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from typing import Any, Iterator

from finallyrics.db import LyricsDatabase
from finallyrics.models import CanonicalLine, SemanticPatch, TimingTrackRecord

from .prompt_protocol import (
    DEFAULT_LANGS, KANJI, ROMAN_LANGS, build_semantic_input, build_semantic_prompts,
    parse_and_validate_patches, unpack_response,
)
from .providers import LLMProvider

DEFAULT_SOURCE = "llm:gpt-6.3-astra"
STAGE = "llm_semantic"


@dataclass
class ImportSummary:
    tracks_enriched: int = 0
    overlays_written: int = 0
    locked_preserved: int = 0
    errors: list[str] = field(default_factory=list)


class _DeferredCommit:
    """Expose the connection operations used by the DB helpers inside our savepoint."""

    def __init__(self, connection: sqlite3.Connection):
        self.execute = connection.execute

    def commit(self) -> None:
        pass


@contextmanager
def _transaction(db: LyricsDatabase) -> Iterator[LyricsDatabase]:
    # Each public DB writer commits. Defer only this copy's commits, leaving the
    # caller's connection and any outer transaction intact.
    conn = db._conn
    scoped = copy(db)
    scoped._conn = _DeferredCommit(conn)
    conn.execute("SAVEPOINT semantic_patch")
    try:
        yield scoped
        conn.execute("RELEASE semantic_patch")
    except BaseException:
        conn.execute("ROLLBACK TO semantic_patch")
        conn.execute("RELEASE semantic_patch")
        raise


def _apply(lines: list[CanonicalLine], patch: SemanticPatch):
    try:
        from finallyrics.compiler.patch_applier import apply_semantic_patch
    except ModuleNotFoundError as exc:
        if exc.name not in {"finallyrics.compiler", "finallyrics.compiler.patch_applier"}:
            raise
        # Development fallback for a checkout without the compiler. Keep word
        # runs intact rather than guessing where to split backing vocals.
        result = deepcopy(lines)
        positions = {line.id: i for i, line in enumerate(result)}
        for section in patch.sections:
            for line in result[positions[section.start_line]:positions[section.end_line] + 1]:
                line.song_part = section.part
        for line in result:
            line.agent = patch.line_agents.get(line.id, line.agent)
        return result, patch.agents
    return apply_semantic_patch(lines, patch)


def _protected(timing: TimingTrackRecord) -> bool:
    return timing.is_locked or timing.timing_source == "human" or timing.semantic_source == "human"


def _overlays(patch: SemanticPatch):
    for lang, lines in patch.translations.items():
        if lang.lower() != (patch.primary_lang or "").lower():
            yield lang, "translation", lines
    if patch.roman:
        yield patch.roman.lang, "roman", patch.roman.lines
    if patch.ruby:
        yield "ja", "ruby", {
            key: [token.to_dict() for token in tokens] for key, tokens in patch.ruby.items()
        }


def apply_patch_to_db(
    db: LyricsDatabase, patch: SemanticPatch, *, source_override: str | None = None,
) -> dict[str, Any]:
    source = source_override or patch.source
    tid = patch.track_id
    if tid is None:
        raise ValueError("Missing track_id")
    timing = db.get_timing_track(tid)
    if not timing or not timing.raw_skeleton:
        raise ValueError(f"No timing skeleton for track {tid}")
    lines = timing.lines
    if _protected(timing):
        # Remember the detected language for future overlay selection without
        # replacing a human choice or writing any part of the timing record.
        db._conn.execute("UPDATE tracks SET primary_lang=? WHERE id=? AND primary_lang IS NULL",
                         (patch.primary_lang, tid))
        db._conn.commit()
    else:
        lines, agents = _apply(timing.raw_skeleton, patch)
        db.update_timing_semantics(track_id=tid, lines=lines, agents=agents,
                                   semantic_source=source, primary_lang=patch.primary_lang)
    leads = {line.id: line.text for line in lines}
    backgrounds = {line.id + "#bg" for line in lines if line.bg}
    locks = {(o.lang_code.lower(), o.overlay_type) for o in db.get_overlays(tid)
             if o.is_locked or o.source == "human"}
    written = preserved = 0
    for lang, kind, values in _overlays(patch):
        if (lang.lower(), kind) in locks:
            preserved += 1
            continue
        # Compiler may decline a background hint that would split a word.
        values = {k: v for k, v in values.items() if k in leads or k in backgrounds}
        if kind == "ruby":
            values = {k: v for k, v in values.items()
                      if "".join(t["base"] for t in v) == leads.get(k)}
        if values:
            if db.upsert_language_overlay(track_id=tid, lang_code=lang, overlay_type=kind,
                                          lines_map=values, source=source):
                written += 1
            else:
                preserved += 1
    return {"track_id": tid, "overlays_written": written, "locked_preserved": preserved}


def _pending_inputs(
    db: LyricsDatabase, target_translations, want_roman: bool, want_ruby: bool,
    limit: int | None, track_ids: list[int] | None, prefer_word_synced: bool,
) -> Iterator[dict]:
    order = "t.tier_rank DESC, a.id" if prefer_word_synced else "a.id"
    rows = db._conn.execute(f"""
        SELECT a.id FROM tracks a JOIN timing_tracks t ON t.track_id=a.id
        WHERE a.instrumental=0 AND t.tier_rank>=1 AND t.raw_skeleton_json!='[]'
        ORDER BY {order}
    """).fetchall()
    selected = set(track_ids) if track_ids is not None else None
    for (tid,) in rows:
        if limit is not None and limit <= 0:
            break
        if selected is not None and tid not in selected:
            continue
        timing = db.get_timing_track(tid)
        track = db.get_track(tid)
        if not timing or not track or not timing.raw_skeleton:
            continue
        lang = (track.primary_lang or "").lower()
        primary = lang.split("-")[0]
        have = {(o.lang_code.lower(), o.overlay_type) for o in db.get_overlays(tid)
                if o.lines_map or o.is_locked or o.source == "human"}
        targets = [tag for tag in target_translations if tag.lower() != lang
                   and (tag.lower(), "translation") not in have]
        roman = want_roman and (not lang or primary in ROMAN_LANGS) and (
            ROMAN_LANGS.get(primary, "").lower(), "roman") not in have
        ruby = (want_ruby and (not lang or primary == "ja") and ("ja", "ruby") not in have
                and (not lang or any(KANJI.search(line.text) for line in timing.raw_skeleton)))
        missing_semantics = not _protected(timing) and (not timing.semantic_source or not lang)
        if missing_semantics or targets or roman or ruby:
            yield build_semantic_input(track, timing, target_translations=targets,
                                       want_roman=roman, want_ruby=ruby)
            if limit is not None:
                limit -= 1


def export_batch_shards(
    db: LyricsDatabase, out_dir: Path, *, batch_size: int = 12,
    target_translations: list[str] | tuple[str, ...] = DEFAULT_LANGS,
    want_roman: bool = True, want_ruby: bool = True, limit: int | None = None,
    track_ids: list[int] | None = None, prefer_word_synced: bool = True,
) -> list[Path]:
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    out_dir.mkdir(parents=True, exist_ok=True)
    pending = _pending_inputs(db, target_translations, want_roman, want_ruby,
                              limit, track_ids, prefer_word_synced)
    paths = []
    while tracks := list(islice(pending, batch_size)):
        number = f"{len(paths) + 1:03d}"
        shard = f"batch_{number}"
        instructions, _ = build_semantic_prompts(tracks[:10])
        instructions += f"\nProcess at most 10 tracks per call. Save results in patch_{number}.json."
        path = out_dir / f"{shard}.json"
        path.write_text(json.dumps({"shard_id": shard, "instructions": instructions,
                                    "tracks": tracks}, ensure_ascii=False, separators=(",", ":")),
                        encoding="utf-8")
        db.enqueue_jobs_bulk([(t["track_id"], STAGE, "") for t in tracks])
        paths.append(path)
    return paths


def _import_one(db: LyricsDatabase, raw: dict, source: str, summary: ImportSummary,
                expected: dict | None = None) -> None:
    tid = raw.get("track_id")
    if type(tid) is not int:
        raise ValueError("Missing or invalid track_id")
    with _transaction(db) as tx:
        timing = tx.get_timing_track(tid)
        if not timing or not timing.raw_skeleton:
            raise ValueError(f"No timing skeleton for track {tid}")
        if expected and expected["lines"] != [
            {"id": line.id, "text": line.text} for line in timing.raw_skeleton
        ]:
            raise ValueError("Skeleton changed during generation")
        patch, = parse_and_validate_patches(raw, {tid: timing.raw_skeleton}, source)
        if expected:
            requested = {code.lower(): code for code in expected["target_translations"]}
            patch.translations = {
                requested[code.lower()]: lines for code, lines in patch.translations.items()
                if code.lower() in requested
            }
            if not expected["want_roman"]:
                patch.roman = None
            if not expected["want_ruby"]:
                patch.ruby = None
        result = apply_patch_to_db(tx, patch)
        tx.enqueue_job(tid, STAGE)
        tx._conn.execute("""
            UPDATE pipeline_jobs SET status='done', provider=?, error_msg=NULL,
                updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')
            WHERE track_id=? AND stage=? AND target_key=''
        """, (source, tid, STAGE))
    summary.tracks_enriched += 1
    summary.overlays_written += result["overlays_written"]
    summary.locked_preserved += result["locked_preserved"]


def import_patch_shards(
    db: LyricsDatabase, patches_path: Path, *, default_source: str = DEFAULT_SOURCE,
) -> ImportSummary:
    paths = sorted(patches_path.glob("patch_*.json*")) if patches_path.is_dir() else [patches_path]
    summary = ImportSummary()
    for path in paths:
        if path.suffix.lower() not in {".json", ".jsonl"}:
            continue
        with path.open(encoding="utf-8-sig") as stream:
            records = stream if path.suffix.lower() == ".jsonl" else [stream.read()]
            for number, record in enumerate(records, 1):
                if not record.strip():
                    continue
                try:
                    patches = unpack_response(record)
                except ValueError as exc:
                    summary.errors.append(f"{path.name}:{number}: {exc}")
                    continue
                for raw in patches:
                    if not isinstance(raw, dict):
                        summary.errors.append(f"{path.name}:{number}: expected patch object")
                        continue
                    try:
                        _import_one(db, raw, default_source, summary)
                    except (ValueError, TypeError, KeyError, sqlite3.Error) as exc:
                        summary.errors.append(f"{path.name} track {raw.get('track_id')}: {exc}")
    return summary


def _claim(db: LyricsDatabase, tid: int, provider: str) -> bool:
    # Reclaim abandoned calls after the CLI timeout, without resetting active workers.
    with db._conn:
        return db._conn.execute("""
            INSERT INTO pipeline_jobs(track_id, stage, status, attempts, provider)
            VALUES (?, ?, 'running', 1, ?)
            ON CONFLICT(track_id,stage,target_key) DO UPDATE SET status='running',
                attempts=attempts+1, provider=excluded.provider, error_msg=NULL,
                updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')
            WHERE status!='running' OR updated_at < strftime('%Y-%m-%dT%H:%M:%SZ','now','-15 minutes')
        """, (tid, STAGE, provider)).rowcount == 1


async def run_live_enrichment(
    db: LyricsDatabase, provider: LLMProvider, *, concurrency: int = 4, batch_size: int = 1,
    target_translations: list[str] | tuple[str, ...] = DEFAULT_LANGS,
    want_roman: bool = True, want_ruby: bool = True, limit: int | None = None,
    track_ids: list[int] | None = None, prefer_word_synced: bool = True,
) -> ImportSummary:
    if not 1 <= batch_size <= 10 or concurrency < 1:
        raise ValueError("Expected batch_size 1..10 and positive concurrency")
    summary = ImportSummary()
    pending = _pending_inputs(db, target_translations, want_roman, want_ruby,
                              limit, track_ids, prefer_word_synced)

    def fail(tid: int, error: Exception) -> None:
        message = f"{type(error).__name__}: {error}"
        with db._conn:
            db._conn.execute("""
                UPDATE pipeline_jobs SET status='failed', error_msg=?,
                    updated_at=strftime('%Y-%m-%dT%H:%M:%SZ','now')
                WHERE track_id=? AND stage=? AND target_key=''
            """, (message, tid, STAGE))
        summary.errors.append(f"track {tid}: {message}")

    async def worker() -> None:
        while batch := list(islice(pending, batch_size)):
            claimed = [item for item in batch if _claim(db, item["track_id"], provider.source_tag)]
            if not claimed:
                continue
            try:
                response = await provider.generate_patches(claimed)
                by_id = {item["track_id"]: item for item in response
                         if isinstance(item, dict) and type(item.get("track_id")) is int}
            except Exception as exc:
                for item in claimed:
                    fail(item["track_id"], exc)
                continue
            for item in claimed:
                tid = item["track_id"]
                try:
                    if tid not in by_id:
                        raise ValueError("Provider omitted track")
                    _import_one(db, by_id[tid], provider.source_tag, summary, item)
                except (ValueError, TypeError, KeyError, sqlite3.Error) as exc:
                    fail(tid, exc)

    await asyncio.gather(*(worker() for _ in range(concurrency)))
    return summary
