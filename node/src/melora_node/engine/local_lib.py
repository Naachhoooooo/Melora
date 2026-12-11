"""Priority-0 local music library scanner & archive mirror (FLAC/WAV/ALAC/M4A/MP3)."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import threading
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
_INVALID_FS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class LocalTrackEntry:
    path: Path
    spotify_uri: str | None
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


def _read_mp4_freeform(mp4_tags: Any, key: str) -> str:
    if not mp4_tags:
        return ""
    atom = mp4_tags.get(key)
    if not atom:
        return ""
    first = atom[0]
    return (
        bytes(first).decode("utf-8", errors="ignore").strip()
        if isinstance(first, (bytes, bytearray))
        else str(first).strip()
    )


def _sanitize_filename_part(raw: str, fallback: str, max_len: int = 75) -> str:
    cleaned = _INVALID_FS_RE.sub("", raw or "").strip(" .")
    cleaned = _WHITESPACE_RE.sub(" ", cleaned)
    if not cleaned:
        cleaned = fallback
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" .")
    return cleaned or fallback


def archive_filename(track: CsvTrack, *, disambiguate: str | None = None) -> str:
    """Build a clean '<Primary Artist> - <Title>.m4a' archive filename."""
    primary_artist = _SPLIT_ARTIST_RE.split(track.artists or "")[0].strip()
    artist_part = _sanitize_filename_part(primary_artist, "Unknown Artist", max_len=60)
    clean_title = normalize_title(track.title or "") or (track.title or "")
    title_part = _sanitize_filename_part(clean_title, "Unknown Track", max_len=85)
    stem = f"{artist_part} - {title_part}"
    if disambiguate:
        tag = _sanitize_filename_part(disambiguate, "alt", max_len=16)
        stem = f"{stem} [{tag}]"
    return f"{stem}.m4a"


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
    spotify_uri = _read_tag_str(mf.tags, "spotify_uri")
    isrc_raw = _read_tag_str(mf.tags, "isrc", "tsrc")

    if suffix == ".m4a":
        try:
            mp4 = MP4(str(path))
            if getattr(mp4.info, "codec", "") == "alac":
                is_lossless = True
            if not isrc_raw:
                isrc_raw = _read_mp4_freeform(mp4.tags, "----:com.apple.iTunes:ISRC")
            if not spotify_uri:
                spotify_uri = _read_mp4_freeform(mp4.tags, "----:com.apple.iTunes:SPOTIFY_URI")
        except Exception:
            pass

    title_raw = _read_tag_str(mf.tags, "title", "\xa9nam") or path.stem
    artist_raw = _read_tag_str(mf.tags, "artist", "albumartist", "\xa9ART")

    return LocalTrackEntry(
        path=path,
        spotify_uri=spotify_uri or None,
        isrc=isrc_raw.upper() if isrc_raw else None,
        title_folded=_fold_text(normalize_title(title_raw)),
        artists_folded=_fold_text(artist_raw),
        duration_sec=dur,
        is_lossless=is_lossless,
    )


class LocalLibraryIndex:
    """Thread-safe local audio index supporting Priority-0 reads and clean archive writes."""

    def __init__(self, entries: list[LocalTrackEntry]) -> None:
        self._lock = threading.Lock()
        self.entries = list(entries)
        self._by_uri: dict[str, list[LocalTrackEntry]] = {}
        self._by_isrc: dict[str, list[LocalTrackEntry]] = {}
        for entry in entries:
            self._index_entry_unlocked(entry)

    def _index_entry_unlocked(self, entry: LocalTrackEntry) -> None:
        if entry.spotify_uri:
            self._by_uri.setdefault(entry.spotify_uri, []).append(entry)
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
                if fname.endswith(".tmp"):
                    continue
                p = Path(root) / fname
                entry = _inspect_audio_file(p)
                if entry is not None:
                    entries.append(entry)
        return cls(entries)

    def find(self, track: CsvTrack) -> LocalTrackEntry | None:
        with self._lock:
            if not self.entries:
                return None
            target_sec = max(1, round(track.duration_ms / 1000))

            # Tier 0: Exact embedded Spotify URI match (lossless preferred)
            if track.spotify_uri:
                uri_hits = [e for e in self._by_uri.get(track.spotify_uri, []) if e.path.exists()]
                if uri_hits:
                    uri_hits.sort(key=lambda e: e.is_lossless, reverse=True)
                    return uri_hits[0]

            # Tier A: Exact ISRC tag match within duration tolerance (lossless preferred)
            if track.isrc:
                hits = [
                    e
                    for e in self._by_isrc.get(track.isrc.strip().upper(), [])
                    if e.path.exists()
                    and (e.duration_sec is None or abs(e.duration_sec - target_sec) <= 8)
                ]
                if hits:
                    hits.sort(
                        key=lambda e: (
                            e.is_lossless,
                            -(abs(e.duration_sec - target_sec) if e.duration_sec else 0),
                        ),
                        reverse=True,
                    )
                    return hits[0]

            entries_snapshot = list(self.entries)

        # Tier B: Strict title + artist + duration match against local metadata
        sp_title = _fold_text(normalize_title(track.title))
        sp_artists = [_fold_text(a) for a in _SPLIT_ARTIST_RE.split(track.artists) if _fold_text(a)]
        sp_primary = sp_artists[0] if sp_artists else _fold_text(track.artists)
        if not sp_title:
            return None

        best: tuple[tuple[int, float], LocalTrackEntry] | None = None
        for entry in entries_snapshot:
            if not entry.path.exists():
                continue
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
                    max(
                        (fuzz.token_set_ratio(a, entry.artists_folded) for a in sp_artists),
                        default=0.0,
                    ),
                )
                if artist_sim < 75.0:
                    continue
            else:
                artist_sim = 80.0
            key = (1 if entry.is_lossless else 0, 0.6 * title_sim + 0.4 * artist_sim)
            if best is None or key > best[0]:
                best = (key, entry)

        return best[1] if best else None

    def archive_file(
        self,
        root_dir: str | Path,
        track: CsvTrack,
        *,
        src_path: Path | None = None,
        raw_bytes: bytes | None = None,
        overwrite: bool = False,
    ) -> Path | None:
        """Persist a clean high-quality .m4a copy into root_dir without clobbering lossless masters."""
        if src_path is None and raw_bytes is None:
            return None
        base = Path(root_dir).expanduser()
        base.mkdir(parents=True, exist_ok=True)

        existing = self.find(track)
        if existing is not None:
            if existing.is_lossless:
                return existing.path
            if not overwrite:
                return existing.path
            dest = existing.path
        else:
            dest = base / archive_filename(track)
            if dest.exists():
                inspected = _inspect_audio_file(dest)
                same_track = bool(
                    inspected
                    and (
                        (inspected.spotify_uri and inspected.spotify_uri == track.spotify_uri)
                        or (track.isrc and inspected.isrc == track.isrc.strip().upper())
                    )
                )
                if same_track:
                    if inspected and inspected.is_lossless:
                        return dest
                    if not overwrite:
                        return dest
                else:
                    suffix_tag = track.isrc or hashlib.sha1(track.spotify_uri.encode("utf-8")).hexdigest()[:8]
                    dest = base / archive_filename(track, disambiguate=suffix_tag)

        tmp_path = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            if src_path is not None:
                shutil.copy2(src_path, tmp_path)
            elif raw_bytes is not None:
                tmp_path.write_bytes(raw_bytes)
            tmp_path.replace(dest)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

        entry = _inspect_audio_file(dest) or LocalTrackEntry(
            path=dest,
            spotify_uri=track.spotify_uri or None,
            isrc=track.isrc.upper() if track.isrc else None,
            title_folded=_fold_text(normalize_title(track.title)),
            artists_folded=_fold_text(track.artists),
            duration_sec=max(1, round(track.duration_ms / 1000)),
            is_lossless=False,
        )
        with self._lock:
            self.entries = [e for e in self.entries if e.path != dest]
            self.entries.append(entry)
            self._index_entry_unlocked(entry)
        return dest
