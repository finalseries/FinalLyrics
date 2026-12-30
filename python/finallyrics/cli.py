"""Command-line entry point. Load individual pipeline stages only on demand."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
from dataclasses import asdict, is_dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from .db import LyricsDatabase
from .models import TIMING_TIER_RANKS


def _positive(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return n


def _langs(value: str) -> list[str]:
    return list(dict.fromkeys(s.strip() for s in value.split(",") if s.strip()))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="finallyrics")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name, handler, help_text, *, select=True, langs=False):
        cmd = commands.add_parser(name, help=help_text)
        cmd.add_argument("--db", type=Path, default=Path("data/lyrics.db"))
        cmd.set_defaults(handler=handler)
        if select:
            cmd.add_argument("--limit", type=_positive)
            if name != "scan":
                cmd.add_argument("--track-ids", type=_positive, nargs="+")
        if langs:
            cmd.add_argument("--langs", type=_langs, default="zh-Hant,en")
        return cmd

    scan = command("scan", _scan, "Scan a local music library")
    scan.add_argument("music_dir", type=Path)
    fetch = command("fetch-seeds", _fetch, "Fetch matching lyric seeds")
    fetch.add_argument("--cache-dir", type=Path, default=Path("data/cache"))
    fetch.add_argument("--concurrency", type=_positive, default=12)
    align = command("align", _align, "Align seed lyrics against local audio")
    align.add_argument("--device", default="cuda")
    align.add_argument("--no-separation", action="store_true")
    align.add_argument("--min-confidence", type=float, default=0.25)

    live = command("enrich", _enrich, "Request semantic patches from a model", langs=True)
    live.add_argument("--provider", choices=("openai", "anthropic", "gemini", "codex-cli", "claude-cli"),
                      default="codex-cli")
    live.add_argument("--model")
    live.add_argument("--base-url")
    live.add_argument("--concurrency", type=_positive, default=4)
    live.add_argument("--batch-size", type=int, choices=range(1, 11), default=1)

    export = command("batch-export", _batch_export, "Write offline semantic shards", langs=True)
    export.add_argument("--out-dir", type=Path, default=Path("data/batches"))
    export.add_argument("--batch-size", type=_positive, default=12)
    for cmd in (live, export):
        cmd.add_argument("--no-roman", action="store_true")
        cmd.add_argument("--no-ruby", action="store_true")
    ingest = command("batch-import", _batch_import, "Apply JSON or JSONL semantic patches", select=False)
    ingest.add_argument("path", type=Path)
    ingest.add_argument("--source", default="llm:gpt-6.3-astra")

    history = command("history", _history, "List replaced versions of a track", select=False)
    history.add_argument("track_id", type=_positive)
    restore = command("restore", _restore, "Bring back a version listed by history", select=False)
    restore.add_argument("revision_id", type=_positive)

    ttml = command("export-ttml", _export_ttml, "Validate and export TTML", langs=True)
    ttml.add_argument("--sidecar", action="store_true")
    ttml.add_argument("--out-dir", type=Path, help="Defaults to exports/ttml unless --sidecar is set")
    ttml.add_argument("--style", choices=("both", "apple", "amll"), default="both")
    ttml.add_argument("--overwrite", action="store_true")
    command("stats", lambda db, args: db.get_stats(), "Show database counts", select=False)
    return parser


def _scan(db, args):
    from .scanner.library_scanner import scan_music_library

    return scan_music_library(args.music_dir, db, limit=args.limit)


def _fetch(db, args):
    from .sources.seed_pipeline import run_seed_acquisition

    return asyncio.run(run_seed_acquisition(
        db, cache_dir=args.cache_dir, concurrency=args.concurrency,
        limit=args.limit, track_ids=args.track_ids,
    ))


def _align(db, args):
    from .aligner import run_batch_alignment

    return run_batch_alignment(
        db, device=args.device, enable_separation=not args.no_separation,
        min_confidence=args.min_confidence, track_ids=args.track_ids, limit=args.limit,
    )


def _semantic_options(args):
    return dict(batch_size=args.batch_size, target_translations=args.langs,
                want_roman=not args.no_roman, want_ruby=not args.no_ruby,
                track_ids=args.track_ids, limit=args.limit)


def _enrich(db, args):
    from .llm.batch_manager import run_live_enrichment
    from .llm.providers import (
        AnthropicProvider, ClaudeCliProvider, CodexCliProvider, GeminiProvider, OpenAICompatProvider,
    )

    adapters = {"openai": OpenAICompatProvider, "anthropic": AnthropicProvider,
                "gemini": GeminiProvider, "codex-cli": CodexCliProvider, "claude-cli": ClaudeCliProvider}
    options = {}
    if args.model:
        options["model"] = args.model
    elif not args.provider.endswith("-cli"):
        raise ValueError("--model is required for API providers")
    if args.base_url:
        if args.provider not in {"openai", "anthropic"}:
            raise ValueError("--base-url requires openai or anthropic")
        options["base_url"] = args.base_url
    provider = adapters[args.provider](**options)
    return asyncio.run(run_live_enrichment(db, provider, concurrency=args.concurrency,
                                           **_semantic_options(args)))


def _batch_export(db, args):
    from .llm.batch_manager import export_batch_shards

    paths = export_batch_shards(db, args.out_dir, **_semantic_options(args))
    return {"shards": [str(path) for path in paths]}


def _batch_import(db, args):
    from .llm.batch_manager import import_patch_shards

    return import_patch_shards(db, args.path, default_source=args.source)


def _history(db, args):
    return {"revisions": db.list_revisions(args.track_id)}


def _restore(db, args):
    return {"restored_track": db.restore_revision(args.revision_id)}


_MARKER = re.compile(rb"\n<!-- (?:FinalLyrics|TTML-LRCLIB) tier=(\w+) sha256=([0-9a-f]{64}) -->\Z")


def _can_replace(path: Path, tier: int) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    data = path.read_bytes()
    marker = _MARKER.search(data)
    if not marker:
        return False
    previous = TIMING_TIER_RANKS.get(marker[1].decode("ascii"))
    return (previous is not None and previous <= tier
            and hashlib.sha256(data[:marker.start()]).hexdigest().encode("ascii") == marker[2])


def _write_ttml(path: Path, payload: bytes, tier: int, overwrite: bool) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not overwrite:
        try:
            with path.open("xb") as stream:
                stream.write(payload)
            return True
        except FileExistsError:
            if not _can_replace(path, tier):
                return False
    # Replacing the directory entry avoids writing through a symlink or hardlink.
    stream = NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(payload)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return True


def _export_ttml(db, args):
    from .compiler import compile_ttml, validate_ttml

    out_dir = args.out_dir or (None if args.sidecar else Path("exports/ttml"))
    selected = set(args.track_ids) if args.track_ids is not None else None
    ids = db._conn.execute("""
        SELECT track_id FROM timing_tracks JOIN tracks ON tracks.id=track_id
        WHERE tier_rank>=1 AND instrumental=0 AND raw_skeleton_json!='[]' ORDER BY track_id
    """).fetchall()
    written = skipped = processed = 0
    errors = []
    for (tid,) in ids:
        if selected is not None and tid not in selected:
            continue
        if args.limit is not None and processed >= args.limit:
            break
        track, timing = db.get_track(tid), db.get_timing_track(tid)
        if not track or not timing or not timing.lines:
            continue
        processed += 1
        xml = compile_ttml(track, timing, db.get_overlays(tid), langs=args.langs,
                           include_ruby=True, style=args.style)
        checksum = hashlib.sha256(xml.encode("utf-8")).hexdigest()
        xml += f"\n<!-- FinalLyrics tier={timing.timing_tier} sha256={checksum} -->"
        result = validate_ttml(xml, expected_skeleton=timing.raw_skeleton)
        if not result.valid:
            errors.append(f"track {tid}: {', '.join(result.errors)}")
            continue
        paths = []
        if args.sidecar and track.audio_path:
            paths.append((Path(track.audio_path).with_suffix(".ttml"), True))
        if out_dir:
            paths.append((out_dir / f"{tid}.ttml", False))
        if not paths:
            skipped += 1
        for path, sidecar in paths:
            try:
                if not _write_ttml(path, xml.encode("utf-8"), timing.tier_rank, args.overwrite):
                    skipped += 1
                    continue
                written += 1
                if sidecar:
                    with db._conn:
                        db._conn.execute("UPDATE tracks SET sidecar_ttml_path=? WHERE id=?",
                                         (str(path), tid))
            except OSError as exc:
                errors.append(f"track {tid}: {exc}")
    return {"written": written, "skipped": skipped, "errors": errors}


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        with LyricsDatabase(args.db) as db:
            result = args.handler(db, args)
    except (OSError, ValueError) as exc:
        print(f"finallyrics: {exc}", file=sys.stderr)
        return 1
    if is_dataclass(result):
        result = asdict(result)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return int(isinstance(result, dict) and bool(result.get("errors")))


if __name__ == "__main__":
    raise SystemExit(main())
