"""Swiss-style Monochrome Textual TUI for melora-node."""

from __future__ import annotations

import asyncio
import time

from rich.markup import escape
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.widgets import Footer, RichLog, Static

from ..api_client import WorkerClient
from ..auth import Ed25519KeyStore, SessionVault
from ..config import NodeConfig
from ..engine.runner import LiveSnapshot, NodeRunner, RunEvent, _fmt_bytes_short


def _bar(done: int, total: int, width: int = 20) -> str:
    ratio = min(1.0, max(0.0, done / total)) if total > 0 else 0.0
    filled = round(ratio * width)
    return f"{'▓' * filled}{'░' * (width - filled)} {round(ratio * 100):>3}%"


def _render_file_bar(s: LiveSnapshot) -> str:
    if s.file_phase in ("DL", "UP") and s.file_total_bytes > 0:
        color = "#56b6c2" if s.file_phase == "DL" else "#61afef"
        bar = _bar(s.file_done_bytes, s.file_total_bytes, width=16)
        done_s = _fmt_bytes_short(s.file_done_bytes)
        tot_s = _fmt_bytes_short(s.file_total_bytes)
        parts = [f"[{color}]{s.file_phase}[/{color}] {bar}", f"{done_s} / {tot_s}", s.file_speed_label]
        if s.file_eta_label != "-":
            parts.append(s.file_eta_label)
        return " · ".join(escape(p) if not p.startswith("[") else p for p in parts)
    if s.file_phase == "DL" and s.file_done_bytes > 0:
        return f"[#56b6c2]DL[/#56b6c2] {_fmt_bytes_short(s.file_done_bytes)} · {escape(s.file_speed_label)}"
    if s.file_phase == "PREP":
        return f"[#98c379]PREP[/#98c379] {'▓' * 16} 100% · Muxing & tagging M4A"
    if s.file_phase == "CACHED":
        return "[dim]Reused from #backend cache[/dim]"
    return "[dim]Waiting...[/dim]"


class MeloraNodeApp(App[list[str]]):
    CSS_PATH = "theme.tcss"
    TITLE = "MELORA NODE v2.0"

    BINDINGS = [
        Binding("p", "toggle_pause", "Pause"),
        Binding("a", "abort_job", "Abort Job"),
        Binding("w", "toggle_watch", "Toggle Watch"),
        Binding("l", "cycle_log_filter", "Filter Log"),
        Binding("q", "safe_exit", "Safe Exit"),
    ]

    def __init__(self, cfg: NodeConfig, watch_mode: bool = False) -> None:
        super().__init__()
        self.cfg = cfg
        self.watch_mode = watch_mode
        self.keystore = Ed25519KeyStore(cfg.key_id)
        self.vault = SessionVault()
        self.worker = WorkerClient(cfg, self.keystore, self.vault)
        self.runner: NodeRunner | None = None
        self._log_only_warn = False
        self._started_at = time.monotonic()
        self._summary_lines: list[str] = []
        self._last_snapshot: LiveSnapshot | None = None

    def compose(self) -> ComposeResult:
        yield Static(id="topbar")
        yield Static(id="rpmbar")
        yield Static(id="handshake-box")
        with Horizontal(id="main-grid"):
            yield Static(id="active-panel")
            yield Static(id="stats-panel")
        yield RichLog(id="event-log", highlight=False, markup=True)
        yield Footer()

    async def on_mount(self) -> None:
        self.query_one("#main-grid").display = False
        self.query_one("#event-log").display = False
        self.query_one("#rpmbar").display = False
        self._set_topbar(
            "○ HANDSHAKE", f"{escape(self.cfg.hostname)} · {'WATCH' if self.watch_mode else 'DRAIN'}"
        )
        self.run_worker(self._lifecycle(), exclusive=True)

    def _set_topbar(self, state: str, right: str) -> None:
        self.query_one("#topbar", Static).update(
            f"[bold]MELORA NODE v2.0[/bold]   [dim]{state}[/dim]   {right}"
        )

    def _render_handshake(self, sid: str, elapsed: int, status_text: str) -> None:
        box = self.query_one("#handshake-box", Static)
        box.update(
            "\n".join(
                [
                    "[bold]Session Approval Required[/bold]",
                    "[italic]Waiting for owner confirmation in Telegram DM.[/italic]",
                    "",
                    f"[bold]Worker[/bold]       {escape(self.cfg.worker_url)}",
                    f"[bold]Key ID[/bold]       {escape(self.cfg.key_id)} (OS Keyring)",
                    f"[bold]Session[/bold]      {escape(sid)} · TTL 4h 00m",
                    f"[bold]Status[/bold]       {escape(status_text)} ({elapsed // 60:02d}:{elapsed % 60:02d})",
                    "",
                    "[dim]Tap [ Approve ] on your phone to unlock RAM-only credentials.[/dim]",
                ]
            )
        )

    def _refresh_log_header(self) -> None:
        log = self.query_one("#event-log", RichLog)
        mode_text = "WARN / ERROR" if self._log_only_warn else "ALL EVENTS"
        log.border_title = f"EVENT LOG · {mode_text}"
        log.border_subtitle = "Press [l] to toggle filter"

    def _on_event(self, ev: RunEvent) -> None:
        if self._log_only_warn and ev.kind not in ("WARN", "ERROR"):
            return
        color = {
            "MATCH": "#56b6c2",
            "BACKEND": "#61afef",
            "PUBLISH": "#98c379",
            "BUNDLE": "#c678dd",
            "WARN": "#e5c07b",
            "ERROR": "#e06c75",
            "INFO": "#7f8c9f",
        }.get(ev.kind, "#abb2bf")
        log = self.query_one("#event-log", RichLog)
        log.write(
            f"[dim]{escape(ev.timestamp)}[/dim]  [bold {color}]{escape(ev.kind):<7}[/bold {color}]  {escape(ev.message)}"
        )

    def _on_snapshot(self, s: LiveSnapshot) -> None:
        self._last_snapshot = s
        rem = max(0, self.vault.expires_at - int(time.time()))
        h, m = divmod(rem // 60, 60)
        mode_tag = "WATCH" if s.watch_mode else "DRAIN"
        state_tag = "◐ PAUSED" if s.paused else "● ONLINE"
        filter_tag = " · LOG:WARN+" if self._log_only_warn else ""
        self._set_topbar(
            state_tag,
            f"{escape(self.vault.session_id or '-')} ({h}h {m:02d}m) · HB {s.last_hb_age}s ago · {mode_tag}{filter_tag}",
        )
        self.query_one("#rpmbar", Static).update(
            f"FRONTEND  {escape(s.frontend_title)} ({s.frontend_rpm}/19 rpm)   │   BACKEND  {escape(s.backend_title)} ({s.backend_rpm}/19 rpm)"
        )
        job_hdr = (
            f"ACTIVE JOB · #{s.job_id} ({escape(s.job_type)})" if s.job_id else "ACTIVE JOB · Idle"
        )
        stage_color = "#e5c07b" if s.paused else "#61afef" if s.job_id else "#7f8c9f"
        stage_text = "Paused" if s.paused else s.stage
        queued_text = f"{s.queued_playlists} playlist{'s' if s.queued_playlists != 1 else ''}"
        active_panel = self.query_one("#active-panel", Static)
        active_panel.border_title = job_hdr
        active_panel.update(
            "\n".join(
                [
                    f"[bold]Playlist[/bold]    {escape(s.playlist_name)}",
                    f"[bold]Queued[/bold]      {escape(queued_text)}",
                    f"[bold]Stage[/bold]       [{stage_color}]● {escape(stage_text)}[/{stage_color}]",
                    f"[bold]Track[/bold]       {escape(s.track_label)}",
                    f"[bold]ISRC[/bold]        [dim]{escape(s.track_isrc)}[/dim]",
                    f"[bold]File Size[/bold]   {escape(s.track_size_label)}",
                    f"[bold]Transfer[/bold]    {_render_file_bar(s)}",
                    f"[bold]Progress[/bold]    {_bar(s.done, s.total)} · {s.done} / {s.total}",
                    f"[bold]ETA[/bold]         [cyan]{escape(s.eta_label)}[/cyan]",
                ]
            )
        )
        stats_panel = self.query_one("#stats-panel", Static)
        stats_panel.border_title = "SESSION COUNTERS"
        stats_panel.update(
            "\n".join(
                [
                    f"[bold]Cached[/bold]      {s.cached} tracks",
                    f"[bold]Uploaded[/bold]    {s.uploaded} tracks",
                    f"[bold]Removed[/bold]     {s.removed} tracks",
                    f"[bold]Failed[/bold]      {s.failed} tracks",
                    f"[bold]RAM Auth[/bold]    {'● Unlocked' if self.vault.is_unlocked else '○ Locked'}",
                ]
            )
        )

    async def _lifecycle(self) -> None:
        try:
            mode = "watch" if self.watch_mode else "drain"
            req = await self.worker.request_session(mode)
            sid = str(req["session_id"])
            t0 = time.monotonic()

            while True:
                elapsed = int(time.monotonic() - t0)
                status_text = (
                    "● Key trusted · unlocking..."
                    if req.get("status") == "approved"
                    else "○ Pending approval..."
                )
                self._render_handshake(sid, elapsed, status_text)
                poll = await self.worker.poll_session(sid)
                st = poll.get("status")
                if st == "approved":
                    self.vault.unlock(
                        sid,
                        str(poll["session_jwt"]),
                        str(poll["bot_token"]),
                        int(poll["expires_at"]),
                    )
                    break
                if st in ("denied", "revoked", "expired"):
                    self._render_handshake(sid, elapsed, f"× Session {st}")
                    await asyncio.sleep(2.0)
                    self._summary_lines = [f"Session {st}"]
                    self.exit(self._summary_lines)
                    return
                if elapsed >= 300:
                    self._render_handshake(sid, elapsed, "× Approval timed out")
                    await asyncio.sleep(2.0)
                    self._summary_lines = ["Approval timed out (300s)"]
                    self.exit(self._summary_lines)
                    return
                await asyncio.sleep(2.0)

            self.query_one("#handshake-box").display = False
            self.query_one("#rpmbar").display = True
            self.query_one("#main-grid").display = True
            self.query_one("#event-log").display = True
            self.query_one("#active-panel", Static).border_title = "ACTIVE JOB"
            self.query_one("#stats-panel", Static).border_title = "SESSION COUNTERS"
            self._refresh_log_header()

            self.runner = NodeRunner(
                self.worker,
                self.vault,
                watch_mode=self.watch_mode,
                on_event=self._on_event,
                on_snapshot=self._on_snapshot,
            )
            await self.runner.run()
            self._summary_lines = list(self.runner.snapshot.completed_jobs)
        except Exception as exc:
            self._summary_lines = [f"Error: {exc}"]
        finally:
            if self.runner:
                await self.runner.close()
            else:
                await self.worker.aclose()
                self.vault.clear()
            self.exit(self._summary_lines)

    def action_toggle_pause(self) -> None:
        if self.runner:
            self.runner.toggle_pause()

    def action_abort_job(self) -> None:
        if self.runner:
            self.runner.request_abort_job()

    def action_toggle_watch(self) -> None:
        if self.runner:
            self.runner.toggle_watch()

    def action_cycle_log_filter(self) -> None:
        self._log_only_warn = not self._log_only_warn
        self._refresh_log_header()
        log = self.query_one("#event-log", RichLog)
        mode_text = "WARN/ERROR only" if self._log_only_warn else "ALL"
        log.write(f"[dim]{time.strftime('%H:%M:%S')}[/dim]  [bold #7f8c9f]INFO   [/bold #7f8c9f]  Log filter: {mode_text}")
        if self._last_snapshot:
            self._on_snapshot(self._last_snapshot)

    def action_safe_exit(self) -> None:
        if self.runner:
            self.runner.request_shutdown()
        else:
            self.exit([])
