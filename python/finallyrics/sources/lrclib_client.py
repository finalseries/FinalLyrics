"""Async LRCLIB lookups with duration and identity checks on search results."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import httpx

from finallyrics.models import TrackRecord, normalize_key, strip_title_qualifiers
from finallyrics.sources.lrc_parser import (
    ParsedLyrics,
    parse_lrc_or_elrc,
    parse_lrclib_lyricsfile,
    parse_plain,
)


@dataclass(slots=True)
class LrclibResult:
    lrclib_id: int | None
    instrumental: bool
    lyrics: ParsedLyrics | None


def _parse(data: dict[str, Any], duration_ms: int) -> LrclibResult | None:
    identifier = int(data["id"]) if data.get("id") is not None else None
    if data.get("instrumental") is True:
        return LrclibResult(identifier, True, None)
    parsed = None
    if data.get("hasWordSync") and data.get("lyricsfile"):
        parsed = parse_lrclib_lyricsfile(data["lyricsfile"], duration_ms)
        if parsed and parsed.has_word_sync:
            return LrclibResult(identifier, False, parsed)
    if isinstance(data.get("syncedLyrics"), str):
        synced = parse_lrc_or_elrc(data["syncedLyrics"], duration_ms)
        if synced.lines and (not parsed or synced.timing_tier != "plain_unsynced"):
            parsed = synced
    if not parsed and isinstance(data.get("plainLyrics"), str):
        parsed = parse_plain(data["plainLyrics"])
    if parsed and parsed.lines:
        return LrclibResult(identifier, False, parsed)
    return None


class LrclibClient:
    def __init__(self, client: httpx.AsyncClient, base_url: str = "https://lrclib.net/api"):
        self.client = client
        self.base_url = base_url.rstrip("/")
        self._cooldown_lock = asyncio.Lock()

    async def _request(self, endpoint: str, **params: str | int) -> Any:
        url = f"{self.base_url}/{endpoint}"
        for attempt in range(5):
            try:
                response = await self.client.get(url, params=params)
            except httpx.TransportError:
                if attempt >= 3:
                    raise
                await asyncio.sleep(0.5 * (2**attempt))
                continue
            if response.status_code in (400, 404):
                return None
            if response.status_code == 429 and attempt < 4:
                retry_after = float(response.headers.get("Retry-After", 4.0 * (attempt + 1)))
                async with self._cooldown_lock:
                    await asyncio.sleep(min(max(retry_after, 2.0), 20.0))
                continue
            if response.status_code in (500, 502, 503, 504) and attempt < 1:
                await asyncio.sleep(0.2)
                continue
            response.raise_for_status()
            return response.json()
        return None

    async def fetch(self, track: TrackRecord, *, search_fallback: bool = True) -> LrclibResult | None:
        hit = await self._request("get", track_name=track.title, artist_name=track.artist,
                                  album_name=track.album, duration=round(track.duration_ms / 1000))
        if isinstance(hit, dict) and (result := _parse(hit, track.duration_ms)):
            return result
        if not search_fallback:
            return None

        attempted = set()
        for title, artist in ((track.title, track.artist), (track.artist, track.title)):
            for name in (title, strip_title_qualifiers(title)):
                key = normalize_key(name), normalize_key(artist)
                if not name or key in attempted:
                    continue
                attempted.add(key)
                rows = await self._request("search", track_name=name, artist_name=artist)
                if not isinstance(rows, list):
                    continue
                matches = []
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    if row.get("trackName") and normalize_key(row["trackName"]) != key[0]:
                        continue
                    if artist and row.get("artistName") and normalize_key(row["artistName"]) != key[1]:
                        continue
                    try:
                        delta = abs(float(row["duration"]) * 1000 - track.duration_ms)
                    except (KeyError, ValueError, TypeError):
                        continue
                    if track.duration_ms and not delta <= 3000:
                        continue
                    album_match = bool(track.album and normalize_key(row.get("albumName"))
                                       == normalize_key(track.album))
                    matches.append((not album_match, delta, row))
                for _, _, row in sorted(matches, key=lambda item: item[:2]):
                    if result := _parse(row, track.duration_ms):
                        return result
        return None
