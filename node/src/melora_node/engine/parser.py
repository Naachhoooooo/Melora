"""Exportify CSV & ZIP parser preserving exact row order and computing SHA-256."""

from __future__ import annotations

import csv
import hashlib
import io
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

MAX_CSV_UNCOMPRESSED_BYTES = 50 * 1024 * 1024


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


@dataclass(frozen=True)
class ParsedPlaylist:
    slug: str
    display_name: str
    sha256: str
    tracks: list[CsvTrack]
    skipped_non_tracks: int = 0


def slug_to_title(filename: str) -> str:
    stem = re.sub(r"\.csv$", "", Path(filename).name, flags=re.IGNORECASE)
    stem = re.sub(r"[_-]+", " ", stem).strip()
    return stem.title() if stem else "Untitled Playlist"


def _clean_artist(raw: str) -> str:
    return re.sub(r"\s*,\s*", ", ", raw.replace(r"\,", ",").replace(";", ",")).strip()


def parse_exportify_csv_bytes(filename: str, raw_bytes: bytes) -> ParsedPlaylist:
    sha = hashlib.sha256(raw_bytes).hexdigest()
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))

    tracks: list[CsvTrack] = []
    seen_uris: set[str] = set()
    pos = 0
    skipped_non_tracks = 0

    for row in reader:
        uri = (row.get("Track URI") or "").strip()
        if not uri:
            sid = (row.get("Spotify ID") or "").strip()
            if sid:
                uri = f"spotify:track:{sid}"
        if uri.startswith("spotify:") and not uri.startswith("spotify:track:"):
            # Skip podcast episodes, local files, shows, and album rows cleanly.
            skipped_non_tracks += 1
            continue
        title = (row.get("Track Name") or "").strip()
        if not uri or not title:
            continue
        if uri in seen_uris:
            continue
        seen_uris.add(uri)

        artists = _clean_artist(row.get("Artist Name(s)") or "Unknown Artist")
        album = (row.get("Album Name") or "").strip()
        rel = (row.get("Album Release Date") or "").strip()[:4]
        img = (row.get("Album Image URL") or "").strip()
        isrc_raw = (row.get("ISRC") or "").strip().upper()
        try:
            dur_ms = int(float((row.get("Track Duration (ms)") or "0").strip() or "0"))
        except ValueError:
            dur_ms = 0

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
                isrc=isrc_raw or None,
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
