"""Main async orchestration engine for melora-node."""

from __future__ import annotations

import asyncio
import html
import re
import time
from collections import deque
from urllib.parse import parse_qs, urlparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from ..api_client import WorkerClient
from ..auth import SessionVault
from ..config import NodeConfig
from .bundler import (
    DELETE_WINDOW_SEC,
    ExistingTrackRef,
    TargetTrackRef,
    execute_zero_downtime_rotation,
    plan_bundle_update,
    publish_bundles_to_topic,
)
from .local_lib import LocalLibraryIndex
from .matcher import MatchResult, TrackMatcher
from .media import (
    BotCheckError,
    PreparedMedia,
    close_media_resources,
    TransferProgress,
    download_and_prepare,
    prepare_local_media,
    purge_all_staging,
)
from .parser import (
    CsvTrack,
    ParsedPlaylist,
    extract_selected_from_zip,
    parse_exportify_csv_bytes,
    slug_to_title,
)
from .tg_upload import TelegramMediaClient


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
    track_label: str = "-"
    track_meta: str = ""
    track_isrc: str = "-"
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
    removed: int = 0
    failed: int = 0
    paused: bool = False
    watch_mode: bool = False
    last_hb_age: int = 0
    completed_jobs: list[str] = field(default_factory=list)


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


class NodeRunner:
    def __init__(
        self,
        worker: WorkerClient,
        vault: SessionVault,
        *,
        watch_mode: bool = False,
        on_event: Callable[[RunEvent], None] | None = None,
        on_snapshot: Callable[[LiveSnapshot], None] | None = None,
    ) -> None:
        self.worker = worker
        self.vault = vault
        self.tg = TelegramMediaClient(vault)
        self.matcher = TrackMatcher(
            enable_musicbrainz=getattr(worker.cfg, "enable_musicbrainz_enrichment", False)
        )
        self.local_index = LocalLibraryIndex([])
        self.executor = ThreadPoolExecutor(max_workers=6, thread_name_prefix="melora-media")
        self.snapshot = LiveSnapshot(watch_mode=watch_mode)
        self._on_event = on_event
        self._on_snapshot = on_snapshot
        self._stop_event = asyncio.Event()
        self._abort_job = False
        self._last_hb_ts = time.monotonic()
        self._last_hb_progress: dict[str, Any] | None = None

    def emit(self, kind: str, msg: str) -> None:
        if self._on_event:
            self._on_event(RunEvent(kind=kind, message=msg))

    def push_snapshot(self) -> None:
        self.snapshot.frontend_rpm = self.tg.frontend_limiter.current_rpm()
        self.snapshot.backend_rpm = self.tg.backend_limiter.current_rpm()
        self.snapshot.last_hb_age = int(time.monotonic() - self._last_hb_ts)
        self.snapshot.queued_playlists = max(0, self.snapshot.playlist_total - self.snapshot.playlist_idx)
        if self._on_snapshot:
            self._on_snapshot(self.snapshot)

    def _reset_file_transfer(self, phase: str = "-") -> None:
        self.snapshot.file_phase = phase
        self.snapshot.file_done_bytes = 0
        self.snapshot.file_total_bytes = 0
        self.snapshot.file_speed_label = "-"
        self.snapshot.file_eta_label = "-"

    def _apply_transfer_progress(self, info: TransferProgress) -> None:
        phase_map = {"download": "DL", "process": "PREP", "upload": "UP"}
        self.snapshot.file_phase = phase_map.get(info.phase, "-")
        self.snapshot.file_done_bytes = max(0, info.done_bytes)
        self.snapshot.file_total_bytes = max(0, info.total_bytes)
        if info.total_bytes > 0 and info.phase == "download":
            self.snapshot.track_size_label = _fmt_bytes_short(info.total_bytes)
        self.snapshot.file_speed_label = _fmt_speed_bps(info.speed_bps)
        self.snapshot.file_eta_label = (
            _fmt_eta_seconds(info.eta_sec) if info.eta_sec is not None and info.eta_sec > 0 else "-"
        )
        self.push_snapshot()

    def _make_transfer_cb(
        self, loop: asyncio.AbstractEventLoop
    ) -> Callable[[TransferProgress], None]:
        def _on_prog(info: TransferProgress) -> None:
            try:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(self._apply_transfer_progress, info)
            except RuntimeError:
                pass

        return _on_prog

    def toggle_pause(self) -> None:
        self.snapshot.paused = not self.snapshot.paused
        self.emit("INFO", "Queue paused" if self.snapshot.paused else "Queue resumed")
        self.push_snapshot()

    def request_abort_job(self) -> None:
        self._abort_job = True
        self.emit("WARN", "Abort requested for active job")

    def toggle_watch(self) -> None:
        self.snapshot.watch_mode = not self.snapshot.watch_mode
        self.emit("INFO", f"Watch mode {'enabled' if self.snapshot.watch_mode else 'disabled'}")
        self.push_snapshot()

    def request_shutdown(self) -> None:
        self._stop_event.set()
        self._abort_job = True

    async def _sleep_interruptible(self, seconds: float) -> None:
        if self._stop_event.is_set():
            return
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def close(self) -> None:
        self._stop_event.set()
        self.executor.shutdown(wait=True, cancel_futures=True)
        self.matcher.close()
        close_media_resources()
        await self.tg.aclose()
        await self.worker.end_session()
        await self.worker.aclose()
        purge_all_staging()
        self.vault.clear()

    async def _wait_if_paused(self) -> None:
        while self.snapshot.paused and not self._stop_event.is_set() and not self._abort_job:
            await self._sleep_interruptible(0.5)

    async def _heartbeat_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                active_job_id = self.snapshot.job_id
                progress: dict[str, Any] | None = None
                if active_job_id is not None:
                    candidate = {
                        "playlist": self.snapshot.playlist_name,
                        "playlist_idx": self.snapshot.playlist_idx,
                        "playlist_total": self.snapshot.playlist_total,
                        "queued_playlists": self.snapshot.queued_playlists,
                        "stage": self.snapshot.stage,
                        "track": self.snapshot.track_label,
                        "eta_label": self.snapshot.eta_label,
                        "done": self.snapshot.done,
                        "total": self.snapshot.total,
                        "cached": self.snapshot.cached,
                        "uploaded": self.snapshot.uploaded,
                        "removed": self.snapshot.removed,
                        "failed": self.snapshot.failed,
                        "paused": self.snapshot.paused,
                    }
                    if candidate != self._last_hb_progress:
                        progress = candidate
                        self._last_hb_progress = candidate
                else:
                    self._last_hb_progress = None

                cmd = await self.worker.heartbeat(active_job_id, progress)
                self._last_hb_ts = time.monotonic()
                if cmd == "PAUSE":
                    self.snapshot.paused = True
                    self.emit("INFO", "Remote PAUSE received from /server")
                elif cmd == "RESUME":
                    self.snapshot.paused = False
                    self.emit("INFO", "Remote RESUME received from /server")
                elif cmd == "ABORT_JOB":
                    self._abort_job = True
                    self.emit("WARN", "Remote ABORT_JOB received from /server")
                elif cmd == "SHUTDOWN":
                    self.emit("WARN", "Remote SHUTDOWN received from /server")
                    self.request_shutdown()
            except Exception as exc:
                self.emit("WARN", f"Heartbeat warning: {exc}")
            self.push_snapshot()
            await self._sleep_interruptible(10.0 if self.snapshot.job_id is not None else 25.0)

    async def _await_confirmation(
        self,
        kind: str,
        playlist: str,
        message_html: str,
        ok_label: str,
        skip_label: str,
        alt_label: str | None = None,
        timeout_sec: int = 300,
    ) -> str:
        payload: dict[str, Any] = {
            "kind": kind,
            "playlist": playlist,
            "message_html": message_html,
            "ok_label": ok_label,
            "skip_label": skip_label,
        }
        if alt_label:
            payload["alt_label"] = alt_label
        cid = await self.worker.request_confirm(payload)
        self.emit("WARN", f"Awaiting Telegram decision: {kind} ({playlist})")

        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline and not self._stop_event.is_set() and not self._abort_job:
            decision = await self.worker.poll_confirm(cid)
            if decision:
                self.emit("INFO", f"Decision for {playlist}: {decision}")
                return decision
            await self._sleep_interruptible(4.0)
        return "skip"

    async def run(self) -> None:
        purge_all_staging()
        boot = await self.worker.bootstrap()
        groups = boot["groups"]
        self.snapshot.frontend_title = groups.get("frontendTitle") or "Unlinked"
        self.snapshot.backend_title = groups.get("backendTitle") or "Unlinked"
        self.emit(
            "INFO",
            f"Connected · Frontend={self.snapshot.frontend_title} · Backend={self.snapshot.backend_title}",
        )
        self.push_snapshot()

        hb_task = asyncio.create_task(self._heartbeat_loop())
        try:
            while not self._stop_event.is_set():
                if self.snapshot.paused:
                    await self._sleep_interruptible(2.0)
                    continue

                lease = await self.worker.lease_job()
                job = lease.get("job")
                if not job:
                    if not self.snapshot.watch_mode:
                        self.emit("INFO", "Queue drained. Shutting down cleanly.")
                        break
                    self.snapshot.job_id = None
                    self.snapshot.stage = "Watching for jobs"
                    self.push_snapshot()
                    await self._sleep_interruptible(15.0)
                    continue

                self._abort_job = False
                boot = await self.worker.bootstrap()
                await self._execute_job(job, boot)
        finally:
            self._stop_event.set()
            hb_task.cancel()
            await asyncio.gather(hb_task, return_exceptions=True)

    async def _execute_job(self, job: dict[str, Any], boot: dict[str, Any]) -> None:
        job_id = int(job["id"])
        job_type = str(job["type"])
        started = time.monotonic()

        self._last_hb_progress = None
        self.snapshot.job_id = job_id
        self.snapshot.job_type = job_type
        self.snapshot.cached = 0
        self.snapshot.uploaded = 0
        self.snapshot.removed = 0
        self.snapshot.failed = 0
        self.snapshot.done = 0
        self.snapshot.total = 0
        self.emit("INFO", f"Leased Job #{job_id} ({job_type})")
        self.push_snapshot()

        changelog_sections: list[str] = []
        unchanged_count = 0
        resolved_dl_id: int | None = None
        status = "done"

        try:
            if self.worker.cfg.local_library_dir:
                loop = asyncio.get_running_loop()
                self.local_index = await loop.run_in_executor(
                    self.executor,
                    lambda: LocalLibraryIndex.scan(
                        self.worker.cfg.local_library_dir,
                        previous=self.local_index,
                    ),
                )
                if self.local_index.entries:
                    self.emit(
                        "INFO",
                        f"Indexed {len(self.local_index.entries)} local audio files (Priority 0)",
                    )
            if job_type == "sync":
                changelog_sections, unchanged_count = await self._run_sync_job(job, boot)
            elif job_type in ("soft_rebuild", "hard_rebuild"):
                sec = await self._run_rebuild_job(job, boot, hard=(job_type == "hard_rebuild"))
                if sec:
                    changelog_sections.append(sec)
            elif job_type == "override":
                resolved_dl_id, sec = await self._run_override_job(job, boot)
                if sec:
                    changelog_sections.append(sec)

            if self._abort_job:
                status = "aborted"
        except Exception as exc:
            status = "failed"
            self.emit("ERROR", f"Job #{job_id} failed: {exc}")
            changelog_sections.append(f"<b>Error</b> · <code>{html.escape(str(exc))}</code>")

        # Clear active job_id BEFORE complete_job so heartbeats never overwrite the final card
        cached = self.snapshot.cached
        uploaded = self.snapshot.uploaded
        removed = self.snapshot.removed
        failed = self.snapshot.failed
        self.snapshot.job_id = None
        self._last_hb_progress = None

        elapsed = _fmt_elapsed(time.monotonic() - started)
        header = [
            f"<b>Sync {'Complete' if status == 'done' else status.title()} · Job #{job_id} · {elapsed}</b>",
            f"<code>{cached}</code> cached · <code>{uploaded}</code> uploaded · <code>{removed}</code> removed · <code>{failed}</code> failed",
        ]
        if changelog_sections:
            header.append("")
            header.extend(changelog_sections)
        if unchanged_count > 0:
            header.append("")
            header.append(
                f"<i>{unchanged_count} playlist{'s' if unchanged_count != 1 else ''} unchanged.</i>"
            )

        await self.worker.complete_job(
            {
                "job_id": job_id,
                "status": status,
                "elapsed_label": elapsed,
                "summary": {
                    "cached": cached,
                    "uploaded": uploaded,
                    "removed": removed,
                    "failed": failed,
                },
                "changelog_html": "\n".join(header),
                "dead_letter_resolved_id": resolved_dl_id,
            }
        )
        summary_line = (
            f"Job #{job_id:<3} {job_type:<12} "
            f"{cached} cached · {uploaded} uploaded · "
            f"{removed} removed · {failed} failed"
        )
        self.snapshot.completed_jobs.append(summary_line)
        self.snapshot.stage = "Idle"
        self.push_snapshot()

    async def _detect_rename_candidate(
        self,
        pl: ParsedPlaylist,
        missing_active: dict[str, dict[str, Any]],
        missing_states: dict[str, dict[str, Any]],
    ) -> tuple[str, dict[str, Any], list[ExistingTrackRef]] | None:
        new_uris = {t.spotify_uri for t in pl.tracks}
        if not new_uris:
            return None

        best: tuple[float, str, dict[str, Any], list[ExistingTrackRef]] | None = None
        for cand_slug, cand_pl in missing_active.items():
            state = missing_states.get(cand_slug)
            if state is None:
                state = await self.worker.fetch_playlist_state(cand_slug, [], include_cached=False)
                missing_states[cand_slug] = state
            refs = [ExistingTrackRef(**r) for r in state["playlist_tracks"]]
            old_uris = {r.spotify_uri for r in refs}
            if len(old_uris) < 3:
                continue
            overlap_old = len(new_uris & old_uris) / len(old_uris)
            overlap_new = len(new_uris & old_uris) / len(new_uris)
            if overlap_old >= 0.75 and overlap_new >= 0.50:
                score = (overlap_old + overlap_new) / 2.0
                if best is None or score > best[0]:
                    best = (score, cand_slug, cand_pl, refs)

        if best is None:
            return None

        score, cand_slug, cand_pl, refs = best
        dec = await self._await_confirmation(
            "Possible Playlist Rename",
            pl.display_name,
            (
                f"<b>Possible Playlist Rename · {html.escape(cand_pl['display_name'])}</b>\n"
                f"<code>{html.escape(cand_slug)}</code> → <code>{html.escape(pl.slug)}</code> "
                f"<i>({score * 100:.0f}% track overlap).</i>\n\n"
                "<i>Migrate existing Frontend topic and rename it cleanly, or create a new topic?</i>"
            ),
            "Migrate & Rename Topic",
            "Create New Playlist",
        )
        if dec == "ok":
            return cand_slug, cand_pl, refs
        return None

    async def _apply_removal_policy(
        self,
        missing_active: dict[str, dict[str, Any]],
        policy: str,
        fe_chat: int,
    ) -> list[str]:
        sections: list[str] = []
        if policy not in ("archive", "delete") or not missing_active:
            return sections

        for m_slug, m_pl in missing_active.items():
            if self._abort_job or self._stop_event.is_set():
                break
            title = str(m_pl.get("display_name") or m_slug)
            thread_id = m_pl.get("frontend_thread_id")
            if policy == "archive":
                if thread_id:
                    await self.tg.close_forum_topic(fe_chat, int(thread_id))
                await self.worker.update_playlist_status(m_slug, "archive")
                self.emit("INFO", f"Archived missing playlist: {title}")
                sections.append(
                    f"<b>{html.escape(title)}</b> · <i>Archived (removed from export)</i>"
                )
            elif policy == "delete":
                if thread_id:
                    await self.tg.delete_forum_topic(fe_chat, int(thread_id))
                await self.worker.update_playlist_status(m_slug, "delete")
                self.emit("WARN", f"Deleted missing playlist topic: {title}")
                sections.append(
                    f"<b>{html.escape(title)}</b> · <i>Deleted (removed from export)</i>"
                )
        return sections

    async def _run_sync_job(
        self, job: dict[str, Any], boot: dict[str, Any]
    ) -> tuple[list[str], int]:
        groups = boot["groups"]
        settings = boot["settings"]
        fe_chat = int(groups["frontendChatId"])
        be_chat = int(groups["backendChatId"])
        be_topic = int(groups["topicBackend"])
        payload = job["payload"]

        self.snapshot.stage = "Downloading Exportify archive"
        self.push_snapshot()
        raw = await self.tg.download_file_bytes(job["ingest_file_id"])

        playlists: list[ParsedPlaylist] = (
            extract_selected_from_zip(raw, payload["selected_files"])
            if payload.get("is_zip")
            else [parse_exportify_csv_bytes(payload["file_name"], raw)]
        )

        existing_by_slug = {p["slug"].lower(): p for p in boot["playlists"]}
        archive_slugs = {
            str(s).lower() for s in payload.get("archive_slugs", []) if isinstance(s, str)
        }
        missing_active: dict[str, dict[str, Any]] = {}
        if payload.get("is_zip") and archive_slugs:
            missing_active = {
                slug: pl_row
                for slug, pl_row in existing_by_slug.items()
                if pl_row.get("status") == "active" and slug not in archive_slugs
            }
        missing_states: dict[str, dict[str, Any]] = {}

        self.snapshot.playlist_total = len(playlists)
        sections: list[str] = []
        unchanged = 0

        for idx, pl in enumerate(playlists, start=1):
            if self._abort_job or self._stop_event.is_set():
                break
            await self._wait_if_paused()

            self.snapshot.playlist_idx = idx
            self.snapshot.playlist_name = pl.display_name
            self.snapshot.done = 0
            self.snapshot.total = len(pl.tracks)
            self.push_snapshot()

            db_pl = existing_by_slug.get(pl.slug)
            if pl.skipped_non_tracks > 0:
                self.emit(
                    "INFO",
                    f"{pl.display_name}: skipped {pl.skipped_non_tracks} non-track row(s)",
                )
            if not pl.tracks and not db_pl:
                skip_note = (
                    f"skipped {pl.skipped_non_tracks} non-track row(s)"
                    if pl.skipped_non_tracks > 0
                    else "0 playable tracks"
                )
                self.emit("WARN", f"Skipped {pl.display_name} ({skip_note})")
                sections.append(
                    f"<b>{html.escape(pl.display_name)}</b> · <i>Skipped ({html.escape(skip_note)})</i>"
                )
                continue
            previous_slug: str | None = None
            preloaded_refs: list[ExistingTrackRef] | None = None

            if (
                not db_pl
                and settings.get("renameCheck", True)
                and missing_active
            ):
                renamed = await self._detect_rename_candidate(pl, missing_active, missing_states)
                if renamed:
                    cand_slug, cand_pl, refs = renamed
                    db_pl = cand_pl
                    previous_slug = cand_slug
                    preloaded_refs = refs
                    missing_active.pop(cand_slug, None)
                    if cand_pl.get("frontend_thread_id"):
                        await self.tg.edit_forum_topic(
                            fe_chat,
                            int(cand_pl["frontend_thread_id"]),
                            pl.display_name,
                        )

            if (
                not previous_slug
                and db_pl
                and db_pl.get("last_csv_sha256") == pl.sha256
                and db_pl.get("status") == "active"
                and int(db_pl.get("track_count") or 0) == len(pl.tracks)
            ):
                unchanged += 1
                self.emit("INFO", f"SHA-256 unchanged · skipped {pl.display_name}")
                continue

            display_name = (
                pl.display_name
                if previous_slug
                else (db_pl["display_name"] if db_pl else pl.display_name)
            )
            state = await self.worker.fetch_playlist_state(
                previous_slug or pl.slug, [t.spotify_uri for t in pl.tracks]
            )
            existing_refs = (
                preloaded_refs
                if preloaded_refs is not None
                else [ExistingTrackRef(**r) for r in state["playlist_tracks"]]
            )
            cached_map: dict[str, dict[str, Any]] = state["cached_tracks"]

            # Safety Fuse check (> threshold % removed)
            old_uris = {r.spotify_uri for r in existing_refs}
            new_uris = {t.spotify_uri for t in pl.tracks}
            removed_uris = old_uris - new_uris
            fuse_pct = int(settings.get("massRemovalFuse", 50))
            if fuse_pct > 0 and len(old_uris) >= 5:
                drop_pct = (len(removed_uris) / len(old_uris)) * 100.0
                if drop_pct > fuse_pct:
                    dec = await self._await_confirmation(
                        "Safety Fuse Triggered",
                        display_name,
                        (
                            f"<b>Safety Fuse Triggered · {html.escape(display_name)}</b>\n"
                            f"<i>This export removes</i> <code>{len(removed_uris)} of {len(old_uris)}</code> "
                            f"<i>tracks ({drop_pct:.1f}%), exceeding your {fuse_pct}% threshold.</i>"
                        ),
                        "Confirm Removal",
                        "Keep Existing",
                    )
                    if dec != "ok":
                        self.emit("WARN", f"Skipped {display_name} due to Safety Fuse")
                        continue

            sec = await self._sync_single_playlist(
                job_id=int(job["id"]),
                slug=pl.slug,
                previous_slug=previous_slug,
                display_name=display_name,
                csv_sha256=pl.sha256,
                tracks=pl.tracks,
                existing_refs=existing_refs,
                cached_map=cached_map,
                old_thread_id=db_pl.get("frontend_thread_id") if db_pl else None,
                fe_chat=fe_chat,
                be_chat=be_chat,
                be_topic=be_topic,
                reorder_guard=int(settings.get("reorderGuard", 50)),
                force_rotation=False,
            )
            if sec:
                sections.append(sec)

        if not self._abort_job and not self._stop_event.is_set() and missing_active:
            removal_policy = str(settings.get("removalPolicy", "archive"))
            sections.extend(
                await self._apply_removal_policy(missing_active, removal_policy, fe_chat)
            )

        return sections, unchanged

    async def _run_rebuild_job(
        self, job: dict[str, Any], boot: dict[str, Any], *, hard: bool
    ) -> str:
        groups = boot["groups"]
        fe_chat = int(groups["frontendChatId"])
        be_chat = int(groups["backendChatId"])
        be_topic = int(groups["topicBackend"])
        payload = job["payload"]
        slug = str(payload["playlist_slug"]).lower()
        display_name = str(payload["display_name"])

        db_pl = next((p for p in boot["playlists"] if p["slug"].lower() == slug), None)
        if not db_pl:
            raise RuntimeError(f"Playlist {slug} not found in D1")

        self.snapshot.playlist_idx = 1
        self.snapshot.playlist_total = 1
        self.snapshot.playlist_name = display_name
        self.snapshot.queued_playlists = 0
        self.snapshot.eta_label = "Calculating..."

        state = await self.worker.fetch_playlist_state(slug, [], include_cached=True)
        existing_refs = [ExistingTrackRef(**r) for r in state["playlist_tracks"]]
        all_cached = state["cached_tracks"]
        cached_map: dict[str, dict[str, Any]] = {} if hard else all_cached

        tracks = [
            CsvTrack(
                position=i,
                spotify_uri=r.spotify_uri,
                title=all_cached.get(r.spotify_uri, {}).get("title", r.spotify_uri),
                artists=all_cached.get(r.spotify_uri, {}).get("artists", "Unknown"),
                album=all_cached.get(r.spotify_uri, {}).get("album") or "",
                release_year="",
                album_image_url="",
                duration_ms=int(all_cached.get(r.spotify_uri, {}).get("duration_ms") or 180000),
                isrc=all_cached.get(r.spotify_uri, {}).get("isrc"),
            )
            for i, r in enumerate(existing_refs)
        ]

        return await self._sync_single_playlist(
            job_id=int(job["id"]),
            slug=slug,
            previous_slug=None,
            display_name=display_name,
            csv_sha256=db_pl.get("last_csv_sha256"),
            tracks=tracks,
            existing_refs=existing_refs,
            cached_map=cached_map,
            old_thread_id=db_pl.get("frontend_thread_id"),
            fe_chat=fe_chat,
            be_chat=be_chat,
            be_topic=be_topic,
            reorder_guard=0,
            force_rotation=True,
            pre_approved_rotation=True,
            replace_backend=all_cached if hard else None,
        )

    @staticmethod
    def _stale_backend_msg_id(
        entry: dict[str, Any] | None, new_msg_id: int, now_ts: float
    ) -> int | None:
        if not entry:
            return None
        old_id = entry.get("backend_msg_id")
        if not old_id or int(old_id) <= 0 or int(old_id) == new_msg_id:
            return None
        updated_at = entry.get("updated_at")
        if updated_at is not None and (now_ts - int(updated_at)) >= DELETE_WINDOW_SEC:
            return None
        return int(old_id)

    def _download_media(
        self,
        job_id: int,
        track: CsvTrack,
        yt_url: str,
        transfer_cb: Any,
    ) -> PreparedMedia:
        return download_and_prepare(
            job_id,
            track,
            yt_url,
            transfer_cb,
            cookies_browser=self.worker.cfg.cookies_browser,
            cookies_file=self.worker.cfg.cookies_file,
        )

    def _reload_cookies_config(self) -> None:
        """Best-effort reload of cookies_browser / cookies_file from config.json after BotCheckError pause."""
        try:
            fresh = NodeConfig.load()
            self.worker.cfg.cookies_browser = fresh.cookies_browser
            self.worker.cfg.cookies_file = fresh.cookies_file
        except Exception:
            pass

    def _mirror_audio_to_local(
        self,
        track: CsvTrack,
        *,
        src_path: Path | None = None,
        raw_bytes: bytes | None = None,
        overwrite: bool = False,
        playlist_name: str | None = None,
    ) -> None:
        lib_dir = self.worker.cfg.local_library_dir
        if not (lib_dir and self.worker.cfg.mirror_local_library):
            return
        try:
            self.local_index.archive_file(
                lib_dir,
                track,
                src_path=src_path,
                raw_bytes=raw_bytes,
                overwrite=overwrite,
                layout=getattr(self.worker.cfg, "local_library_layout", "flat"),
                playlist_name=playlist_name,
            )
        except Exception as exc:
            self.emit("WARN", f"Local archive save failed ({track.title}): {exc}")

    async def _run_override_job(
        self, job: dict[str, Any], boot: dict[str, Any]
    ) -> tuple[int | None, str]:
        groups = boot["groups"]
        fe_chat = int(groups["frontendChatId"])
        be_chat = int(groups["backendChatId"])
        be_topic = int(groups["topicBackend"])
        p = job["payload"]
        dl_raw = p.get("dead_letter_id")
        dl_id = int(dl_raw) if dl_raw else None
        slug = str(p.get("playlist_slug") or "").lower()

        track = CsvTrack(
            position=0,
            spotify_uri=p["spotify_uri"],
            title=p["title"],
            artists=p["artists"],
            album="",
            release_year="",
            album_image_url="",
            duration_ms=int(p.get("duration_ms") or 180000),
            isrc=p.get("isrc"),
        )

        self.snapshot.playlist_idx = 1
        self.snapshot.playlist_total = 1
        self.snapshot.playlist_name = slug
        self.snapshot.queued_playlists = 0
        self.snapshot.done = 0
        self.snapshot.total = 1
        self.snapshot.track_label = f"{track.title} — {track.artists}"
        self.snapshot.track_isrc = track.isrc or "None"
        self.snapshot.track_size_label = "Pending"
        self.snapshot.eta_label = "Finalizing..."
        self.snapshot.stage = "Downloading M4A + HD Art"
        self._reset_file_transfer("DL")
        self.push_snapshot()

        loop = asyncio.get_running_loop()
        transfer_cb = self._make_transfer_cb(loop)

        yt_url = p.get("override_url")
        source = "override"
        vid = extract_yt_video_id(yt_url)
        score: float | None = None
        if not yt_url:
            match, reason = await loop.run_in_executor(
                self.executor, self.matcher.match, track
            )
            if not match:
                raise RuntimeError(f"Retry match failed: {reason}")
            yt_url = match.url
            source = match.source
            vid = match.video_id
            score = match.score
            if not track.album_image_url and match.thumb_url:
                track = replace(track, album_image_url=match.thumb_url)

        media = await loop.run_in_executor(
            self.executor, self._download_media, int(job["id"]), track, yt_url, transfer_cb
        )
        self.snapshot.track_size_label = _fmt_bytes_short(media.file_size_bytes)
        self.snapshot.stage = "Uploading to #backend"
        self._reset_file_transfer("UP")
        self.push_snapshot()
        try:
            db_pl_match = next(
                (pl for pl in boot["playlists"] if pl["slug"].lower() == slug), None
            )
            pl_label = str(db_pl_match["display_name"]) if db_pl_match else slug_to_title(slug)
            caption = format_backend_caption(
                track,
                match_source=source,
                playlist_name=pl_label,
                file_size_bytes=media.file_size_bytes,
                score=score,
                video_id=vid,
                yt_url=yt_url,
            )
            up = await self.tg.upload_to_backend(
                be_chat,
                be_topic,
                audio_path=media.audio_path,
                thumb_path=media.thumb_path,
                title=track.title,
                performer=track.artists,
                duration_sec=media.duration_sec,
                caption=caption,
                on_progress=self._apply_transfer_progress,
            )
            self._mirror_audio_to_local(
                track,
                src_path=media.audio_path,
                overwrite=True,
                playlist_name=pl_label,
            )
            await self.worker.commit_tracks(
                [
                    {
                        "spotify_uri": track.spotify_uri,
                        "isrc": track.isrc,
                        "title": track.title,
                        "artists": track.artists,
                        "album": track.album or None,
                        "duration_ms": track.duration_ms,
                        "yt_video_id": vid,
                        "backend_file_id": up.file_id,
                        "backend_msg_id": up.message_id,
                        "file_size_bytes": up.file_size_bytes,
                        "match_source": source,
                    }
                ]
            )
            stale_id = self._stale_backend_msg_id(
                {"backend_msg_id": p.get("old_backend_msg_id"), "updated_at": p.get("old_updated_at")},
                up.message_id,
                time.time(),
            )
            if stale_id:
                await self.tg.delete_messages_batched(be_chat, [stale_id], ignore_errors=True)
                self.emit("BACKEND", f"Removed superseded #{stale_id} from #backend")
            self.snapshot.uploaded += 1
            self.snapshot.done = 1
            self.emit(
                "BACKEND", f"Override indexed: {track.title} ({up.file_size_bytes // 1024} KB)"
            )
        finally:
            media.cleanup()

        # Auto-publish resolved override track into active Frontend playlist topics
        raw_slugs = p.get("affected_slugs") or ([slug] if slug else [])
        target_slugs = [str(s).lower() for s in raw_slugs if str(s).strip()]
        pl_by_slug = {pl["slug"].lower(): pl for pl in boot["playlists"]}
        updated_playlists: list[str] = []
        fe_note = "<i>Backend indexed</i>"

        for target_slug in target_slugs:
            db_pl = pl_by_slug.get(target_slug)
            if not (db_pl and db_pl.get("status") == "active" and db_pl.get("frontend_thread_id")):
                continue
            state = await self.worker.fetch_playlist_state(target_slug, [], include_cached=True)
            existing_refs = [ExistingTrackRef(**r) for r in state["playlist_tracks"]]
            all_cached = state["cached_tracks"]
            targets: list[TargetTrackRef] = []
            replaced = False
            for r in existing_refs:
                if r.spotify_uri == track.spotify_uri:
                    targets.append(
                        TargetTrackRef(
                            position=len(targets),
                            spotify_uri=r.spotify_uri,
                            backend_file_id=up.file_id,
                            file_size_bytes=up.file_size_bytes,
                        )
                    )
                    replaced = True
                elif r.spotify_uri in all_cached:
                    c = all_cached[r.spotify_uri]
                    targets.append(
                        TargetTrackRef(
                            position=len(targets),
                            spotify_uri=r.spotify_uri,
                            backend_file_id=c["backend_file_id"],
                            file_size_bytes=int(c.get("file_size_bytes") or 0),
                        )
                    )
            if not replaced and target_slug == slug:
                targets.append(
                    TargetTrackRef(
                        position=len(targets),
                        spotify_uri=track.spotify_uri,
                        backend_file_id=up.file_id,
                        file_size_bytes=up.file_size_bytes,
                    )
                )

            # Flag the overridden URI as dirty so in-place #backend replacements republish affected bundles
            plan = plan_bundle_update(
                existing_refs,
                targets,
                force_dirty_uris={track.spotify_uri},
            )
            old_tid = int(db_pl["frontend_thread_id"])
            disp = str(db_pl["display_name"])
            if plan.republish_count > 0:
                total_sz = sum(t.file_size_bytes for t in targets)

                async def _commit_override_rotation(new_tid: int, all_rows: list[dict[str, Any]]) -> None:
                    await self.worker.commit_playlist(
                        {
                            "slug": target_slug,
                            "display_name": disp,
                            "frontend_thread_id": new_tid,
                            "status": "active",
                            "csv_sha256": None,
                            "total_size_bytes": total_sz,
                            "tracks": all_rows,
                        }
                    )

                needs_rot = plan.needs_topic_rotation
                if not needs_rot and plan.stale_msg_ids:
                    try:
                        await self.tg.delete_messages_batched(fe_chat, plan.stale_msg_ids)
                    except RuntimeError as exc:
                        if "can't be deleted" in str(exc).lower():
                            needs_rot = True
                        else:
                            raise

                if needs_rot:
                    dec = await self._await_confirmation(
                        "Topic Rotation Required",
                        disp,
                        (
                            f"<b>Topic Rotation Required · {html.escape(disp)}</b>\n"
                            "<i>Updating this override affects a bundle older than 47 hours.</i>"
                        ),
                        "Rotate Topic",
                        "Backend Only",
                    )
                    if dec == "ok":
                        await execute_zero_downtime_rotation(
                            self.tg,
                            fe_chat,
                            old_tid,
                            disp,
                            targets,
                            on_before_delete_old=_commit_override_rotation,
                        )
                        updated_playlists.append(disp)
                else:
                    new_tail = await publish_bundles_to_topic(
                        self.tg,
                        fe_chat,
                        old_tid,
                        plan.tail_targets,
                        start_position=plan.unchanged_prefix_count,
                    )
                    await self.worker.commit_playlist(
                        {
                            "slug": target_slug,
                            "display_name": disp,
                            "frontend_thread_id": old_tid,
                            "status": "active",
                            "csv_sha256": None,
                            "total_size_bytes": total_sz,
                            "replace_from_position": plan.unchanged_prefix_count,
                            "track_count": len(targets),
                            "tracks": new_tail,
                        }
                    )
                    updated_playlists.append(disp)

        if updated_playlists:
            fe_note = f"<i>Published to {html.escape(', '.join(updated_playlists))}</i>"

        return dl_id, f"<b>Override Indexed</b> · <code>{html.escape(track.title)}</code> · {fe_note}"

    async def _sync_single_playlist(
        self,
        *,
        job_id: int,
        slug: str,
        previous_slug: str | None,
        display_name: str,
        csv_sha256: str | None,
        tracks: list[CsvTrack],
        existing_refs: list[ExistingTrackRef],
        cached_map: dict[str, dict[str, Any]],
        old_thread_id: int | None,
        fe_chat: int,
        be_chat: int,
        be_topic: int,
        reorder_guard: int,
        force_rotation: bool,
        pre_approved_rotation: bool = False,
        replace_backend: dict[str, dict[str, Any]] | None = None,
    ) -> str:
        loop = asyncio.get_running_loop()
        resolved_targets: list[TargetTrackRef] = []
        diff_lines: list[str] = []
        playlist_failed = 0
        playlist_cached = 0
        playlist_uploaded = 0
        old_uris = {r.spotify_uri for r in existing_refs}
        new_uris = {t.spotify_uri for t in tracks}
        removed_count = len(old_uris - new_uris)
        self.snapshot.removed += removed_count

        pending_track_commits: list[dict[str, Any]] = []
        stale_be_msg_ids: list[int] = []
        commit_lock = asyncio.Lock()
        active_commit_task: asyncio.Task[None] | None = None
        last_commit_ts = time.monotonic()
        COMMIT_BATCH_SIZE = 10
        COMMIT_MAX_AGE_SEC = 15.0
        PREFETCH_DEPTH = 2
        now_ts = time.time()
        track_durations: deque[float] = deque(maxlen=15)
        self.snapshot.eta_label = "Calculating..." if tracks else "-"

        async def _flush_pending_commits(*, raise_on_error: bool = False) -> None:
            nonlocal last_commit_ts
            async with commit_lock:
                if not pending_track_commits:
                    return
                batch = list(pending_track_commits)
                stale_batch = list(stale_be_msg_ids)
                try:
                    await self.worker.commit_tracks(batch)
                    del pending_track_commits[: len(batch)]
                    last_commit_ts = time.monotonic()
                    if stale_batch:
                        await self.tg.delete_messages_batched(
                            be_chat, stale_batch, ignore_errors=True
                        )
                        del stale_be_msg_ids[: len(stale_batch)]
                except Exception as exc:
                    if raise_on_error:
                        raise
                    self.emit("WARN", f"Deferred track commit (will retry): {exc}")

        def _update_eta(done_idx: int, iter_t0: float, *, min_sec: float = 0.2) -> None:
            self.snapshot.done = done_idx + 1
            track_durations.append(max(min_sec, time.monotonic() - iter_t0))
            rem = max(0, len(tracks) - (done_idx + 1))
            if rem == 0:
                self.snapshot.eta_label = "Finalizing..."
            elif len(track_durations) >= 2:
                avg_s = sum(track_durations) / len(track_durations)
                self.snapshot.eta_label = _fmt_eta_seconds(avg_s * rem)

        async def _prepare_uncached(
            cand: CsvTrack, progress_cb: Any
        ) -> tuple[str, Any, PreparedMedia | None]:
            local_hit = await loop.run_in_executor(self.executor, self.local_index.find, cand)
            if local_hit is not None:
                try:
                    prep = await loop.run_in_executor(
                        self.executor,
                        lambda: prepare_local_media(
                            job_id,
                            cand,
                            local_hit.path,
                            progress_cb,
                            is_lossless=local_hit.is_lossless,
                        ),
                    )
                    m_local = MatchResult(
                        video_id="",
                        url="",
                        source="local",
                        score=100.0,
                        matched_title=local_hit.path.name,
                    )
                    return "ok", m_local, prep
                except Exception as exc:
                    self.emit(
                        "WARN",
                        f"Local file prep failed ({local_hit.path.name}): {exc}; falling back to YouTube",
                    )

            match, reason = await loop.run_in_executor(self.executor, self.matcher.match, cand)
            if not match:
                return "match_fail", reason, None
            dl_track = (
                replace(cand, album_image_url=match.thumb_url)
                if not cand.album_image_url and match.thumb_url
                else cand
            )
            try:
                prep = await loop.run_in_executor(
                    self.executor,
                    self._download_media,
                    job_id,
                    dl_track,
                    match.url,
                    progress_cb,
                )
                return "ok", match, prep
            except BotCheckError as exc:
                return "bot_check", (match, str(exc)), None
            except Exception as exc:
                return "dl_fail", (match, str(exc)[:180]), None

        prefetch_queue: dict[int, asyncio.Task[tuple[str, Any, PreparedMedia | None]]] = {}

        async def _cancel_all_prefetches() -> None:
            if not prefetch_queue:
                return
            items = list(prefetch_queue.values())
            prefetch_queue.clear()
            for task in items:
                if not task.done():
                    task.cancel()
            for task in items:
                try:
                    _, _, orphan = await task
                    if orphan is not None:
                        orphan.cleanup()
                except BaseException:
                    pass

        def _schedule_prefetches(current_idx: int) -> None:
            if self.snapshot.paused or self._abort_job or self._stop_event.is_set():
                return
            scheduled_uris = {tracks[current_idx].spotify_uri}
            for p_idx in prefetch_queue:
                scheduled_uris.add(tracks[p_idx].spotify_uri)
            scan = current_idx + 1
            while scan < len(tracks) and len(prefetch_queue) < PREFETCH_DEPTH:
                cand = tracks[scan]
                if (
                    scan not in prefetch_queue
                    and cand.spotify_uri not in cached_map
                    and cand.spotify_uri not in scheduled_uris
                ):
                    scheduled_uris.add(cand.spotify_uri)
                    prefetch_queue[scan] = asyncio.create_task(_prepare_uncached(cand, None))
                scan += 1

        # Bounded backfill queue prevents unbounded Task RAM growth on large cached playlists
        backfill_queue: asyncio.Queue[tuple[CsvTrack, str] | None] = asyncio.Queue(maxsize=32)
        backfill_workers: list[asyncio.Task[None]] = []
        backfill_enabled = bool(
            self.worker.cfg.local_library_dir and self.worker.cfg.mirror_local_library
        )
        lib_layout = getattr(self.worker.cfg, "local_library_layout", "flat")

        async def _backfill_worker() -> None:
            while True:
                item = await backfill_queue.get()
                try:
                    if item is None:
                        return
                    tr, fid = item
                    if self._stop_event.is_set() or self._abort_job:
                        continue
                    already = await loop.run_in_executor(self.executor, self.local_index.find, tr)
                    if already is not None:
                        if lib_layout == "playlist" and self.worker.cfg.local_library_dir:
                            target_dir = self.local_index.resolve_target_dir(
                                self.worker.cfg.local_library_dir,
                                tr,
                                lib_layout,
                                playlist_name=display_name,
                            )
                            try:
                                in_target = already.path.parent.resolve() == target_dir.resolve()
                            except OSError:
                                in_target = already.path.parent == target_dir
                            if in_target:
                                continue
                            if already.path.suffix.lower() == ".m4a" and not already.is_lossless:
                                await loop.run_in_executor(
                                    self.executor,
                                    lambda t=tr, p=already.path: self._mirror_audio_to_local(
                                        t, src_path=p, playlist_name=display_name
                                    ),
                                )
                                continue
                        else:
                            continue
                    raw = await self.tg.download_file_bytes(fid)
                    await loop.run_in_executor(
                        self.executor,
                        lambda t=tr, b=raw: self._mirror_audio_to_local(
                            t, raw_bytes=b, playlist_name=display_name
                        ),
                    )
                except Exception as exc:
                    if item is not None:
                        self.emit("WARN", f"Local backfill skipped ({item[0].title}): {exc}")
                finally:
                    backfill_queue.task_done()

        if backfill_enabled:
            backfill_workers = [asyncio.create_task(_backfill_worker()) for _ in range(2)]

        normal_completion = False
        try:
            for idx, track in enumerate(tracks):
                if self._abort_job or self._stop_event.is_set():
                    return ""
                await self._wait_if_paused()
                iter_t0 = time.monotonic()

                self.snapshot.track_label = f"{track.title} — {track.artists}"
                self.snapshot.track_isrc = track.isrc or "None"
                cached = cached_map.get(track.spotify_uri)
                if cached:
                    cached_size = int(cached.get("file_size_bytes") or 0)
                    if backfill_enabled and 0 < cached_size <= 19 * 1024 * 1024:
                        await backfill_queue.put((track, str(cached["backend_file_id"])))
                    playlist_cached += 1
                    self.snapshot.cached += 1
                    self.snapshot.stage = "Reusing #backend cache"
                    self.snapshot.track_size_label = (
                        _fmt_bytes_short(cached_size) if cached_size > 0 else "Cached"
                    )
                    self._reset_file_transfer("CACHED")
                    _update_eta(idx, iter_t0, min_sec=0.02)
                    if track.spotify_uri not in old_uris:
                        diff_lines.append(
                            f"~ {html.escape(track.title)} — {html.escape(track.artists)} (cached)"
                        )
                    resolved_targets.append(
                        TargetTrackRef(
                            position=len(resolved_targets),
                            spotify_uri=track.spotify_uri,
                            backend_file_id=cached["backend_file_id"],
                            file_size_bytes=cached_size,
                        )
                    )
                    self.push_snapshot()
                    continue

                if idx in prefetch_queue:
                    task = prefetch_queue.pop(idx)
                    if not task.done():
                        self.snapshot.track_size_label = "Pending"
                        self.snapshot.stage = "Preparing Next Track"
                        self._reset_file_transfer("DL")
                        self.push_snapshot()
                    prep_kind, prep_info, media = await task
                    if prep_kind in ("ok", "bot_check", "dl_fail"):
                        m_obj = prep_info[0] if isinstance(prep_info, tuple) else prep_info
                        isrc_tag = f" · {track.isrc}" if track.isrc else ""
                        if m_obj.source == "local":
                            codec_tag = media.codec_label if media else "LOCAL"
                            self.emit(
                                "MATCH",
                                f"LOCAL {codec_tag} · {track.title}{isrc_tag} ({m_obj.matched_title})",
                            )
                            self.snapshot.track_meta = f"LOCAL · {codec_tag}"
                        else:
                            self.emit(
                                "MATCH",
                                f"{m_obj.source.upper()} {m_obj.score:.0f}% · {track.title}{isrc_tag} (yt:{m_obj.video_id})",
                            )
                            self.snapshot.track_meta = f"{m_obj.source.upper()} · yt:{m_obj.video_id}"
                else:
                    self.snapshot.track_size_label = "Pending"
                    self.snapshot.stage = "Matching Audio"
                    self._reset_file_transfer("-")
                    self.push_snapshot()

                    local_hit = await loop.run_in_executor(self.executor, self.local_index.find, track)
                    prep_kind = ""
                    prep_info = None
                    media = None
                    if local_hit is not None:
                        isrc_tag = f" · {track.isrc}" if track.isrc else ""
                        self.snapshot.stage = (
                            "Packaging 16-bit ALAC" if local_hit.is_lossless else "Packaging Local Audio"
                        )
                        self._reset_file_transfer("PREP")
                        self.push_snapshot()
                        try:
                            media = await loop.run_in_executor(
                                self.executor,
                                lambda: prepare_local_media(
                                    job_id,
                                    track,
                                    local_hit.path,
                                    self._make_transfer_cb(loop),
                                    is_lossless=local_hit.is_lossless,
                                ),
                            )
                            m_local = MatchResult(
                                video_id="",
                                url="",
                                source="local",
                                score=100.0,
                                matched_title=local_hit.path.name,
                            )
                            self.emit(
                                "MATCH",
                                f"LOCAL {media.codec_label} · {track.title}{isrc_tag} ({local_hit.path.name})",
                            )
                            self.snapshot.track_meta = f"LOCAL · {media.codec_label}"
                            prep_kind, prep_info = "ok", m_local
                        except Exception as exc:
                            self.emit(
                                "WARN",
                                f"Local file prep failed ({local_hit.path.name}): {exc}; falling back to YouTube",
                            )
                            media = None

                    if prep_kind != "ok":
                        match, reason = await loop.run_in_executor(
                            self.executor, self.matcher.match, track
                        )
                        if not match:
                            prep_kind, prep_info, media = "match_fail", reason, None
                        else:
                            isrc_tag = f" · {track.isrc}" if track.isrc else ""
                            self.emit(
                                "MATCH",
                                f"{match.source.upper()} {match.score:.0f}% · {track.title}{isrc_tag} (yt:{match.video_id})",
                            )
                            self.snapshot.stage = "Downloading M4A + HD Art"
                            self.snapshot.track_meta = f"{match.source.upper()} · yt:{match.video_id}"
                            self._reset_file_transfer("DL")
                            self.push_snapshot()
                            dl_track = (
                                replace(track, album_image_url=match.thumb_url)
                                if not track.album_image_url and match.thumb_url
                                else track
                            )
                            transfer_cb = self._make_transfer_cb(loop)
                            try:
                                media = await loop.run_in_executor(
                                    self.executor,
                                    self._download_media,
                                    job_id,
                                    dl_track,
                                    match.url,
                                    transfer_cb,
                                )
                                prep_kind, prep_info = "ok", match
                            except BotCheckError as exc:
                                prep_kind, prep_info, media = "bot_check", (match, str(exc)), None
                            except Exception as exc:
                                prep_kind, prep_info, media = "dl_fail", (match, str(exc)[:180]), None

                if prep_kind == "match_fail":
                    reason = str(prep_info)
                    self.snapshot.failed += 1
                    playlist_failed += 1
                    self.emit("WARN", f"{track.title} · {reason} -> #dead-letter")
                    await self.worker.report_dead_letter(
                        {
                            "playlist_slug": slug,
                            "playlist_name": display_name,
                            "spotify_uri": track.spotify_uri,
                            "title": track.title,
                            "artists": track.artists,
                            "isrc": track.isrc,
                            "duration_ms": track.duration_ms,
                            "reason": reason,
                        }
                    )
                    _schedule_prefetches(idx)
                    _update_eta(idx, iter_t0)
                    self.push_snapshot()
                    continue

                if prep_kind == "bot_check":
                    # Stop lookahead immediately so queued tracks do not hammer YouTube during sign-in gate
                    await _cancel_all_prefetches()
                    match, bot_err = prep_info
                    dl_track = (
                        replace(track, album_image_url=match.thumb_url)
                        if not track.album_image_url and match.thumb_url
                        else track
                    )
                    transfer_cb = self._make_transfer_cb(loop)
                    while True:
                        self.snapshot.paused = True
                        self.snapshot.stage = "Paused · YouTube Sign-In Check"
                        self._reset_file_transfer("-")
                        self.emit(
                            "WARN",
                            f"YouTube sign-in check triggered on '{track.title}'. Refresh cookies in config.json or switch IP, then press Resume. ({bot_err})",
                        )
                        self.push_snapshot()
                        await self._wait_if_paused()
                        if self._abort_job or self._stop_event.is_set():
                            return ""
                        self._reload_cookies_config()
                        self.snapshot.stage = "Downloading M4A + HD Art"
                        self._reset_file_transfer("DL")
                        self.push_snapshot()
                        try:
                            media = await loop.run_in_executor(
                                self.executor,
                                self._download_media,
                                job_id,
                                dl_track,
                                match.url,
                                transfer_cb,
                            )
                            prep_kind, prep_info = "ok", match
                            break
                        except BotCheckError as exc:
                            bot_err = str(exc)
                        except Exception as exc:
                            prep_kind, prep_info, media = "dl_fail", (match, str(exc)[:180]), None
                            break

                if prep_kind == "dl_fail" or media is None:
                    dl_failed_reason = (
                        prep_info[1] if isinstance(prep_info, tuple) else "Download failed"
                    )
                    self.snapshot.failed += 1
                    playlist_failed += 1
                    self.emit("WARN", f"Download failed ({track.title}): {dl_failed_reason}")
                    await self.worker.report_dead_letter(
                        {
                            "playlist_slug": slug,
                            "playlist_name": display_name,
                            "spotify_uri": track.spotify_uri,
                            "title": track.title,
                            "artists": track.artists,
                            "isrc": track.isrc,
                            "duration_ms": track.duration_ms,
                            "reason": dl_failed_reason or "Download failed",
                        }
                    )
                    _schedule_prefetches(idx)
                    _update_eta(idx, iter_t0)
                    self.push_snapshot()
                    continue

                match = prep_info
                try:
                    # Maintain 2-track lookahead while uploading current track to Telegram
                    _schedule_prefetches(idx)

                    size_str = _fmt_bytes_short(media.file_size_bytes)
                    self.snapshot.stage = "Uploading to #backend"
                    self.snapshot.track_size_label = size_str
                    self.snapshot.track_meta = f"{media.codec_label} · {size_str}"
                    self._reset_file_transfer("UP")
                    self.snapshot.file_total_bytes = media.file_size_bytes
                    self.push_snapshot()
                    caption = format_backend_caption(
                        track,
                        match_source=match.source,
                        playlist_name=display_name,
                        file_size_bytes=media.file_size_bytes,
                        score=match.score,
                        video_id=match.video_id or None,
                        yt_url=match.url or None,
                        codec_label=media.codec_label,
                    )
                    up = await self.tg.upload_to_backend(
                        be_chat,
                        be_topic,
                        audio_path=media.audio_path,
                        thumb_path=media.thumb_path,
                        title=track.title,
                        performer=track.artists,
                        duration_sec=media.duration_sec,
                        caption=caption,
                        on_progress=self._apply_transfer_progress,
                    )
                    self.emit(
                        "BACKEND",
                        f"#{up.message_id} · {track.title} · {_fmt_bytes_short(up.file_size_bytes)}",
                    )
                    if match.source != "local" or (lib_layout == "playlist" and backfill_enabled):
                        await loop.run_in_executor(
                            self.executor,
                            lambda tr=track, ap=media.audio_path: self._mirror_audio_to_local(
                                tr, src_path=ap, playlist_name=display_name
                            ),
                        )
                    cached_map[track.spotify_uri] = {
                        "backend_file_id": up.file_id,
                        "file_size_bytes": up.file_size_bytes,
                    }
                    pending_track_commits.append(
                        {
                            "spotify_uri": track.spotify_uri,
                            "isrc": track.isrc,
                            "title": track.title,
                            "artists": track.artists,
                            "album": track.album or None,
                            "duration_ms": track.duration_ms,
                            "yt_video_id": match.video_id or None,
                            "backend_file_id": up.file_id,
                            "backend_msg_id": up.message_id,
                            "file_size_bytes": up.file_size_bytes,
                            "match_source": match.source,
                        }
                    )
                    if replace_backend:
                        stale_id = self._stale_backend_msg_id(
                            replace_backend.get(track.spotify_uri), up.message_id, now_ts
                        )
                        if stale_id:
                            stale_be_msg_ids.append(stale_id)

                    # Batch D1 track commits (every 10 tracks or 15s) to cut Worker calls & auth_nonces by ~90%
                    should_flush = (
                        len(pending_track_commits) >= COMMIT_BATCH_SIZE
                        or (time.monotonic() - last_commit_ts) >= COMMIT_MAX_AGE_SEC
                    )
                    if should_flush and (active_commit_task is None or active_commit_task.done()):
                        if active_commit_task is not None and active_commit_task.done():
                            await active_commit_task
                        active_commit_task = asyncio.create_task(_flush_pending_commits())

                    playlist_uploaded += 1
                    self.snapshot.uploaded += 1
                    diff_lines.append(f"+ {html.escape(track.title)} — {html.escape(track.artists)}")
                    resolved_targets.append(
                        TargetTrackRef(
                            position=len(resolved_targets),
                            spotify_uri=track.spotify_uri,
                            backend_file_id=up.file_id,
                            file_size_bytes=up.file_size_bytes,
                        )
                    )
                finally:
                    media.cleanup()
                    _update_eta(idx, iter_t0)
                    self.push_snapshot()
            normal_completion = True
        finally:
            await _cancel_all_prefetches()
            if active_commit_task is not None:
                try:
                    await active_commit_task
                except Exception as exc:
                    self.emit("WARN", f"Deferred track commit check: {exc}")
            if backfill_workers:
                for _ in backfill_workers:
                    await backfill_queue.put(None)
                await asyncio.gather(*backfill_workers, return_exceptions=True)
            if not normal_completion and pending_track_commits:
                try:
                    await _flush_pending_commits(raise_on_error=False)
                except Exception:
                    pass

        # P0 Safety Gate: Guarantee every uploaded track exists in D1 BEFORE mutating Frontend topics
        if pending_track_commits:
            await _flush_pending_commits(raise_on_error=True)

        plan = plan_bundle_update(
            existing_refs,
            resolved_targets,
            force_full_rotation=force_rotation,
        )

        if plan.republish_count == 0 and old_thread_id is not None and not previous_slug:
            return ""

        if plan.needs_topic_rotation and old_thread_id is not None and not pre_approved_rotation:
            est_min = max(1, (len(resolved_targets) + 19) // 20)
            bundles = (len(resolved_targets) + 9) // 10
            dec = await self._await_confirmation(
                "Topic Rotation Required",
                display_name,
                (
                    f"<b>Topic Rotation Required · {html.escape(display_name)}</b>\n"
                    "<i>This edit affects tracks older than 47 hours, which Telegram blocks bots from deleting in place.</i>\n\n"
                    f"<b>Tracks to Republish</b> · <code>{len(resolved_targets)} tracks</code> <i>({bundles} bundles)</i>\n"
                    f"<b>Estimated Time</b> · <code>~{est_min} minutes</code>\n"
                    "<i>Melora will build a fresh topic from Backend in exact CSV order, then replace the old topic with zero downtime.</i>"
                ),
                "Rotate Topic",
                "Skip Playlist",
            )
            if dec != "ok":
                self.emit("WARN", f"Topic rotation skipped for {display_name}")
                return f"<b>{html.escape(display_name)}</b> · <i>Rotation skipped</i>"

        elif (
            not plan.needs_topic_rotation
            and reorder_guard > 0
            and plan.republish_count > reorder_guard
            and len(plan.stale_msg_ids) > 0
        ):
            est_min = max(1, (plan.republish_count + 19) // 20)
            dec = await self._await_confirmation(
                "Reorder Guard",
                display_name,
                (
                    f"<b>Reorder Guard · {html.escape(display_name)}</b>\n"
                    f"<i>This edit requires republishing</i> <code>{plan.republish_count} tracks</code> "
                    f"<i>(~{est_min} min) to maintain exact CSV order.</i>"
                ),
                "Continue Sync",
                "Skip Playlist",
            )
            if dec != "ok":
                return f"<b>{html.escape(display_name)}</b> · <i>Reorder skipped</i>"

        async def _on_bundle(b_idx: int, b_tot: int, count: int) -> None:
            self.snapshot.stage = f"Publishing Bundle {b_idx} / {b_tot} ({count} tracks)"
            self.emit("PUBLISH", f"Sent {count}-track bundle {b_idx}/{b_tot} to {display_name}")
            self.push_snapshot()

        if not resolved_targets and old_thread_id is None:
            self.emit(
                "WARN",
                f"Skipped topic creation for {display_name} (0 tracks resolved; {playlist_failed} failed)",
            )
            return (
                f"<b>{html.escape(display_name)}</b> · "
                f"<i>Skipped ({playlist_failed} failed)</i>"
            )

        total_size = sum(t.file_size_bytes for t in resolved_targets)
        playlist_stats = {
            "cached": playlist_cached,
            "uploaded": playlist_uploaded,
            "removed": removed_count,
            "failed": playlist_failed,
        }

        async def _commit_full_playlist(target_tid: int, rows_payload: list[dict[str, Any]]) -> None:
            await self.worker.commit_playlist(
                {
                    "slug": slug,
                    "previous_slug": previous_slug,
                    "display_name": display_name,
                    "frontend_thread_id": target_tid,
                    "status": "active",
                    "csv_sha256": csv_sha256 if playlist_failed == 0 else "",
                    "total_size_bytes": total_size,
                    "tracks": rows_payload,
                    "notify": True,
                    "stats": playlist_stats,
                }
            )

        needs_rotation_now = plan.needs_topic_rotation or old_thread_id is None
        if not needs_rotation_now and plan.stale_msg_ids:
            try:
                await self.tg.delete_messages_batched(fe_chat, plan.stale_msg_ids)
                self.emit(
                    "BUNDLE", f"Wiped {len(plan.stale_msg_ids)} stale tail msgs via deleteMessages"
                )
            except RuntimeError as exc:
                if "can't be deleted" in str(exc).lower():
                    self.emit(
                        "WARN",
                        f"48h Telegram delete cutoff hit on {display_name}; falling back to Zero-Downtime Rotation",
                    )
                    needs_rotation_now = True
                else:
                    raise

        if needs_rotation_now:
            self.snapshot.prefix_note = "Zero-Downtime Topic Rotation"
            self.push_snapshot()
            thread_id, all_rows = await execute_zero_downtime_rotation(
                self.tg,
                fe_chat,
                old_thread_id,
                display_name,
                resolved_targets,
                on_bundle_sent=_on_bundle,
                on_before_delete_old=_commit_full_playlist,
            )
            synced_count = len(all_rows)
        else:
            thread_id = old_thread_id
            assert thread_id is not None
            intact_bundles = plan.unchanged_prefix_count // 10
            self.snapshot.prefix_note = (
                f"Bundles 0-{max(0, intact_bundles - 1)} intact · Tail from #{plan.unchanged_prefix_count}"
            )
            self.push_snapshot()
            new_tail_rows = await publish_bundles_to_topic(
                self.tg,
                fe_chat,
                thread_id,
                plan.tail_targets,
                start_position=plan.unchanged_prefix_count,
                on_bundle_sent=_on_bundle,
            )
            if previous_slug:
                preserved = [
                    {
                        "position": e.position,
                        "spotify_uri": e.spotify_uri,
                        "frontend_msg_id": e.frontend_msg_id,
                        "bundle_index": e.bundle_index,
                        "posted_at": e.posted_at,
                    }
                    for e in existing_refs
                    if e.position < plan.unchanged_prefix_count
                ]
                await _commit_full_playlist(thread_id, preserved + new_tail_rows)
                synced_count = len(preserved) + len(new_tail_rows)
            else:
                # Incremental tail-only D1 write preserves intact prefix rows cleanly
                synced_count = len(resolved_targets)
                await self.worker.commit_playlist(
                    {
                        "slug": slug,
                        "previous_slug": None,
                        "display_name": display_name,
                        "frontend_thread_id": thread_id,
                        "status": "active",
                        "csv_sha256": csv_sha256 if playlist_failed == 0 else "",
                        "total_size_bytes": total_size,
                        "replace_from_position": plan.unchanged_prefix_count,
                        "track_count": synced_count,
                        "tracks": new_tail_rows,
                        "notify": True,
                        "stats": playlist_stats,
                    }
                )

        delta_tag = f"+{len(diff_lines)}" + (f" / -{removed_count}" if removed_count else "")
        if not diff_lines:
            return f"<b>{html.escape(display_name)}</b> · <code>{synced_count} tracks</code> <i>(rebuilt in exact CSV order)</i>"
        body = "\n".join(diff_lines[:60])
        if len(diff_lines) > 60:
            body += f"\n… and {len(diff_lines) - 60} more"
        return f"<b>{html.escape(display_name)}</b> · <code>{delta_tag}</code>\n<blockquote expandable>{body}</blockquote>"
