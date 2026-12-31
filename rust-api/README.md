# FinalLyrics server

This Rust service reads the shared SQLite database directly. The binary embeds
`../sql/schema.sql` at build time and bundles SQLite with FTS5. It needs no
Python runtime or schema file at deployment.

## Run locally

From `rust-api/`, use a Rust toolchain with Cargo and a C compiler for bundled SQLite.
The local build was tested with Rust 1.100.1.

```sh
cargo test --locked
cargo run --locked --release -- serve --db ../data/lyrics.db --bind 127.0.0.1:3300
```

Both flags above show their defaults. Startup creates missing directories, tables,
indexes and triggers, and enables WAL. Keep the database directory writable so
SQLite can create its WAL and shared memory files. Each request uses a consistent
snapshot. The service supports gzip and allows cross-origin GET requests.

## HTTP API

| Route | Behavior |
| --- | --- |
| `GET /api/health` | Returns `{"status":"ok"}` |
| `GET /api/stats` | Track and instrumental totals, counts by timing tier and overlay type |
| `GET /api/get` | Look up a track by external ID or metadata |
| `GET /api/get/42` | Look up local numeric ID 42, also available at `/api/get-by-id?id=42` |
| `GET /api/lyrics` | Same lookup with TTML as the default format |
| `GET /api/search` | JSON array of track results, default limit 20, maximum 50 |
| `POST /api/tracks/42/overlays` | Insert or update one overlay, also available at `/api/overlays/42` |

Lookup tries `isrc`, `apple_music_id`, `spotify_id`, `ncm_id`, `qq_id` and
`lrclib_id` in order. If none matches, supply `track_name` and `artist_name`.
Names use NFKC, Unicode case folding and collapsed whitespace. Exact titles
take priority over a fallback that drops bracketed qualifiers and featured
artist suffixes. Optional `duration` in seconds accepts decimals. Integer
`duration_ms` takes precedence. Within ±2 seconds the closest duration wins,
then a matching `album_name`, then the lowest ID. Missing tracks return 404.

Search accepts `q` for FTS5 token prefixes across the title, artist and album,
or `track_name` with optional `artist_name` and `album_name` for normalized
substring matching. Each search result uses the same JSON fields as a lookup.

```sh
curl 'http://127.0.0.1:3300/api/search?q=blue+sk&limit=5'
curl 'http://127.0.0.1:3300/api/get?track_name=Blue+Sky&artist_name=Duo&duration=183.2'
curl 'http://127.0.0.1:3300/api/lyrics?id=42&lang=zh-Hant,en&style=both'
curl 'http://127.0.0.1:3300/api/get/42?format=lrc&lang=en'
```

### Lyrics and overlays

* `format=json` is the default for lookup unless the client explicitly accepts
  `application/ttml+xml`. An explicit format wins. Other values are `ttml`,
  `plain` and `lrc`. Unsynced tracks have null `syncedLyrics` and empty LRC.
* `lang=zh-Hant,en` selects translations in that order. Omit it for all TTML
  translations or use `lang=none` for none. LRC includes translations only
  when explicitly selected, at the original line timestamp.
* `roman=true` includes romanizations independently of translations.
  `ruby=true` adds a JSON `ruby` object keyed by language and then line ID,
  and writes standard `tts:ruby` spans in the TTML. A reading carries the time
  of the text below it. Ruby defaults to off.
* `style=both` emits Apple header entries and AMLL inline spans.
  `style=apple` and `style=amll` select one representation. Timing, agents,
  background vocals and provenance remain present.

Send an overlay as JSON with `Content-Type: application/json`. Each submission
replaces the complete line map for that track, language and type.

```json
{
  "lang_code": "zh-Hant",
  "overlay_type": "translation",
  "lines_map": {"L1": "天空", "L1#bg": "(啊)"},
  "source": "human"
}
```

Translations and romanizations (`roman`) map line IDs to strings. Ruby maps
line IDs to arrays such as `[{"base":"青","ruby":"あお"}]`. The default
`human` source sets the lock. Automated updates to locked or human entries
return 409. The server trusts the submitted source and has no authentication.
Keep it on a trusted network, or serve with `--read-only` as described below.

## Public server

```sh
cargo run --locked --release -- dump --public --db ../data/lyrics.db --output ../data/public.sqlite
cargo run --locked --release -- serve --read-only --db ../data/public.sqlite --bind 0.0.0.0:3300
```

`--read-only`, or `FINALLYRICS_READ_ONLY=true`, leaves out both write routes and
opens the file read-only. It creates no tables, so the database must exist.
Give it a file made by `dump`: that one needs no WAL, and so no writable directory.
Making the file and its directory read-only for the server's user is a second
lock: a server started without the setting then stops instead of accepting writes.

## Export a SQLite snapshot

```sh
cargo run --locked --release -- dump --db ../data/lyrics.db --output ../data/community.sqlite
```

`VACUUM INTO` creates a compact snapshot including committed WAL data.
An existing output requires `--overwrite`. The CLI writes a temporary file
in the output directory and replaces the destination only after success.
The export contains **all tables and columns**, including local paths and job
records. Add `--public` to leave out local paths, file sizes and dates, job
records and replaced versions. Titles, lyrics and overlays stay, so check your
rights to them before sharing.

## Docker

Use the repository root as the build context so Cargo can embed the shared schema.

```sh
docker build -t finallyrics -f rust-api/Dockerfile .
docker run --rm -p 127.0.0.1:3300:3300 -v lyrics-data:/data finallyrics
docker run --rm -v lyrics-data:/data finallyrics dump --db /data/lyrics.db --output /data/community.sqlite
```

The container runs as UID and GID 65532. If using a bind mount, give this user
write access to the database directory and file.
