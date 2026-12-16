"""Authenticated localhost HTTP + SSE sidecar server for Melora Node v3.0 Tauri desktop app."""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import os
import secrets
import signal
import socket
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import __version__
from .api_client import WorkerClient, check_worker_health
from .auth import Ed25519KeyStore, ProviderCredentialStore, SessionVault
from .cache import LocalCacheDB, default_cache_db
from .config import (
    CONFIG_FILE,
    DEFAULT_GITHUB_REPO,
    NodeConfig,
    normalize_github_repo,
    normalize_source_priority,
    validate_manifest_url,
    validate_worker_url,
)
from .engine.local_lib import LocalLibraryIndex
from .engine.lossless.accounts import OfficialAccountPool
from .engine.lossless.mirrors import MirrorPool
from .engine.media import detect_js_runtimes, purge_all_staging
from .engine.models import LiveSnapshot, RunEvent
from .engine.runner import NodeRunner
from .updater import check_github_release_update, download_and_launch_update

ALLOWED_ORIGINS: frozenset[str] = frozenset(
    {
        "tauri://localhost",
        "http://tauri.localhost",
        "https://tauri.localhost",
        "https://appassets.androidplatform.net",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:1420",
        "http://127.0.0.1:1420",
    }
)

MAX_REQUEST_BODY_BYTES = 512 * 1024  # 512 KB cap for JSON API payloads
MAX_EVENT_HISTORY = 300


class SidecarController:
    """Manages v3 NodeRunner lifecycle, OS-Keyring credentials, local cache DB, and SSE subscribers."""

    def __init__(
        self,
        *,
        cache_db: LocalCacheDB | None = None,
        cred_store: ProviderCredentialStore | None = None,
    ) -> None:
        self.cache_db = cache_db or default_cache_db()
        self.cred_store = cred_store or ProviderCredentialStore()
        self.accounts = OfficialAccountPool(self.cred_store)
        self.mirrors = MirrorPool(self.cache_db)

        self.state: str = "idle"  # idle | handshake | connected | stopping
        self.handshake_info: dict[str, Any] | None = None
        self.snapshot: LiveSnapshot = LiveSnapshot()
        self.events: deque[dict[str, Any]] = deque(maxlen=MAX_EVENT_HISTORY)
        self.last_summary: dict[str, Any] | None = None

        self._session_task: asyncio.Task[None] | None = None
        self._runner: NodeRunner | None = None
        self._cancel_handshake = asyncio.Event()
        self._subscribers: set[asyncio.Queue[tuple[str, dict[str, Any]]]] = set()

        self._sync_mirror_manifest()

    def _sync_mirror_manifest(self) -> None:
        if NodeConfig.exists():
            try:
                cfg = NodeConfig.load()
                self.mirrors.set_manifest_url(cfg.mirror_manifest_url)
            except Exception:
                pass

    def close(self) -> None:
        self.accounts.close()
        self.mirrors.close()
        self.cache_db.close()

    # ── SSE Pub/Sub ────────────────────────────────────────────────────────

    def subscribe(self) -> asyncio.Queue[tuple[str, dict[str, Any]]]:
        q: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=128)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[tuple[str, dict[str, Any]]]) -> None:
        self._subscribers.discard(q)

    def broadcast(self, event_name: str, payload: dict[str, Any]) -> None:
        dead: list[asyncio.Queue[tuple[str, dict[str, Any]]]] = []
        for q in self._subscribers:
            try:
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                q.put_nowait((event_name, payload))
            except Exception:
                dead.append(q)
        for q in dead:
            self._subscribers.discard(q)

    def _record_event(self, ev: RunEvent) -> None:
        row = {
            "timestamp": ev.timestamp,
            "kind": ev.kind,
            "message": ev.message,
        }
        self.events.append(row)
        self.broadcast("event", row)

    def _set_state(self, new_state: str, *, detail: str = "") -> None:
        self.state = new_state
        self.broadcast("state", {"state": new_state, "detail": detail})

    # ── Bootstrap & Pairing ────────────────────────────────────────────────

    def _try_load_config(self) -> NodeConfig | None:
        if not NodeConfig.exists():
            return None
        try:
            return NodeConfig.load()
        except Exception:
            return None

    def _registration_string(self, cfg: NodeConfig) -> tuple[str, str]:
        try:
            pub_b64 = Ed25519KeyStore(cfg.key_id).public_key_b64()
            return pub_b64, f"{cfg.key_id} {pub_b64} {cfg.device_name}"
        except Exception:
            return "", ""

    def get_bootstrap(self) -> dict[str, Any]:
        cfg = self._try_load_config()
        pub_b64 = ""
        reg_str = ""
        if cfg is not None:
            pub_b64, reg_str = self._registration_string(cfg)
            self.mirrors.set_manifest_url(cfg.mirror_manifest_url)

        return {
            "version": __version__,
            "paired": cfg is not None,
            "config": cfg.to_public_dict() if cfg is not None else None,
            "public_key": pub_b64,
            "registration_string": reg_str,
            "state": self.state,
            "handshake": self.handshake_info,
            "snapshot": self.snapshot.to_dict(),
            "events": list(self.events),
            "last_summary": self.last_summary,
            "vault_stats": self._format_vault_stats(),
            "sources": self.get_sources_payload(cfg),
            "runtime": {
                "hostname": socket.gethostname(),
                "js_runtimes": list(detect_js_runtimes().keys()),
            },
        }

    async def check_health(self, worker_url: str) -> dict[str, Any]:
        ok, message = await check_worker_health(worker_url)
        return {"ok": ok, "message": message}

    def pair_init(self, worker_url: str, device_name: str) -> dict[str, Any]:
        clean_url = validate_worker_url(worker_url)
        clean_name = (device_name or "").strip() or socket.gethostname()
        key_id, pub_b64 = Ed25519KeyStore.generate_and_store()
        cfg = NodeConfig(
            worker_url=clean_url,
            key_id=key_id,
            device_name=clean_name,
        )
        cfg.save()
        self.mirrors.set_manifest_url(cfg.mirror_manifest_url)
        reg_str = f"{key_id} {pub_b64} {cfg.device_name}"
        return {
            "key_id": key_id,
            "public_key": pub_b64,
            "registration_string": reg_str,
            "config": cfg.to_public_dict(),
        }

    def get_pair_key(self) -> dict[str, Any]:
        cfg = NodeConfig.load()
        pub_b64, reg_str = self._registration_string(cfg)
        if not pub_b64:
            raise RuntimeError("Ed25519 private key not found in OS Keyring. Re-pair this device.")
        return {
            "key_id": cfg.key_id,
            "public_key": pub_b64,
            "registration_string": reg_str,
        }

    async def reset_pairing(self) -> dict[str, Any]:
        await self.disconnect_session()
        try:
            if CONFIG_FILE.exists():
                CONFIG_FILE.unlink()
        except OSError as exc:
            raise RuntimeError(f"Could not remove config file: {exc}") from exc
        return {"paired": False}

    # ── Session Lifecycle ──────────────────────────────────────────────────

    async def connect_session(self, *, watch_mode: bool = False) -> dict[str, Any]:
        if self._session_task is not None and not self._session_task.done():
            return {"state": self.state, "already_active": True}

        cfg = NodeConfig.load()
        self._cancel_handshake.clear()
        self.last_summary = None
        self.snapshot = LiveSnapshot(watch_mode=watch_mode, stage="Requesting Telegram approval")
        self._set_state("handshake", detail="Requesting Telegram session approval")
        self._session_task = asyncio.create_task(self._session_lifecycle(cfg, watch_mode))
        return {"state": self.state}

    async def disconnect_session(self) -> dict[str, Any]:
        self._cancel_handshake.set()
        if self._runner is not None:
            self._set_state("stopping", detail="Disconnecting session")
            self._runner.request_shutdown()
        task = self._session_task
        if task is not None and not task.done():
            try:
                await asyncio.wait_for(task, timeout=15.0)
            except asyncio.TimeoutError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self._session_task = None
        self._runner = None
        self.handshake_info = None
        self._set_state("idle", detail="Disconnected")
        return {"state": self.state}

    def toggle_pause(self) -> dict[str, Any]:
        if self._runner is None:
            raise RuntimeError("No active session to pause.")
        self._runner.toggle_pause()
        return {"paused": self._runner.snapshot.paused}

    def abort_job(self) -> dict[str, Any]:
        if self._runner is None:
            raise RuntimeError("No active session.")
        self._runner.request_abort_job()
        return {"aborted": True}

    def toggle_watch(self) -> dict[str, Any]:
        if self._runner is not None:
            self._runner.toggle_watch()
            return {"watch_mode": self._runner.snapshot.watch_mode}
        self.snapshot.watch_mode = not self.snapshot.watch_mode
        self.broadcast("snapshot", self.snapshot.to_dict())
        return {"watch_mode": self.snapshot.watch_mode}

    async def _session_lifecycle(self, cfg: NodeConfig, watch_mode: bool) -> None:
        started = time.monotonic()
        keystore = Ed25519KeyStore(cfg.key_id)
        vault = SessionVault()
        worker = WorkerClient(cfg, keystore, vault)
        runner: NodeRunner | None = None
        completed: list[str] = []

        try:
            req = await worker.request_session("watch" if watch_mode else "drain")
            session_id = str(req["session_id"])
            deadline = time.time() + 300.0
            self.handshake_info = {
                "session_id": session_id,
                "remaining_sec": 300,
                "expires_at": int(deadline),
            }
            self.broadcast("handshake", self.handshake_info)
            self._record_event(
                RunEvent(
                    kind="INFO",
                    message=f"Session {session_id} requested · approve in Telegram DM",
                )
            )

            while not self._cancel_handshake.is_set():
                rem = int(deadline - time.time())
                if rem <= 0:
                    raise TimeoutError("Telegram session approval timed out after 300s.")
                self.handshake_info = {
                    "session_id": session_id,
                    "remaining_sec": rem,
                    "expires_at": int(deadline),
                }
                self.broadcast("handshake", self.handshake_info)

                poll = await worker.poll_session(session_id)
                st = str(poll.get("status") or "")
                if st == "approved":
                    vault.unlock(
                        session_id,
                        str(poll["session_jwt"]),
                        str(poll["bot_token"]),
                        int(poll["expires_at"]),
                    )
                    break
                if st in ("denied", "revoked", "expired"):
                    raise RuntimeError(f"Session {st} by Telegram owner.")
                try:
                    await asyncio.wait_for(self._cancel_handshake.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    pass

            if self._cancel_handshake.is_set():
                self.handshake_info = None
                self.broadcast("handshake", {"cancelled": True})
                return

            self.handshake_info = None
            self.broadcast("handshake", {"approved": True})
            self._set_state("connected", detail="Session approved")

            def _on_snap(snap: LiveSnapshot) -> None:
                self.snapshot = snap
                self.broadcast("snapshot", snap.to_dict())

            runner = NodeRunner(
                worker,
                vault,
                watch_mode=watch_mode,
                cache_db=self.cache_db,
                cred_store=self.cred_store,
                on_event=self._record_event,
                on_snapshot=_on_snap,
            )
            self._runner = runner
            await runner.run()
            completed = list(runner.snapshot.completed_jobs)
        except Exception as exc:
            msg = str(exc) or exc.__class__.__name__
            self._record_event(RunEvent(kind="ERROR", message=msg))
            self.broadcast("error", {"message": msg})
        finally:
            self.handshake_info = None
            if runner is not None:
                try:
                    await runner.close()
                except Exception:
                    pass
            else:
                try:
                    await worker.aclose()
                except Exception:
                    pass
                vault.clear()
            freed = purge_all_staging()
            self._runner = None
            elapsed = max(0, int(time.monotonic() - started))
            self.last_summary = {
                "completed_jobs": completed,
                "elapsed_sec": elapsed,
                "freed_bytes": freed,
                "ended_at": int(time.time()),
            }
            self.broadcast("summary", self.last_summary)
            self._set_state("idle", detail="Session closed")

    # ── Sources & Official Accounts ────────────────────────────────────────

    def get_sources_payload(self, cfg: NodeConfig | None = None) -> dict[str, Any]:
        active_cfg = cfg or self._try_load_config()
        if active_cfg is not None:
            self.mirrors.set_manifest_url(active_cfg.mirror_manifest_url)
        return {
            "lossless_enabled": active_cfg.lossless_enabled if active_cfg else True,
            "source_priority": (
                list(active_cfg.source_priority) if active_cfg else ["accounts", "mirrors", "ytm"]
            ),
            "mirror_manifest_url": active_cfg.mirror_manifest_url if active_cfg else "",
            "mirrors": self.mirrors.get_status_snapshot(),
            "accounts": self.cred_store.status_summary(),
        }

    async def probe_mirrors(self) -> dict[str, Any]:
        cfg = self._try_load_config()
        if cfg is not None:
            self.mirrors.set_manifest_url(cfg.mirror_manifest_url)
        rows = await asyncio.to_thread(self.mirrors.probe_all)
        return {"mirrors": rows}

    async def start_tidal_auth(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.accounts.start_tidal_device_auth)

    async def poll_tidal_auth(self, device_code: str) -> dict[str, Any]:
        result = await asyncio.to_thread(self.accounts.poll_tidal_device_auth, device_code)
        return {**result, "accounts": self.cred_store.status_summary()}

    def connect_qobuz(self, auth_token: str, app_id: str, label: str = "") -> dict[str, Any]:
        res = self.accounts.connect_qobuz_token(auth_token, app_id, label)
        return {**res, "accounts": self.cred_store.status_summary()}

    def connect_deezer(self, arl: str, label: str = "") -> dict[str, Any]:
        res = self.accounts.connect_deezer_arl(arl, label)
        return {**res, "accounts": self.cred_store.status_summary()}

    def disconnect_account(self, provider: str) -> dict[str, Any]:
        self.accounts.disconnect(provider)
        return {"accounts": self.cred_store.status_summary()}

    # ── Library (FLAC Vault) ───────────────────────────────────────────────

    def _format_vault_stats(self) -> dict[str, Any]:
        raw = self.cache_db.vault_stats()
        return {
            "total_tracks": int(raw.get("total_tracks") or 0),
            "flac_tracks": int(raw.get("lossless_tracks") or 0),
            "m4a_tracks": int(raw.get("lossy_tracks") or 0),
            "total_bytes": int(raw.get("total_bytes") or 0),
        }

    def _format_vault_rows(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for r in rows:
            rel_path = str(r.get("path") or "")
            is_lossless = bool(r.get("is_lossless"))
            ext = Path(rel_path).suffix.lstrip(".").lower()
            fmt = "flac" if (is_lossless or ext == "flac") else (ext or "m4a")
            out.append(
                {
                    "spotify_uri": str(r.get("spotify_uri") or ""),
                    "title": str(r.get("title") or Path(rel_path).stem),
                    "artist": str(r.get("artists") or ""),
                    "album": str(r.get("album") or ""),
                    "isrc": str(r.get("isrc") or ""),
                    "file_path": rel_path,
                    "format": fmt,
                    "codec": str(r.get("codec") or fmt.upper()),
                    "bits_per_sample": int(r.get("bits_per_sample") or 0),
                    "sample_rate": int(r.get("sample_rate") or 0),
                    "file_size": int(r.get("file_size") or 0),
                    "source_provider": "Local Vault",
                    "playlist_name": str(r.get("playlist_hint") or ""),
                    "updated_at": 0,
                }
            )
        return out

    def get_library(
        self,
        *,
        search: str = "",
        fmt: str = "all",
        limit: int = 250,
        offset: int = 0,
    ) -> dict[str, Any]:
        cfg = self._try_load_config()
        raw_tracks = self.cache_db.query_vault_tracks(
            search=search,
            format_filter=fmt,
            limit=max(1, min(2000, limit + max(0, offset))),
        )
        sliced = raw_tracks[max(0, offset) : max(0, offset) + max(1, limit)]
        return {
            "vault_dir": cfg.vault_dir if cfg else "",
            "stats": self._format_vault_stats(),
            "tracks": self._format_vault_rows(sliced),
        }

    async def rescan_library(self) -> dict[str, Any]:
        cfg = NodeConfig.load()
        vault_root = Path(cfg.vault_dir).expanduser()
        vault_root.mkdir(parents=True, exist_ok=True)
        index = await asyncio.to_thread(LocalLibraryIndex.scan, vault_root)
        rows = index.export_index_rows(vault_root)
        self.cache_db.replace_vault_tracks(rows)
        raw_tracks = self.cache_db.query_vault_tracks(limit=250)
        return {
            "scanned": len(rows),
            "vault_dir": cfg.vault_dir,
            "stats": self._format_vault_stats(),
            "tracks": self._format_vault_rows(raw_tracks),
        }

    # ── Settings ───────────────────────────────────────────────────────────

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        cfg = NodeConfig.load()

        if "worker_url" in patch:
            cfg.worker_url = validate_worker_url(str(patch["worker_url"]))
        if "device_name" in patch:
            name = str(patch["device_name"]).strip()
            if name:
                cfg.device_name = name
        if "vault_dir" in patch:
            raw_vault = str(patch["vault_dir"]).strip()
            if raw_vault:
                cfg.vault_dir = str(Path(raw_vault).expanduser())
        if "mirror_playlists" in patch:
            cfg.mirror_playlists = bool(patch["mirror_playlists"])
        if "write_m3u8" in patch:
            cfg.write_m3u8 = bool(patch["write_m3u8"])
        if "lossless_enabled" in patch:
            cfg.lossless_enabled = bool(patch["lossless_enabled"])
        if "mirror_manifest_url" in patch:
            cfg.mirror_manifest_url = validate_manifest_url(str(patch["mirror_manifest_url"]))
        if "source_priority" in patch and isinstance(patch["source_priority"], list):
            cfg.source_priority = normalize_source_priority(patch["source_priority"])
        if "auto_upgrade_lossless" in patch:
            cfg.auto_upgrade_lossless = bool(patch["auto_upgrade_lossless"])
        if "prefetch_depth" in patch:
            cfg.prefetch_depth = int(patch["prefetch_depth"])
        if "enable_musicbrainz" in patch:
            cfg.enable_musicbrainz = bool(patch["enable_musicbrainz"])
        if "cookies_browser" in patch:
            val = patch["cookies_browser"]
            cfg.cookies_browser = str(val).strip() or None if val is not None else None
            if cfg.cookies_browser:
                cfg.cookies_file = None
        if "cookies_file" in patch:
            val = patch["cookies_file"]
            cfg.cookies_file = str(val).strip() or None if val is not None else None
            if cfg.cookies_file:
                cfg.cookies_browser = None
        if "theme" in patch:
            cfg.theme = str(patch["theme"]).strip().lower()
        if "minimize_to_tray" in patch:
            cfg.minimize_to_tray = bool(patch["minimize_to_tray"])
        if "github_repo" in patch:
            cfg.github_repo = str(patch["github_repo"]).strip()
        if "auto_check_updates" in patch:
            cfg.auto_check_updates = bool(patch["auto_check_updates"])

        # Re-run strict dataclass validation before writing
        validated = NodeConfig(**cfg.to_public_dict())
        validated.save()
        self.mirrors.set_manifest_url(validated.mirror_manifest_url)
        if self._runner is not None:
            self._runner.lossless_engine.enabled = validated.lossless_enabled
            self._runner.lossless_engine.source_priority = list(validated.source_priority)
            self._runner.lossless_engine.mirrors.set_manifest_url(validated.mirror_manifest_url)

        return {
            "config": validated.to_public_dict(),
            "sources": self.get_sources_payload(validated),
        }

    # ── Updates ────────────────────────────────────────────────────────────

    def _resolve_update_repo(self, override_repo: str = "") -> str:
        clean_override = normalize_github_repo(override_repo)
        if clean_override:
            return clean_override
        cfg = self._try_load_config()
        if cfg is not None and cfg.github_repo:
            return normalize_github_repo(cfg.github_repo) or DEFAULT_GITHUB_REPO
        return DEFAULT_GITHUB_REPO

    async def check_updates(self, *, force: bool = False, repo: str = "") -> dict[str, Any]:
        target_repo = self._resolve_update_repo(repo)
        return await check_github_release_update(target_repo, __version__, force=force)

    async def install_update(self, *, repo: str = "") -> dict[str, Any]:
        target_repo = self._resolve_update_repo(repo)
        return await download_and_launch_update(target_repo, __version__)


# ── Pure-Stdlib Async HTTP/1.1 + SSE Server ────────────────────────────────


class SidecarServer:
    """Authenticated HTTP + SSE server (loopback-only by default; explicit opt-in for LAN/Termux)."""

    def __init__(
        self,
        controller: SidecarController,
        token: str,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        allow_remote: bool = False,
    ) -> None:
        clean_host = (host or "127.0.0.1").strip()
        if not allow_remote and clean_host not in ("127.0.0.1", "localhost"):
            raise ValueError("Sidecar server must bind exclusively to loopback (127.0.0.1).")
        self.controller = controller
        self._token = token
        self.host = "127.0.0.1" if clean_host == "localhost" else clean_host
        self.allow_remote = allow_remote
        self.requested_port = port
        self.bound_port: int = 0
        self._server: asyncio.AbstractServer | None = None

    async def start(self) -> int:
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self.host,
            port=self.requested_port,
        )
        sockets = self._server.sockets or []
        if not sockets:
            raise RuntimeError("Failed to bind sidecar TCP socket.")
        self.bound_port = int(sockets[0].getsockname()[1])
        return self.bound_port

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        await self.controller.disconnect_session()
        self.controller.close()

    def _is_authorized(self, headers: dict[str, str]) -> bool:
        auth_val = headers.get("authorization", "")
        if not auth_val.startswith("Bearer "):
            return False
        provided = auth_val[7:].strip()
        if not provided:
            return False
        return hmac.compare_digest(provided.encode("utf-8"), self._token.encode("utf-8"))

    def _cors_headers(self, origin: str | None) -> list[tuple[str, str]]:
        if origin and origin in ALLOWED_ORIGINS:
            return [
                ("Access-Control-Allow-Origin", origin),
                ("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS"),
                ("Access-Control-Allow-Headers", "Authorization, Content-Type"),
                ("Vary", "Origin"),
            ]
        return [("Vary", "Origin")]

    async def _send_json(
        self,
        writer: asyncio.StreamWriter,
        status_code: int,
        reason: str,
        payload: dict[str, Any],
        origin: str | None,
    ) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        hdrs = [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
            ("Connection", "close"),
            *self._cors_headers(origin),
        ]
        head = f"HTTP/1.1 {status_code} {reason}\r\n" + "".join(
            f"{k}: {v}\r\n" for k, v in hdrs
        ) + "\r\n"
        writer.write(head.encode("ascii") + body)
        await writer.drain()

    async def _handle_sse(
        self,
        writer: asyncio.StreamWriter,
        origin: str | None,
    ) -> None:
        hdrs = [
            ("Content-Type", "text/event-stream; charset=utf-8"),
            ("Cache-Control", "no-cache"),
            ("Connection", "keep-alive"),
            ("X-Accel-Buffering", "no"),
            *self._cors_headers(origin),
        ]
        head = "HTTP/1.1 200 OK\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs) + "\r\n"
        writer.write(head.encode("ascii"))
        await writer.drain()

        queue = self.controller.subscribe()
        try:
            init_payload = json.dumps(
                {
                    "state": self.controller.state,
                    "snapshot": self.controller.snapshot.to_dict(),
                },
                separators=(",", ":"),
            )
            writer.write(f"event: init\ndata: {init_payload}\n\n".encode("utf-8"))
            await writer.drain()

            while True:
                try:
                    ev_name, data = await asyncio.wait_for(queue.get(), timeout=15.0)
                    msg = f"event: {ev_name}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"
                    writer.write(msg.encode("utf-8"))
                    await writer.drain()
                except asyncio.TimeoutError:
                    writer.write(b": ping\n\n")
                    await writer.drain()
        except (ConnectionError, BrokenPipeError, asyncio.CancelledError):
            pass
        finally:
            self.controller.unsubscribe(queue)

    async def _handle_client(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        origin: str | None = None
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10.0)
        except Exception:
            writer.close()
            return

        try:
            head_text = raw_head.decode("iso-8859-1")
            lines = head_text.split("\r\n")
            if not lines or len(lines[0].split(" ")) < 2:
                await self._send_json(writer, 400, "Bad Request", {"error": "Malformed request"}, None)
                return

            method, raw_target = lines[0].split(" ")[:2]
            method = method.upper()
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            origin = headers.get("origin")
            if origin and origin not in ALLOWED_ORIGINS:
                await self._send_json(
                    writer,
                    403,
                    "Forbidden",
                    {"error": "Origin not allowed"},
                    None,
                )
                return

            if method == "OPTIONS":
                hdrs = [
                    ("Content-Length", "0"),
                    ("Connection", "close"),
                    *self._cors_headers(origin),
                ]
                resp = "HTTP/1.1 204 No Content\r\n" + "".join(
                    f"{k}: {v}\r\n" for k, v in hdrs
                ) + "\r\n"
                writer.write(resp.encode("ascii"))
                await writer.drain()
                return

            if not self._is_authorized(headers):
                await self._send_json(
                    writer,
                    401,
                    "Unauthorized",
                    {"error": "Missing or invalid Bearer token"},
                    origin,
                )
                return

            parsed = urlparse(raw_target)
            path = parsed.path
            query = parse_qs(parsed.query)

            if method == "GET" and path == "/api/events":
                await self._handle_sse(writer, origin)
                return

            content_len = int(headers.get("content-length") or "0")
            if content_len > MAX_REQUEST_BODY_BYTES:
                await self._send_json(
                    writer,
                    413,
                    "Payload Too Large",
                    {"error": "Request body exceeds 512 KB limit"},
                    origin,
                )
                return

            body_json: dict[str, Any] = {}
            if content_len > 0:
                raw_body = await asyncio.wait_for(reader.readexactly(content_len), timeout=10.0)
                try:
                    parsed_body = json.loads(raw_body.decode("utf-8"))
                    if isinstance(parsed_body, dict):
                        body_json = parsed_body
                except ValueError:
                    await self._send_json(
                        writer,
                        400,
                        "Bad Request",
                        {"error": "Invalid JSON body"},
                        origin,
                    )
                    return

            status, reason, result = await self._dispatch(method, path, query, body_json)
            await self._send_json(writer, status, reason, result, origin)
        except Exception as exc:
            try:
                await self._send_json(
                    writer,
                    500,
                    "Internal Server Error",
                    {"error": str(exc) or "Internal server error"},
                    origin,
                )
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _dispatch(
        self,
        method: str,
        path: str,
        query: dict[str, list[str]],
        body: dict[str, Any],
    ) -> tuple[int, str, dict[str, Any]]:
        ctrl = self.controller
        try:
            if method == "GET" and path == "/api/health":
                return 200, "OK", {"ok": True, "version": __version__, "state": ctrl.state}

            if method == "GET" and path == "/api/bootstrap":
                return 200, "OK", ctrl.get_bootstrap()

            if method == "POST" and path == "/api/pair/health":
                res = await ctrl.check_health(str(body.get("worker_url") or ""))
                return 200, "OK", res

            if method == "POST" and path == "/api/pair/init":
                res = ctrl.pair_init(
                    str(body.get("worker_url") or ""),
                    str(body.get("device_name") or ""),
                )
                return 200, "OK", res

            if method == "GET" and path == "/api/pair/key":
                return 200, "OK", ctrl.get_pair_key()

            if method == "POST" and path == "/api/pair/reset":
                res = await ctrl.reset_pairing()
                return 200, "OK", res

            if method == "POST" and path == "/api/session/connect":
                res = await ctrl.connect_session(watch_mode=bool(body.get("watch_mode", False)))
                return 200, "OK", res

            if method == "POST" and path == "/api/session/disconnect":
                res = await ctrl.disconnect_session()
                return 200, "OK", res

            if method == "POST" and path == "/api/session/pause":
                return 200, "OK", ctrl.toggle_pause()

            if method == "POST" and path == "/api/session/abort":
                return 200, "OK", ctrl.abort_job()

            if method == "POST" and path == "/api/session/watch":
                return 200, "OK", ctrl.toggle_watch()

            if method == "GET" and path == "/api/sources":
                return 200, "OK", ctrl.get_sources_payload()

            if method == "POST" and path == "/api/sources/probe":
                return 200, "OK", await ctrl.probe_mirrors()

            if method == "POST" and path == "/api/sources/accounts/tidal/start":
                return 200, "OK", await ctrl.start_tidal_auth()

            if method == "POST" and path == "/api/sources/accounts/tidal/poll":
                return 200, "OK", await ctrl.poll_tidal_auth(str(body.get("device_code") or ""))

            if method == "POST" and path == "/api/sources/accounts/qobuz":
                return (
                    200,
                    "OK",
                    ctrl.connect_qobuz(
                        str(body.get("auth_token") or ""),
                        str(body.get("app_id") or ""),
                        str(body.get("label") or ""),
                    ),
                )

            if method == "POST" and path == "/api/sources/accounts/deezer":
                return (
                    200,
                    "OK",
                    ctrl.connect_deezer(
                        str(body.get("arl") or ""),
                        str(body.get("label") or ""),
                    ),
                )

            if method == "DELETE" and path.startswith("/api/sources/accounts/"):
                provider = path.rsplit("/", 1)[-1]
                return 200, "OK", ctrl.disconnect_account(provider)

            if method == "GET" and path == "/api/library":
                search = (query.get("q") or [""])[0]
                fmt = (query.get("format") or ["all"])[0]
                limit = int((query.get("limit") or ["250"])[0])
                offset = int((query.get("offset") or ["0"])[0])
                return 200, "OK", ctrl.get_library(search=search, fmt=fmt, limit=limit, offset=offset)

            if method == "POST" and path == "/api/library/rescan":
                return 200, "OK", await ctrl.rescan_library()

            if method == "PUT" and path == "/api/settings":
                return 200, "OK", ctrl.update_settings(body)

            if method == "GET" and path == "/api/updates/check":
                force_flag = (query.get("force") or ["0"])[0].lower() in ("1", "true", "yes")
                repo_param = (query.get("repo") or [""])[0]
                return 200, "OK", await ctrl.check_updates(force=force_flag, repo=repo_param)

            if method == "POST" and path == "/api/updates/install":
                repo_param = str(body.get("repo") or "")
                return 200, "OK", await ctrl.install_update(repo=repo_param)

            return 404, "Not Found", {"error": f"Unknown route {method} {path}"}
        except (ValueError, FileNotFoundError) as exc:
            return 400, "Bad Request", {"error": str(exc)}
        except RuntimeError as exc:
            return 409, "Conflict", {"error": str(exc)}


def _read_token_from_stdin() -> str:
    line = sys.stdin.readline().strip()
    if line.startswith("TOKEN="):
        tok = line[6:].strip()
        if len(tok) >= 32:
            return tok
    raise ValueError("Expected TOKEN=<hex> line on stdin with at least 32 characters.")


def ensure_bundled_binaries_on_path() -> list[str]:
    """Prepend bundled executable/AppImage binary directories to PATH so bundled ffmpeg is preferred."""
    candidates: list[Path] = []
    env_dir = os.environ.get("MELORA_BIN_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    if getattr(sys, "frozen", False):
        try:
            candidates.append(Path(sys.executable).resolve().parent)
        except OSError:
            pass
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            candidates.append(Path(meipass))
    appdir = os.environ.get("APPDIR", "").strip()
    if appdir:
        candidates.append(Path(appdir) / "usr" / "bin")

    current = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    seen = {os.path.normcase(str(Path(p))) for p in current}
    added: list[str] = []
    for folder in reversed(candidates):
        if not folder.is_dir():
            continue
        try:
            resolved = str(folder.resolve())
        except OSError:
            resolved = str(folder)
        key = os.path.normcase(resolved)
        if key not in seen:
            current.insert(0, resolved)
            seen.add(key)
            added.append(resolved)
    if added:
        os.environ["PATH"] = os.pathsep.join(current)
    return added


async def run_sidecar(
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    token: str | None = None,
    token_stdin: bool = False,
    emit_token: bool = False,
    allow_remote: bool = False,
) -> None:
    ensure_bundled_binaries_on_path()
    resolved_token = (token or "").strip()
    if token_stdin:
        resolved_token = _read_token_from_stdin()
    elif not resolved_token:
        resolved_token = os.environ.get("MELORA_SIDECAR_TOKEN", "").strip()
    if not resolved_token:
        resolved_token = secrets.token_hex(32)
    elif len(resolved_token) < 16:
        raise ValueError("Sidecar Bearer token must be at least 16 characters.")

    controller = SidecarController()
    server = SidecarServer(
        controller,
        resolved_token,
        host=host,
        port=port,
        allow_remote=allow_remote,
    )
    bound_port = await server.start()

    ready_payload: dict[str, Any] = {
        "ready": True,
        "host": server.host,
        "port": bound_port,
        "version": __version__,
    }
    if emit_token:
        ready_payload["token"] = resolved_token
    sys.stdout.write(json.dumps(ready_payload, separators=(",", ":")) + "\n")
    sys.stdout.flush()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass

    try:
        await stop_event.wait()
    finally:
        await server.stop()


def main() -> None:
    parser = argparse.ArgumentParser(description=f"Melora Node v{__version__} local sidecar server")
    parser.add_argument(
        "--host",
        type=str,
        default="127.0.0.1",
        help="Bind interface (default 127.0.0.1; pass --allow-remote to bind 0.0.0.0 for LAN/Android)",
    )
    parser.add_argument("--port", type=int, default=0, help="TCP port (0 = ephemeral)")
    parser.add_argument(
        "--token",
        type=str,
        default=None,
        help="Explicit Bearer token (>= 16 chars) for headless LAN/Termux mode",
    )
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="Allow binding to non-loopback interfaces (e.g. 0.0.0.0) for Android Companion access",
    )
    parser.add_argument(
        "--token-stdin",
        action="store_true",
        help="Read per-launch Bearer token from first line of stdin (TOKEN=<hex>)",
    )
    parser.add_argument(
        "--emit-token",
        action="store_true",
        help="Include generated token in stdout JSON handshake (for local CLI/Android pairing)",
    )
    args = parser.parse_args()
    try:
        asyncio.run(
            run_sidecar(
                host=args.host,
                port=args.port,
                token=args.token,
                token_stdin=args.token_stdin,
                emit_token=args.emit_token,
                allow_remote=args.allow_remote,
            )
        )
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
