"""Async Telegram Bot API client (RAM-only token) with dual group sliding-window rate limiters."""

from __future__ import annotations

import asyncio
import io
import os
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import httpx

from ..auth import SessionVault
from .media import MAX_UPLOAD_BYTES, TransferProgress

MAX_GETFILE_BYTES = 20 * 1024 * 1024  # Telegram Bot API hard limit for getFile downloads


class GroupRateLimiter:
    """Sliding-window rate limiter strictly respecting Telegram's 20 msg/min per-group cap."""

    def __init__(self, max_per_minute: int = 19, window_seconds: float = 60.5) -> None:
        self.max_per_minute = max_per_minute
        self.window_seconds = window_seconds
        self._timestamps: deque[float] = deque()
        self._lock = asyncio.Lock()

    def current_rpm(self) -> int:
        now = time.monotonic()
        while self._timestamps and now - self._timestamps[0] >= self.window_seconds:
            self._timestamps.popleft()
        return len(self._timestamps)

    async def acquire(self, cost: int = 1) -> None:
        cost = max(1, min(cost, self.max_per_minute))
        while True:
            async with self._lock:
                now = time.monotonic()
                while self._timestamps and now - self._timestamps[0] >= self.window_seconds:
                    self._timestamps.popleft()
                if len(self._timestamps) + cost <= self.max_per_minute:
                    for _ in range(cost):
                        self._timestamps.append(now)
                    return
                needed = len(self._timestamps) + cost - self.max_per_minute
                target_ts = self._timestamps[min(needed - 1, len(self._timestamps) - 1)]
                wait_for = max(0.25, (self.window_seconds + 0.25) - (now - target_ts))
            await asyncio.sleep(wait_for)


@dataclass(frozen=True)
class BackendUploadResult:
    file_id: str
    message_id: int
    file_size_bytes: int


class _ProgressFileReader(io.RawIOBase):
    """Streaming file wrapper reporting live read bytes, throughput, and ETA cleanly across retries."""

    def __init__(
        self,
        raw: io.BufferedReader,
        total_bytes: int,
        on_progress: Callable[[TransferProgress], None] | None,
    ) -> None:
        self._raw = raw
        self._total = max(0, total_bytes)
        self._on_progress = on_progress
        self._sent = 0
        self._started = time.monotonic()
        self._last_emit = 0.0

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return self._raw.seekable()

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        pos = self._raw.seek(offset, whence)
        if offset == 0 and whence == os.SEEK_SET:
            self._sent = 0
            self._started = time.monotonic()
            self._last_emit = 0.0
        return pos

    def tell(self) -> int:
        return self._raw.tell()

    def read(self, size: int = -1) -> bytes:
        chunk = self._raw.read(size)
        if chunk and self._on_progress is not None:
            self._sent = min(self._total, self._sent + len(chunk)) if self._total else self._sent + len(chunk)
            now = time.monotonic()
            if now - self._last_emit >= 0.15 or (self._total and self._sent >= self._total):
                self._last_emit = now
                elapsed = max(0.05, now - self._started)
                speed = self._sent / elapsed
                rem = max(0, self._total - self._sent)
                eta = (rem / speed) if (speed > 0 and self._total > 0) else None
                self._on_progress(
                    TransferProgress(
                        phase="upload",
                        done_bytes=self._sent,
                        total_bytes=self._total,
                        speed_bps=speed,
                        eta_sec=eta,
                    )
                )
        return chunk

    def close(self) -> None:
        try:
            self._raw.close()
        finally:
            super().close()


class TelegramMediaClient:
    def __init__(self, vault: SessionVault) -> None:
        self.vault = vault
        # Frontend uses 20 slots over a 64s window so two 10-track sendMediaGroup bundles fit
        # back-to-back (~18.75 tracks/min sustained) while the 4s pad absorbs Telegram clock skew.
        self.frontend_limiter = GroupRateLimiter(max_per_minute=20, window_seconds=64.0)
        self.backend_limiter = GroupRateLimiter(max_per_minute=19, window_seconds=60.5)
        # Keep Telegram Bot API uploads on HTTP/1.1 so multi-MB M4A multipart streams
        # avoid pure-Python h2 64 KB window ACK throttling.
        self._http = httpx.AsyncClient(
            http2=False,
            timeout=httpx.Timeout(300.0, connect=15.0),
            limits=httpx.Limits(
                max_keepalive_connections=8,
                max_connections=16,
                keepalive_expiry=60.0,
            ),
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    def _api_url(self, method: str) -> str:
        if not self.vault.bot_token:
            raise RuntimeError("RAM SessionVault has no active bot_token")
        return f"https://api.telegram.org/bot{self.vault.bot_token}/{method}"

    async def _call(
        self,
        method: str,
        *,
        data: dict[str, Any] | None = None,
        files_factory: Callable[[], tuple[dict[str, Any], list[Any]]] | None = None,
        json_body: dict[str, Any] | None = None,
        limiter: GroupRateLimiter | None = None,
        cost: int = 1,
    ) -> Any:
        last_exc: Exception | None = None
        for attempt in range(5):
            if limiter is not None:
                await limiter.acquire(cost)

            opened_handles: list[Any] = []
            try:
                files = None
                if files_factory is not None:
                    files, opened_handles = files_factory()

                resp = await self._http.post(
                    self._api_url(method),
                    data=data,
                    files=files,
                    json=json_body,
                )
            except httpx.HTTPError as exc:
                last_exc = exc
                if attempt < 4:
                    await asyncio.sleep(min(16, 2**attempt))
                    continue
                raise RuntimeError(f"Telegram API {method} network error: {exc}") from exc
            finally:
                for fh in opened_handles:
                    try:
                        fh.close()
                    except Exception:
                        pass

            try:
                payload = resp.json()
            except ValueError as exc:
                last_exc = exc
                if resp.status_code >= 500 and attempt < 4:
                    await asyncio.sleep(min(16, 2**attempt))
                    continue
                raise RuntimeError(
                    f"Telegram API {method} returned non-JSON HTTP {resp.status_code}"
                ) from exc

            if payload.get("ok"):
                return payload["result"]

            code = int(payload.get("error_code", 0))
            desc = str(payload.get("description", "Unknown Telegram API error"))
            if code == 429:
                retry_after = int(payload.get("parameters", {}).get("retry_after", 10))
                if attempt < 4:
                    await asyncio.sleep(retry_after + 1)
                    continue
                raise RuntimeError(
                    f"Telegram API {method} rate-limited (429): retry_after={retry_after}s"
                )
            if code >= 500 and attempt < 4:
                await asyncio.sleep(min(16, 2**attempt))
                continue
            raise RuntimeError(f"Telegram API {method} failed ({code}): {desc}")

        if last_exc:
            raise last_exc
        raise RuntimeError(f"Telegram API {method} exceeded retries")

    async def download_file_bytes(self, file_id: str) -> bytes:
        meta = await self._call("getFile", json_body={"file_id": file_id})
        if int(meta.get("file_size") or 0) > MAX_GETFILE_BYTES:
            raise RuntimeError("Telegram file exceeds 20 MB getFile limit")
        file_path = meta["file_path"]
        url = f"https://api.telegram.org/file/bot{self.vault.bot_token}/{file_path}"

        for attempt in range(3):
            try:
                resp = await self._http.get(url)
                if resp.status_code >= 500 and attempt < 2:
                    await asyncio.sleep(2**attempt)
                    continue
                resp.raise_for_status()
                return resp.content
            except httpx.HTTPError:
                if attempt < 2:
                    await asyncio.sleep(2**attempt)
                    continue
                raise
        raise RuntimeError("Failed to download Telegram file")

    async def upload_to_backend(
        self,
        backend_chat_id: int,
        backend_thread_id: int,
        *,
        audio_path: Path,
        thumb_path: Path | None,
        title: str,
        performer: str,
        duration_sec: int,
        caption: str,
        parse_mode: str | None = "HTML",
        on_progress: Callable[[TransferProgress], None] | None = None,
    ) -> BackendUploadResult:
        """Upload M4A once to #backend via multipart/form-data so Telegram binds cover art + tags to file_id."""
        data: dict[str, Any] = {
            "chat_id": str(backend_chat_id),
            "message_thread_id": str(backend_thread_id),
            "title": title[:64],
            "performer": performer[:64],
            "duration": str(duration_sec),
            "caption": caption if parse_mode else caption[:1024],
            "disable_notification": "true",
        }
        if parse_mode:
            data["parse_mode"] = parse_mode

        audio_size = audio_path.stat().st_size
        if audio_size > MAX_UPLOAD_BYTES:
            raise RuntimeError(
                f"Audio file ({audio_size / (1024 * 1024):.1f} MB) exceeds 48 MB Telegram bot upload ceiling"
            )

        def _open_files() -> tuple[dict[str, Any], list[Any]]:
            handles: list[Any] = []
            raw_af = audio_path.open("rb", buffering=256 * 1024)
            af: Any = (
                _ProgressFileReader(raw_af, audio_size, on_progress)
                if on_progress is not None
                else raw_af
            )
            handles.append(af)
            files_map: dict[str, Any] = {
                "audio": (audio_path.name, af, "audio/mp4"),
            }
            if thumb_path and thumb_path.exists():
                tf = thumb_path.open("rb")
                handles.append(tf)
                files_map["thumbnail"] = ("cover.jpg", tf, "image/jpeg")
            return files_map, handles

        msg = await self._call(
            "sendAudio",
            data=data,
            files_factory=_open_files,
            limiter=self.backend_limiter,
            cost=1,
        )

        audio_obj = msg["audio"]
        return BackendUploadResult(
            file_id=str(audio_obj["file_id"]),
            message_id=int(msg["message_id"]),
            file_size_bytes=int(audio_obj.get("file_size") or audio_path.stat().st_size),
        )

    async def repost_backend_audio(
        self,
        backend_chat_id: int,
        backend_thread_id: int,
        *,
        file_id: str,
        title: str,
        performer: str,
        duration_sec: int,
        caption: str,
        parse_mode: str | None = "HTML",
    ) -> BackendUploadResult:
        """Re-post an already cached audio file_id into a fresh #backend topic (zero re-download)."""
        body: dict[str, Any] = {
            "chat_id": backend_chat_id,
            "message_thread_id": backend_thread_id,
            "audio": file_id,
            "title": title[:64],
            "performer": performer[:64],
            "duration": duration_sec,
            "caption": caption if parse_mode else caption[:1024],
            "disable_notification": True,
        }
        if parse_mode:
            body["parse_mode"] = parse_mode

        msg = await self._call(
            "sendAudio",
            json_body=body,
            limiter=self.backend_limiter,
            cost=1,
        )
        audio_obj = msg.get("audio") or {}
        return BackendUploadResult(
            file_id=str(audio_obj.get("file_id") or file_id),
            message_id=int(msg["message_id"]),
            file_size_bytes=int(audio_obj.get("file_size") or 0),
        )

    async def create_backend_topic(
        self,
        backend_chat_id: int,
        name: str = "backend",
        *,
        icon_color: int = 0x6FB9F0,
    ) -> int:
        res = await self._call(
            "createForumTopic",
            json_body={
                "chat_id": backend_chat_id,
                "name": name[:128],
                "icon_color": icon_color,
            },
            limiter=self.backend_limiter,
            cost=1,
        )
        return int(res["message_thread_id"])

    async def send_frontend_bundle(
        self,
        frontend_chat_id: int,
        frontend_thread_id: int,
        file_ids: list[str],
    ) -> list[int]:
        """Publish 2-10 tracks via sendMediaGroup (or 1 track via sendAudio) with empty captions."""
        if not file_ids:
            return []
        if len(file_ids) == 1:
            msg = await self._call(
                "sendAudio",
                json_body={
                    "chat_id": frontend_chat_id,
                    "message_thread_id": frontend_thread_id,
                    "audio": file_ids[0],
                    "caption": "",
                    "disable_notification": True,
                },
                limiter=self.frontend_limiter,
                cost=1,
            )
            return [int(msg["message_id"])]

        media = [{"type": "audio", "media": fid, "caption": ""} for fid in file_ids[:10]]
        msgs = await self._call(
            "sendMediaGroup",
            json_body={
                "chat_id": frontend_chat_id,
                "message_thread_id": frontend_thread_id,
                "media": media,
                "disable_notification": True,
            },
            limiter=self.frontend_limiter,
            cost=len(media),
        )
        return [int(m["message_id"]) for m in msgs]

    async def send_and_pin_header(
        self,
        frontend_chat_id: int,
        frontend_thread_id: int,
        html_text: str,
    ) -> int | None:
        """Send and silently pin a Swiss-minimal playlist header card at Message #1 of a fresh topic."""
        try:
            msg = await self._call(
                "sendMessage",
                json_body={
                    "chat_id": frontend_chat_id,
                    "message_thread_id": frontend_thread_id,
                    "text": html_text,
                    "parse_mode": "HTML",
                    "disable_notification": True,
                    "link_preview_options": {"is_disabled": True},
                },
                limiter=self.frontend_limiter,
                cost=1,
            )
            msg_id = int(msg["message_id"])
            try:
                await self._call(
                    "pinChatMessage",
                    json_body={
                        "chat_id": frontend_chat_id,
                        "message_id": msg_id,
                        "disable_notification": True,
                    },
                )
            except Exception:
                pass
            return msg_id
        except Exception:
            return None

    async def edit_header_card(
        self,
        frontend_chat_id: int,
        message_id: int,
        html_text: str,
    ) -> None:
        """Edit a pinned playlist header card in place, tolerating unchanged content."""
        try:
            await self._call(
                "editMessageText",
                json_body={
                    "chat_id": frontend_chat_id,
                    "message_id": message_id,
                    "text": html_text,
                    "parse_mode": "HTML",
                    "link_preview_options": {"is_disabled": True},
                },
                limiter=self.frontend_limiter,
                cost=1,
            )
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return
            return

    async def edit_frontend_audio(
        self,
        frontend_chat_id: int,
        message_id: int,
        file_id: str,
    ) -> None:
        """Swap an existing Frontend audio message in place via editMessageMedia (no 48h window limit)."""
        try:
            await self._call(
                "editMessageMedia",
                json_body={
                    "chat_id": frontend_chat_id,
                    "message_id": message_id,
                    "media": {"type": "audio", "media": file_id, "caption": ""},
                },
                limiter=self.frontend_limiter,
                cost=1,
            )
        except RuntimeError as exc:
            if "message is not modified" in str(exc).lower():
                return
            raise

    async def delete_messages_batched(
        self, chat_id: int, message_ids: list[int], *, ignore_errors: bool = False
    ) -> None:
        """Delete messages (<48h old) in chunks of 100, tolerating already-deleted IDs."""
        unique_ids = sorted(set(message_ids))
        for i in range(0, len(unique_ids), 100):
            chunk = unique_ids[i : i + 100]
            try:
                await self._call(
                    "deleteMessages",
                    json_body={"chat_id": chat_id, "message_ids": chunk},
                )
            except RuntimeError as exc:
                low = str(exc).lower()
                if "message to delete not found" in low:
                    continue
                if ignore_errors and (
                    "can't be deleted" in low or "message_id_invalid" in low
                ):
                    continue
                raise

    @staticmethod
    def _is_permanent_topic_icon_error(exc: Exception) -> bool:
        low = str(exc).lower()
        return (
            "topic_icon_invalid" in low
            or "document_invalid" in low
            or "custom_emoji_invalid" in low
            or "icon_custom_emoji_id" in low
            or "sticker_invalid" in low
            or ("(400)" in low and ("custom emoji" in low or "topic icon" in low))
        )

    async def create_forum_topic(
        self,
        chat_id: int,
        name: str,
        *,
        icon_color: int | None = None,
        icon_custom_emoji_id: str | None = None,
        on_icon_fallback: Callable[[Exception], None] | None = None,
    ) -> int:
        body: dict[str, Any] = {"chat_id": chat_id, "name": name[:128]}
        if icon_color is not None:
            body["icon_color"] = icon_color
        custom_id = (icon_custom_emoji_id or "").strip() or None
        if custom_id:
            try:
                res = await self._call(
                    "createForumTopic",
                    json_body={**body, "icon_custom_emoji_id": custom_id},
                    limiter=self.frontend_limiter,
                    cost=1,
                )
                return int(res["message_thread_id"])
            except RuntimeError as exc:
                if not self._is_permanent_topic_icon_error(exc):
                    raise
                res = await self._call(
                    "createForumTopic",
                    json_body=body,
                    limiter=self.frontend_limiter,
                    cost=1,
                )
                new_tid = int(res["message_thread_id"])
                try:
                    await self.edit_forum_topic(
                        chat_id,
                        new_tid,
                        name,
                        icon_custom_emoji_id=custom_id,
                    )
                    return new_tid
                except RuntimeError as edit_exc:
                    if on_icon_fallback is not None:
                        on_icon_fallback(edit_exc)
                    return new_tid
        res = await self._call(
            "createForumTopic",
            json_body=body,
            limiter=self.frontend_limiter,
            cost=1,
        )
        return int(res["message_thread_id"])

    async def edit_forum_topic(
        self,
        chat_id: int,
        thread_id: int,
        name: str,
        *,
        icon_custom_emoji_id: str | None = None,
    ) -> None:
        body: dict[str, Any] = {
            "chat_id": chat_id,
            "message_thread_id": thread_id,
            "name": name[:128],
        }
        if icon_custom_emoji_id is not None:
            body["icon_custom_emoji_id"] = icon_custom_emoji_id.strip()
        try:
            await self._call(
                "editForumTopic",
                json_body=body,
                limiter=self.frontend_limiter,
                cost=1,
            )
        except RuntimeError as exc:
            if "TOPIC_NOT_MODIFIED" in str(exc):
                return
            raise

    async def close_forum_topic(self, chat_id: int, thread_id: int) -> None:
        try:
            await self._call(
                "closeForumTopic",
                json_body={"chat_id": chat_id, "message_thread_id": thread_id},
                limiter=self.frontend_limiter,
                cost=1,
            )
        except RuntimeError as exc:
            low = str(exc).lower()
            if "topic_not_modified" in low or "topic_id_invalid" in low:
                return
            raise

    async def delete_forum_topic(
        self,
        chat_id: int,
        thread_id: int,
        *,
        limiter: GroupRateLimiter | None = None,
    ) -> None:
        try:
            await self._call(
                "deleteForumTopic",
                json_body={"chat_id": chat_id, "message_thread_id": thread_id},
                limiter=limiter or self.frontend_limiter,
                cost=1,
            )
        except RuntimeError as exc:
            low = str(exc).lower()
            if (
                "topic_id_invalid" in low
                or "message thread not found" in low
                or "topic_deleted" in low
            ):
                return
            raise
