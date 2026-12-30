"""Bounded, resumable Stage 1 seed acquisition."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from xml.etree.ElementTree import ParseError

import httpx

from finallyrics.db import LyricsDatabase
from finallyrics.models import TIMING_TIER_RANKS, TrackRecord
from finallyrics.sources.amll_index import AmllIndexMatcher, fetch_amll_ttml
from finallyrics.sources.import_lyrics import import_lyrics, import_ttml
from finallyrics.sources.lrclib_client import LrclibClient

_LOG = logging.getLogger(__name__)


@dataclass
class SeedStats:
    processed: int = 0
    amll: int = 0
    lrclib: int = 0
    instrumental: int = 0
    missing: int = 0
    errors: int = 0
    forced_align: int = 0
    llm_semantic: int = 0


async def _acquire(db: LyricsDatabase, track: TrackRecord, matcher: AmllIndexMatcher,
                   client: httpx.AsyncClient, lrclib: LrclibClient, stats: SeedStats) -> None:
    timing = db.get_timing_track(track.id)
    if timing and (timing.is_locked or timing.timing_source == "human"):
        return
    entry = matcher.match(track)
    if entry:
        ids = entry.ids
        with db._conn:
            db._conn.execute(
                """UPDATE tracks SET isrc = COALESCE(isrc, ?), ncm_id = COALESCE(ncm_id, ?),
                   qq_id = COALESCE(qq_id, ?), spotify_id = COALESCE(spotify_id, ?),
                   apple_music_id = COALESCE(apple_music_id, ?) WHERE id = ?""",
                (ids.get("isrc"), ids.get("ncm_id"), ids.get("qq_id"),
                 ids.get("spotify_id"), ids.get("apple_music_id"), track.id),
            )
        if not timing or timing.timing_tier != "human_verified":
            try:
                xml = await fetch_amll_ttml(entry.raw_lyric_file, client)
                if import_ttml(db, track.id, xml, "amll-ttml-db"):
                    stats.amll += 1
                    return
            except (httpx.HTTPError, ValueError, ParseError) as exc:
                _LOG.warning("AMLL import failed for track %s: %s", track.id, exc)
    if track.instrumental or (timing and timing.tier_rank >= TIMING_TIER_RANKS["converted_elrc"]):
        return
    alb_low = (track.album or "").casefold()
    is_ost = any(k in alb_low for k in ("original soundtrack", "sound box", "maplestory music", "soundtrack volume"))
    allow_search = (timing is None) and (not is_ost)
    result = await lrclib.fetch(track, search_fallback=allow_search)
    if not result:
        return
    with db._conn:
        db._conn.execute(
            "UPDATE tracks SET instrumental = ?, lrclib_id = COALESCE(?, lrclib_id) WHERE id = ?",
            (int(result.instrumental), result.lrclib_id, track.id),
        )
    if result.lyrics and (not timing or TIMING_TIER_RANKS[result.lyrics.timing_tier] > timing.tier_rank):
        if import_lyrics(db, track.id, result.lyrics, "lrclib"):
            stats.lrclib += 1


def _schedule(db: LyricsDatabase, track_id: int, stats: SeedStats) -> None:
    track = db.get_track(track_id)
    timing = db.get_timing_track(track_id)
    if track.instrumental:
        stats.instrumental += 1
    if not timing or not timing.lines:
        if not track.instrumental:
            stats.missing += 1
        return
    if not track.instrumental and timing.timing_tier in {"line_synced", "plain_unsynced"}:
        stats.forced_align += db.enqueue_jobs_bulk([(track_id, "forced_align", "")])
    stats.llm_semantic += db.enqueue_jobs_bulk([(track_id, "llm_semantic", "")])


async def run_seed_acquisition(db: LyricsDatabase, *, cache_dir: Path, concurrency: int = 12,
                               limit: int | None = None, track_ids: list[int] | None = None) -> SeedStats:
    """Drain pending fetch jobs. Explicit track IDs also allow a targeted retry."""
    if concurrency < 1:
        raise ValueError("concurrency must be positive")
    stats = SeedStats()
    if track_ids is None:
        rows = db._conn.execute(
            """SELECT t.id FROM tracks t LEFT JOIN pipeline_jobs j
               ON t.id = j.track_id AND j.stage = 'fetch_seed' AND j.target_key = ''
               WHERE j.status = 'pending' OR j.id IS NULL ORDER BY t.id LIMIT ?""",
            (limit if limit is not None else -1,),
        )
        ids = [row[0] for row in rows]
    else:
        ids = list(dict.fromkeys(track_ids))[:limit]
        ids = [tid for tid in ids if db.get_track(tid)]
    if not ids:
        return stats
    db.enqueue_jobs_bulk([(tid, "fetch_seed", "") for tid in ids])
    matcher = AmllIndexMatcher(Path(cache_dir) / "raw-lyrics-index.jsonl")
    async with httpx.AsyncClient(timeout=20, headers={"User-Agent": "finallyrics/0.1"}) as client:
        try:
            await matcher.load(client)
        except (httpx.HTTPError, OSError, ValueError) as exc:
            _LOG.warning("AMLL index unavailable: %s", exc)
        lrclib = LrclibClient(client)
        if limit is None and len(ids) > 20:
            existing_timed = {
                r[0] for r in db._conn.execute("SELECT track_id FROM timing_tracks").fetchall()
            }
            def _prio(tid: int) -> tuple[int, int]:
                tr = db.get_track(tid)
                if not tr:
                    return (4, tid)
                if matcher.match(tr) is not None:
                    return (0, tid)
                if tid in existing_timed:
                    return (1, tid)
                alb = (tr.album or "").casefold()
                if any(k in alb for k in ("original soundtrack", "sound box", "maplestory music", "soundtrack volume")):
                    return (3, tid)
                return (2, tid)
            ids.sort(key=_prio)
        queue = iter(ids)

        async def worker() -> None:
            for tid in queue:
                condition = "status != 'running'" if track_ids is not None else "status = 'pending'"
                with db._conn:
                    row = db._conn.execute(
                        f"""UPDATE pipeline_jobs SET status = 'running', attempts = attempts + 1,
                            worker_id = 'seed' WHERE stage = 'fetch_seed' AND target_key = ''
                            AND track_id = ? AND {condition} RETURNING id""", (tid,),
                    ).fetchone()
                if not row:
                    continue
                stats.processed += 1
                try:
                    await _acquire(db, db.get_track(tid), matcher, client, lrclib, stats)
                except (httpx.HTTPError, ValueError, ParseError, TypeError) as exc:
                    stats.errors += 1
                    db.complete_job(row[0], status="failed", error_msg=str(exc))
                    _LOG.warning("Seed lookup failed for track %s: %s", tid, exc)
                else:
                    db.complete_job(row[0])
                _schedule(db, tid, stats)

        await asyncio.gather(*(worker() for _ in range(min(concurrency, len(ids)))))
    return stats
