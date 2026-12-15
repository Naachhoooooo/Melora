"""Cross-platform Spotify -> Tidal / Qobuz / Deezer / Amazon ID resolver (Songlink + ISRC)."""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from ...cache import LocalCacheDB
from ..parser import CsvTrack

SONGLINK_API_URL = "https://api.song.link/v1-alpha.1/links"
DEEZER_ISRC_URL = "https://api.deezer.com/2.0/track/isrc:{isrc}"
_TIDAL_ID_RE = re.compile(r"/track/(\d+)")
_QOBUZ_ID_RE = re.compile(r"/track/(?:[^/]+/)?(\d+)")
_DEEZER_ID_RE = re.compile(r"/track/(\d+)")


@dataclass(frozen=True)
class ResolvedTrackIds:
    spotify_uri: str
    spotify_id: str
    isrc: str
    tidal_id: str = ""
    qobuz_id: str = ""
    deezer_id: str = ""
    amazon_url: str = ""

    @property
    def has_any_platform_id(self) -> bool:
        return bool(self.tidal_id or self.qobuz_id or self.deezer_id or self.amazon_url)


def extract_spotify_track_id(spotify_uri: str) -> str:
    uri = (spotify_uri or "").strip()
    if uri.startswith("spotify:track:"):
        return uri.split(":", 2)[2].strip()
    if "open.spotify.com/track/" in uri:
        path = urlparse(uri).path
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2 and parts[0] == "track":
            return parts[1].strip()
    return ""


def _extract_id(url: str, pattern: re.Pattern[str]) -> str:
    if not url:
        return ""
    m = pattern.search(url)
    return m.group(1) if m else ""


class CrossPlatformResolver:
    """Resolves Spotify tracks to canonical Tidal, Qobuz, Deezer, and Amazon IDs with SQLite caching."""

    def __init__(
        self,
        cache_db: LocalCacheDB | None = None,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._cache = cache_db
        self._owns_http = http_client is None
        self._http = http_client or httpx.Client(
            timeout=httpx.Timeout(12.0, connect=6.0),
            follow_redirects=True,
            headers={"User-Agent": "MeloraNode/3.0"},
        )
        self._rate_lock = threading.Lock()
        self._last_songlink_ts = 0.0

    def close(self) -> None:
        if self._owns_http:
            try:
                self._http.close()
            except Exception:
                pass

    def _query_songlink(self, spotify_id: str) -> dict[str, str]:
        if not spotify_id:
            return {}
        # Respect Songlink's public rate budget (~10 req/min unauthenticated) with light pacing
        with self._rate_lock:
            wait = 0.65 - (time.monotonic() - self._last_songlink_ts)
            if wait > 0:
                time.sleep(wait)
            self._last_songlink_ts = time.monotonic()

        try:
            resp = self._http.get(
                SONGLINK_API_URL,
                params={
                    "url": f"https://open.spotify.com/track/{spotify_id}",
                    "userCountry": "US",
                },
            )
            if resp.status_code != 200:
                return {}
            data: dict[str, Any] = resp.json()
        except Exception:
            return {}

        links = data.get("linksByPlatform")
        if not isinstance(links, dict):
            return {}

        tidal_url = str((links.get("tidal") or {}).get("url") or "")
        qobuz_url = str((links.get("qobuz") or {}).get("url") or "")
        deezer_url = str((links.get("deezer") or {}).get("url") or "")
        amazon_url = str((links.get("amazonMusic") or {}).get("url") or "")

        entities = data.get("entitiesByUniqueId")
        if isinstance(entities, dict):
            if not tidal_url:
                tidal_uid = str((links.get("tidal") or {}).get("entityUniqueId") or "")
                tidal_id = str((entities.get(tidal_uid) or {}).get("id") or "")
            else:
                tidal_id = _extract_id(tidal_url, _TIDAL_ID_RE)
            if not qobuz_url:
                qobuz_uid = str((links.get("qobuz") or {}).get("entityUniqueId") or "")
                qobuz_id = str((entities.get(qobuz_uid) or {}).get("id") or "")
            else:
                qobuz_id = _extract_id(qobuz_url, _QOBUZ_ID_RE)
            if not deezer_url:
                deezer_uid = str((links.get("deezer") or {}).get("entityUniqueId") or "")
                deezer_id = str((entities.get(deezer_uid) or {}).get("id") or "")
            else:
                deezer_id = _extract_id(deezer_url, _DEEZER_ID_RE)
        else:
            tidal_id = _extract_id(tidal_url, _TIDAL_ID_RE)
            qobuz_id = _extract_id(qobuz_url, _QOBUZ_ID_RE)
            deezer_id = _extract_id(deezer_url, _DEEZER_ID_RE)

        return {
            "tidal_id": tidal_id,
            "qobuz_id": qobuz_id,
            "deezer_id": deezer_id,
            "amazon_url": amazon_url,
        }

    def _query_deezer_isrc(self, isrc: str, expected_duration_ms: int) -> str:
        clean_isrc = re.sub(r"[\s-]+", "", isrc or "").upper()
        if not clean_isrc:
            return ""
        try:
            resp = self._http.get(DEEZER_ISRC_URL.format(isrc=clean_isrc))
            if resp.status_code != 200:
                return ""
            data = resp.json()
            if not isinstance(data, dict) or data.get("error"):
                return ""
            dz_id = str(data.get("id") or "").strip()
            dz_dur = int(data.get("duration") or 0)
            if expected_duration_ms > 0 and dz_dur > 0:
                expected_sec = round(expected_duration_ms / 1000)
                if abs(dz_dur - expected_sec) > max(5, round(expected_sec * 0.05)):
                    return ""
            return dz_id
        except Exception:
            return ""

    def resolve(self, track: CsvTrack) -> ResolvedTrackIds:
        spotify_id = extract_spotify_track_id(track.spotify_uri)
        clean_isrc = re.sub(r"[\s-]+", "", track.isrc or "").upper()

        if self._cache is not None and track.spotify_uri:
            cached = self._cache.get_resolved_ids(track.spotify_uri)
            if cached is not None and (
                cached.tidal_id or cached.qobuz_id or cached.deezer_id or cached.amazon_url
            ):
                return ResolvedTrackIds(
                    spotify_uri=track.spotify_uri,
                    spotify_id=spotify_id,
                    isrc=clean_isrc or cached.isrc,
                    tidal_id=cached.tidal_id,
                    qobuz_id=cached.qobuz_id,
                    deezer_id=cached.deezer_id,
                    amazon_url=cached.amazon_url,
                )

        found = self._query_songlink(spotify_id)
        tidal_id = found.get("tidal_id", "")
        qobuz_id = found.get("qobuz_id", "")
        deezer_id = found.get("deezer_id", "")
        amazon_url = found.get("amazon_url", "")

        if not deezer_id and clean_isrc:
            deezer_id = self._query_deezer_isrc(clean_isrc, track.duration_ms)

        result = ResolvedTrackIds(
            spotify_uri=track.spotify_uri,
            spotify_id=spotify_id,
            isrc=clean_isrc,
            tidal_id=tidal_id,
            qobuz_id=qobuz_id,
            deezer_id=deezer_id,
            amazon_url=amazon_url,
        )

        if self._cache is not None and track.spotify_uri and result.has_any_platform_id:
            self._cache.put_resolved_ids(
                spotify_uri=track.spotify_uri,
                isrc=result.isrc,
                tidal_id=result.tidal_id,
                qobuz_id=result.qobuz_id,
                deezer_id=result.deezer_id,
                amazon_url=result.amazon_url,
            )
        return result
