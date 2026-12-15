"""Zero-config community lossless mirror pool with adaptive circuit breaker and optional remote manifest."""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from ...cache import LocalCacheDB, MirrorHealthRecord
from ..media import _validate_public_http_url
from .resolver import ResolvedTrackIds


@dataclass(frozen=True)
class MirrorEndpoint:
    mirror_id: str
    name: str
    provider: str  # tidal | qobuz | deezer | amazon
    base_url: str
    kind: str  # hifi_tidal | qobuz_json | dab_api | generic_json
    health_path: str = "/"
    track_path: str = "/track/"
    priority: int = 10


# Default zero-config community lossless endpoints (automatically health-checked & circuit-broken)
BUILTIN_MIRRORS: tuple[MirrorEndpoint, ...] = (
    MirrorEndpoint(
        mirror_id="hifi-tidal-1",
        name="Hi-Fi Tidal Relay A",
        provider="tidal",
        base_url="https://triton.squid.wtf",
        kind="hifi_tidal",
        health_path="/",
        track_path="/track/",
        priority=10,
    ),
    MirrorEndpoint(
        mirror_id="hifi-tidal-2",
        name="Hi-Fi Tidal Relay B",
        provider="tidal",
        base_url="https://wolf.qqdl.site",
        kind="hifi_tidal",
        health_path="/",
        track_path="/track/",
        priority=15,
    ),
    MirrorEndpoint(
        mirror_id="hifi-tidal-3",
        name="Hi-Fi Tidal Relay C",
        provider="tidal",
        base_url="https://tidal-api.binimum.org",
        kind="hifi_tidal",
        health_path="/",
        track_path="/track/",
        priority=20,
    ),
    MirrorEndpoint(
        mirror_id="dab-qobuz-1",
        name="Qobuz Lossless Relay A",
        provider="qobuz",
        base_url="https://dab.yeet.su",
        kind="qobuz_json",
        health_path="/api/health",
        track_path="/api/stream",
        priority=25,
    ),
    MirrorEndpoint(
        mirror_id="qobuz-relay-2",
        name="Qobuz Lossless Relay B",
        provider="qobuz",
        base_url="https://eu.qobuz.squid.wtf",
        kind="qobuz_json",
        health_path="/",
        track_path="/api/download-music",
        priority=30,
    ),
)


def _extract_stream_url_from_json(payload: Any) -> str | None:
    """Extract a direct FLAC URL from standard Hi-Fi relay JSON or base64 Tidal manifest payloads."""
    if not isinstance(payload, dict):
        return None

    for key in ("OriginalTrackUrl", "download_url", "stream_url", "flac_url", "url"):
        val = payload.get(key)
        if isinstance(val, str) and val.startswith(("http://", "https://")):
            return val

    data = payload.get("data")
    if isinstance(data, dict):
        direct = _extract_stream_url_from_json(data)
        if direct:
            return direct
        manifest_b64 = data.get("manifest")
        if isinstance(manifest_b64, str) and manifest_b64:
            try:
                decoded = base64.b64decode(manifest_b64).decode("utf-8", errors="ignore")
                parsed_manifest = json.loads(decoded)
                urls = parsed_manifest.get("urls")
                if isinstance(urls, list):
                    for u in urls:
                        if isinstance(u, str) and u.startswith(("http://", "https://")):
                            return u
            except Exception:
                pass
    elif isinstance(data, list):
        for item in data:
            found = _extract_stream_url_from_json(item)
            if found:
                return found

    return None


class MirrorPool:
    """Manages built-in + optional manifest lossless mirrors with adaptive cooldown & latency sorting."""

    def __init__(
        self,
        cache_db: LocalCacheDB | None = None,
        *,
        manifest_url: str = "",
        http_client: httpx.Client | None = None,
    ) -> None:
        self._cache = cache_db
        self._manifest_url = (manifest_url or "").strip()
        self._owns_http = http_client is None
        self._http = http_client or httpx.Client(
            timeout=httpx.Timeout(18.0, connect=6.0),
            follow_redirects=True,
            headers={"User-Agent": "MeloraNode/3.0"},
        )
        self._endpoints: list[MirrorEndpoint] = list(BUILTIN_MIRRORS)
        self._manifest_loaded_at: float = 0.0

    def close(self) -> None:
        if self._owns_http:
            try:
                self._http.close()
            except Exception:
                pass

    def set_manifest_url(self, url: str) -> None:
        cleaned = (url or "").strip()
        if cleaned != self._manifest_url:
            self._manifest_url = cleaned
            self._manifest_loaded_at = 0.0

    def refresh_manifest_if_configured(self, *, force: bool = False) -> int:
        """Load optional user-specified HTTPS JSON manifest of mirror endpoints."""
        if not self._manifest_url:
            self._endpoints = list(BUILTIN_MIRRORS)
            return len(self._endpoints)
        if not force and (time.monotonic() - self._manifest_loaded_at) < 1800.0:
            return len(self._endpoints)

        try:
            safe_url = _validate_public_http_url(self._manifest_url)
            if urlparse(safe_url).scheme != "https":
                return len(self._endpoints)
            resp = self._http.get(safe_url)
            resp.raise_for_status()
            raw = resp.json()
            entries = raw.get("mirrors") if isinstance(raw, dict) else raw
            if not isinstance(entries, list):
                return len(self._endpoints)

            custom: list[MirrorEndpoint] = []
            seen_ids: set[str] = set()
            for idx, item in enumerate(entries[:24]):
                if not isinstance(item, dict):
                    continue
                base_url = str(item.get("base_url") or "").strip().rstrip("/")
                provider = str(item.get("provider") or "").strip().lower()
                if not base_url or provider not in ("tidal", "qobuz", "deezer", "amazon"):
                    continue
                try:
                    _validate_public_http_url(base_url)
                    if urlparse(base_url).scheme != "https":
                        continue
                except Exception:
                    continue
                mid = str(item.get("id") or f"custom-{provider}-{idx}").strip()[:48]
                if mid in seen_ids:
                    continue
                seen_ids.add(mid)
                custom.append(
                    MirrorEndpoint(
                        mirror_id=mid,
                        name=str(item.get("name") or f"Custom {provider.title()} #{idx + 1}")[:64],
                        provider=provider,
                        base_url=base_url,
                        kind=str(item.get("kind") or "hifi_tidal"),
                        health_path=str(item.get("health_path") or "/"),
                        track_path=str(item.get("track_path") or "/track/"),
                        priority=int(item.get("priority") or (idx + 1)),
                    )
                )

            if custom:
                builtin_rest = [m for m in BUILTIN_MIRRORS if m.mirror_id not in seen_ids]
                self._endpoints = custom + builtin_rest
            self._manifest_loaded_at = time.monotonic()
        except Exception:
            pass
        return len(self._endpoints)

    def list_endpoints(self) -> list[MirrorEndpoint]:
        self.refresh_manifest_if_configured(force=False)
        return list(self._endpoints)

    def get_status_snapshot(self) -> list[dict[str, Any]]:
        """Return clean UI-ready mirror health rows."""
        health_map = self._cache.list_mirror_health() if self._cache else {}
        now = int(time.time())
        rows: list[dict[str, Any]] = []
        for ep in self.list_endpoints():
            rec: MirrorHealthRecord | None = health_map.get(ep.mirror_id)
            if rec is None:
                status = "ready"
                latency_ms = 0
                last_checked_at = 0
                last_error = ""
                cooldown_remaining = 0
            else:
                cooldown_remaining = max(0, rec.cooldown_until - now)
                if rec.status == "ready" or cooldown_remaining == 0:
                    status = "ready" if rec.consecutive_failures == 0 else "cooldown"
                else:
                    status = rec.status
                latency_ms = rec.latency_ms
                last_checked_at = rec.last_checked_at
                last_error = rec.last_error
            rows.append(
                {
                    "id": ep.mirror_id,
                    "name": ep.name,
                    "provider": ep.provider,
                    "host": urlparse(ep.base_url).hostname or ep.base_url,
                    "status": status,
                    "latency_ms": latency_ms,
                    "cooldown_sec": cooldown_remaining,
                    "last_checked_at": last_checked_at,
                    "last_error": last_error,
                }
            )
        return rows

    def probe_all(self) -> list[dict[str, Any]]:
        """Probe every active mirror endpoint and update health + latency records."""
        self.refresh_manifest_if_configured(force=True)
        for ep in self._endpoints:
            t0 = time.monotonic()
            ok = False
            err = ""
            try:
                probe_url = f"{ep.base_url}{ep.health_path}"
                _validate_public_http_url(probe_url)
                resp = self._http.get(probe_url, timeout=6.0)
                ok = resp.status_code < 500
                if not ok:
                    err = f"HTTP {resp.status_code}"
            except Exception as exc:
                ok = False
                err = str(exc)[:140]
            latency_ms = int(round((time.monotonic() - t0) * 1000))
            if self._cache is not None:
                self._cache.record_mirror_result(
                    mirror_id=ep.mirror_id,
                    name=ep.name,
                    provider=ep.provider,
                    ok=ok,
                    latency_ms=latency_ms,
                    error=err,
                )
        return self.get_status_snapshot()

    def _ordered_candidates(self, resolved: ResolvedTrackIds) -> list[MirrorEndpoint]:
        health_map = self._cache.list_mirror_health() if self._cache else {}
        now = int(time.time())
        eligible: list[tuple[int, int, int, MirrorEndpoint]] = []
        for ep in self.list_endpoints():
            if ep.provider == "tidal" and not resolved.tidal_id:
                continue
            if ep.provider == "qobuz" and not resolved.qobuz_id:
                continue
            if ep.provider == "deezer" and not resolved.deezer_id:
                continue
            if ep.provider == "amazon" and not resolved.amazon_url:
                continue

            rec = health_map.get(ep.mirror_id)
            if rec is not None and rec.cooldown_until > now:
                continue
            fails = rec.consecutive_failures if rec is not None else 0
            lat = rec.latency_ms if (rec is not None and rec.latency_ms > 0) else 9999
            eligible.append((fails, ep.priority, lat, ep))

        eligible.sort(key=lambda item: (item[0], item[1], item[2]))
        return [item[3] for item in eligible]

    def resolve_stream_url(
        self, resolved: ResolvedTrackIds
    ) -> tuple[str, MirrorEndpoint] | None:
        """Try healthy mirrors in priority/latency order and return (direct_flac_url, endpoint)."""
        for ep in self._ordered_candidates(resolved):
            t0 = time.monotonic()
            try:
                url = self._query_endpoint(ep, resolved)
                latency_ms = int(round((time.monotonic() - t0) * 1000))
                if url:
                    safe_stream = _validate_public_http_url(url)
                    if self._cache is not None:
                        self._cache.record_mirror_result(
                            mirror_id=ep.mirror_id,
                            name=ep.name,
                            provider=ep.provider,
                            ok=True,
                            latency_ms=latency_ms,
                        )
                    return safe_stream, ep
            except Exception as exc:
                latency_ms = int(round((time.monotonic() - t0) * 1000))
                if self._cache is not None:
                    self._cache.record_mirror_result(
                        mirror_id=ep.mirror_id,
                        name=ep.name,
                        provider=ep.provider,
                        ok=False,
                        latency_ms=latency_ms,
                        error=str(exc)[:140],
                    )
        return None

    def _query_endpoint(self, ep: MirrorEndpoint, resolved: ResolvedTrackIds) -> str | None:
        endpoint_url = f"{ep.base_url}{ep.track_path}"
        _validate_public_http_url(endpoint_url)

        params: dict[str, str] = {}
        if ep.provider == "tidal" and resolved.tidal_id:
            params = {"id": resolved.tidal_id, "quality": "LOSSLESS"}
        elif ep.provider == "qobuz" and resolved.qobuz_id:
            params = {"trackId": resolved.qobuz_id, "track_id": resolved.qobuz_id, "quality": "6"}
        elif ep.provider == "deezer" and resolved.deezer_id:
            params = {"id": resolved.deezer_id, "quality": "FLAC"}
        elif ep.provider == "amazon" and resolved.amazon_url:
            params = {"url": resolved.amazon_url}
        else:
            return None

        resp = self._http.get(endpoint_url, params=params)
        if resp.status_code in (429, 500, 502, 503, 504):
            raise RuntimeError(f"HTTP {resp.status_code}")
        if resp.status_code != 200:
            return None

        ct = resp.headers.get("content-type", "").lower()
        if "audio/flac" in ct or "audio/x-flac" in ct:
            return str(resp.url)
        try:
            data = resp.json()
        except ValueError:
            return None
        return _extract_stream_url_from_json(data)
