"""Exportify CSV & ZIP parser preserving exact row order, explicit flags, normalized ISRCs, rich metadata, and SHA-256."""

from __future__ import annotations

import csv
import hashlib
import io
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

MAX_CSV_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
_ISRC_CLEAN_RE = re.compile(r"[\s-]+")


@dataclass(frozen=True)
class CsvTrack:
    position: int
    spotify_uri: str
    title: str
    artists: str
    album: str
    release_year: str
    album_image_url: str
    duration_ms: int
    isrc: str | None
    explicit: bool | None = None
    label: str = ""
    copyrights: str = ""
    album_genres: str = ""
    artist_genres: str = ""
    tempo: float | None = None


@dataclass(frozen=True)
class ParsedPlaylist:
    slug: str
    display_name: str
    sha256: str
    tracks: list[CsvTrack]
    skipped_non_tracks: int = 0
    duplicate_tracks: int = 0


def slug_to_title(filename: str) -> str:
    stem = re.sub(r"\.csv$", "", Path(filename).name, flags=re.IGNORECASE)
    stem = re.sub(r"[_-]+", " ", stem).strip()
    return stem.title() if stem else "Untitled Playlist"


def _clean_artist(raw: str) -> str:
    return re.sub(r"\s*,\s*", ", ", raw.replace(r"\,", ",").replace(";", ",")).strip()


def _parse_bool_flag(raw: str | None) -> bool | None:
    if raw is None:
        return None
    low = raw.strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    return None


def _normalize_isrc(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = _ISRC_CLEAN_RE.sub("", raw).upper()
    return cleaned or None


def parse_exportify_csv_bytes(filename: str, raw_bytes: bytes) -> ParsedPlaylist:
    sha = hashlib.sha256(raw_bytes).hexdigest()
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))

    tracks: list[CsvTrack] = []
    seen_uris: set[str] = set()
    pos = 0
    skipped_non_tracks = 0
    duplicate_tracks = 0

    for row in reader:
        uri = (row.get("Track URI") or "").strip()
        if not uri:
            sid = (row.get("Spotify ID") or "").strip()
            if sid:
                uri = f"spotify:track:{sid}"
        if uri.startswith("spotify:") and not uri.startswith("spotify:track:"):
            skipped_non_tracks += 1
            continue
        title = (row.get("Track Name") or "").strip()
        if not uri or not title:
            continue
        if uri in seen_uris:
            duplicate_tracks += 1
            continue
        seen_uris.add(uri)

        artists = _clean_artist(row.get("Artist Name(s)") or "Unknown Artist")
        album = (row.get("Album Name") or "").strip()
        rel = (row.get("Album Release Date") or "").strip()[:4]
        img = (row.get("Album Image URL") or "").strip()
        isrc_norm = _normalize_isrc(row.get("ISRC"))
        explicit = _parse_bool_flag(row.get("Explicit"))
        try:
            dur_ms = int(float((row.get("Track Duration (ms)") or "0").strip() or "0"))
        except ValueError:
            dur_ms = 0
        tempo_val: float | None = None
        raw_tempo = (row.get("Tempo") or "").strip()
        if raw_tempo:
            try:
                t_f = float(raw_tempo)
                if 20.0 <= t_f <= 300.0:
                    tempo_val = t_f
            except ValueError:
                tempo_val = None

        tracks.append(
            CsvTrack(
                position=pos,
                spotify_uri=uri,
                title=title,
                artists=artists,
                album=album,
                release_year=rel,
                album_image_url=img,
                duration_ms=dur_ms,
                isrc=isrc_norm,
                explicit=explicit,
                label=(row.get("Label") or "").strip(),
                copyrights=(row.get("Copyrights") or "").strip(),
                album_genres=(row.get("Album Genres") or "").strip(),
                artist_genres=(row.get("Artist Genres") or "").strip(),
                tempo=tempo_val,
            )
        )
        pos += 1

    base = Path(filename).name.lower()
    return ParsedPlaylist(
        slug=base,
        display_name=slug_to_title(base),
        sha256=sha,
        tracks=tracks,
        skipped_non_tracks=skipped_non_tracks,
        duplicate_tracks=duplicate_tracks,
    )


def extract_selected_from_zip(
    zip_bytes: bytes, selected_files: list[str]
) -> list[ParsedPlaylist]:
    wanted = {Path(name.replace("\\", "/")).name.lower() for name in selected_files}
    found: dict[str, ParsedPlaylist] = {}
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        for info in zf.infolist():
            norm_name = info.filename.replace("\\", "/")
            if info.is_dir() or "__MACOSX/" in norm_name:
                continue
            base = Path(norm_name).name.lower()
            if base in wanted and base not in found:
                if info.file_size > MAX_CSV_UNCOMPRESSED_BYTES:
                    raise RuntimeError(f"CSV entry '{base}' exceeds 50 MB uncompressed limit")
                found[base] = parse_exportify_csv_bytes(base, zf.read(info))
    return [
        found[Path(n.replace("\\", "/")).name.lower()]
        for n in selected_files
        if Path(n.replace("\\", "/")).name.lower() in found
    ]
