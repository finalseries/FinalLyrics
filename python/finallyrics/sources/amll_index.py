"""AMLL's chronological metadata index, with exact ID and fallback name matching."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time
from urllib.parse import quote

import httpx

from finallyrics.models import TrackRecord, normalize_key, strip_title_qualifiers

_ROOT = "https://raw.githubusercontent.com/amll-dev/amll-ttml-db/refs/heads/main"
INDEX_URL = f"{_ROOT}/metadata/raw-lyrics-index.jsonl"
_ID_FIELDS = {
    "isrc": "isrc", "ncm_id": "ncmMusicId", "qq_id": "qqMusicId",
    "spotify_id": "spotifyId", "apple_music_id": "appleMusicId",
}


def _id_key(field: str, value: str) -> str:
    value = str(value).strip()
    return value.replace("-", "").upper() if field == "isrc" else value


def _primary(artist: str) -> str:
    return normalize_key(re.split(r"\s*(?:[,，、;/&]|\bfeat\.?\s|\bft\.?\s)\s*", artist, 1, re.I)[0])


@dataclass(slots=True)
class AmllEntry:
    raw_lyric_file: str
    metadata: dict[str, list[str]]

    @property
    def ids(self) -> dict[str, str]:
        return {field: self.metadata[key][0] for field, key in _ID_FIELDS.items()
                if self.metadata.get(key)}


class AmllIndexMatcher:
    def __init__(self, cache_path: Path):
        self.cache_path = Path(cache_path)
        self.by_id: dict[tuple[str, str], AmllEntry] = {}
        self.exact: dict[tuple[str, str], AmllEntry] = {}
        self.relaxed: dict[tuple[str, str], AmllEntry] = {}

    def load_jsonl(self, text: str) -> int:
        self.by_id.clear()
        self.exact.clear()
        self.relaxed.clear()
        count = 0
        for line in text.lstrip("\ufeff").splitlines():
            if not line.strip():
                continue
            try:
                data = json.loads(line)
                name = data["rawLyricFile"]
                if not isinstance(name, str) or not name:
                    continue
                metadata: dict[str, list[str]] = {}
                for key, values in data["metadata"]:
                    if isinstance(values, list):
                        metadata.setdefault(key, []).extend(
                            str(v).strip() for v in values if v is not None and str(v).strip()
                        )
            except (ValueError, KeyError, TypeError):
                continue
            entry = AmllEntry(name, metadata)
            count += 1
            for field, key in _ID_FIELDS.items():
                for value in metadata.get(key, []):
                    self.by_id[field, _id_key(field, value)] = entry
            artists = metadata.get("artists")
            if not artists:
                continue
            for title in metadata.get("musicName", []):
                for artist in (artists[0], " / ".join(artists)):
                    self.exact[normalize_key(title), normalize_key(artist)] = entry
                self.relaxed[strip_title_qualifiers(title), _primary(artists[0])] = entry
        return count

    async def load(self, client: httpx.AsyncClient, *, refresh: bool = False) -> None:
        """Reuse a recent cache and retain the last good copy on refresh failure."""
        path = self.cache_path
        cached = path.exists() and self.load_jsonl(path.read_text(encoding="utf-8"))
        if cached and not refresh and time() - path.stat().st_mtime < 86400:
            return
        try:
            response = await client.get(INDEX_URL)
            response.raise_for_status()
            if not self.load_jsonl(response.text):
                raise ValueError("Empty or invalid AMLL index")
        except (httpx.HTTPError, ValueError):
            if not cached:
                raise
            self.load_jsonl(path.read_text(encoding="utf-8"))
            logging.warning("AMLL refresh failed, using cached index")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp.write(response.content)
        Path(tmp.name).replace(path)

    def match(self, track: TrackRecord) -> AmllEntry | None:
        for field in _ID_FIELDS:
            value = getattr(track, field)
            if value and (entry := self.by_id.get((field, _id_key(field, value)))):
                return entry
        # Look up both orders without letting a reversed filename mask an exact pair.
        pairs = [(track.title, track.artist), (track.artist, track.title)]
        for title, artist in pairs:
            if entry := self.exact.get((normalize_key(title), normalize_key(artist))):
                return entry
        for title, artist in pairs:
            key = strip_title_qualifiers(title), _primary(artist)
            if all(key) and (entry := self.relaxed.get(key)):
                return entry
        return None


async def fetch_amll_ttml(raw_lyric_file: str, client: httpx.AsyncClient) -> str:
    response = await client.get(f"{_ROOT}/raw-lyrics/{quote(raw_lyric_file, safe='')}")
    response.raise_for_status()
    return response.content.decode("utf-8-sig")
