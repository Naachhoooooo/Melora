"""Shared telemetry models, formatters, and Telegram HTML caption helpers for Melora Node."""

from __future__ import annotations

import html
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlparse

from .parser import CsvTrack


@dataclass
class RunEvent:
    kind: str  # INFO | MATCH | MEDIA | BACKEND | BUNDLE | PUBLISH | WARN | ERROR
    message: str
    timestamp: str = field(default_factory=lambda: time.strftime("%H:%M:%S"))


@dataclass
class LiveSnapshot:
    frontend_title: str = "Unlinked"
    backend_title: str = "Unlinked"
    frontend_rpm: int = 0
    backend_rpm: int = 0
    job_id: int | None = None
    job_type: str = "Idle"
    playlist_name: str = "-"
    playlist_idx: int = 0
    playlist_total: int = 0
    queued_playlists: int = 0
    stage: str = "Idle"
    phase: str = ""
    track_label: str = "-"
    track_meta: str = ""
    track_isrc: str = "-"
    track_cover_url: str = ""
    source_provider: str = ""
    audio_spec: str = ""
    track_size_label: str = "-"
    eta_label: str = "-"
    file_phase: str = "-"
    file_done_bytes: int = 0
    file_total_bytes: int = 0
    file_speed_label: str = "-"
    file_eta_label: str = "-"
    done: int = 0
    total: int = 0
    prefix_note: str = "-"
    cached: int = 0
    uploaded: int = 0
    lossless_count: int = 0
    fallback_count: int = 0
    removed: int = 0
    failed: int = 0
    paused: bool = False
    pause_reason: str = ""
    watch_mode: bool = False
    last_hb_age: int = 0
    completed_jobs: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        return {
            "frontend_title": self.frontend_title,
            "backend_title": self.backend_title,
            "frontend_rpm": self.frontend_rpm,
            "backend_rpm": self.backend_rpm,
            "job_id": self.job_id,
            "job_type": self.job_type,
            "playlist_name": self.playlist_name,
            "playlist_idx": self.playlist_idx,
            "playlist_total": self.playlist_total,
            "queued_playlists": self.queued_playlists,
            "stage": self.stage,
            "phase": self.phase,
            "track_label": self.track_label,
            "track_meta": self.track_meta,
            "track_isrc": self.track_isrc,
            "track_cover_url": self.track_cover_url,
            "source_provider": self.source_provider,
            "audio_spec": self.audio_spec,
            "track_size_label": self.track_size_label,
            "eta_label": self.eta_label,
            "file_phase": self.file_phase,
            "file_done_bytes": self.file_done_bytes,
            "file_total_bytes": self.file_total_bytes,
            "file_speed_label": self.file_speed_label,
            "file_eta_label": self.file_eta_label,
            "done": self.done,
            "total": self.total,
            "prefix_note": self.prefix_note,
            "cached": self.cached,
            "uploaded": self.uploaded,
            "lossless_count": self.lossless_count,
            "fallback_count": self.fallback_count,
            "removed": self.removed,
            "failed": self.failed,
            "paused": self.paused,
            "pause_reason": self.pause_reason,
            "watch_mode": self.watch_mode,
            "last_hb_age": self.last_hb_age,
            "completed_jobs": list(self.completed_jobs),
        }


def _fmt_bytes_short(size_bytes: int) -> str:
    if size_bytes <= 0:
        return "-"
    mb = 1024 * 1024
    if size_bytes >= mb:
        return f"{size_bytes / mb:.2f} MB"
    return f"{max(1, round(size_bytes / 1024))} KB"


def _fmt_eta_seconds(seconds: float) -> str:
    sec = max(1, int(round(seconds)))
    if sec < 60:
        return f"~{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"~{m}m {s:02d}s"
    h, rem_m = divmod(m, 60)
    return f"~{h}h {rem_m:02d}m"


def _fmt_speed_bps(bps: float | None) -> str:
    if bps is None or bps <= 0:
        return "-"
    mb = 1024 * 1024
    if bps >= mb:
        return f"{bps / mb:.1f} MB/s"
    return f"{max(1, round(bps / 1024))} KB/s"


def _fmt_elapsed(seconds: float) -> str:
    sec = max(1, int(seconds))
    m, s = divmod(sec, 60)
    return f"{m}m {s:02d}s" if m else f"{s}s"


def format_playlist_header_html(
    *,
    slug: str,
    display_name: str,
    track_count: int,
    lossless_count: int,
    total_duration_ms: int,
    total_size_bytes: int,
    description: str | None = None,
    status: str = "active",
    syncing: bool = False,
) -> str:
    """Format Swiss-minimal Frontend showcase pinned header card HTML anchored at Message #1."""
    del slug, status
    lossless_pct = round((lossless_count / track_count) * 100) if track_count > 0 else 0
    aac_pct = max(0, 100 - lossless_pct)
    gb = 1024 * 1024 * 1024
    mb = 1024 * 1024
    size_str = (
        f"{total_size_bytes / gb:.2f} GB"
        if total_size_bytes >= gb
        else f"{total_size_bytes / mb:.1f} MB"
        if total_size_bytes > 0
        else "0 MB"
    )
    avg_str = (
        f"{(total_size_bytes / track_count) / mb:.2f} MB"
        if track_count > 0 and total_size_bytes > 0
        else "0 MB"
    )
    if track_count == 0:
        quality = "Pending"
    elif lossless_pct == 100:
        quality = "100% ALAC"
    elif lossless_pct == 0:
        quality = "100% AAC"
    else:
        quality = f"{lossless_pct}% ALAC · {aac_pct}% AAC"
    total_min = max(0, round(total_duration_ms / 60_000))
    h, m = divmod(total_min, 60)
    dur_str = f"{h}h {m:02d}m" if h > 0 else f"{m}m"
    now_ts = int(time.time())
    lines = [f"<b>{html.escape(display_name)}</b>"]
    desc_clean = (description or "").strip()
    if desc_clean:
        lines.append(f"<i>{html.escape(desc_clean)}</i>")
    lines.extend(
        [
            "",
            f"<b>Total Tracks</b> · <code>{track_count}</code>",
            f"<b>Total Runtime</b> · <code>{dur_str}</code>",
            f"<b>Total Size</b> · <code>{html.escape(size_str)}</code>",
            f"<b>Average Size</b> · <code>{html.escape(avg_str)}</code>",
            f"<b>Audio Quality</b> · <code>{html.escape(quality)}</code>",
            "<b>Status</b> · <code>Syncing...</code>"
            if syncing
            else f'<b>Last Synced</b> · <tg-time unix="{now_ts}" format="r">just now</tg-time>',
        ]
    )
    return "\n".join(lines)


def extract_yt_video_id(url: str | None) -> str | None:
    if not url:
        return None
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host == "youtu.be":
        vid = parsed.path.lstrip("/").split("/", 1)[0]
        return vid or None
    if "youtube.com" in host:
        qs_v = parse_qs(parsed.query).get("v", [])
        if qs_v:
            return qs_v[0]
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live"):
            return parts[1]
    return None


def format_backend_caption(
    track: CsvTrack,
    *,
    match_source: str,
    playlist_name: str | None = None,
    file_size_bytes: int | None = None,
    score: float | None = None,
    video_id: str | None = None,
    yt_url: str | None = None,
    codec_label: str | None = None,
) -> str:
    """Format clean Swiss Minimal HTML caption for #backend audio vault messages (<= 1024 chars)."""
    title = (track.title or "").strip() or "Unknown Track"
    if len(title) > 120:
        title = f"{title[:119].rstrip()}…"
    artists = (track.artists or "").strip() or "Unknown Artist"
    if len(artists) > 120:
        artists = f"{artists[:119].rstrip()}…"

    if match_source == "isrc":
        badge = "ISRC"
    elif match_source == "override":
        badge = "OVERRIDE"
    elif match_source in ("lossless", "mirror", "account"):
        if codec_label and codec_label.startswith("ALAC"):
            badge = "FLAC -> ALAC 16-BIT"
        elif codec_label:
            badge = f"LOSSLESS {codec_label.upper()}"
        else:
            badge = "LOSSLESS"
    elif match_source == "local":
        if codec_label and codec_label.startswith("ALAC"):
            badge = "LOCAL 16-BIT"
        elif codec_label:
            badge = f"LOCAL {codec_label.upper()}"
        else:
            badge = "LOCAL"
    elif score is not None:
        badge = f"FUZZY {round(score)}%"
    else:
        badge = match_source.upper()

    meta_parts = [f"<b>Match</b> · <code>{html.escape(badge)}</code>"]
    if track.isrc:
        meta_parts.append(f"<code>{html.escape(track.isrc)}</code>")

    if track.spotify_uri.startswith("spotify:track:"):
        sp_id = track.spotify_uri.split(":", 2)[2]
        sp_url = html.escape(f"https://open.spotify.com/track/{sp_id}", quote=True)
        meta_parts.append(f'<a href="{sp_url}">Spotify</a>')
    elif track.spotify_uri:
        meta_parts.append(f"<code>{html.escape(track.spotify_uri)}</code>")

    resolved_vid = video_id or extract_yt_video_id(yt_url)
    if resolved_vid:
        yt_link = html.escape(f"https://music.youtube.com/watch?v={resolved_vid}", quote=True)
        meta_parts.append(f'<a href="{yt_link}">YouTube</a>')
    elif yt_url and len(yt_url) <= 300:
        yt_link = html.escape(yt_url, quote=True)
        meta_parts.append(f'<a href="{yt_link}">YouTube</a>')

    lines = [
        f"<b>Track</b> · <code>{html.escape(title)}</code>",
        f"<b>Artist</b> · <code>{html.escape(artists)}</code>",
    ]
    alb_clean = (track.album or "").strip()
    if alb_clean:
        if len(alb_clean) > 100:
            alb_clean = f"{alb_clean[:99].rstrip()}…"
        lines.append(f"<b>Album</b> · <code>{html.escape(alb_clean)}</code>")
    if playlist_name and playlist_name.strip():
        pl_clean = playlist_name.strip()
        if len(pl_clean) > 80:
            pl_clean = f"{pl_clean[:79].rstrip()}…"
        lines.append(f"<b>Playlist</b> · <code>{html.escape(pl_clean)}</code>")
    if file_size_bytes and file_size_bytes > 0:
        mb = 1024 * 1024
        size_label = (
            f"{file_size_bytes / mb:.2f} MB"
            if file_size_bytes >= mb
            else f"{max(1, round(file_size_bytes / 1024))} KB"
        )
        lines.append(f"<b>File Size</b> · <code>{html.escape(size_label)}</code>")
    lines.append(" · ".join(meta_parts))
    return "\n".join(lines)
