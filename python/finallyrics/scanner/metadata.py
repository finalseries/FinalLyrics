"""Read audio headers and normalize Vorbis, ID3, MP4 and ffprobe tag names."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import mutagen

from .encoding import decode_text_bytes


def _comment_payload(payload: bytes, key: bytes) -> bytes:
    """AES-ECB with PKCS padding, as used by the legacy metadata format."""
    if len(key) != 16 or not payload or len(payload) % 16:
        raise ValueError("Invalid metadata key or block length")
    if os.name != "nt":
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives.padding import PKCS7

        decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
        padded = decryptor.update(payload) + decryptor.finalize()
        unpadder = PKCS7(128).unpadder()
        return unpadder.update(padded) + unpadder.finalize()

    # Windows CNG is available without installing another Python dependency.
    import ctypes as ct

    def check(status: int) -> None:
        if status < 0:
            raise ValueError("Cannot decode metadata comment")

    cng = ct.WinDLL("bcrypt.dll")
    provider, handle = ct.c_void_p(), ct.c_void_p()
    mode = ct.create_unicode_buffer("ChainingModeECB")
    output = ct.create_string_buffer(len(payload))
    size = ct.c_ulong()
    check(cng.BCryptOpenAlgorithmProvider(ct.byref(provider), "AES", None, 0))
    try:
        check(cng.BCryptSetProperty(provider, "ChainingMode", mode, ct.sizeof(mode), 0))
        check(cng.BCryptGenerateSymmetricKey(provider, ct.byref(handle), None, 0, key, len(key), 0))
        try:
            check(cng.BCryptDecrypt(handle, payload, len(payload), None, None, 0,
                                    output, len(output), ct.byref(size), 1))  # BCRYPT_BLOCK_PADDING
            return output.raw[:size.value]
        finally:
            cng.BCryptDestroyKey(handle)
    finally:
        cng.BCryptCloseAlgorithmProvider(provider, 0)


def _netease_id(comment: str) -> str | None:
    """Read an encrypted 163 metadata comment with an explicitly configured AES key."""
    marker = "163 key(Don't modify):"
    key = os.environ.get("NETEASE_METADATA_KEY_HEX")
    if not key or marker not in comment:
        return None
    try:
        payload = base64.b64decode(comment.partition(marker)[2].strip(), validate=True)
        raw = _comment_payload(payload, bytes.fromhex(key))
        return str(json.loads(raw.removeprefix(b"music:"))["musicId"])
    except (ImportError, OSError, TypeError, ValueError, KeyError):
        return None


def _tags(raw: Any) -> dict[str, str]:
    tags = {}
    for key, value in (raw or {}).items():
        key = key.casefold()
        if key.startswith(("apic", "covr", "metadata_block_picture", "coverart", "geob:")):
            continue
        if key.startswith(("uslt:", "comm:")):
            key = key.split(":")[0]
        elif key.startswith(("txxx:", "----:")):
            key = key.rsplit(":", 1)[-1]
        elif key == "ufid:http://musicbrainz.org":
            key, value = "musicbrainz_trackid", getattr(value, "data", value)
        key = re.sub(r"[\s_-]", "", key)
        value = getattr(value, "text", value)
        if isinstance(value, (list, tuple)):
            value = next((item for item in value if item), None)
        if isinstance(value, bytes):
            value = decode_text_bytes(value)
        if value is not None and str(value).strip():
            tags.setdefault(key, str(value).strip())
    return tags


def _probe(path: Path) -> tuple[int, dict[str, str]]:
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", str(path)],
            capture_output=True, timeout=20, check=True,
        )
        data = json.loads(result.stdout)["format"]
        return max(0, round(float(data.get("duration") or 0) * 1000)), _tags(data.get("tags"))
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, OverflowError):
        return 0, {}


def _names(stem: str, title: str, artist: str) -> tuple[str, str]:
    left, sep, right = stem.partition(" - ")
    if not sep:
        return title or stem, artist
    left, right = left.strip(), right.strip()
    if ((title and title.casefold() == left.casefold())
            or (artist and artist.casefold() == right.casefold())
            or re.search(r"[\[(（](?:live|remix|feat\.?|ver\.)", left, re.I)):
        left, right = right, left
    return title or right or stem, artist or left


def read_metadata(path: Path) -> tuple[dict[str, Any], str]:
    tags = {}
    duration = 0
    try:
        audio = mutagen.File(path)
        if audio is not None:
            tags = _tags(audio.tags)
            duration = round(float(audio.info.length) * 1000)
    except (mutagen.MutagenError, OSError, ValueError, TypeError, AttributeError, OverflowError):
        pass
    if duration <= 0:
        duration, fallback = _probe(path)
        tags = fallback | tags

    def get(*keys: str) -> str | None:
        return next((tags[k] for k in keys if k in tags), None)

    title, artist = _names(path.stem, get("title", "tit2", "©nam") or "",
                          get("artist", "tpe1", "©art", "albumartist", "tpe2", "aart") or "")
    fields = dict(
        title=title, artist=artist, album=get("album", "talb", "©alb") or "",
        duration_ms=duration, isrc=get("isrc", "tsrc"),
        musicbrainz_track_id=get("musicbrainztrackid", "musicbrainzrecordingid"),
        ncm_id=get("ncmid", "ncmmusicid", "neteaseid") or _netease_id(get("comment", "comm", "©cmt") or ""),
        spotify_id=get("spotifyid", "spotifytrackid"),
        apple_music_id=get("applemusicid", "cnid"), qq_id=get("qqid", "qqmusicid"),
    )
    return fields, get("lyrics", "unsyncedlyrics", "uslt", "©lyr") or ""
