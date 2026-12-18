"""Signed async HTTPS pull client for Cloudflare Worker /api/node/* with HTTP/2 pooling."""

from __future__ import annotations

import asyncio
import importlib.util
import json
from typing import Any

import httpx

from .auth import Ed25519KeyStore, SessionVault
from .config import NodeConfig, validate_worker_url


class D1QuotaExceededError(RuntimeError):
    """Raised when the Cloudflare Worker returns HTTP 503 with quota_exceeded=true."""

    def __init__(self, message: str, *, resets_in_sec: int = 3600) -> None:
        super().__init__(message)
        self.resets_in_sec = resets_in_sec


def _has_h2() -> bool:
    return importlib.util.find_spec("h2") is not None


async def check_worker_health(worker_url: str, *, timeout: float = 8.0) -> tuple[bool, str]:
    """Verify Worker URL reachability against GET /health without requiring auth."""
    try:
        clean_url = validate_worker_url(worker_url)
    except ValueError as exc:
        return False, str(exc)

    try:
        async with httpx.AsyncClient(
            http2=_has_h2(),
            timeout=httpx.Timeout(timeout, connect=5.0),
        ) as client:
            resp = await client.get(f"{clean_url}/health")
            if resp.status_code != 200:
                return False, f"HTTP {resp.status_code} from {clean_url}/health"
            try:
                data = resp.json()
            except ValueError:
                return False, "Unexpected non-JSON response from /health"
            if isinstance(data, dict) and data.get("ok"):
                service = str(data.get("service") or "melora-worker")
                return True, f"Healthy ({service})"
            return False, "Worker /health did not return ok=true"
    except httpx.TimeoutException:
        return False, "Connection timed out"
    except httpx.HTTPError as exc:
        return False, f"Connection error: {exc}"


class WorkerClient:
    def __init__(self, cfg: NodeConfig, keystore: Ed25519KeyStore, vault: SessionVault) -> None:
        self.cfg = cfg
        self.keystore = keystore
        self.vault = vault
        self.recommended_heartbeat_sec: float = 20.0
        self.last_quota_level: str = "green"
        self._http = httpx.AsyncClient(
            http2=_has_h2(),
            timeout=httpx.Timeout(30.0, connect=10.0),
            limits=httpx.Limits(
                max_keepalive_connections=8,
                max_connections=16,
                keepalive_expiry=60.0,
            ),
        )

    async def aclose(self) -> None:
        await self._http.aclose()
        self.keystore.clear()

    async def _request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        require_jwt: bool = True,
    ) -> dict[str, Any]:
        target_url = httpx.URL(f"{self.cfg.worker_url}{path}", params=params)
        full_url_str = str(target_url)
        body_text = json.dumps(payload, separators=(",", ":")) if payload is not None else ""

        last_exc: Exception | None = None
        for attempt in range(3):
            # Regenerate timestamp, nonce, and Ed25519 signature on EVERY attempt
            headers = self.keystore.sign_headers(method, full_url_str, body_text)
            if body_text:
                headers["Content-Type"] = "application/json"
            if require_jwt:
                if not self.vault.session_jwt:
                    raise RuntimeError("SessionVault is locked")
                headers["Authorization"] = f"Bearer {self.vault.session_jwt}"

            try:
                resp = await self._http.request(
                    method,
                    target_url,
                    content=body_text.encode("utf-8") if body_text else None,
                    headers=headers,
                )
                if resp.status_code == 429 and attempt < 2:
                    retry_hdr = resp.headers.get("Retry-After", "")
                    try:
                        delay = min(15.0, max(0.5, float(retry_hdr)))
                    except ValueError:
                        delay = 1.0 * (attempt + 1)
                    await asyncio.sleep(delay)
                    continue
                if resp.status_code == 503:
                    try:
                        err_json = resp.json()
                    except Exception:
                        err_json = {}
                    if isinstance(err_json, dict) and err_json.get("quota_exceeded"):
                        resets = int(err_json.get("resets_in_sec") or 3600)
                        raise D1QuotaExceededError(
                            f"Cloudflare D1 free-tier daily quota exceeded (resets in ~{max(1, resets // 60)}m at 00:00 UTC)",
                            resets_in_sec=resets,
                        )
                if resp.status_code >= 500 and attempt < 2:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                if resp.status_code == 401 and require_jwt:
                    raise RuntimeError(
                        "Worker session expired or revoked (HTTP 401) — restart melora-node."
                    )
                resp.raise_for_status()
                return resp.json()
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < 2:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                raise

        if last_exc:
            raise last_exc
        raise RuntimeError(f"Worker request {method} {path} failed")

    async def request_session(self, mode: str) -> dict[str, Any]:
        return await self._request(
            "POST",
            "/api/node/session/request",
            {"hostname": self.cfg.hostname, "mode": mode},
            require_jwt=False,
        )

    async def poll_session(self, session_id: str) -> dict[str, Any]:
        return await self._request(
            "GET",
            "/api/node/session/poll",
            params={"session_id": session_id},
            require_jwt=False,
        )

    async def end_session(self) -> None:
        if not self.vault.is_unlocked:
            return
        try:
            await self._request("POST", "/api/node/session/end", {})
        except Exception:
            pass

    async def bootstrap(self) -> dict[str, Any]:
        return await self._request("GET", "/api/node/bootstrap")

    async def fetch_playlist_state(
        self,
        slug: str,
        uris: list[str],
        *,
        include_cached: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"slug": slug.lower(), "uris": uris}
        if include_cached:
            payload["include_cached"] = True
        return await self._request("POST", "/api/node/state/playlist", payload)

    async def fetch_track_refs(
        self, uris: list[str], *, exclude_slug: str | None = None
    ) -> list[dict[str, Any]]:
        if not uris:
            return []
        payload: dict[str, Any] = {"uris": uris}
        if exclude_slug:
            payload["exclude_slug"] = exclude_slug.lower()
        data = await self._request("POST", "/api/node/state/track-refs", payload)
        refs = data.get("refs")
        return list(refs) if isinstance(refs, list) else []

    async def touch_playlist_refs(self, updates: list[dict[str, Any]]) -> None:
        if not updates:
            return
        await self._request("POST", "/api/node/playlist/touch-refs", {"updates": updates})

    async def lease_job(self) -> dict[str, Any]:
        return await self._request("POST", "/api/node/lease", {})

    async def heartbeat(
        self, job_id: int | None = None, progress: dict[str, Any] | None = None
    ) -> str | None:
        payload: dict[str, Any] = {}
        if job_id is not None:
            payload["job_id"] = job_id
        if progress is not None:
            payload["progress"] = progress
        data = await self._request("POST", "/api/node/heartbeat", payload)
        hb_sec = data.get("heartbeat_interval_sec")
        if isinstance(hb_sec, (int, float)) and 10 <= hb_sec <= 60:
            self.recommended_heartbeat_sec = float(hb_sec)
        q_lvl = data.get("quota_level")
        if isinstance(q_lvl, str) and q_lvl:
            self.last_quota_level = q_lvl
        return data.get("command")

    async def commit_tracks(self, tracks: list[dict[str, Any]]) -> None:
        if not tracks:
            return
        await self._request("POST", "/api/node/commit/tracks", {"tracks": tracks})

    async def commit_playlist(self, payload: dict[str, Any]) -> None:
        await self._request("POST", "/api/node/commit/playlist", payload)

    async def patch_playlist_tracks(self, payload: dict[str, Any]) -> None:
        await self._request("POST", "/api/node/playlist/patch-tracks", payload)

    async def update_playlist_status(self, slug: str, action: str) -> None:
        await self._request(
            "POST",
            "/api/node/playlist/status",
            {"slug": slug.lower(), "action": action},
        )

    async def report_dead_letter(self, payload: dict[str, Any]) -> int:
        data = await self._request("POST", "/api/node/dead-letter", payload)
        return int(data.get("dead_letter_id", 0))

    async def request_confirm(self, payload: dict[str, Any]) -> str:
        data = await self._request("POST", "/api/node/confirm/request", payload)
        return str(data["confirm_id"])

    async def poll_confirm(self, confirm_id: str) -> str | None:
        data = await self._request(
            "GET", "/api/node/confirm/poll", params={"confirm_id": confirm_id}
        )
        return data.get("decision")

    async def send_alert(
        self,
        kind: str,
        title: str,
        detail: str,
        *,
        job_id: int | None = None,
    ) -> None:
        payload: dict[str, Any] = {"kind": kind, "title": title, "detail": detail}
        if job_id is not None:
            payload["job_id"] = job_id
        await self._request("POST", "/api/node/alert", payload)

    async def fetch_backend_tracks(
        self, *, cursor_uri: str | None = None, limit: int = 200
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"limit": limit}
        if cursor_uri:
            payload["cursor_uri"] = cursor_uri
        return await self._request("POST", "/api/node/backend/tracks", payload)

    async def set_backend_topic(self, topic_backend: int) -> None:
        await self._request("POST", "/api/node/backend/topic", {"topic_backend": topic_backend})

    async def complete_job(self, payload: dict[str, Any]) -> None:
        await self._request("POST", "/api/node/job/complete", payload)
