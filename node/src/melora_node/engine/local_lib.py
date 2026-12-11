"""Priority-0 local music library scanner (FLAC/WAV/ALAC/M4A/MP3) with ISRC + fuzzy fallback."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mutagen import File as MutagenFile
from mutagen.mp4 import MP4
from rapidfuzz import fuzz

from .matcher import _fold_text, normalize_title
from .parser import CsvTrack

AUDIO_EXTENSIONS = {
    ".flac",
    ".wav",
    ".aiff",
    ".aif",
    ".alac",
    ".m4a",
    ".aac",
    ".mp3",
    ".opus",
    ".ogg",
}
LOSSLESS_EXTENSIONS = {".flac", ".wav", ".aiff", ".aif", ".alac"}
_SPLIT_ARTIST_RE = re.compile(r"[,;]")


@dataclass(frozen=True)
class LocalTrackEntry:
    path: Path
    isrc: str | None
    title_folded: str
    artists_folded: str
    duration_sec: int | None
    is_lossless: bool


def _read_tag_str(tags: Any, *keys: str) -> str:
    if not tags:
        return ""
    for k in keys:
        val = tags.get(k)
        if isinstance(val, (list, tuple)) and val:
            first = val[0]
            txt = first.decode("utf-8", errors="ignore") if isinstance(first, bytes) else str(first)
            if txt.strip():
                return txt.strip()
        elif isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _inspect_audio_file(path: Path) -> LocalTrackEntry | None:
    suffix = path.suffix.lower()
    if suffix not in AUDIO_EXTENSIONS:
        return None
    try:
        mf = MutagenFile(str(path), easy=True)
    except Exception:
        return None
    if mf is None:
        return None

    dur: int | None = None
    if getattr(mf, "info", None) and getattr(mf.info, "length", None):
        dur = max(1, round(float(mf.info.length)))

    is_lossless = suffix in LOSSLESS_EXTENSIONS
    if suffix == ".m4a":
        try:
            mp4 = MP4(str(path))
            if getattr(mp4.info, "codec", "") == "alac":
                is_lossless = True
        except Exception:
            pass

    title_raw = _read_tag_str(mf.tags, "title", "\xa9nam") or path.stem
    artist_raw = _read_tag_str(mf.tags, "artist", "albumartist", "\xa9ART")
    isrc_raw = _read_tag_str(mf.tags, "isrc", "tsrc", "----:com.apple.iTunes:ISRC")
    if not isrc_raw and suffix == ".m4a":
        try:
            mp4_raw = MP4(str(path))
            atom = mp4_raw.tags.get("----:com.apple.iTunes:ISRC") if mp4_raw.tags else None
            if atom:
                first = atom[0]
                isrc_raw = (
                    bytes(first).decode("utf-8", errors="ignore").strip()
                    if isinstance(first, (bytes, bytearray))
                    else str(first).strip()
                )
        except Exception:
            pass

    return LocalTrackEntry(
        path=path,
        isrc=isrc_raw.upper() if isrc_raw else None,
        title_folded=_fold_text(normalize_title(title_raw)),
        artists_folded=_fold_text(artist_raw),
        duration_sec=dur,
        is_lossless=is_lossless,
    )


class LocalLibraryIndex:
    """In-memory index of local audio files prioritizing verified ISRC & lossless masters."""

    def __init__(self, entries: list[LocalTrackEntry]) -> None:
        self.entries = entries
        self._by_isrc: dict[str, list[LocalTrackEntry]] = {}
        for entry in entries:
            if entry.isrc:
                self._by_isrc.setdefault(entry.isrc, []).append(entry)

    @classmethod
    def scan(cls, root_dir: str | Path | None) -> LocalLibraryIndex:
        if not root_dir:
            return cls([])
        base = Path(root_dir).expanduser()
        if not base.is_dir():
            return cls([])
        entries: list[LocalTrackEntry] = []
        for root, _, files in os.walk(base):
            for fname in files:
                p = Path(root) / fname
                entry = _inspect_audio_file(p)
                if entry is not None:
                    entries.append(entry)
        return cls(entries)

    def find(self, track: CsvTrack) -> LocalTrackEntry | None:
        if not self.entries:
            return None
        target_sec = max(1, round(track.duration_ms / 1000))

        # Tier A: Exact ISRC tag match within duration tolerance (lossless preferred)
        if track.isrc:
            hits = self._by_isrc.get(track.isrc.strip().upper(), [])
            valid_hits = [
                e
                for e in hits
                if e.duration_sec is None or abs(e.duration_sec - target_sec) <= 8
            ]
            if valid_hits:
                valid_hits.sort(
                    key=lambda e: (
                        e.is_lossless,
                        -(abs(e.duration_sec - target_sec) if e.duration_sec else 0),
                    ),
                    reverse=True,
                )
                return valid_hits[0]

        # Tier B: Strict title + artist + duration match against local metadata
        sp_title = _fold_text(normalize_title(track.title))
        sp_artists = [_fold_text(a) for a in _SPLIT_ARTIST_RE.split(track.artists) if _fold_text(a)]
        sp_primary = sp_artists[0] if sp_artists else _fold_text(track.artists)
        if not sp_title:
            return None

        best: tuple[tuple[int, float], LocalTrackEntry] | None = None
        for entry in self.entries:
            if entry.duration_sec is None or abs(entry.duration_sec - target_sec) > 6:
                continue
            title_sim = max(
                fuzz.ratio(sp_title, entry.title_folded),
                fuzz.token_sort_ratio(sp_title, entry.title_folded),
            )
            if title_sim < 88.0:
                continue
            if sp_primary and entry.artists_folded:
                artist_sim = max(
                    fuzz.token_set_ratio(sp_primary, entry.artists_folded),
                    max((fuzz.token_set_ratio(a, entry.artists_folded) for a in sp_artists), default=0.0),
                )
                if artist_sim < 75.0:
                    continue
            else:
                artist_sim = 80.0
            key = (1 if entry.is_lossless else 0, 0.6 * title_sim + 0.4 * artist_sim)
            if best is None or key > best[0]:
                best = (key, entry)

        return best[1] if best else None
