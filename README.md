<div align="center">

# FinalLyrics

**Build a word-by-word lyrics library from your own music, and serve it to your player.**

English · [繁體中文](README.zh-TW.md)

</div>

FinalLyrics scans a music folder, finds lyrics, times every word against your own audio, adds translations and readings, and writes standard TTML. A small server answers lookups in the style of [LRCLIB](https://github.com/tranxuanthang/lrclib).

> [!IMPORTANT]
> **No lyrics are included.** This repository holds the tools only. Lyrics belong to their writers and publishers; check what you may do with them before you share a database or run a public server.
>
> This is an early version, built and used on Windows with an NVIDIA GPU. It is an independent project, not affiliated with LRCLIB, AMLL or Apple.

## What it does

| Step | What happens |
| --- | --- |
| Find | Looks in [amll-ttml-db](https://github.com/amll-dev/amll-ttml-db), LRCLIB, and lyrics embedded in or next to your files |
| Time | Separates the vocal with Demucs, then aligns each word with MMS or Whisper. If the match is poor, the original line times stay |
| Enrich | A language model adds translations, romanization, furigana, singers and song sections. It never sees or changes the times |
| Write | Produces `.ttml` with word times, `tts:ruby` furigana, duet and backing vocals, for players that read Apple Music or AMLL style files |
| Serve | A Rust server looks songs up by name or ID and returns JSON, TTML, LRC or plain text |

Better sources are never overwritten by worse ones, manual edits are locked, and every replaced version can be restored.

## Install

You need Python 3.11 or newer, [FFmpeg](https://ffmpeg.org) on your `PATH`, and [Rust](https://rustup.rs) for the server. An NVIDIA GPU is strongly recommended for timing.

```sh
git clone https://github.com/finalseries/FinalLyrics
cd FinalLyrics
python -m venv .venv
.venv/Scripts/activate        # Windows; on Linux: source .venv/bin/activate
pip install -e ".[align]"
```

For GPU use, install the CUDA build of PyTorch from [pytorch.org](https://pytorch.org/get-started/locally/) first.

## Build a library

```sh
finallyrics scan "D:/Music"
finallyrics fetch-seeds
finallyrics align --device cuda
finallyrics enrich --provider openai --model MODEL --langs zh-Hant,en
finallyrics export-ttml
finallyrics stats
```

- Every step can be stopped and run again; try `--limit 20` first.
- `enrich` also works with `anthropic`, `gemini`, `codex-cli` and `claude-cli`. API keys are read from the usual variables, such as `OPENAI_API_KEY`. Lyrics are sent to the provider you choose.
- `export-ttml` writes to `exports/ttml`. Add `--sidecar` to put each file next to its song. Files that FinalLyrics did not write are kept unless you pass `--overwrite`.

## Run the server

```sh
cd rust-api
cargo run --locked --release -- serve --db ../data/lyrics.db
```

```sh
curl "http://127.0.0.1:3300/api/get?track_name=Blue+Sky&artist_name=Duo&duration=183"
```

The TTML is in `ttmlLyrics`. All routes and options are in [rust-api/README.md](rust-api/README.md).

> [!WARNING]
> **The write routes have no login.** The server listens on this computer only by default. To open it to a network, add `--read-only`; see [Public server](rust-api/README.md#public-server).

## Good to know

- Machine timing is not perfect. Line ends are typically off by about 0.2 seconds, and some words can still get no length.
- Singers and song sections are guessed from the text, so some are wrong.
- `revision_history` and `dump` keep everything, including the paths of your files. `dump --public` leaves out the paths and the history.

## Development

```sh
pip install -e ".[dev]"
pytest
cd rust-api && cargo test --locked
```

The data formats are described in [SPEC.md](SPEC.md).

## License

[Apache-2.0](LICENSE). It covers this code only.

`align` downloads models with their own terms. **The MMS alignment model is [CC-BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/), so it may not be used commercially.**
