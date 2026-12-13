"""Priority-0 local music library scanner & crash-safe archive mirror (FLAC/WAV/ALAC/M4A/MP3)."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mutagen import File as MutagenFile
from mutagen.mp4 import MP4
from rapidfuzz import fuzz

from .matcher import (
    _ALT_VERSION_RE,
    _extract_qualifiers,
    _fold_text,
    _has_disallowed_keyword,
    normalize_title,
)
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
_WINDOWS_RESERVED_RE = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$", re.IGNORECASE)
MAX_SAFE_PATH_CHARS = 240


@dataclass(frozen=True)
class LocalTrackEntry:
    path: Path
    spotify_uri: str | None
    isrc: str | None
    title_raw: str
    title_folded: str
    artists_folded: str
    duration_sec: int | None
    is_lossless: bool
    mtime_ns: int = 0
    file_size: int = 0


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
    if not cleaned:
        cleaned = fallback
    if _WINDOWS_RESERVED_RE.match(cleaned):
        cleaned = f"{cleaned}_"
    return cleaned


def archive_filename(
    track: CsvTrack,
    *,
    disambiguate: str | None = None,
    max_stem_len: int = 150,
) -> str:
    """Build a clean, OS-safe '<Primary Artist> - <Title>.m4a' archive filename."""
    primary_artist = _SPLIT_ARTIST_RE.split(track.artists or "")[0].strip()
    artist_part = _sanitize_filename_part(primary_artist, "Unknown Artist", max_len=60)
    clean_title = normalize_title(track.title or "") or (track.title or "")
    title_part = _sanitize_filename_part(clean_title, "Unknown Track", max_len=85)
    suffix_tag = ""
    if disambiguate:
        tag = _sanitize_filename_part(disambiguate, "alt", max_len=16)
        suffix_tag = f" [{tag}]"

    stem = f"{artist_part} - {title_part}{suffix_tag}"
    if len(stem) > max_stem_len:
        avail_title = max(12, max_stem_len - len(artist_part) - len(suffix_tag) - 3)
        if len(title_part) > avail_title:
            title_part = title_part[:avail_title].rstrip(" .") or "Track"
        stem = f"{artist_part} - {title_part}{suffix_tag}"
        if len(stem) > max_stem_len:
            avail_artist = max(8, max_stem_len - len(title_part) - len(suffix_tag) - 3)
            artist_part = artist_part[:avail_artist].rstrip(" .") or "Artist"
            stem = f"{artist_part} - {title_part}{suffix_tag}"
    return f"{stem}.m4a"


def _inspect_audio_file(path: Path, stat_res: os.stat_result | None = None) -> LocalTrackEntry | None:
    suffix = path.suffix.lower()
    if suffix not in AUDIO_EXTENSIONS:
        return None
    try:
        st = stat_res or path.stat()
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

    title_raw = _read_tag_str(mf.tags, "title", "\xa9nam")
    artist_raw = _read_tag_str(mf.tags, "artist", "albumartist", "\xa9ART")

    if not title_raw and not artist_raw and " - " in path.stem:
        left, right = path.stem.split(" - ", 1)
        artist_raw, title_raw = left.strip(), right.strip()
    elif not title_raw:
        title_raw = path.stem

    isrc_clean = re.sub(r"[\s-]+", "", isrc_raw).upper() if isrc_raw else None
    return LocalTrackEntry(
        path=path,
        spotify_uri=spotify_uri or None,
        isrc=isrc_clean or None,
        title_raw=title_raw,
        title_folded=_fold_text(normalize_title(title_raw)),
        artists_folded=_fold_text(artist_raw),
        duration_sec=dur,
        is_lossless=is_lossless,
        mtime_ns=st.st_mtime_ns,
        file_size=st.st_size,
    )


def _fsync_file(path: Path) -> None:
    try:
        with path.open("rb") as fh:
            os.fsync(fh.fileno())
    except OSError:
        pass


class LocalLibraryIndex:
    """Thread-safe local audio index supporting incremental scans, Priority-0 reads, and crash-safe archive writes."""

    def __init__(self, entries: list[LocalTrackEntry]) -> None:
        self._lock = threading.Lock()
        self.entries: list[LocalTrackEntry] = []
        self._by_path: dict[Path, LocalTrackEntry] = {}
        self._by_uri: dict[str, list[LocalTrackEntry]] = {}
        self._by_isrc: dict[str, list[LocalTrackEntry]] = {}
        self._inflight_dests: set[Path] = set()
        for entry in entries:
            self._upsert_entry_unlocked(entry)

    def _upsert_entry_unlocked(self, entry: LocalTrackEntry) -> None:
        old = self._by_path.get(entry.path)
        if old is not None:
            self.entries = [e for e in self.entries if e.path != entry.path]
            if old.spotify_uri and old.spotify_uri in self._by_uri:
                self._by_uri[old.spotify_uri] = [
                    e for e in self._by_uri[old.spotify_uri] if e.path != entry.path
                ]
                if not self._by_uri[old.spotify_uri]:
                    del self._by_uri[old.spotify_uri]
            if old.isrc and old.isrc in self._by_isrc:
                self._by_isrc[old.isrc] = [
                    e for e in self._by_isrc[old.isrc] if e.path != entry.path
                ]
                if not self._by_isrc[old.isrc]:
                    del self._by_isrc[old.isrc]
        self._by_path[entry.path] = entry
        self.entries.append(entry)
        if entry.spotify_uri:
            self._by_uri.setdefault(entry.spotify_uri, []).append(entry)
        if entry.isrc:
            self._by_isrc.setdefault(entry.isrc, []).append(entry)

    @classmethod
    def scan(
        cls,
        root_dir: str | Path | None,
        *,
        previous: LocalLibraryIndex | None = None,
    ) -> LocalLibraryIndex:
        if not root_dir:
            return cls([])
        base = Path(root_dir).expanduser()
        if not base.is_dir():
            return cls([])

        prev_by_path: dict[Path, LocalTrackEntry] = {}
        if previous is not None:
            with previous._lock:
                prev_by_path = dict(previous._by_path)

        entries: list[LocalTrackEntry] = []
        to_inspect: list[tuple[Path, os.stat_result]] = []
        for root, _, files in os.walk(base):
            for fname in files:
                if fname.endswith(".tmp"):
                    continue
                p = Path(root) / fname
                if p.suffix.lower() not in AUDIO_EXTENSIONS:
                    continue
                try:
                    st = p.stat()
                except OSError:
                    continue
                cached = prev_by_path.get(p)
                if (
                    cached is not None
                    and cached.mtime_ns == st.st_mtime_ns
                    and cached.file_size == st.st_size
                ):
                    entries.append(cached)
                    continue
                to_inspect.append((p, st))

        if len(to_inspect) == 1:
            p, st = to_inspect[0]
            entry = _inspect_audio_file(p, stat_res=st)
            if entry is not None:
                entries.append(entry)
        elif len(to_inspect) > 1:
            workers = min(8, os.cpu_count() or 4, len(to_inspect))
            with ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix="melora-scan"
            ) as pool:
                for entry in pool.map(
                    lambda item: _inspect_audio_file(item[0], stat_res=item[1]),
                    to_inspect,
                ):
                    if entry is not None:
                        entries.append(entry)

        return cls(entries)

    @staticmethod
    def _matches_dir(entry_path: Path, resolved_dir: Path | None) -> bool:
        if resolved_dir is None:
            return True
        try:
            return entry_path.parent.resolve() == resolved_dir
        except OSError:
            return entry_path.parent == resolved_dir

    def find(self, track: CsvTrack, *, in_dir: Path | None = None) -> LocalTrackEntry | None:
        resolved_dir: Path | None = None
        if in_dir is not None:
            try:
                resolved_dir = in_dir.resolve()
            except OSError:
                resolved_dir = in_dir

        with self._lock:
            if not self.entries:
                return None
            target_sec = max(1, round(track.duration_ms / 1000))
            isrc_tol = max(4, min(8, round(target_sec * 0.04)))
            fuzzy_tol = max(4, min(7, round(target_sec * 0.04)))

            if track.spotify_uri:
                uri_hits = [
                    e
                    for e in self._by_uri.get(track.spotify_uri, [])
                    if self._matches_dir(e.path, resolved_dir) and e.path.exists()
                ]
                if uri_hits:
                    uri_hits.sort(key=lambda e: e.is_lossless, reverse=True)
                    return uri_hits[0]

            if track.isrc:
                clean_isrc = re.sub(r"[\s-]+", "", track.isrc).upper()
                hits = [
                    e
                    for e in self._by_isrc.get(clean_isrc, [])
                    if self._matches_dir(e.path, resolved_dir)
                    and e.path.exists()
                    and (e.duration_sec is None or abs(e.duration_sec - target_sec) <= isrc_tol)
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

            entries_snapshot = [
                e for e in self.entries if self._matches_dir(e.path, resolved_dir)
            ]

        sp_title = _fold_text(normalize_title(track.title))
        sp_artists = [_fold_text(a) for a in _SPLIT_ARTIST_RE.split(track.artists) if _fold_text(a)]
        sp_primary = sp_artists[0] if sp_artists else _fold_text(track.artists)
        if not sp_title:
            return None

        allowed_ref = f"{track.title} {track.album}".lower()
        allowed_paren_ref = f"{_extract_qualifiers(track.title)} {_extract_qualifiers(track.album)}".strip()

        best: tuple[tuple[int, float], LocalTrackEntry] | None = None
        for entry in entries_snapshot:
            if not entry.path.exists():
                continue
            if entry.duration_sec is None:
                continue
            delta = abs(entry.duration_sec - target_sec)
            if delta > fuzzy_tol:
                continue
            if _has_disallowed_keyword(
                _ALT_VERSION_RE,
                entry.title_raw,
                allowed_ref,
                allowed_paren_ref=allowed_paren_ref,
            ):
                continue

            title_sim = max(
                fuzz.ratio(sp_title, entry.title_folded),
                fuzz.token_sort_ratio(sp_title, entry.title_folded),
            )
            if sp_primary and entry.artists_folded:
                if title_sim < 88.0:
                    continue
                artist_sim = max(
                    fuzz.token_sort_ratio(sp_primary, entry.artists_folded),
                    max(
                        (
                            max(
                                fuzz.ratio(a, entry.artists_folded),
                                fuzz.token_set_ratio(a, entry.artists_folded)
                                if len(a.split()) >= 2 or len(a) >= 6
                                else fuzz.ratio(a, entry.artists_folded),
                            )
                            for a in sp_artists
                        ),
                        default=0.0,
                    ),
                )
                if artist_sim < 75.0:
                    continue
            else:
                if title_sim < 94.0 or delta > 3:
                    continue
                artist_sim = 80.0

            key = (1 if entry.is_lossless else 0, 0.6 * title_sim + 0.4 * artist_sim)
            if best is None or key > best[0]:
                best = (key, entry)

        return best[1] if best else None

    def _resolve_target_dir(
        self,
        base: Path,
        track: CsvTrack,
        layout: str,
        *,
        playlist_name: str | None = None,
    ) -> Path:
        if layout == "playlist":
            pl_dir = _sanitize_filename_part(playlist_name or "Unsorted", "Unsorted", max_len=64)
            return base / pl_dir
        if layout == "artist":
            primary_artist = _SPLIT_ARTIST_RE.split(track.artists or "")[0].strip()
            return base / _sanitize_filename_part(primary_artist, "Unknown Artist", max_len=60)
        if layout == "artist_album":
            primary_artist = _SPLIT_ARTIST_RE.split(track.artists or "")[0].strip()
            a_dir = _sanitize_filename_part(primary_artist, "Unknown Artist", max_len=50)
            alb_dir = _sanitize_filename_part(track.album or "Singles", "Singles", max_len=60)
            return base / a_dir / alb_dir
        return base

    def resolve_target_dir(
        self,
        root_dir: str | Path,
        track: CsvTrack,
        layout: str = "flat",
        *,
        playlist_name: str | None = None,
    ) -> Path:
        return self._resolve_target_dir(
            Path(root_dir).expanduser(), track, layout, playlist_name=playlist_name
        )

    def archive_file(
        self,
        root_dir: str | Path,
        track: CsvTrack,
        *,
        src_path: Path | None = None,
        raw_bytes: bytes | None = None,
        overwrite: bool = False,
        layout: str = "flat",
        playlist_name: str | None = None,
    ) -> Path | None:
        """Persist a clean high-quality .m4a copy into root_dir atomically without clobbering lossless masters."""
        if src_path is None and raw_bytes is None:
            return None
        base = Path(root_dir).expanduser()
        target_dir = self._resolve_target_dir(base, track, layout, playlist_name=playlist_name)
        target_dir.mkdir(parents=True, exist_ok=True)

        existing = self.find(track, in_dir=target_dir if layout == "playlist" else None)

        reserved_dest: Path | None = None
        try:
            with self._lock:
                if existing is not None:
                    if existing.is_lossless or not overwrite:
                        return existing.path
                    dest = existing.path
                else:
                    max_stem = max(32, MAX_SAFE_PATH_CHARS - len(str(target_dir)) - 12)
                    dest = target_dir / archive_filename(track, max_stem_len=max_stem)
                    if dest.exists() or dest in self._inflight_dests:
                        inspected = _inspect_audio_file(dest) if dest.exists() else None
                        same_track = bool(
                            inspected
                            and (
                                (inspected.spotify_uri and inspected.spotify_uri == track.spotify_uri)
                                or (
                                    track.isrc
                                    and inspected.isrc == re.sub(r"[\s-]+", "", track.isrc).upper()
                                )
                            )
                        )
                        if same_track:
                            if (inspected and inspected.is_lossless) or not overwrite:
                                return dest
                        else:
                            suffix_tag = (
                                track.isrc
                                or hashlib.sha1(track.spotify_uri.encode("utf-8")).hexdigest()[:8]
                            )
                            dest = target_dir / archive_filename(
                                track, disambiguate=suffix_tag, max_stem_len=max_stem
                            )
                self._inflight_dests.add(dest)
                reserved_dest = dest

            tmp_path = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                if src_path is not None:
                    shutil.copy2(src_path, tmp_path)
                elif raw_bytes is not None:
                    tmp_path.write_bytes(raw_bytes)
                _fsync_file(tmp_path)
                tmp_path.replace(dest)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise

            entry = _inspect_audio_file(dest) or LocalTrackEntry(
                path=dest,
                spotify_uri=track.spotify_uri or None,
                isrc=re.sub(r"[\s-]+", "", track.isrc).upper() if track.isrc else None,
                title_raw=track.title,
                title_folded=_fold_text(normalize_title(track.title)),
                artists_folded=_fold_text(track.artists),
                duration_sec=max(1, round(track.duration_ms / 1000)),
                is_lossless=False,
            )
            with self._lock:
                self._upsert_entry_unlocked(entry)
            return dest
        finally:
            if reserved_dest is not None:
                with self._lock:
                    self._inflight_dests.discard(reserved_dest)
