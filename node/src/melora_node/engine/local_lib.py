"""Priority-0 local music library scanner, quality comparator, & crash-safe archive/playlist mirror."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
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

MELORA_MANIFEST_FILE = "melora.json"
CACHE_DIR_NAME = ".cache"
HQ_LOSSY_KBPS = 240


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
    bitrate_kbps: int = 0
    artists_raw: str = ""
    album_raw: str = ""
    codec: str = ""
    bits_per_sample: int = 0
    sample_rate: int = 0

    @property
    def quality_tier(self) -> int:
        """3 = Lossless (FLAC/WAV/ALAC/AIFF), 2 = High-bitrate lossy (>=240k), 1 = Standard lossy."""
        if self.is_lossless:
            return 3
        if self.bitrate_kbps >= HQ_LOSSY_KBPS:
            return 2
        return 1


def estimate_cached_quality(cached: dict[str, Any], duration_ms: int) -> tuple[int, int]:
    """Estimate (quality_tier, approx_kbps) for a D1 cached #backend track."""
    size_bytes = int(cached.get("file_size_bytes") or 0)
    dur_sec = max(1, round((duration_ms or int(cached.get("duration_ms") or 0)) / 1000))
    if size_bytes <= 0:
        return (1, 128)
    # Subtract ~220 KB embedded HD cover + MP4 atom overhead on full-size tracks
    audio_bytes = max(size_bytes // 2, size_bytes - (220 * 1024 if size_bytes > 500 * 1024 else 0))
    kbps = max(64, round((audio_bytes * 8) / (dur_sec * 1000)))
    src = str(cached.get("match_source") or "").lower()
    if src in ("local", "lossless", "mirror", "account") and kbps >= 450:
        return (3, kbps)
    if kbps >= 220:
        return (2, kbps)
    return (1, kbps)


def is_higher_quality_than_cached(
    local_entry: LocalTrackEntry,
    cached: dict[str, Any],
    duration_ms: int,
) -> bool:
    """Return True strictly when `local_entry` is meaningfully higher quality than the cached #backend file."""
    cached_tier, cached_kbps = estimate_cached_quality(cached, duration_ms)
    if local_entry.quality_tier > cached_tier:
        return True
    if (
        local_entry.quality_tier == cached_tier
        and not local_entry.is_lossless
        and local_entry.bitrate_kbps >= cached_kbps + 48
    ):
        return True
    return False


def is_higher_quality_entry(
    candidate: LocalTrackEntry | None,
    existing: LocalTrackEntry | None,
) -> bool:
    """Return True strictly when `candidate` is higher audio quality than `existing` (never downgrades)."""
    if candidate is None or existing is None:
        return False
    if candidate.quality_tier > existing.quality_tier:
        return True
    if (
        candidate.quality_tier == existing.quality_tier
        and not existing.is_lossless
        and candidate.bitrate_kbps >= existing.bitrate_kbps + 48
    ):
        return True
    return False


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
    ext: str = ".m4a",
) -> str:
    """Build a clean, OS-safe '<Primary Artist> - <Title>.<ext>' archive filename."""
    clean_ext = ext if ext.startswith(".") else f".{ext}"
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
    return f"{stem}{clean_ext.lower()}"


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
    bitrate_kbps = 0
    bits_per_sample = 0
    sample_rate = 0
    codec = suffix.lstrip(".").upper()
    if getattr(mf, "info", None):
        if getattr(mf.info, "length", None):
            dur = max(1, round(float(mf.info.length)))
        raw_br = getattr(mf.info, "bitrate", None)
        if raw_br:
            bitrate_kbps = max(0, round(float(raw_br) / 1000.0))
        bits_per_sample = int(getattr(mf.info, "bits_per_sample", 0) or 0)
        sample_rate = int(getattr(mf.info, "sample_rate", 0) or 0)

    is_lossless = suffix in LOSSLESS_EXTENSIONS
    spotify_uri = _read_tag_str(mf.tags, "spotify_uri")
    isrc_raw = _read_tag_str(mf.tags, "isrc", "tsrc")

    if suffix == ".m4a":
        try:
            mp4 = MP4(str(path))
            if getattr(mp4.info, "codec", "") == "alac":
                is_lossless = True
                codec = "ALAC"
            else:
                codec = "AAC"
            if not bitrate_kbps and getattr(mp4.info, "bitrate", None):
                bitrate_kbps = max(0, round(float(mp4.info.bitrate) / 1000.0))
            if not bits_per_sample:
                bits_per_sample = int(getattr(mp4.info, "bits_per_sample", 0) or 0)
            if not sample_rate:
                sample_rate = int(getattr(mp4.info, "sample_rate", 0) or 0)
            if not isrc_raw:
                isrc_raw = _read_mp4_freeform(mp4.tags, "----:com.apple.iTunes:ISRC")
            if not spotify_uri:
                spotify_uri = _read_mp4_freeform(mp4.tags, "----:com.apple.iTunes:SPOTIFY_URI")
        except Exception:
            pass
    if is_lossless and bitrate_kbps < 500:
        bitrate_kbps = 900

    title_raw = _read_tag_str(mf.tags, "title", "\xa9nam")
    artist_raw = _read_tag_str(mf.tags, "artist", "albumartist", "\xa9ART")
    album_raw = _read_tag_str(mf.tags, "album", "\xa9alb")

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
        bitrate_kbps=bitrate_kbps,
        artists_raw=artist_raw,
        album_raw=album_raw,
        codec=codec,
        bits_per_sample=bits_per_sample,
        sample_rate=sample_rate,
    )


def _fsync_file(path: Path) -> None:
    try:
        with path.open("rb") as fh:
            os.fsync(fh.fileno())
    except OSError:
        pass


class LocalLibraryIndex:
    """Thread-safe local audio index supporting parallel incremental scans, Priority-0 reads, and crash-safe archive writes."""

    def __init__(self, entries: list[LocalTrackEntry]) -> None:
        self._lock = threading.Lock()
        self.entries: list[LocalTrackEntry] = []
        self._by_path: dict[Path, LocalTrackEntry] = {}
        self._by_uri: dict[str, list[LocalTrackEntry]] = {}
        self._by_isrc: dict[str, list[LocalTrackEntry]] = {}
        self._by_duration: dict[int, list[LocalTrackEntry]] = {}
        self._inflight_dests: set[Path] = set()
        self.newest_mtime_ns: int = 0
        for entry in entries:
            self._upsert_entry_unlocked(entry)

    @property
    def newest_mtime_sec(self) -> int:
        return int(self.newest_mtime_ns // 1_000_000_000) if self.newest_mtime_ns else 0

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
            if old.duration_sec is not None and old.duration_sec in self._by_duration:
                self._by_duration[old.duration_sec] = [
                    e for e in self._by_duration[old.duration_sec] if e.path != entry.path
                ]
                if not self._by_duration[old.duration_sec]:
                    del self._by_duration[old.duration_sec]
        self._by_path[entry.path] = entry
        self.entries.append(entry)
        if entry.spotify_uri:
            self._by_uri.setdefault(entry.spotify_uri, []).append(entry)
        if entry.isrc:
            self._by_isrc.setdefault(entry.isrc, []).append(entry)
        if entry.duration_sec is not None:
            self._by_duration.setdefault(entry.duration_sec, []).append(entry)
        if entry.mtime_ns > self.newest_mtime_ns:
            self.newest_mtime_ns = entry.mtime_ns

    @classmethod
    def scan(
        cls,
        root_dir: str | Path | None,
        *,
        extra_dirs: list[str | Path] | None = None,
        previous: LocalLibraryIndex | None = None,
    ) -> LocalLibraryIndex:
        roots: list[tuple[Path, bool]] = []
        seen_roots: set[Path] = set()
        if root_dir:
            base = Path(root_dir).expanduser()
            if base.is_dir():
                resolved_base = base.resolve()
                seen_roots.add(resolved_base)
                roots.append((base, False))
        for raw_extra in extra_dirs or ():
            if not raw_extra:
                continue
            extra = Path(raw_extra).expanduser()
            if extra.is_dir():
                resolved_extra = extra.resolve()
                if resolved_extra not in seen_roots:
                    seen_roots.add(resolved_extra)
                    roots.append((extra, True))
        if not roots:
            return cls([])

        prev_by_path: dict[Path, LocalTrackEntry] = {}
        if previous is not None:
            with previous._lock:
                prev_by_path = dict(previous._by_path)

        discovered: list[tuple[int, Path, os.stat_result]] = []
        for scan_root, is_watch_dir in roots:
            cache_root = (scan_root / CACHE_DIR_NAME).resolve()
            vault_root = (scan_root / "Vault").resolve()
            playlists_root = (scan_root / "Playlists").resolve()
            stack: list[Path] = [scan_root]
            while stack:
                cur_dir = stack.pop()
                try:
                    with os.scandir(cur_dir) as it:
                        for dirent in it:
                            try:
                                if dirent.is_dir(follow_symlinks=False):
                                    stack.append(Path(dirent.path))
                                    continue
                                if not dirent.is_file(follow_symlinks=False):
                                    continue
                            except OSError:
                                continue
                            fname = dirent.name
                            if fname.endswith(".tmp") or fname.startswith("."):
                                continue
                            p = Path(dirent.path)
                            if p.suffix.lower() not in AUDIO_EXTENSIONS:
                                continue
                            try:
                                st = dirent.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            if is_watch_dir:
                                prio = 0
                            else:
                                try:
                                    resolved_p = p.resolve()
                                    if resolved_p.is_relative_to(cache_root) or resolved_p.is_relative_to(vault_root):
                                        prio = 0
                                    elif resolved_p.is_relative_to(playlists_root):
                                        prio = 2
                                    else:
                                        prio = 1
                                except Exception:
                                    prio = 1
                            discovered.append((prio, p, st))
                except OSError:
                    continue

        # Sort so watch-folder masters, .cache/, & Vault/ (priority 0) claim shared hardlink inodes first
        discovered.sort(key=lambda item: item[0])
        seen_inodes: set[tuple[int, int]] = set()
        entries: list[LocalTrackEntry] = []
        to_inspect: list[tuple[Path, os.stat_result]] = []
        for _, p, st in discovered:
            if st.st_ino:
                ino_key = (st.st_dev, st.st_ino)
                if ino_key in seen_inodes:
                    continue
                seen_inodes.add(ino_key)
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
                    uri_hits.sort(
                        key=lambda e: (e.quality_tier, e.bitrate_kbps, e.file_size),
                        reverse=True,
                    )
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
                            e.quality_tier,
                            e.bitrate_kbps,
                            -(abs(e.duration_sec - target_sec) if e.duration_sec else 0),
                        ),
                        reverse=True,
                    )
                    return hits[0]

            candidates: list[LocalTrackEntry] = []
            for sec in range(max(1, target_sec - fuzzy_tol), target_sec + fuzzy_tol + 1):
                bucket = self._by_duration.get(sec)
                if bucket:
                    candidates.extend(
                        e for e in bucket if self._matches_dir(e.path, resolved_dir)
                    )

        if not candidates:
            return None

        sp_title = _fold_text(normalize_title(track.title))
        sp_artists = [_fold_text(a) for a in _SPLIT_ARTIST_RE.split(track.artists) if _fold_text(a)]
        sp_primary = sp_artists[0] if sp_artists else _fold_text(track.artists)
        if not sp_title:
            return None

        allowed_ref = f"{track.title} {track.album}".lower()
        allowed_paren_ref = f"{_extract_qualifiers(track.title)} {_extract_qualifiers(track.album)}".strip()

        best: tuple[tuple[int, int, float], LocalTrackEntry] | None = None
        for entry in candidates:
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

            key = (entry.quality_tier, entry.bitrate_kbps, 0.6 * title_sim + 0.4 * artist_sim)
            if (best is None or key > best[0]) and entry.path.exists():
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
            if playlist_name and playlist_name.strip():
                return base / _sanitize_filename_part(playlist_name, "Untitled Playlist", max_len=80)
            return base
        if layout == "vault":
            return base / "Vault"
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
        replace_if_higher_quality: bool = True,
        layout: str = "playlist",
        playlist_name: str | None = None,
    ) -> Path | None:
        """Persist a clean high-quality audio copy atomically, auto-replacing lower-quality files when better audio arrives."""
        if src_path is None and raw_bytes is None:
            return None
        base = Path(root_dir).expanduser()
        target_dir = self._resolve_target_dir(base, track, layout, playlist_name=playlist_name)
        target_dir.mkdir(parents=True, exist_ok=True)

        existing = self.find(track, in_dir=target_dir if layout == "playlist" else None)
        cand_entry = _inspect_audio_file(src_path) if src_path is not None and src_path.exists() else None
        is_upgrade = bool(
            replace_if_higher_quality
            and existing is not None
            and is_higher_quality_entry(cand_entry, existing)
        )

        src_ext = (src_path.suffix.lower() if src_path is not None and src_path.suffix else ".m4a")
        if src_ext not in AUDIO_EXTENSIONS:
            src_ext = ".m4a"
        superseded_path: Path | None = None
        reserved_dest: Path | None = None
        try:
            with self._lock:
                if existing is not None:
                    if existing.is_lossless and not (cand_entry and cand_entry.is_lossless and overwrite):
                        return existing.path
                    if not overwrite and not is_upgrade:
                        return existing.path
                    if existing.path.suffix.lower() != src_ext:
                        max_stem = max(32, MAX_SAFE_PATH_CHARS - len(str(target_dir)) - 12)
                        dest = target_dir / archive_filename(track, max_stem_len=max_stem, ext=src_ext)
                        superseded_path = existing.path
                    else:
                        dest = existing.path
                else:
                    max_stem = max(32, MAX_SAFE_PATH_CHARS - len(str(target_dir)) - 12)
                    dest = target_dir / archive_filename(track, max_stem_len=max_stem, ext=src_ext)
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
                            same_upgrade = bool(
                                replace_if_higher_quality
                                and is_higher_quality_entry(cand_entry, inspected)
                            )
                            if (inspected and inspected.is_lossless) or (not overwrite and not same_upgrade):
                                return dest
                        else:
                            suffix_tag = (
                                track.isrc
                                or hashlib.sha1(track.spotify_uri.encode("utf-8")).hexdigest()[:8]
                            )
                            dest = target_dir / archive_filename(
                                track, disambiguate=suffix_tag, max_stem_len=max_stem, ext=src_ext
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
                if superseded_path is not None and superseded_path != dest:
                    superseded_path.unlink(missing_ok=True)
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
                is_lossless=bool(cand_entry and cand_entry.is_lossless),
                bitrate_kbps=cand_entry.bitrate_kbps if cand_entry else 0,
                artists_raw=track.artists,
                album_raw=track.album,
                codec=src_ext.lstrip(".").upper(),
            )
            with self._lock:
                self._upsert_entry_unlocked(entry)
            return dest
        finally:
            if reserved_dest is not None:
                with self._lock:
                    self._inflight_dests.discard(reserved_dest)

    def export_index_rows(self, vault_root: str | Path | None = None) -> list[dict[str, Any]]:
        """Serialize indexed local vault entries for persistence into ~/.melora/v3/cache.db."""
        base = Path(vault_root).expanduser().resolve() if vault_root else None
        rows: list[dict[str, Any]] = []
        with self._lock:
            snapshot_entries = list(self.entries)
        for e in snapshot_entries:
            playlist_hint = ""
            if base is not None:
                try:
                    rel = e.path.resolve().relative_to(base)
                    if len(rel.parts) >= 2 and rel.parts[0] != CACHE_DIR_NAME:
                        playlist_hint = rel.parts[0]
                except Exception:
                    pass
            rows.append(
                {
                    "path": str(e.path),
                    "spotify_uri": e.spotify_uri or "",
                    "isrc": e.isrc or "",
                    "title": e.title_raw,
                    "artists": e.artists_raw or e.artists_folded,
                    "album": e.album_raw,
                    "duration_sec": int(e.duration_sec or 0),
                    "codec": e.codec or e.path.suffix.lstrip(".").upper(),
                    "bits_per_sample": int(e.bits_per_sample or 0),
                    "sample_rate": int(e.sample_rate or 0),
                    "bitrate_kbps": int(e.bitrate_kbps or 0),
                    "is_lossless": bool(e.is_lossless),
                    "file_size": int(e.file_size or 0),
                    "mtime_ns": int(e.mtime_ns or 0),
                    "playlist_hint": playlist_hint,
                }
            )
        return rows

    def promote_to_vault(
        self,
        root_dir: str | Path,
        track: CsvTrack,
        src_path: Path,
        *,
        layout: str = "vault",
    ) -> Path:
        """Ensure a user-dropped local master inside Playlists/ is hardlinked (or copied) into Vault/."""
        base = Path(root_dir).expanduser()
        target_dir = self._resolve_target_dir(base, track, layout)
        try:
            if src_path.resolve().is_relative_to(target_dir.resolve()):
                return src_path
        except Exception:
            pass
        target_dir.mkdir(parents=True, exist_ok=True)
        ext = src_path.suffix.lower() or ".m4a"
        max_stem = max(32, MAX_SAFE_PATH_CHARS - len(str(target_dir)) - 12)
        base_name = archive_filename(track, max_stem_len=max_stem)
        dest = target_dir / f"{Path(base_name).stem}{ext}"
        if dest.exists():
            try:
                if os.path.samefile(src_path, dest):
                    return dest
            except OSError:
                pass
            tag = track.isrc or hashlib.sha1(track.spotify_uri.encode("utf-8")).hexdigest()[:8]
            dis_name = archive_filename(track, disambiguate=tag, max_stem_len=max_stem)
            dest = target_dir / f"{Path(dis_name).stem}{ext}"
        if not dest.exists():
            try:
                os.link(src_path, dest)
            except OSError:
                shutil.copy2(src_path, dest)
        entry = _inspect_audio_file(dest)
        if entry is not None:
            with self._lock:
                self._upsert_entry_unlocked(entry)
        return dest


def resolve_playlists_root(root_dir: str | Path, layout: str = "playlist") -> Path:
    """Return playlist folder root: `<root_dir>` directly in single-folder `playlist` layout, else `<root_dir>/Playlists`."""
    base = Path(root_dir).expanduser()
    return base if layout == "playlist" else (base / "Playlists")


def playlist_folder_path(
    root_dir: str | Path,
    display_name: str,
    *,
    layout: str = "playlist",
) -> Path:
    safe_name = _sanitize_filename_part(display_name, "Untitled Playlist", max_len=80)
    return resolve_playlists_root(root_dir, layout) / safe_name


def playlist_m3u8_path(
    root_dir: str | Path,
    display_name: str,
    *,
    layout: str = "playlist",
) -> Path:
    safe_name = _sanitize_filename_part(display_name, "Untitled Playlist", max_len=80)
    return resolve_playlists_root(root_dir, layout) / f"{safe_name}.m3u8"


def manifest_file_path(root_dir: str | Path, *, layout: str = "playlist") -> Path:
    return resolve_playlists_root(root_dir, layout) / MELORA_MANIFEST_FILE


def _load_melora_manifest(manifest_path: Path) -> dict[str, Any]:
    if manifest_path.is_file():
        try:
            raw = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if not isinstance(raw.get("playlists"), dict):
                    raw["playlists"] = {}
                if not isinstance(raw.get("cache"), dict):
                    raw["cache"] = {}
                return raw
        except Exception:
            pass
    return {"schema_version": 2, "cache": {}, "playlists": {}}


def _save_melora_manifest(manifest_path: Path, data: dict[str, Any]) -> None:
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = manifest_path.parent / f".{manifest_path.name}.tmp"
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(manifest_path)


def _persist_canonical_cache_file(
    playlists_root: Path,
    track: CsvTrack,
    master_path: Path,
    manifest_cache: dict[str, Any],
    now_iso: str,
) -> Path:
    """Keep a durable, quality-upgrading canonical copy inside `<root>/.cache/` for cross-run reuse."""
    cache_dir = playlists_root / CACHE_DIR_NAME
    cache_dir.mkdir(parents=True, exist_ok=True)
    ext = master_path.suffix.lower() or ".m4a"
    max_stem = max(32, MAX_SAFE_PATH_CHARS - len(str(cache_dir)) - 12)
    base_stem = Path(archive_filename(track, max_stem_len=max_stem)).stem
    desired = cache_dir / f"{base_stem}{ext}"

    prev_meta = manifest_cache.get(track.spotify_uri) if track.spotify_uri else None
    existing_path: Path | None = None
    if isinstance(prev_meta, dict) and isinstance(prev_meta.get("file"), str):
        cand_prev = playlists_root / prev_meta["file"]
        if cand_prev.is_file():
            existing_path = cand_prev
    if existing_path is None and desired.is_file():
        existing_path = desired

    incoming_entry = _inspect_audio_file(master_path)
    chosen_path = desired

    if existing_path is not None:
        try:
            same_file = os.path.samefile(existing_path, master_path)
        except OSError:
            same_file = False
        if same_file:
            chosen_path = existing_path
        else:
            existing_entry = _inspect_audio_file(existing_path)
            if is_higher_quality_entry(incoming_entry, existing_entry):
                tmp_dest = desired.with_name(f".{desired.name}.{os.getpid()}.tmp")
                try:
                    shutil.copy2(master_path, tmp_dest)
                    _fsync_file(tmp_dest)
                    tmp_dest.replace(desired)
                except Exception:
                    tmp_dest.unlink(missing_ok=True)
                    raise
                if existing_path != desired:
                    existing_path.unlink(missing_ok=True)
                chosen_path = desired
            else:
                chosen_path = existing_path
    else:
        if desired.exists():
            tag = track.isrc or hashlib.sha1(track.spotify_uri.encode("utf-8")).hexdigest()[:8]
            dis_stem = Path(archive_filename(track, disambiguate=tag, max_stem_len=max_stem)).stem
            desired = cache_dir / f"{dis_stem}{ext}"
        try:
            os.link(master_path, desired)
        except OSError:
            tmp_dest = desired.with_name(f".{desired.name}.{os.getpid()}.tmp")
            try:
                shutil.copy2(master_path, tmp_dest)
                _fsync_file(tmp_dest)
                tmp_dest.replace(desired)
            except Exception:
                tmp_dest.unlink(missing_ok=True)
                raise
        chosen_path = desired

    final_entry = _inspect_audio_file(chosen_path)
    if track.spotify_uri:
        try:
            rel_cache = chosen_path.relative_to(playlists_root).as_posix()
        except ValueError:
            rel_cache = chosen_path.as_posix()
        try:
            sz = chosen_path.stat().st_size
        except OSError:
            sz = 0
        manifest_cache[track.spotify_uri] = {
            "file": rel_cache,
            "title": track.title,
            "artists": track.artists,
            "quality_tier": final_entry.quality_tier if final_entry else 1,
            "bitrate_kbps": final_entry.bitrate_kbps if final_entry else 0,
            "is_lossless": bool(final_entry.is_lossless) if final_entry else False,
            "size_bytes": sz,
            "updated_at": now_iso,
        }
    return chosen_path


def sync_local_playlist(
    root_dir: str | Path,
    display_name: str,
    ordered_tracks: list[tuple[CsvTrack, Path]],
    *,
    layout: str = "playlist",
    playlist_slug: str | None = None,
    previous_display_name: str | None = None,
    extra_managed_paths: set[Path] | None = None,
    write_m3u8: bool = False,
) -> tuple[Path, Path | None]:
    """
    Maintain persistent cross-run `<root_dir>/.cache/` + ordered playlist folders
    `<root_dir>/<Playlist Name>/` (or `<root_dir>/Playlists/<Playlist Name>/` for non-playlist layouts)
    using zero-duplicate hardlinks, indexed by one unified root `<root_dir>/melora.json` manifest.
    Never deletes manually dropped user files not tracked by Melora.
    """
    playlists_root = resolve_playlists_root(root_dir, layout)
    pl_dir = playlist_folder_path(root_dir, display_name, layout=layout)
    m3u_file = playlist_m3u8_path(root_dir, display_name, layout=layout)
    manifest_path = manifest_file_path(root_dir, layout=layout)
    pl_dir.mkdir(parents=True, exist_ok=True)

    if previous_display_name and previous_display_name.strip() != display_name.strip():
        remove_local_playlist(root_dir, previous_display_name, layout=layout)

    manifest = _load_melora_manifest(manifest_path)
    manifest_cache = manifest.setdefault("cache", {})
    prev_entry = manifest["playlists"].get(display_name)
    prev_managed: set[str] = set()
    if isinstance(prev_entry, dict) and isinstance(prev_entry.get("files"), list):
        prev_managed = {str(x) for x in prev_entry["files"]}

    pl_dir_res = pl_dir.resolve()
    for ep in extra_managed_paths or ():
        try:
            if ep.parent.resolve() == pl_dir_res:
                prev_managed.add(ep.name)
        except OSError:
            pass

    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    pad = 4 if len(ordered_tracks) >= 1000 else 3
    active_managed: set[str] = set()
    m3u_lines: list[str] = ["#EXTM3U", f"#PLAYLIST:{display_name}"]

    for idx, (track, master_path) in enumerate(ordered_tracks, start=1):
        if not master_path.exists():
            continue
        canonical_path = _persist_canonical_cache_file(
            playlists_root, track, master_path, manifest_cache, now_iso
        )
        ext = canonical_path.suffix.lower() or ".m4a"
        max_stem = max(32, MAX_SAFE_PATH_CHARS - len(str(pl_dir)) - 16)
        clean_stem = Path(archive_filename(track, max_stem_len=max_stem)).stem
        link_name = f"{idx:0{pad}d} - {clean_stem}{ext}"
        dest = pl_dir / link_name

        in_same_folder = False
        try:
            in_same_folder = master_path.parent.resolve() == pl_dir_res
        except OSError:
            in_same_folder = False

        if in_same_folder and master_path.name not in prev_managed and master_path.name != link_name:
            final_path = master_path
        else:
            active_managed.add(link_name)
            already_linked = False
            if dest.exists():
                try:
                    already_linked = os.path.samefile(dest, canonical_path)
                except OSError:
                    already_linked = False
            if not already_linked:
                dest.unlink(missing_ok=True)
                try:
                    os.link(canonical_path, dest)
                except OSError:
                    shutil.copy2(canonical_path, dest)
            final_path = dest

        if write_m3u8:
            dur_sec = max(1, round(track.duration_ms / 1000)) if track.duration_ms else -1
            m3u_lines.append(f"#EXTINF:{dur_sec},{track.artists} - {track.title}")
            try:
                rel_ref = os.path.relpath(final_path, playlists_root).replace("\\", "/")
            except ValueError:
                rel_ref = final_path.as_posix()
            m3u_lines.append(rel_ref)

    for stale_name in prev_managed - active_managed:
        (pl_dir / stale_name).unlink(missing_ok=True)

    manifest["schema_version"] = 3
    manifest["layout"] = layout
    manifest["cache_dir"] = CACHE_DIR_NAME
    manifest["updated_at"] = now_iso
    manifest["playlists"][display_name] = {
        "slug": (playlist_slug or "").lower() or None,
        "folder": pl_dir.name,
        "track_count": len(ordered_tracks),
        "files": sorted(active_managed),
        "updated_at": now_iso,
    }
    _save_melora_manifest(manifest_path, manifest)

    written_m3u: Path | None = None
    if write_m3u8:
        m3u_tmp = playlists_root / f".{m3u_file.name}.tmp"
        m3u_tmp.write_text("\n".join(m3u_lines) + "\n", encoding="utf-8")
        m3u_tmp.replace(m3u_file)
        written_m3u = m3u_file
    return pl_dir, written_m3u


def remove_local_playlist(
    root_dir: str | Path,
    display_name: str,
    *,
    layout: str = "playlist",
) -> None:
    """Remove Melora-managed playlist folder links, optional .m3u8, and melora.json entry safely."""
    pl_dir = playlist_folder_path(root_dir, display_name, layout=layout)
    m3u_file = playlist_m3u8_path(root_dir, display_name, layout=layout)
    manifest_path = manifest_file_path(root_dir, layout=layout)
    m3u_file.unlink(missing_ok=True)

    managed_files: set[str] = set()
    manifest = _load_melora_manifest(manifest_path)
    entry = manifest["playlists"].pop(display_name, None)
    if isinstance(entry, dict) and isinstance(entry.get("files"), list):
        managed_files.update(str(x) for x in entry["files"])

    if pl_dir.is_dir():
        for fn in managed_files:
            (pl_dir / fn).unlink(missing_ok=True)
        try:
            if not any(pl_dir.iterdir()):
                pl_dir.rmdir()
        except OSError:
            pass

    if manifest_path.is_file():
        _save_melora_manifest(manifest_path, manifest)
