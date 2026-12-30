"""Single-pass local and UNC library scans with an audio stat cache."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from xml.etree.ElementTree import ParseError

from finallyrics.db import LyricsDatabase
from finallyrics.sources.import_lyrics import import_lyrics, import_ttml
from finallyrics.sources.lrc_parser import parse_lrc_or_elrc, parse_plain

from .encoding import decode_text_bytes
from .metadata import read_metadata

_AUDIO = {".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".dsf",
          ".dff", ".aif", ".aiff", ".ape", ".wma"}
_SKIP = {"attachments", "_roon_backup_", "@eadir", "#recycle"}
_SIDECARS = {".ttml", ".elrc", ".lrc", ".txt"}
_LOG = logging.getLogger(__name__)


@dataclass
class ScanSummary:
    scanned: int = 0
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    imported: int = 0
    enqueued: int = 0
    errors: int = 0


def _walk(root: str, summary: ScanSummary) -> Iterator[tuple[os.DirEntry, dict[str, os.DirEntry]]]:
    pending = [root]
    while pending:
        folder = pending.pop()
        audio = []
        sidecars = {}
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    name = entry.name.casefold()
                    if name.startswith(".") or name.endswith(".downloading"):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        if name not in _SKIP and not getattr(entry, "is_junction", lambda: False)():
                            pending.append(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        ext = os.path.splitext(name)[1]
                        if ext in _AUDIO:
                            audio.append(entry)
                        elif ext in _SIDECARS:
                            sidecars[name] = entry
        except OSError as exc:
            if folder == root:
                raise
            summary.errors += 1
            _LOG.warning("Cannot scan %s: %s", folder, exc)
        for entry in audio:
            yield entry, sidecars


def _local(db: LyricsDatabase, track_id: int, duration: int, sidecars: dict[str, os.DirEntry],
           embedded: str, summary: ScanSummary) -> bool:
    for ext in (".ttml", ".elrc", ".lrc", "embedded", ".txt"):
        entry = sidecars.get(ext)
        try:
            if ext == "embedded":
                if not embedded:
                    continue
                text, source = embedded, "local_embedded"
            else:
                if entry is None or (ext == ".txt" and entry.stat().st_size >= 20 * 1024):
                    continue
                text = decode_text_bytes(Path(entry.path).read_bytes())
                source = "local_sidecar:" + ext
            if ext == ".ttml":
                return import_ttml(db, track_id, text, source)
            if ext == ".txt":
                rows = [row for row in text.splitlines() if row.strip()]
                if len(rows) < 2 or "\0" in text or not any(c.isalpha() for c in text):
                    continue
                parsed = parse_plain(text)
            else:
                parsed = parse_lrc_or_elrc(text, duration)
            if parsed.lines:
                return import_lyrics(db, track_id, parsed, source)
        except (OSError, ValueError, ParseError) as exc:
            summary.errors += 1
            _LOG.warning("Ignoring invalid %s for track %s: %s", ext, track_id, exc)
    return False


def scan_music_library(root_path: str | Path, db: LyricsDatabase, *, enqueue_fetch: bool = True,
                       limit: int | None = None) -> ScanSummary:
    summary = ScanSummary()
    # DirEntry.stat uses FindFirstFile data on Windows. Avoid Path.resolve,
    # sidecar probes, metadata reads and per-file SQL on the unchanged path.
    cache = {
        row["audio_path"]: (row["id"], row["audio_mtime_ns"], row["audio_size_bytes"],
                            row["instrumental"], row["job_id"])
        for row in db._conn.execute(
            "SELECT t.audio_path, t.id, t.audio_mtime_ns, t.audio_size_bytes, t.instrumental, j.id AS job_id "
            "FROM tracks t LEFT JOIN pipeline_jobs j ON j.track_id = t.id "
            "AND j.stage = 'fetch_seed' AND j.target_key = '' WHERE t.audio_path IS NOT NULL"
        )
    }
    jobs = []
    for entry, files in islice(_walk(os.path.abspath(root_path), summary), limit):
        summary.scanned += 1
        try:
            stat = entry.stat(follow_symlinks=False)
            old = cache.get(entry.path)
            if old and old[1:3] == (stat.st_mtime_ns, stat.st_size):
                summary.unchanged += 1
                track_id = old[0]
            else:
                path = Path(entry.path)
                fields, embedded = read_metadata(path)
                stem = path.stem.casefold()
                sidecars = {ext: files[stem + ext] for ext in _SIDECARS if stem + ext in files}
                track_id = db.upsert_track(
                    **fields, audio_path=entry.path, audio_mtime_ns=stat.st_mtime_ns,
                    audio_size_bytes=stat.st_size, instrumental=bool(old and old[3]),
                    sidecar_ttml_path=sidecars[".ttml"].path if ".ttml" in sidecars else None,
                )
                if old:
                    summary.updated += 1
                else:
                    summary.added += 1
                if _local(db, track_id, fields["duration_ms"], sidecars, embedded, summary):
                    summary.imported += 1
            if enqueue_fetch and (not old or old[4] is None):
                jobs.append((track_id, "fetch_seed", ""))
        except (OSError, ValueError) as exc:
            summary.errors += 1
            _LOG.warning("Cannot scan %s: %s", entry.path, exc)
    if jobs:
        summary.enqueued = db.enqueue_jobs_bulk(jobs)
    return summary
