"""Main async session orchestration engine for melora-node."""

from __future__ import annotations

import asyncio
import html
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from ..api_client import D1QuotaExceededError, WorkerClient
from ..auth import ProviderCredentialStore, SessionVault
from ..cache import LocalCacheDB, default_cache_db
from .job_handlers import JobHandlersMixin
from .local_lib import LocalLibraryIndex
from .lossless import HybridLosslessEngine
from .matcher import TrackMatcher
from .media import (
    PreparedMedia,
    TransferProgress,
    close_media_resources,
    download_and_prepare,
    prepare_local_media,
    prepare_lossless_dual_output,
    purge_all_staging,
)
from .models import (
    LiveSnapshot,
    RunEvent,
    _fmt_bytes_short,
    _fmt_elapsed,
    _fmt_eta_seconds,
    _fmt_speed_bps,
    extract_yt_video_id,
    format_backend_caption,
)
from .parser import CsvTrack
from .sync_pipeline import SyncPipelineMixin
from .tg_upload import TelegramMediaClient

__all__ = [
    "LiveSnapshot",
    "NodeRunner",
    "RunEvent",
    "_fmt_bytes_short",
    "_fmt_elapsed",
    "_fmt_eta_seconds",
    "_fmt_speed_bps",
    "download_and_prepare",
    "extract_yt_video_id",
    "format_backend_caption",
    "prepare_local_media",
    "prepare_lossless_dual_output",
    "purge_all_staging",
]


class NodeRunner(SyncPipelineMixin, JobHandlersMixin):
    """Coordinates Worker job leasing, adaptive heartbeats, hybrid lossless acquisition, and clean shutdown."""

    def __init__(
        self,
        worker: WorkerClient,
        vault: SessionVault,
        *,
        watch_mode: bool = False,
        cache_db: LocalCacheDB | None = None,
        cred_store: ProviderCredentialStore | None = None,
        on_event: Callable[[RunEvent], None] | None = None,
        on_snapshot: Callable[[LiveSnapshot], None] | None = None,
    ) -> None:
        self.worker = worker
        self.vault = vault
        self._owns_cache_db = cache_db is None
        self.cache_db = cache_db or default_cache_db()
        self.cred_store = cred_store or ProviderCredentialStore()
        self.tg = TelegramMediaClient(vault)
        self.matcher = TrackMatcher(
            enable_musicbrainz=bool(worker.cfg.enable_musicbrainz)
        )
        self.lossless_engine = HybridLosslessEngine(
            cache_db=self.cache_db,
            cred_store=self.cred_store,
            manifest_url=worker.cfg.mirror_manifest_url,
            source_priority=worker.cfg.source_priority,
            enabled=worker.cfg.lossless_enabled,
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
        self._rich_metadata: bool = True
        self._frontend_report_sections: list[dict[str, Any]] = []

    def emit(self, kind: str, msg: str) -> None:
        if self._on_event:
            self._on_event(RunEvent(kind=kind, message=msg))

    def push_snapshot(self) -> None:
        self.snapshot.frontend_rpm = self.tg.frontend_limiter.current_rpm()
        self.snapshot.backend_rpm = self.tg.backend_limiter.current_rpm()
        self.snapshot.last_hb_age = int(time.monotonic() - self._last_hb_ts)
        self.snapshot.queued_playlists = max(
            0, self.snapshot.playlist_total - self.snapshot.playlist_idx
        )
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
        if not self.snapshot.paused:
            if info.phase == "download":
                self.snapshot.phase = "downloading"
                self.snapshot.stage = "Downloading"
            elif info.phase == "process":
                self.snapshot.phase = "converting"
                self.snapshot.stage = "Converting"
            elif info.phase == "upload":
                self.snapshot.phase = "uploading"
                self.snapshot.stage = "Uploading"
        self.snapshot.file_done_bytes = max(0, info.done_bytes)
        self.snapshot.file_total_bytes = max(0, info.total_bytes)
        if info.total_bytes > 0 and info.phase == "download":
            self.snapshot.track_size_label = _fmt_bytes_short(info.total_bytes)
        self.snapshot.file_speed_label = _fmt_speed_bps(info.speed_bps)
        self.snapshot.file_eta_label = (
            _fmt_eta_seconds(info.eta_sec)
            if info.eta_sec is not None and info.eta_sec > 0
            else "-"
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

    def _download_media(
        self,
        job_id: int,
        track: CsvTrack,
        yt_url: str,
        transfer_cb: Any,
        *,
        rich_metadata: bool = False,
    ) -> PreparedMedia:
        return download_and_prepare(
            job_id,
            track,
            yt_url,
            transfer_cb,
            cookies_browser=self.worker.cfg.cookies_browser,
            cookies_file=self.worker.cfg.cookies_file,
            rich_metadata=rich_metadata,
        )

    def _prepare_local_media(
        self,
        job_id: int,
        track: CsvTrack,
        source_path: Path,
        transfer_cb: Any,
        *,
        is_lossless: bool,
        rich_metadata: bool = False,
    ) -> PreparedMedia:
        return prepare_local_media(
            job_id,
            track,
            source_path,
            transfer_cb,
            is_lossless=is_lossless,
            rich_metadata=rich_metadata,
        )

    def toggle_pause(self) -> None:
        self.snapshot.paused = not self.snapshot.paused
        if not self.snapshot.paused:
            self.snapshot.pause_reason = ""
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
        self.lossless_engine.close()
        self.matcher.close()
        if self._owns_cache_db:
            self.cache_db.close()
        close_media_resources()
        await self.tg.aclose()
        await self.worker.end_session()
        await self.worker.aclose()
        purge_all_staging()
        self.vault.clear()

    async def _wait_if_paused(self) -> None:
        while self.snapshot.paused and not self._stop_event.is_set() and not self._abort_job:
            await self._sleep_interruptible(0.5)

    def _build_hb_progress(self) -> dict[str, Any]:
        return {
            "playlist": self.snapshot.playlist_name,
            "playlist_idx": self.snapshot.playlist_idx,
            "playlist_total": self.snapshot.playlist_total,
            "queued_playlists": self.snapshot.queued_playlists,
            "stage": self.snapshot.stage,
            "phase": self.snapshot.phase,
            "track": self.snapshot.track_label,
            "eta_label": self.snapshot.eta_label,
            "done": self.snapshot.done,
            "total": self.snapshot.total,
            "cached": self.snapshot.cached,
            "uploaded": self.snapshot.uploaded,
            "removed": self.snapshot.removed,
            "failed": self.snapshot.failed,
            "paused": self.snapshot.paused,
            "pause_reason": self.snapshot.pause_reason,
        }

    async def _push_stage_heartbeat(self) -> None:
        """Push an immediate best-effort heartbeat on major stage transitions so Telegram reflects them promptly."""
        active_job_id = self.snapshot.job_id
        if active_job_id is None:
            return
        candidate = self._build_hb_progress()
        if candidate == self._last_hb_progress:
            return
        try:
            await self.worker.heartbeat(active_job_id, candidate)
            self._last_hb_progress = candidate
            self._last_hb_ts = time.monotonic()
        except Exception:
            pass

    async def _heartbeat_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                active_job_id = self.snapshot.job_id
                progress: dict[str, Any] | None = None
                if active_job_id is not None:
                    candidate = self._build_hb_progress()
                    if candidate != self._last_hb_progress:
                        progress = candidate
                        self._last_hb_progress = candidate
                else:
                    self._last_hb_progress = None

                cmd = await self.worker.heartbeat(active_job_id, progress)
                self._last_hb_ts = time.monotonic()
                if cmd == "PAUSE":
                    self.snapshot.paused = True
                    self.snapshot.pause_reason = "Remote /server Pause"
                    self.emit("INFO", "Remote PAUSE received from /server")
                elif cmd == "RESUME":
                    self.snapshot.paused = False
                    self.snapshot.pause_reason = ""
                    self.emit("INFO", "Remote RESUME received from /server")
                elif cmd == "ABORT_JOB":
                    self._abort_job = True
                    self.emit("WARN", "Remote ABORT_JOB received from /server")
                elif cmd == "SHUTDOWN":
                    self.emit("WARN", "Remote SHUTDOWN received from /server")
                    self.request_shutdown()
            except D1QuotaExceededError as exc:
                self.emit("WARN", f"Heartbeat paused by D1 quota guard: {exc}")
                self.push_snapshot()
                await self._sleep_interruptible(min(300.0, max(60.0, float(exc.resets_in_sec))))
                continue
            except Exception as exc:
                self.emit("WARN", f"Heartbeat warning: {exc}")
            self.push_snapshot()
            base_interval = float(getattr(self.worker, "recommended_heartbeat_sec", 20.0))
            sleep_sec = (
                max(10.0, min(60.0, base_interval))
                if self.snapshot.job_id is not None
                else max(25.0, min(60.0, base_interval))
            )
            await self._sleep_interruptible(sleep_sec)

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
        if self.lossless_engine.enabled:
            self.emit(
                "INFO",
                f"Hybrid Lossless Engine active ({' -> '.join(self.lossless_engine.source_priority)})",
            )
        self.push_snapshot()

        hb_task = asyncio.create_task(self._heartbeat_loop())
        try:
            while not self._stop_event.is_set():
                if self.snapshot.paused:
                    await self._sleep_interruptible(2.0)
                    continue

                try:
                    lease = await self.worker.lease_job()
                except D1QuotaExceededError as exc:
                    wait_s = min(300.0, max(60.0, float(exc.resets_in_sec)))
                    self.snapshot.job_id = None
                    self.snapshot.stage = "Paused · D1 Daily Quota"
                    self.emit("WARN", f"{exc} — retrying in {int(wait_s)}s")
                    self.push_snapshot()
                    await self._sleep_interruptible(wait_s)
                    continue

                if lease.get("quota_paused"):
                    resets = int(lease.get("resets_in_sec") or 300)
                    wait_s = min(300.0, max(60.0, float(resets)))
                    self.snapshot.job_id = None
                    self.snapshot.stage = "Paused · D1 Daily Quota"
                    self.emit(
                        "WARN",
                        f"D1 free-tier quota guard active (resets in ~{max(1, resets // 60)}m). Waiting {int(wait_s)}s.",
                    )
                    self.push_snapshot()
                    await self._sleep_interruptible(wait_s)
                    continue

                if lease.get("cloud_busy"):
                    self.snapshot.job_id = None
                    self.snapshot.stage = "Waiting · Cloud Soft Rebuild"
                    self.push_snapshot()
                    await self._sleep_interruptible(12.0)
                    continue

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
        self._frontend_report_sections = []
        self._stale_backend_48h_count = 0
        self._rich_metadata = bool(boot.get("settings", {}).get("richMetadata", True))
        self.snapshot.job_id = job_id
        self.snapshot.job_type = job_type
        self.snapshot.cached = 0
        self.snapshot.uploaded = 0
        self.snapshot.lossless_count = 0
        self.snapshot.fallback_count = 0
        self.snapshot.removed = 0
        self.snapshot.failed = 0
        self.snapshot.done = 0
        self.snapshot.total = 0
        self.snapshot.phase = ""
        self.snapshot.pause_reason = ""
        process_labels = {
            "sync": "Sync",
            "hard_rebuild": "Hard Rebuild",
            "soft_rebuild": "Soft Rebuild",
            "override": "Track Override",
            "rotate_backend": "#backend Rotation",
        }
        process_title = process_labels.get(
            job_type, job_type.replace("_", " ").title()
        )
        self.emit("INFO", f"Started {process_title}")
        self.push_snapshot()

        changelog_sections: list[str] = []
        unchanged_count = 0
        resolved_dl_id: int | None = None
        status = "done"

        try:
            vault_root = Path(self.worker.cfg.vault_dir).expanduser()
            vault_root.mkdir(parents=True, exist_ok=True)
            loop = asyncio.get_running_loop()
            self.local_index = await loop.run_in_executor(
                self.executor,
                lambda: LocalLibraryIndex.scan(
                    vault_root,
                    previous=self.local_index,
                ),
            )
            if self.local_index.entries:
                self.cache_db.replace_vault_tracks(
                    self.local_index.export_index_rows(vault_root)
                )
                self.emit(
                    "INFO",
                    f"Indexed {len(self.local_index.entries)} local vault tracks (Priority 0)",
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
            elif job_type == "rotate_backend":
                sec = await self._run_rotate_backend_job(job, boot)
                if sec:
                    changelog_sections.append(sec)

            if self._abort_job:
                status = "aborted"
        except Exception as exc:
            status = "failed"
            self.emit("ERROR", f"{process_title} failed: {exc}")
            changelog_sections.append(f"<b>Error</b> · <code>{html.escape(str(exc))}</code>")

        # Clear active job_id BEFORE complete_job so heartbeats never overwrite the final card
        cached = self.snapshot.cached
        uploaded = self.snapshot.uploaded
        removed = self.snapshot.removed
        failed = self.snapshot.failed
        stale_48h = self._stale_backend_48h_count
        self.snapshot.job_id = None
        self.snapshot.pause_reason = ""
        self._last_hb_progress = None

        elapsed = _fmt_elapsed(time.monotonic() - started)
        if status == "done":
            status_label = "● Complete"
        elif status == "aborted":
            status_label = "◐ Aborted"
        else:
            status_label = "○ Failed"
        header = [
            f"<b>Melora › Ops Log · {html.escape(process_title)}</b>",
            f"<code>{status_label} · Time Taken {elapsed}</code>",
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

        complete_payload: dict[str, Any] = {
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
        if stale_48h > 0:
            complete_payload["stale_backend_48h_count"] = stale_48h
        if self._frontend_report_sections:
            complete_payload["frontend_report"] = self._frontend_report_sections

        await self.worker.complete_job(complete_payload)
        summary_line = (
            f"{process_title:<14} "
            f"{cached} cached · {uploaded} uploaded · "
            f"{removed} removed · {failed} failed ({elapsed})"
        )
        self.snapshot.completed_jobs.append(summary_line)
        self.snapshot.stage = "Idle"
        self.snapshot.phase = ""
        self.push_snapshot()
