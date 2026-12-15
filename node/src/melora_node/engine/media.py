"""Zero-transcode M4A downloader (yt-dlp + Deno/Node fallback), direct URL SSRF-safe fetcher, ffmpeg art normalizer, rich mutagen tagger."""

from __future__ import annotations

import atexit
import base64
import hashlib
import importlib.util
import ipaddress
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx
import yt_dlp
from mutagen import File as MutagenFile
from mutagen.flac import FLAC, Picture
from mutagen.mp4 import AtomDataType, MP4, MP4Cover, MP4FreeForm

from ..config import STAGING_ROOT
from .parser import CsvTrack

MAX_UPLOAD_BYTES = 48 * 1024 * 1024    # 48 MB hard ceiling strictly below Telegram's 50 MB bot sendAudio upload limit
MAX_BOT_GETFILE_BYTES = 19 * 1024 * 1024  # 19 MB guard strictly below Telegram's 20 MB bot getFile download limit
MAX_BOT_SAFE_BYTES = MAX_BOT_GETFILE_BYTES  # Backwards-compatible alias for 20 MB getFile download guard
MAX_THUMB_BYTES = 195 * 1024           # Strictly below Telegram's 200 KB thumbnail limit
MAX_EMBED_COVER_BYTES = 512 * 1024     # HD cover art budget embedded directly in M4A covr atom
ALAC_SKIP_DURATION_SEC = 450           # >7.5m stereo 16-bit/44.1kHz ALAC typically exceeds 48 MB; encode 320k AAC directly
AAC_BITRATE_LADDER_KBPS: tuple[int, ...] = (320, 256, 192, 160, 128)
MAX_DIRECT_AUDIO_DOWNLOAD_BYTES = 200 * 1024 * 1024
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_BOT_CHECK_RE = re.compile(
    r"confirm you['’]?re not a bot|sign in to confirm", re.IGNORECASE
)
_YT_AUTH_COOKIE_NAMES = {"__Secure-3PSID", "SAPISID", "LOGIN_INFO", "SID"}
_COPYRIGHT_NOISE_RE = re.compile(r"\b(?:C\s*(?:©|\(C\))|P\s*(?:℗|\(P\)))\s*", re.IGNORECASE)


class BotCheckError(RuntimeError):
    """Raised when YouTube gates downloads behind a sign-in / anti-bot check."""


def validate_cookies_file(path: str | Path) -> tuple[bool, str]:
    """Inspect a Netscape cookies.txt for valid YouTube authentication cookies and expiry."""
    p = Path(path).expanduser()
    if not p.is_file():
        return False, f"File not found: {p}"
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return False, f"Could not read cookies file: {exc}"

    now = int(time.time())
    yt_entries = 0
    valid_auth = 0
    expired_auth = 0
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        domain = parts[0].lower()
        if "youtube.com" not in domain and "google.com" not in domain:
            continue
        yt_entries += 1
        name = parts[5]
        try:
            exp = int(parts[4])
        except ValueError:
            exp = 0
        if name in _YT_AUTH_COOKIE_NAMES:
            if exp == 0 or exp > now:
                valid_auth += 1
            else:
                expired_auth += 1

    if yt_entries == 0:
        return False, "No YouTube/Google entries found (expected tab-separated Netscape cookies.txt)"
    if valid_auth == 0 and expired_auth > 0:
        return False, f"YouTube auth cookies are expired ({expired_auth} expired) — re-export fresh cookies"
    if valid_auth == 0:
        return False, "Missing signed-in YouTube auth cookies (SID/SAPISID/__Secure-3PSID)"
    return True, f"Valid ({yt_entries} YT/Google cookies, {valid_auth} active auth tokens)"


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text).strip()


@dataclass(frozen=True)
class TransferProgress:
    phase: str  # download | process | upload
    done_bytes: int
    total_bytes: int
    speed_bps: float | None = None
    eta_sec: float | None = None


@dataclass
class PreparedMedia:
    audio_path: Path
    thumb_path: Path | None
    duration_sec: int
    file_size_bytes: int
    work_dir: Path
    codec_label: str = "AAC"
    bitrate_kbps: int = 0
    local_master_path: Path | None = None
    audio_spec: str = ""

    def cleanup(self) -> None:
        shutil.rmtree(self.work_dir, ignore_errors=True)


@lru_cache(maxsize=1)
def detect_js_runtimes() -> dict[str, dict[str, str]]:
    """Auto-detect Deno first, falling back to Node.js for post-2027 Deno sunset resilience."""
    if shutil.which("deno"):
        return {"deno": {}}
    if shutil.which("node"):
        return {"node": {}}
    return {}


_ORIG_HTTPX_CLIENT = httpx.Client
_COVER_CLIENT_LOCK = threading.Lock()
_SHARED_COVER_CLIENT: httpx.Client | None = None
_COVER_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="melora-cover")


def _has_h2() -> bool:
    return importlib.util.find_spec("h2") is not None


def _get_shared_cover_client() -> httpx.Client:
    global _SHARED_COVER_CLIENT
    with _COVER_CLIENT_LOCK:
        if _SHARED_COVER_CLIENT is None or _SHARED_COVER_CLIENT.is_closed:
            _SHARED_COVER_CLIENT = httpx.Client(
                http2=_has_h2(),
                timeout=15.0,
                follow_redirects=True,
                limits=httpx.Limits(max_keepalive_connections=6, max_connections=12),
            )
        return _SHARED_COVER_CLIENT


def close_media_resources() -> None:
    global _SHARED_COVER_CLIENT
    with _COVER_CLIENT_LOCK:
        if _SHARED_COVER_CLIENT is not None and not _SHARED_COVER_CLIENT.is_closed:
            try:
                _SHARED_COVER_CLIENT.close()
            except Exception:
                pass
            _SHARED_COVER_CLIENT = None


atexit.register(close_media_resources)


def _download_cover_bytes(cover_url: str) -> bytes:
    if httpx.Client is not _ORIG_HTTPX_CLIENT:
        with httpx.Client(timeout=15.0, follow_redirects=True) as client:
            r = client.get(cover_url)
            r.raise_for_status()
            return r.content
    client = _get_shared_cover_client()
    r = client.get(cover_url)
    r.raise_for_status()
    return r.content


def _subprocess_flags() -> int:
    if sys.platform == "win32":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


def _resolve_downloaded_path(ydl: yt_dlp.YoutubeDL, info: dict[str, Any], work_dir: Path) -> Path:
    req = info.get("requested_downloads")
    if isinstance(req, list) and req:
        fp = req[0].get("filepath")
        if fp and Path(fp).exists():
            return Path(fp)
    candidate = Path(ydl.prepare_filename(info))
    if candidate.exists():
        return candidate
    matches = sorted(work_dir.glob("audio.*"))
    if matches:
        return matches[0]
    raise RuntimeError("yt-dlp did not produce an audio file")


def _render_jpeg(
    src_path: Path,
    out_path: Path,
    *,
    max_dim: int,
    max_bytes: int,
    qscales: tuple[str, ...],
) -> Path | None:
    scale_expr = (
        f"scale='min({max_dim},iw)':'min({max_dim},ih)':force_original_aspect_ratio=decrease"
    )
    for qscale in qscales:
        cmd = [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(src_path),
            "-vf",
            scale_expr,
            "-pix_fmt",
            "yuvj420p",
            "-q:v",
            qscale,
            str(out_path),
        ]
        try:
            subprocess.run(
                cmd,
                check=True,
                timeout=45,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_subprocess_flags(),
            )
        except Exception:
            return None
        if out_path.exists() and out_path.stat().st_size <= max_bytes:
            return out_path
    return out_path if out_path.exists() and out_path.stat().st_size <= max_bytes else None


def _normalize_cover_bytes(raw_bytes: bytes, work_dir: Path) -> tuple[Path | None, Path | None]:
    """Normalize raw cover bytes into (hd_embed_cover_640, tg_thumbnail_320) in one ffmpeg pass."""
    if not raw_bytes:
        return None, None
    raw_img = work_dir / "cover_raw.img"
    try:
        raw_img.write_bytes(raw_bytes)
    except OSError:
        return None, None

    thumb_path = work_dir / "cover_320.jpg"
    embed_path = work_dir / "cover_640.jpg"
    single_pass_cmd = [
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        "-i",
        str(raw_img),
        "-filter_complex",
        (
            "[0:v]split=2[s1][s2];"
            "[s1]scale='min(320,iw)':'min(320,ih)':force_original_aspect_ratio=decrease[v1];"
            "[s2]scale='min(640,iw)':'min(640,ih)':force_original_aspect_ratio=decrease[v2]"
        ),
        "-map",
        "[v1]",
        "-pix_fmt",
        "yuvj420p",
        "-q:v",
        "4",
        str(thumb_path),
        "-map",
        "[v2]",
        "-pix_fmt",
        "yuvj420p",
        "-q:v",
        "2",
        str(embed_path),
    ]
    try:
        subprocess.run(
            single_pass_cmd,
            check=True,
            timeout=45,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_subprocess_flags(),
        )
    except Exception:
        pass

    tg_thumb: Path | None = (
        thumb_path if thumb_path.exists() and thumb_path.stat().st_size <= MAX_THUMB_BYTES else None
    )
    if tg_thumb is None:
        tg_thumb = _render_jpeg(
            raw_img, thumb_path, max_dim=320, max_bytes=MAX_THUMB_BYTES, qscales=("7", "11")
        )

    embed_cover: Path | None = (
        embed_path if embed_path.exists() and embed_path.stat().st_size <= MAX_EMBED_COVER_BYTES else None
    )
    if embed_cover is None:
        embed_cover = _render_jpeg(
            raw_img, embed_path, max_dim=640, max_bytes=MAX_EMBED_COVER_BYTES, qscales=("4", "6")
        )
    return embed_cover or tg_thumb, tg_thumb


def _extract_embedded_cover_bytes(src_path: Path) -> bytes | None:
    """Extract raw embedded artwork bytes from FLAC, MP4/M4A, MP3 (ID3 APIC), or Vorbis tags."""
    suffix = src_path.suffix.lower()
    try:
        if suffix == ".flac":
            fl = FLAC(str(src_path))
            if fl.pictures:
                return bytes(fl.pictures[0].data)
        if suffix in (".m4a", ".mp4", ".alac"):
            mp4 = MP4(str(src_path))
            covr = mp4.tags.get("covr") if mp4.tags else None
            if covr:
                return bytes(covr[0])
        mf = MutagenFile(str(src_path))
        if mf is not None and mf.tags:
            for k, v in mf.tags.items():
                if str(k).startswith("APIC") and hasattr(v, "data") and v.data:
                    return bytes(v.data)
            mbp = mf.tags.get("metadata_block_picture")
            if isinstance(mbp, list) and mbp:
                pic = Picture(base64.b64decode(mbp[0]))
                if pic.data:
                    return bytes(pic.data)
    except Exception:
        return None
    return None


def _prepare_cover_art(cover_url: str, work_dir: Path) -> tuple[Path | None, Path | None]:
    """Return (hd_embed_cover_640, tg_thumbnail_320) generated in a single ffmpeg pass when possible."""
    if not cover_url:
        return None, None
    try:
        raw_bytes = _download_cover_bytes(cover_url)
    except Exception:
        return None, None
    return _normalize_cover_bytes(raw_bytes, work_dir)


def resolve_rich_metadata(track: CsvTrack) -> dict[str, str | int]:
    """Resolve Genre (Album -> Artist fallback), Label (Label -> Copyright entity), Copyrights & BPM."""
    out: dict[str, str | int] = {}

    raw_genres = (track.album_genres or "").strip() or (track.artist_genres or "").strip()
    if raw_genres:
        seen_g: set[str] = set()
        clean_genres: list[str] = []
        for token in raw_genres.split(","):
            g = token.strip()
            if not g:
                continue
            low = g.lower()
            if low in seen_g:
                continue
            seen_g.add(low)
            clean_genres.append(g.title())
            if len(clean_genres) >= 3:
                break
        if clean_genres:
            out["genre"] = ", ".join(clean_genres)

    raw_cprt = (track.copyrights or "").strip()
    clean_cprt = ""
    if raw_cprt:
        parts = [
            p.strip(" ,.")
            for p in re.split(
                r",\s*(?=(?:C|P)\s*(?:©|℗|\(C\)|\(P\)|\d{4}))", raw_cprt
            )
            if p.strip()
        ]
        primary = parts[0] if parts else raw_cprt
        cleaned = _COPYRIGHT_NOISE_RE.sub("© ", primary).strip()
        cleaned = re.sub(r"^(?:C|P)\s+(?=\d{4}\b)", "© ", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"©\s*©", "©", cleaned)
        clean_cprt = cleaned[:180]

    label = (track.label or "").strip()
    if not label and clean_cprt:
        m_lbl = re.sub(r"^[©℗\s]*\d{4}\s*", "", clean_cprt).strip(" ,.")
        if m_lbl:
            label = m_lbl[:100]
    if label:
        out["label"] = label

    if not clean_cprt and label:
        yr = (track.release_year or "").strip()
        clean_cprt = f"℗ {yr} {label}".strip() if yr else f"℗ {label}"
    if clean_cprt:
        out["copyright"] = clean_cprt

    if track.tempo is not None and 20.0 <= track.tempo <= 300.0:
        out["bpm"] = int(round(track.tempo))

    return out


def _tag_m4a(
    audio_path: Path,
    track: CsvTrack,
    cover_path: Path | None,
    *,
    rich_metadata: bool = False,
) -> int:
    mp4 = MP4(str(audio_path))
    mp4["\xa9nam"] = [track.title]
    mp4["\xa9ART"] = [track.artists]
    if track.album:
        mp4["\xa9alb"] = [track.album]
    if track.release_year:
        mp4["\xa9day"] = [track.release_year]
    if track.isrc:
        mp4["----:com.apple.iTunes:ISRC"] = [
            MP4FreeForm(track.isrc.encode("utf-8"), dataformat=AtomDataType.UTF8)
        ]
    if track.spotify_uri:
        mp4["----:com.apple.iTunes:SPOTIFY_URI"] = [
            MP4FreeForm(track.spotify_uri.encode("utf-8"), dataformat=AtomDataType.UTF8)
        ]
    if rich_metadata:
        rich = resolve_rich_metadata(track)
        if "genre" in rich:
            mp4["\xa9gen"] = [str(rich["genre"])]
        if "label" in rich:
            mp4["----:com.apple.iTunes:LABEL"] = [
                MP4FreeForm(str(rich["label"]).encode("utf-8"), dataformat=AtomDataType.UTF8)
            ]
        if "copyright" in rich:
            mp4["cprt"] = [str(rich["copyright"])]
        if "bpm" in rich:
            mp4["tmpo"] = [int(rich["bpm"])]
    if cover_path and cover_path.exists():
        mp4["covr"] = [MP4Cover(cover_path.read_bytes(), imageformat=MP4Cover.FORMAT_JPEG)]
    mp4.save()
    return (
        int(round(mp4.info.length))
        if mp4.info and mp4.info.length
        else max(1, round(track.duration_ms / 1000))
    )


def _tag_flac(
    flac_path: Path,
    track: CsvTrack,
    cover_path: Path | None,
    *,
    rich_metadata: bool = True,
) -> int:
    """Tag a native FLAC master with Vorbis comments and embedded HD JPEG artwork."""
    fl = FLAC(str(flac_path))
    fl["TITLE"] = [track.title]
    fl["ARTIST"] = [track.artists]
    if track.album:
        fl["ALBUM"] = [track.album]
    if track.release_year:
        fl["DATE"] = [track.release_year]
    if track.isrc:
        fl["ISRC"] = [track.isrc]
    if track.spotify_uri:
        fl["SPOTIFY_URI"] = [track.spotify_uri]
    if rich_metadata:
        rich = resolve_rich_metadata(track)
        if "genre" in rich:
            fl["GENRE"] = [str(rich["genre"])]
        if "label" in rich:
            fl["ORGANIZATION"] = [str(rich["label"])]
            fl["LABEL"] = [str(rich["label"])]
        if "copyright" in rich:
            fl["COPYRIGHT"] = [str(rich["copyright"])]
        if "bpm" in rich:
            fl["BPM"] = [str(rich["bpm"])]
    if cover_path and cover_path.exists():
        pic = Picture()
        pic.type = 3  # Cover (front)
        pic.mime = "image/jpeg"
        pic.desc = "Cover"
        pic.data = cover_path.read_bytes()
        fl.clear_pictures()
        fl.add_picture(pic)
    fl.save()
    return (
        int(round(fl.info.length))
        if fl.info and fl.info.length
        else max(1, round(track.duration_ms / 1000))
    )


def _run_ffmpeg_audio(src_path: Path, out_m4a: Path, audio_args: list[str]) -> None:
    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel",
        "error",
        "-i",
        str(src_path),
        "-vn",
        *audio_args,
        "-movflags",
        "+faststart",
        str(out_m4a),
    ]
    subprocess.run(
        cmd,
        check=True,
        timeout=120,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=_subprocess_flags(),
    )


def _choose_aac_bitrate_kbps(
    duration_sec: int,
    audio_budget_bytes: int | None = None,
    *,
    preferred_kbps: int = 320,
) -> int:
    """Pick the highest transparent AAC bitrate fitting within `audio_budget_bytes` (defaults to 48 MB upload budget)."""
    budget = MAX_UPLOAD_BYTES if audio_budget_bytes is None else audio_budget_bytes
    if duration_sec <= 0 or budget <= 0:
        return min(320, max(128, preferred_kbps))
    # Reserve ~5% margin for MP4 container atoms + VBR peaks
    max_safe_kbps = int((budget * 8 * 0.95) / (duration_sec * 1000))
    for rung in AAC_BITRATE_LADDER_KBPS:
        if rung <= preferred_kbps and rung <= max_safe_kbps:
            return rung
    return AAC_BITRATE_LADDER_KBPS[-1]


def _encode_aac_fitting_budget(
    src_path: Path,
    audio_m4a: Path,
    *,
    duration_sec: int,
    audio_budget: int,
    preferred_kbps: int = 320,
) -> tuple[str, int]:
    """Encode AAC-LC (.m4a) stepping cleanly down the bitrate ladder if needed to stay strictly <= `audio_budget`."""
    start_kbps = _choose_aac_bitrate_kbps(
        duration_sec, audio_budget, preferred_kbps=preferred_kbps
    )
    rungs = [r for r in AAC_BITRATE_LADDER_KBPS if r <= start_kbps]
    if not rungs:
        rungs = [AAC_BITRATE_LADDER_KBPS[-1]]
    chosen = rungs[0]
    for kbps in rungs:
        chosen = kbps
        _run_ffmpeg_audio(src_path, audio_m4a, ["-c:a", "aac", "-b:a", f"{kbps}k"])
        if audio_m4a.stat().st_size <= audio_budget:
            break
    return f"AAC {chosen}k", chosen


def _finalize_m4a_container(
    src_path: Path,
    work_dir: Path,
    track: CsvTrack,
    *,
    is_lossless: bool,
    copy_if_aac: bool,
    prefetched_cover: tuple[Path | None, Path | None] | None = None,
    rich_metadata: bool = False,
    preferred_aac_kbps: int = 320,
) -> PreparedMedia:
    """Package audio into .m4a strictly <= 48 MB (< 50 MB Telegram bot sendAudio upload limit).

    - Lossless sources <= 48 MB (up to ~7.5 min): preserved as true 16-bit/44.1kHz ALAC (.m4a).
    - Longer/larger lossless sources (> 48 MB): encoded to 320k AAC (.m4a), stepping down cleanly only for very long tracks.
    - Compatible AAC M4A <= 48 MB: zero-transcode stream copy (steps down cleanly if oversized).
    - Non-AAC sources (e.g. YouTube Opus 160k/256k): transcoded to high-bitrate AAC (.m4a) with +faststart.
    """
    if prefetched_cover is not None:
        embed_cover, thumb_path = prefetched_cover
    else:
        embed_cover, thumb_path = _prepare_cover_art(track.album_image_url, work_dir)
    if embed_cover is None and thumb_path is None:
        embedded_raw = _extract_embedded_cover_bytes(src_path)
        if embedded_raw:
            embed_cover, thumb_path = _normalize_cover_bytes(embedded_raw, work_dir)
    tag_headroom = (
        (embed_cover.stat().st_size if embed_cover and embed_cover.exists() else 0) + 128 * 1024
    )
    audio_budget = MAX_UPLOAD_BYTES - tag_headroom
    alac_budget = audio_budget
    est_sec = round(track.duration_ms / 1000) if track.duration_ms else 0
    if est_sec <= 0:
        try:
            mf_probe = MutagenFile(str(src_path))
            if mf_probe and getattr(mf_probe, "info", None) and getattr(mf_probe.info, "length", None):
                est_sec = max(1, round(float(mf_probe.info.length)))
        except Exception:
            est_sec = 0
    audio_m4a = work_dir / "track.m4a"
    codec_label = "AAC 320k"
    target_kbps = preferred_aac_kbps

    try:
        if is_lossless:
            if est_sec > ALAC_SKIP_DURATION_SEC:
                codec_label, target_kbps = _encode_aac_fitting_budget(
                    src_path,
                    audio_m4a,
                    duration_sec=est_sec,
                    audio_budget=audio_budget,
                    preferred_kbps=320,
                )
            else:
                can_copy_alac = False
                if src_path.suffix.lower() == ".m4a":
                    try:
                        info = MP4(str(src_path)).info
                        can_copy_alac = (
                            getattr(info, "codec", "") == "alac"
                            and getattr(info, "bits_per_sample", 16) <= 16
                            and src_path.stat().st_size <= alac_budget
                        )
                    except Exception:
                        can_copy_alac = False
                if can_copy_alac:
                    _run_ffmpeg_audio(src_path, audio_m4a, ["-c:a", "copy"])
                else:
                    _run_ffmpeg_audio(
                        src_path,
                        audio_m4a,
                        ["-c:a", "alac", "-sample_fmt", "s16p", "-ar", "44100"],
                    )
                if audio_m4a.stat().st_size <= alac_budget:
                    codec_label = "ALAC 16-bit"
                    target_kbps = 900
                else:
                    codec_label, target_kbps = _encode_aac_fitting_budget(
                        src_path,
                        audio_m4a,
                        duration_sec=est_sec,
                        audio_budget=audio_budget,
                        preferred_kbps=320,
                    )
        elif copy_if_aac and src_path.stat().st_size <= audio_budget:
            _run_ffmpeg_audio(src_path, audio_m4a, ["-c:a", "copy"])
            codec_label = "AAC"
            target_kbps = 0
        else:
            codec_label, target_kbps = _encode_aac_fitting_budget(
                src_path,
                audio_m4a,
                duration_sec=est_sec,
                audio_budget=audio_budget,
                preferred_kbps=preferred_aac_kbps,
            )
    except Exception as exc:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise RuntimeError(f"ffmpeg container prep failed: {exc}") from exc

    size_bytes = audio_m4a.stat().st_size
    if size_bytes > MAX_UPLOAD_BYTES:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise RuntimeError(
            f"Track size {size_bytes / (1024 * 1024):.1f} MB exceeds 48 MB Telegram bot upload limit"
        )

    duration_sec = _tag_m4a(audio_m4a, track, embed_cover, rich_metadata=rich_metadata)
    final_size = audio_m4a.stat().st_size
    if final_size > MAX_UPLOAD_BYTES:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise RuntimeError(
            f"Tagged track size {final_size / (1024 * 1024):.1f} MB exceeds 48 MB Telegram bot upload limit"
        )

    measured_kbps = target_kbps
    try:
        mp4_info = MP4(str(audio_m4a)).info
        if getattr(mp4_info, "bitrate", None):
            measured_kbps = max(measured_kbps, round(float(mp4_info.bitrate) / 1000.0))
    except Exception:
        pass
    if measured_kbps <= 0 and duration_sec > 0:
        measured_kbps = max(64, round((final_size * 8) / (duration_sec * 1000)))
    if codec_label == "AAC" and measured_kbps >= 220:
        codec_label = f"AAC {measured_kbps}k"

    return PreparedMedia(
        audio_path=audio_m4a,
        thumb_path=thumb_path,
        duration_sec=duration_sec,
        file_size_bytes=final_size,
        work_dir=work_dir,
        codec_label=codec_label,
        bitrate_kbps=measured_kbps,
    )


def prepare_local_media(
    job_id: int,
    track: CsvTrack,
    source_path: Path,
    on_progress: Callable[[TransferProgress], None] | None = None,
    *,
    is_lossless: bool = False,
    rich_metadata: bool = False,
) -> PreparedMedia:
    """Prepare a local audio file for Telegram upload (16-bit ALAC up to 48 MB preferred, adaptive AAC fallback)."""
    track_hash = hashlib.sha1(track.spotify_uri.encode("utf-8")).hexdigest()[:12]
    work_dir = STAGING_ROOT / f"job_{job_id}" / f"{track_hash}_loc"
    work_dir.mkdir(parents=True, exist_ok=True)
    if on_progress is not None:
        src_sz = source_path.stat().st_size if source_path.exists() else 0
        on_progress(TransferProgress(phase="process", done_bytes=src_sz, total_bytes=src_sz))

    copy_if_aac = False
    if (not is_lossless) and source_path.suffix.lower() == ".m4a":
        try:
            codec = str(getattr(MP4(str(source_path)).info, "codec", "") or "").lower()
            copy_if_aac = codec.startswith("mp4a") or codec == "aac"
        except Exception:
            copy_if_aac = False
    return _finalize_m4a_container(
        source_path,
        work_dir,
        track,
        is_lossless=is_lossless,
        copy_if_aac=copy_if_aac,
        rich_metadata=rich_metadata,
    )


def prepare_lossless_dual_output(
    job_id: int,
    track: CsvTrack,
    source_flac: Path,
    on_progress: Callable[[TransferProgress], None] | None = None,
    *,
    rich_metadata: bool = True,
    source_spec: str = "",
) -> PreparedMedia:
    """Dual-artifact lossless packaging: tag untouched native .flac for local vault AND pack 16-bit ALAC .m4a for Telegram."""
    track_hash = hashlib.sha1(track.spotify_uri.encode("utf-8")).hexdigest()[:12]
    work_dir = STAGING_ROOT / f"job_{job_id}" / f"{track_hash}_dual"
    work_dir.mkdir(parents=True, exist_ok=True)
    if on_progress is not None:
        src_sz = source_flac.stat().st_size if source_flac.exists() else 0
        on_progress(TransferProgress(phase="process", done_bytes=src_sz, total_bytes=src_sz))

    embed_cover, thumb_path = _prepare_cover_art(track.album_image_url, work_dir)
    if embed_cover is None and thumb_path is None:
        embedded_raw = _extract_embedded_cover_bytes(source_flac)
        if embedded_raw:
            embed_cover, thumb_path = _normalize_cover_bytes(embedded_raw, work_dir)

    vault_flac = work_dir / "vault_master.flac"
    shutil.copy2(source_flac, vault_flac)
    _tag_flac(vault_flac, track, embed_cover, rich_metadata=rich_metadata)

    prepared = _finalize_m4a_container(
        vault_flac,
        work_dir,
        track,
        is_lossless=True,
        copy_if_aac=False,
        prefetched_cover=(embed_cover, thumb_path),
        rich_metadata=rich_metadata,
    )
    prepared.local_master_path = vault_flac
    prepared.audio_spec = (
        f"{source_spec} -> {prepared.codec_label}" if source_spec else f"FLAC -> {prepared.codec_label}"
    )
    return prepared


def download_and_prepare(
    job_id: int,
    track: CsvTrack,
    yt_url: str,
    on_progress: Callable[[TransferProgress], None] | None = None,
    *,
    cookies_browser: str | None = None,
    cookies_file: str | None = None,
    rich_metadata: bool = False,
) -> PreparedMedia:
    """Download highest-quality audio in parallel with cover-art normalization, remux +faststart, and tag HD art + ISRC."""
    track_hash = hashlib.sha1(track.spotify_uri.encode("utf-8")).hexdigest()[:12]
    work_dir = STAGING_ROOT / f"job_{job_id}" / track_hash
    work_dir.mkdir(parents=True, exist_ok=True)

    cover_future: Future[tuple[Path | None, Path | None]] | None = (
        _COVER_POOL.submit(_prepare_cover_art, track.album_image_url, work_dir)
        if track.album_image_url
        else None
    )

    out_tmpl = str(work_dir / "audio.%(ext)s")
    base_opts: dict[str, object] = {
        "format": (
            "bestaudio[ext=m4a][abr>=256]/bestaudio[acodec^=mp4a][abr>=256]/"
            "bestaudio[abr>=160]/"
            "bestaudio[ext=m4a][abr>=128]/bestaudio[acodec^=mp4a][abr>=128]/"
            "bestaudio[ext=m4a][abr>=96]/bestaudio[acodec^=mp4a][abr>=96]/bestaudio/best"
        ),
        "outtmpl": out_tmpl,
        "quiet": True,
        "no_warnings": True,
        "nocolor": True,
        "noplaylist": True,
        "retries": 4,
        "fragment_retries": 4,
        "concurrent_fragment_downloads": 4,
        "socket_timeout": 20,
    }
    if on_progress is not None:
        last_emit = [0.0]

        def _yt_hook(d: dict[str, Any]) -> None:
            st = d.get("status")
            now = time.monotonic()
            downloaded_b = int(d.get("downloaded_bytes") or 0)
            total_b = int(d.get("total_bytes") or d.get("total_bytes_estimate") or 0)
            if st == "downloading":
                if now - last_emit[0] < 0.15 and downloaded_b < total_b:
                    return
                last_emit[0] = now
                spd = d.get("speed")
                eta = d.get("eta")
                on_progress(
                    TransferProgress(
                        phase="download",
                        done_bytes=downloaded_b,
                        total_bytes=total_b,
                        speed_bps=float(spd) if spd is not None else None,
                        eta_sec=float(eta) if eta is not None else None,
                    )
                )
            elif st == "finished":
                last_emit[0] = now
                final_b = total_b or downloaded_b
                on_progress(
                    TransferProgress(
                        phase="process",
                        done_bytes=final_b,
                        total_bytes=final_b,
                    )
                )

        base_opts["progress_hooks"] = [_yt_hook]
    runtimes = detect_js_runtimes()
    if runtimes:
        base_opts["js_runtimes"] = runtimes
    if cookies_file:
        cookie_path = Path(cookies_file).expanduser()
        if cookie_path.is_file():
            base_opts["cookiefile"] = str(cookie_path)
    elif cookies_browser and cookies_browser.strip():
        base_opts["cookiesfrombrowser"] = (cookies_browser.strip(),)

    def _cleanup_after_failure() -> None:
        if cover_future is not None and not cover_future.cancel() and not cover_future.done():
            cover_future.add_done_callback(lambda _: shutil.rmtree(work_dir, ignore_errors=True))
        else:
            shutil.rmtree(work_dir, ignore_errors=True)

    info: dict[str, Any] = {}
    downloaded: Path | None = None
    last_exc: Exception | None = None
    for attempt in range(2):
        work_dir.mkdir(parents=True, exist_ok=True)
        attempt_opts = dict(base_opts)
        if attempt > 0:
            for partial in work_dir.glob("*.part"):
                partial.unlink(missing_ok=True)
            attempt_opts["nopart"] = True
        try:
            with yt_dlp.YoutubeDL(attempt_opts) as ydl:
                info = ydl.extract_info(yt_url, download=True) or {}
                downloaded = _resolve_downloaded_path(ydl, info, work_dir)
                break
        except Exception as exc:
            clean_msg = _strip_ansi(str(exc))
            if _BOT_CHECK_RE.search(clean_msg):
                _cleanup_after_failure()
                raise BotCheckError(clean_msg) from exc
            last_exc = exc
            if attempt == 0:
                time.sleep(0.6)

    if downloaded is None:
        _cleanup_after_failure()
        clean_err = _strip_ansi(str(last_exc or "unknown error"))
        raise RuntimeError(f"yt-dlp download failed: {clean_err}") from last_exc

    if on_progress is not None:
        dl_size = downloaded.stat().st_size if downloaded.exists() else 0
        on_progress(TransferProgress(phase="process", done_bytes=dl_size, total_bytes=dl_size))

    prefetched_cover: tuple[Path | None, Path | None] = (None, None)
    if cover_future is not None:
        try:
            prefetched_cover = cover_future.result(timeout=45)
        except Exception:
            prefetched_cover = (None, None)
    elif isinstance(info.get("thumbnail"), str) and str(info["thumbnail"]).startswith("http"):
        prefetched_cover = _prepare_cover_art(str(info["thumbnail"]), work_dir)

    acodec = str(info.get("acodec") or "").lower()
    if acodec and acodec != "none":
        is_aac = acodec.startswith("mp4a") or acodec == "aac"
    else:
        is_aac = downloaded.suffix.lower() == ".m4a"
    try:
        src_abr = float(info.get("abr") or 0)
    except (TypeError, ValueError):
        src_abr = 0.0
    preferred_aac_kbps = 320 if src_abr >= 220 else 256
    return _finalize_m4a_container(
        downloaded,
        work_dir,
        track,
        is_lossless=False,
        copy_if_aac=is_aac,
        prefetched_cover=prefetched_cover,
        rich_metadata=rich_metadata,
        preferred_aac_kbps=preferred_aac_kbps,
    )


def _validate_public_http_url(url: str) -> str:
    """Validate that a direct audio URL points exclusively to a public HTTP(S) host."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Direct audio URL must use http or https with a valid hostname")
    host = parsed.hostname.strip().lower()
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        raise ValueError("Refusing to download from local hostname")
    try:
        ip_literal = ipaddress.ip_address(host)
    except ValueError:
        ip_literal = None
    if ip_literal is not None:
        if (
            ip_literal.is_private
            or ip_literal.is_loopback
            or ip_literal.is_link_local
            or ip_literal.is_reserved
            or ip_literal.is_multicast
            or ip_literal.is_unspecified
        ):
            raise ValueError(f"Refusing to download from non-public IP address ({ip_literal})")
        return url.strip()

    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise RuntimeError(f"Could not resolve host '{host}': {exc}") from exc
    for _, _, _, _, sockaddr in infos:
        ip_obj = ipaddress.ip_address(sockaddr[0])
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        ):
            raise ValueError(f"Refusing to download from non-public IP address ({ip_obj})")
    return url.strip()


def _detect_is_lossless_suffix(name: str, content_type: str = "") -> bool:
    low = name.lower()
    ct = content_type.lower()
    return (
        low.endswith((".flac", ".wav", ".aiff", ".aif", ".alac"))
        or "flac" in ct
        or "wav" in ct
        or "aiff" in ct
    )


def download_direct_audio_url(
    job_id: int,
    track: CsvTrack,
    url: str,
    on_progress: Callable[[TransferProgress], None] | None = None,
    *,
    rich_metadata: bool = False,
) -> PreparedMedia:
    """Download a direct HTTP(S) audio file (FLAC/M4A/WAV/MP3) with public-host verification and package to ALAC/AAC."""
    safe_url = _validate_public_http_url(url)
    track_hash = hashlib.sha1(track.spotify_uri.encode("utf-8")).hexdigest()[:12]
    work_dir = STAGING_ROOT / f"job_{job_id}" / f"{track_hash}_url"
    work_dir.mkdir(parents=True, exist_ok=True)

    url_path = urlparse(safe_url).path
    ext = Path(url_path).suffix.lower()
    if ext not in (".flac", ".m4a", ".mp3", ".wav", ".alac", ".aac", ".ogg", ".opus", ".aiff", ".aif"):
        ext = ".audio"
    raw_file = work_dir / f"direct{ext}"

    t0 = time.monotonic()
    downloaded = 0
    content_type = ""
    try:
        with httpx.Client(
            timeout=httpx.Timeout(120.0, connect=20.0),
            follow_redirects=True,
            headers={"User-Agent": "MeloraNode/2.3"},
        ) as client:
            with client.stream("GET", safe_url) as resp:
                resp.raise_for_status()
                _validate_public_http_url(str(resp.url))
                content_type = resp.headers.get("content-type", "")
                total_bytes = int(resp.headers.get("content-length") or 0)
                if total_bytes > MAX_DIRECT_AUDIO_DOWNLOAD_BYTES:
                    raise RuntimeError("Direct audio file exceeds 200 MB safety ceiling")
                if ext == ".audio":
                    if "flac" in content_type.lower():
                        raw_file = work_dir / "direct.flac"
                    elif "mp4" in content_type.lower() or "m4a" in content_type.lower():
                        raw_file = work_dir / "direct.m4a"
                    elif "mpeg" in content_type.lower() or "mp3" in content_type.lower():
                        raw_file = work_dir / "direct.mp3"
                    elif "wav" in content_type.lower():
                        raw_file = work_dir / "direct.wav"
                with raw_file.open("wb") as fh:
                    for chunk in resp.iter_bytes(256 * 1024):
                        if not chunk:
                            continue
                        downloaded += len(chunk)
                        if downloaded > MAX_DIRECT_AUDIO_DOWNLOAD_BYTES:
                            raise RuntimeError("Direct audio stream exceeded 200 MB safety ceiling")
                        fh.write(chunk)
                        if on_progress is not None:
                            elapsed = max(0.05, time.monotonic() - t0)
                            on_progress(
                                TransferProgress(
                                    phase="download",
                                    done_bytes=downloaded,
                                    total_bytes=total_bytes or downloaded,
                                    speed_bps=downloaded / elapsed,
                                )
                            )
    except Exception:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise

    is_lossless = _detect_is_lossless_suffix(raw_file.name, content_type)
    copy_if_aac = (not is_lossless) and raw_file.suffix.lower() == ".m4a"
    return _finalize_m4a_container(
        raw_file,
        work_dir,
        track,
        is_lossless=is_lossless,
        copy_if_aac=copy_if_aac,
        rich_metadata=rich_metadata,
    )


def prepare_override_bytes(
    job_id: int,
    track: CsvTrack,
    raw_bytes: bytes,
    file_name: str,
    *,
    rich_metadata: bool = False,
) -> PreparedMedia:
    """Package raw audio bytes uploaded via Telegram #backend reply into tagged ALAC/AAC."""
    track_hash = hashlib.sha1(track.spotify_uri.encode("utf-8")).hexdigest()[:12]
    work_dir = STAGING_ROOT / f"job_{job_id}" / f"{track_hash}_tg"
    work_dir.mkdir(parents=True, exist_ok=True)
    ext = Path(file_name).suffix.lower() or ".m4a"
    raw_file = work_dir / f"upload{ext}"
    raw_file.write_bytes(raw_bytes)
    is_lossless = _detect_is_lossless_suffix(raw_file.name)
    copy_if_aac = (not is_lossless) and raw_file.suffix.lower() == ".m4a"
    return _finalize_m4a_container(
        raw_file,
        work_dir,
        track,
        is_lossless=is_lossless,
        copy_if_aac=copy_if_aac,
        rich_metadata=rich_metadata,
    )


def purge_all_staging() -> int:
    """Remove all temporary files under ~/.melora/staging and return freed byte count."""
    if not STAGING_ROOT.exists():
        return 0
    total = 0
    for root, _, files in os.walk(STAGING_ROOT):
        for fn in files:
            try:
                total += (Path(root) / fn).stat().st_size
            except OSError:
                pass
    shutil.rmtree(STAGING_ROOT, ignore_errors=True)
    return total
