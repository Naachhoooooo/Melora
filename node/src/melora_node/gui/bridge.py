"""Thread-safe async bridge connecting NodeRunner to Tkinter's main UI thread."""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Callable

from ..api_client import WorkerClient, check_worker_health
from ..auth import Ed25519KeyStore, SessionVault
from ..config import NodeConfig
from ..engine.media import purge_all_staging
from ..engine.models import LiveSnapshot, RunEvent
from ..engine.runner import NodeRunner
from ..updater import (
    ApplyResult,
    UpdateInfo,
    apply_staged_update,
    check_for_update,
    download_and_stage_update,
)

HANDSHAKE_TIMEOUT_SEC = 300


@dataclass(frozen=True)
class UiMessage:
    """Typed message emitted from the background async thread to the UI thread."""

    kind: str  # state | handshake | snapshot | event | summary | error
    payload: Any


class NodeController:
    """Owns a single background asyncio thread executing handshake + NodeRunner lifecycle."""

    def __init__(
        self,
        *,
        worker_factory: Callable[[NodeConfig, Ed25519KeyStore, SessionVault], WorkerClient]
        | None = None,
        poll_interval_sec: float = 2.0,
    ) -> None:
        self.messages: queue.Queue[UiMessage] = queue.Queue()
        self._worker_factory = worker_factory or WorkerClient
        self._poll_interval_sec = poll_interval_sec

        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._runner: NodeRunner | None = None
        self._cancel_handshake = threading.Event()
        self._running = False
        self._vault_unlocked = False

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def vault_unlocked(self) -> bool:
        with self._lock:
            return self._vault_unlocked

    def drain_messages(self, limit: int = 100) -> list[UiMessage]:
        items: list[UiMessage] = []
        for _ in range(limit):
            try:
                items.append(self.messages.get_nowait())
            except queue.Empty:
                break
        return items

    def start(self, cfg: NodeConfig, *, watch_mode: bool = False) -> bool:
        with self._lock:
            if self._running:
                return False
            self._running = True
            self._vault_unlocked = False
            self._cancel_handshake.clear()

        self._emit("state", {"status": "connecting", "label": "Connecting"})
        thread = threading.Thread(
            target=self._thread_main,
            args=(cfg, watch_mode),
            name="melora-node-worker",
            daemon=True,
        )
        with self._lock:
            self._thread = thread
        thread.start()
        return True

    def stop(self) -> None:
        self._cancel_handshake.set()
        with self._lock:
            loop = self._loop
            runner = self._runner
        self._emit("state", {"status": "disconnecting", "label": "Disconnecting"})
        if runner is not None and loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(runner.request_shutdown)
            except RuntimeError:
                pass

    def wait_until_stopped(self, timeout: float = 5.0) -> None:
        with self._lock:
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def toggle_pause(self) -> None:
        with self._lock:
            loop = self._loop
            runner = self._runner
        if runner is not None and loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(runner.toggle_pause)

    def request_abort_job(self) -> None:
        with self._lock:
            loop = self._loop
            runner = self._runner
        if runner is not None and loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(runner.request_abort_job)

    def toggle_watch(self) -> None:
        with self._lock:
            loop = self._loop
            runner = self._runner
        if runner is not None and loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(runner.toggle_watch)

    def test_health_async(
        self,
        worker_url: str,
        on_done: Callable[[bool, str], None],
    ) -> None:
        """Run GET /health in a short-lived daemon thread and invoke on_done(ok, detail)."""

        def _worker() -> None:
            try:
                ok, detail = asyncio.run(check_worker_health(worker_url))
            except Exception as exc:
                ok, detail = False, str(exc)
            on_done(ok, detail)

        threading.Thread(target=_worker, name="melora-health", daemon=True).start()

    def check_updates_async(
        self,
        repo: str,
        on_done: Callable[[UpdateInfo | None, str | None], None],
    ) -> None:
        """Query GitHub Releases in a daemon thread and invoke on_done(info, error)."""

        def _worker() -> None:
            try:
                info = check_for_update(repo)
                on_done(info, None)
            except Exception as exc:
                on_done(None, str(exc))

        threading.Thread(target=_worker, name="melora-update-check", daemon=True).start()

    def install_update_async(
        self,
        info: UpdateInfo,
        on_progress: Callable[[int, int], None],
        on_done: Callable[[ApplyResult | None, str | None], None],
    ) -> None:
        """Download, SHA-256 verify, extract, and schedule update installation off the UI thread."""

        def _worker() -> None:
            try:
                staged = download_and_stage_update(info, on_progress=on_progress)
                res = apply_staged_update(staged)
                on_done(res, None)
            except Exception as exc:
                on_done(None, str(exc))

        threading.Thread(target=_worker, name="melora-update-install", daemon=True).start()

    def _emit(self, kind: str, payload: Any) -> None:
        self.messages.put(UiMessage(kind=kind, payload=payload))

    def _thread_main(self, cfg: NodeConfig, watch_mode: bool) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        with self._lock:
            self._loop = loop
        try:
            loop.run_until_complete(self._async_session(cfg, watch_mode))
        except Exception as exc:
            self._emit("error", f"Unexpected session error: {exc}")
        finally:
            try:
                loop.close()
            except Exception:
                pass
            with self._lock:
                self._loop = None
                self._runner = None
                self._running = False
                self._vault_unlocked = False
            self._emit("state", {"status": "offline", "label": "Offline"})

    async def _async_session(self, cfg: NodeConfig, watch_mode: bool) -> None:
        started = time.monotonic()
        keystore = Ed25519KeyStore(cfg.key_id)
        vault = SessionVault()
        worker = self._worker_factory(cfg, keystore, vault)
        runner: NodeRunner | None = None
        completed_jobs: list[str] = []

        try:
            mode_str = "watch" if watch_mode else "drain"
            req = await worker.request_session(mode_str)
            session_id = str(req["session_id"])
            handshake_start = time.monotonic()

            self._emit(
                "state",
                {"status": "awaiting_approval", "label": "Awaiting Approval"},
            )
            self._emit(
                "handshake",
                {
                    "session_id": session_id,
                    "worker_url": cfg.worker_url,
                    "key_id": cfg.key_id,
                    "hostname": cfg.hostname,
                    "elapsed": 0,
                    "timeout": HANDSHAKE_TIMEOUT_SEC,
                },
            )
            self._emit(
                "event",
                RunEvent(
                    "INFO",
                    f"Session {session_id} requested ({mode_str}). Tap Approve in Telegram DM.",
                ),
            )

            while True:
                if self._cancel_handshake.is_set():
                    self._emit("event", RunEvent("WARN", "Session handshake cancelled."))
                    return

                elapsed_hs = int(time.monotonic() - handshake_start)
                if elapsed_hs >= HANDSHAKE_TIMEOUT_SEC:
                    self._emit("error", "Session approval timed out after 300 seconds.")
                    return

                poll = await worker.poll_session(session_id)
                st = str(poll.get("status") or "pending")
                if st == "approved":
                    vault.unlock(
                        session_id,
                        str(poll["session_jwt"]),
                        str(poll["bot_token"]),
                        int(poll["expires_at"]),
                    )
                    with self._lock:
                        self._vault_unlocked = True
                    break
                if st in ("denied", "revoked", "expired"):
                    self._emit("error", f"Session {st} by Worker or Owner.")
                    return

                self._emit(
                    "handshake",
                    {
                        "session_id": session_id,
                        "worker_url": cfg.worker_url,
                        "key_id": cfg.key_id,
                        "hostname": cfg.hostname,
                        "elapsed": elapsed_hs,
                        "timeout": HANDSHAKE_TIMEOUT_SEC,
                    },
                )
                await asyncio.sleep(self._poll_interval_sec)

            def _on_event(ev: RunEvent) -> None:
                self._emit("event", ev)

            def _on_snapshot(snap: LiveSnapshot) -> None:
                # Emit shallow copy so Tkinter always reads an immutable point-in-time snapshot
                snap_copy = replace(snap, completed_jobs=list(snap.completed_jobs))
                self._emit("snapshot", snap_copy)
                paused_label = (
                    f"Paused · {snap_copy.pause_reason}"
                    if snap_copy.paused and snap_copy.pause_reason
                    else ("Paused" if snap_copy.paused else "Connected")
                )
                self._emit(
                    "state",
                    {
                        "status": "paused" if snap_copy.paused else "connected",
                        "label": paused_label,
                    },
                )

            runner = NodeRunner(
                worker,
                vault,
                watch_mode=watch_mode,
                on_event=_on_event,
                on_snapshot=_on_snapshot,
            )
            with self._lock:
                self._runner = runner

            self._emit("state", {"status": "connected", "label": "Connected"})
            await runner.run()
            completed_jobs = list(runner.snapshot.completed_jobs)
        except Exception as exc:
            self._emit("error", str(exc))
        finally:
            if runner is not None:
                try:
                    await runner.close()
                except Exception as exc:
                    self._emit("event", RunEvent("WARN", f"Cleanup notice: {exc}"))
            else:
                try:
                    await worker.end_session()
                except Exception:
                    pass
                try:
                    await worker.aclose()
                except Exception:
                    pass
                vault.clear()

            freed_bytes = purge_all_staging()
            with self._lock:
                self._vault_unlocked = False
            self._emit(
                "summary",
                {
                    "elapsed_sec": max(1, int(time.monotonic() - started)),
                    "completed_jobs": completed_jobs,
                    "freed_bytes": freed_bytes,
                },
            )
