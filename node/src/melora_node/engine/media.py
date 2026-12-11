"""Zero-transcode M4A downloader (yt-dlp + Deno/Node fallback), parallel ffmpeg art normalizer, mutagen tagger."""

from __future__ import annotations

import atexit
import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

import httpx
import yt_dlp
from mutagen.mp4 import AtomDataType, MP4, MP4Cover, MP4FreeForm

from ..config import STAGING_ROOT
from .parser import CsvTrack

MAX_UPLOAD_BYTES = 48 * 1024 * 1024  # 48 MB guard below Telegram's 50 MB Bot API ceiling
MAX_THUMB_BYTES = 195 * 1024         # Strictly below Telegram's 200 KB thumbnail limit
MAX_EMBED_COVER_BYTES = 512 * 1024   # HD cover art budget embedded directly in M4A covr atom
ALAC_SKIP_DURATION_SEC = 540         # >9m stereo 16-bit/44.1kHz ALAC almost always exceeds 48 MB; encode 256k AAC directly
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_BOT_CHECK_RE = re.compile(
    r"confirm you['’]?re not a bot|sign in to confirm", re.IGNORECASE
)


class BotCheckError(RuntimeError):
    """Raised when YouTube gates downloads behind a sign-in / anti-bot check."""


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


def _prepare_cover_art(cover_url: str, work_dir: Path) -> tuple[Path | None, Path | None]:
    """Return (hd_embed_cover_640, tg_thumbnail_320) generated in a single ffmpeg pass when possible."""
    if not cover_url:
        return None, None
    raw_img = work_dir / "cover_raw.img"
    try:
        raw_img.write_bytes(_download_cover_bytes(cover_url))
    except Exception:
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


def _tag_m4a(audio_path: Path, track: CsvTrack, cover_path: Path | None) -> int:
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
    if cover_path and cover_path.exists():
        mp4["covr"] = [MP4Cover(cover_path.read_bytes(), imageformat=MP4Cover.FORMAT_JPEG)]
    mp4.save()
    return (
        int(round(mp4.info.length))
        if mp4.info and mp4.info.length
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


def _finalize_m4a_container(
    src_path: Path,
    work_dir: Path,
    track: CsvTrack,
    *,
    is_lossless: bool,
    copy_if_aac: bool,
    prefetched_cover: tuple[Path | None, Path | None] | None = None,
) -> PreparedMedia:
    """Package audio as 16-bit ALAC (.m4a) when lossless & <= 48 MB, else 256k AAC (.m4a)."""
    if prefetched_cover is not None:
        embed_cover, thumb_path = prefetched_cover
    else:
        embed_cover, thumb_path = _prepare_cover_art(track.album_image_url, work_dir)
    tag_headroom = (
        (embed_cover.stat().st_size if embed_cover and embed_cover.exists() else 0) + 128 * 1024
    )
    audio_budget = MAX_UPLOAD_BYTES - tag_headroom
    audio_m4a = work_dir / "track.m4a"
    codec_label = "AAC 256k"

    try:
        if is_lossless:
            est_sec = round(track.duration_ms / 1000) if track.duration_ms else 0
            if est_sec > ALAC_SKIP_DURATION_SEC:
                _run_ffmpeg_audio(src_path, audio_m4a, ["-c:a", "aac", "-b:a", "256k"])
                codec_label = "AAC 256k"
            else:
                can_copy_alac = False
                if src_path.suffix.lower() == ".m4a":
                    try:
                        info = MP4(str(src_path)).info
                        can_copy_alac = (
                            getattr(info, "codec", "") == "alac"
                            and getattr(info, "bits_per_sample", 16) <= 16
                            and src_path.stat().st_size <= audio_budget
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
                if audio_m4a.stat().st_size <= audio_budget:
                    codec_label = "ALAC 16-bit"
                else:
                    _run_ffmpeg_audio(src_path, audio_m4a, ["-c:a", "aac", "-b:a", "256k"])
                    codec_label = "AAC 256k"
        elif copy_if_aac:
            _run_ffmpeg_audio(src_path, audio_m4a, ["-c:a", "copy"])
            codec_label = "AAC"
        else:
            _run_ffmpeg_audio(src_path, audio_m4a, ["-c:a", "aac", "-b:a", "256k"])
            codec_label = "AAC 256k"
    except Exception as exc:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise RuntimeError(f"ffmpeg container prep failed: {exc}") from exc

    size_bytes = audio_m4a.stat().st_size
    if size_bytes > MAX_UPLOAD_BYTES:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise RuntimeError(
            f"Track size {size_bytes / (1024 * 1024):.1f} MB exceeds 48 MB Telegram Bot API guard"
        )

    duration_sec = _tag_m4a(audio_m4a, track, embed_cover)
    final_size = audio_m4a.stat().st_size
    if final_size > MAX_UPLOAD_BYTES:
        shutil.rmtree(work_dir, ignore_errors=True)
        raise RuntimeError(
            f"Tagged track size {final_size / (1024 * 1024):.1f} MB exceeds 48 MB Telegram Bot API guard"
        )

    return PreparedMedia(
        audio_path=audio_m4a,
        thumb_path=thumb_path,
        duration_sec=duration_sec,
        file_size_bytes=final_size,
        work_dir=work_dir,
        codec_label=codec_label,
    )


def prepare_local_media(
    job_id: int,
    track: CsvTrack,
    source_path: Path,
    on_progress: Callable[[TransferProgress], None] | None = None,
    *,
    is_lossless: bool = False,
) -> PreparedMedia:
    """Prepare a local audio file for Telegram upload (16-bit ALAC preferred, 256k AAC fallback)."""
    track_hash = hashlib.sha1(track.spotify_uri.encode("utf-8")).hexdigest()[:12]
    work_dir = STAGING_ROOT / f"job_{job_id}" / f"{track_hash}_loc"
    work_dir.mkdir(parents=True, exist_ok=True)
    if on_progress is not None:
        src_sz = source_path.stat().st_size if source_path.exists() else 0
        on_progress(TransferProgress(phase="process", done_bytes=src_sz, total_bytes=src_sz))

    copy_if_aac = (not is_lossless) and source_path.suffix.lower() == ".m4a"
    return _finalize_m4a_container(
        source_path,
        work_dir,
        track,
        is_lossless=is_lossless,
        copy_if_aac=copy_if_aac,
    )


def download_and_prepare(
    job_id: int,
    track: CsvTrack,
    yt_url: str,
    on_progress: Callable[[TransferProgress], None] | None = None,
    *,
    cookies_browser: str | None = None,
    cookies_file: str | None = None,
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
                if cover_future is not None:
                    cover_future.cancel()
                shutil.rmtree(work_dir, ignore_errors=True)
                raise BotCheckError(clean_msg) from exc
            last_exc = exc
            if attempt == 0:
                time.sleep(0.6)

    if downloaded is None:
        if cover_future is not None:
            cover_future.cancel()
        shutil.rmtree(work_dir, ignore_errors=True)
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

    acodec = str(info.get("acodec") or "").lower()
    if acodec and acodec != "none":
        is_aac = acodec.startswith("mp4a") or acodec == "aac"
    else:
        is_aac = downloaded.suffix.lower() == ".m4a"
    return _finalize_m4a_container(
        downloaded,
        work_dir,
        track,
        is_lossless=False,
        copy_if_aac=is_aac,
        prefetched_cover=prefetched_cover,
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
