<div align="center">

# FinalLyrics

**用自己的音樂建立逐字歌詞庫，再提供給播放器使用。**

[English](README.md) · 繁體中文

</div>

FinalLyrics 會掃描音樂資料夾、找歌詞、對照你自己的音檔算出每個字的時間，再加上翻譯和讀音，輸出標準的 TTML。附帶一個小型伺服器，查詢方式仿照 [LRCLIB](https://github.com/tranxuanthang/lrclib)。

> [!IMPORTANT]
> **這裡不附任何歌詞**，只有工具。歌詞的權利屬於原作者和發行商，分享資料庫或公開架站之前，請先確認你能不能這樣用。
>
> 這是早期版本，在 Windows 和 NVIDIA 顯示卡上開發和使用。這是獨立專案，和 LRCLIB、AMLL、Apple 都沒有關係。

## 功能

| 步驟 | 做什麼 |
| --- | --- |
| 找歌詞 | 查 [amll-ttml-db](https://github.com/amll-dev/amll-ttml-db)、LRCLIB，以及音檔內嵌或同資料夾的歌詞 |
| 對時 | 用 Demucs 分離人聲，再用 MMS 或 Whisper 對每個字。對不準就保留原本的逐行時間 |
| 加工 | 由語言模型加上翻譯、羅馬拼音、假名注音、歌手和段落。模型看不到時間，也不能改時間 |
| 輸出 | 產生 `.ttml`，包含逐字時間、`tts:ruby` 注音、對唱與和聲，適用於支援 Apple Music 或 AMLL 寫法的播放器 |
| 查詢 | Rust 伺服器可用歌名或 ID 查歌，回傳 JSON、TTML、LRC 或純文字 |

較差的來源不會蓋掉較好的，手動修改會上鎖，被取代的舊版本都可以還原。

## 安裝

需要 Python 3.11 以上、[FFmpeg](https://ffmpeg.org)（要在 `PATH` 裡），伺服器需要 [Rust](https://rustup.rs)。對時強烈建議使用 NVIDIA 顯示卡。

```sh
git clone https://github.com/finalseries/FinalLyrics
cd FinalLyrics
python -m venv .venv
.venv/Scripts/activate        # Windows；Linux 用 source .venv/bin/activate
pip install -e ".[align]"
```

要用顯示卡，請先從 [pytorch.org](https://pytorch.org/get-started/locally/) 安裝 CUDA 版的 PyTorch。

## 建立歌詞庫

```sh
finallyrics scan "D:/Music"
finallyrics fetch-seeds
finallyrics align --device cuda
finallyrics enrich --provider openai --model MODEL --langs zh-Hant,en
finallyrics export-ttml
finallyrics stats
```

- 每一步都可以中斷後再執行，建議先加 `--limit 20` 試跑。
- `enrich` 也支援 `anthropic`、`gemini`、`codex-cli` 和 `claude-cli`。API 金鑰從常用的環境變數讀取，例如 `OPENAI_API_KEY`。歌詞會傳給你選的供應商。
- `export-ttml` 預設輸出到 `exports/ttml`。加上 `--sidecar` 會放在音檔旁邊。不是 FinalLyrics 產生的檔案會保留，除非加上 `--overwrite`。

## 啟動伺服器

```sh
cd rust-api
cargo run --locked --release -- serve --db ../data/lyrics.db
```

```sh
curl "http://127.0.0.1:3300/api/get?track_name=Blue+Sky&artist_name=Duo&duration=183"
```

TTML 在 `ttmlLyrics` 欄位。所有路徑和參數請看 [rust-api/README.md](rust-api/README.md)（英文）。

> [!WARNING]
> **寫入功能沒有登入驗證。** 伺服器預設只有本機連得到。要開放到網路上，請加上 `--read-only`，見 [Public server](rust-api/README.md#public-server)（英文）。

## 使用前要知道

- 機器對時不完美。句尾通常有約 0.2 秒誤差，少數字可能沒有長度。
- 歌手和段落是看文字推測的，會有錯。
- `revision_history` 和 `dump` 會保留全部資料，包含你的檔案路徑。`dump --public` 會去掉路徑和歷史記錄。

## 開發

```sh
pip install -e ".[dev]"
pytest
cd rust-api && cargo test --locked
```

資料格式說明在 [SPEC.md](SPEC.md)（英文）。

## 授權

程式碼採用 [Apache-2.0](LICENSE)。

`align` 會下載其他模型，各有自己的條款。**其中 MMS 對時模型是 [CC-BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/)，不能用於商業用途。**
