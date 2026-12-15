"""Local SQLite cache (~/.melora/v3/cache.db) for cross-platform IDs, mirror health, and FLAC vault index."""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import CACHE_DB_FILE, CONFIG_DIR

RESOLVED_TTL_SEC = 14 * 86400  # Cache Songlink/ISRC cross-platform IDs for 14 days


@dataclass(frozen=True)
class CachedResolvedIds:
    spotify_uri: str
    isrc: str
    tidal_id: str
    qobuz_id: str
    deezer_id: str
    amazon_url: str
    updated_at: int


@dataclass(frozen=True)
class MirrorHealthRecord:
    mirror_id: str
    name: str
    provider: str
    status: str  # ready | cooldown | unavailable
    latency_ms: int
    consecutive_failures: int
    cooldown_until: int
    last_checked_at: int
    last_error: str


class LocalCacheDB:
    """Thread-safe SQLite store with strictly parameterized queries."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or CACHE_DB_FILE
        self._lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;

                CREATE TABLE IF NOT EXISTS resolved_ids (
                    spotify_uri TEXT PRIMARY KEY,
                    isrc TEXT NOT NULL DEFAULT '',
                    tidal_id TEXT NOT NULL DEFAULT '',
                    qobuz_id TEXT NOT NULL DEFAULT '',
                    deezer_id TEXT NOT NULL DEFAULT '',
                    amazon_url TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS mirror_health (
                    mirror_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'ready',
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    cooldown_until INTEGER NOT NULL DEFAULT 0,
                    last_checked_at INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS vault_tracks (
                    path TEXT PRIMARY KEY,
                    spotify_uri TEXT NOT NULL DEFAULT '',
                    isrc TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    artists TEXT NOT NULL DEFAULT '',
                    album TEXT NOT NULL DEFAULT '',
                    duration_sec INTEGER NOT NULL DEFAULT 0,
                    codec TEXT NOT NULL DEFAULT '',
                    bits_per_sample INTEGER NOT NULL DEFAULT 0,
                    sample_rate INTEGER NOT NULL DEFAULT 0,
                    bitrate_kbps INTEGER NOT NULL DEFAULT 0,
                    is_lossless INTEGER NOT NULL DEFAULT 0,
                    file_size INTEGER NOT NULL DEFAULT 0,
                    mtime_ns INTEGER NOT NULL DEFAULT 0,
                    playlist_hint TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_vault_spotify_uri ON vault_tracks(spotify_uri);
                CREATE INDEX IF NOT EXISTS idx_vault_isrc ON vault_tracks(isrc);
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    # ── Cross-Platform ID Cache ────────────────────────────────────────────

    def get_resolved_ids(self, spotify_uri: str) -> CachedResolvedIds | None:
        if not spotify_uri:
            return None
        now = int(time.time())
        with self._lock:
            row = self._conn.execute(
                """
                SELECT spotify_uri, isrc, tidal_id, qobuz_id, deezer_id, amazon_url, updated_at
                FROM resolved_ids
                WHERE spotify_uri = ?
                """,
                (spotify_uri,),
            ).fetchone()
        if row is None:
            return None
        if now - int(row["updated_at"]) > RESOLVED_TTL_SEC:
            return None
        return CachedResolvedIds(
            spotify_uri=str(row["spotify_uri"]),
            isrc=str(row["isrc"]),
            tidal_id=str(row["tidal_id"]),
            qobuz_id=str(row["qobuz_id"]),
            deezer_id=str(row["deezer_id"]),
            amazon_url=str(row["amazon_url"]),
            updated_at=int(row["updated_at"]),
        )

    def put_resolved_ids(
        self,
        *,
        spotify_uri: str,
        isrc: str = "",
        tidal_id: str = "",
        qobuz_id: str = "",
        deezer_id: str = "",
        amazon_url: str = "",
    ) -> None:
        if not spotify_uri:
            return
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO resolved_ids (
                    spotify_uri, isrc, tidal_id, qobuz_id, deezer_id, amazon_url, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(spotify_uri) DO UPDATE SET
                    isrc = CASE WHEN excluded.isrc != '' THEN excluded.isrc ELSE resolved_ids.isrc END,
                    tidal_id = CASE WHEN excluded.tidal_id != '' THEN excluded.tidal_id ELSE resolved_ids.tidal_id END,
                    qobuz_id = CASE WHEN excluded.qobuz_id != '' THEN excluded.qobuz_id ELSE resolved_ids.qobuz_id END,
                    deezer_id = CASE WHEN excluded.deezer_id != '' THEN excluded.deezer_id ELSE resolved_ids.deezer_id END,
                    amazon_url = CASE WHEN excluded.amazon_url != '' THEN excluded.amazon_url ELSE resolved_ids.amazon_url END,
                    updated_at = excluded.updated_at
                """,
                (spotify_uri, isrc, tidal_id, qobuz_id, deezer_id, amazon_url, now),
            )
            self._conn.commit()

    # ── Mirror Health & Circuit Breaker ────────────────────────────────────

    def record_mirror_result(
        self,
        *,
        mirror_id: str,
        name: str,
        provider: str,
        ok: bool,
        latency_ms: int,
        error: str = "",
    ) -> MirrorHealthRecord:
        now = int(time.time())
        with self._lock:
            prev = self._conn.execute(
                "SELECT consecutive_failures FROM mirror_health WHERE mirror_id = ?",
                (mirror_id,),
            ).fetchone()
            prev_fails = int(prev["consecutive_failures"]) if prev is not None else 0

            if ok:
                fails = 0
                status = "ready"
                cooldown_until = 0
                err_clean = ""
            else:
                fails = prev_fails + 1
                cooldown_steps = (30, 120, 300, 600)
                backoff = cooldown_steps[min(fails - 1, len(cooldown_steps) - 1)]
                cooldown_until = now + backoff
                status = "unavailable" if fails >= 3 else "cooldown"
                err_clean = (error or "Request failed")[:180]

            self._conn.execute(
                """
                INSERT INTO mirror_health (
                    mirror_id, name, provider, status, latency_ms,
                    consecutive_failures, cooldown_until, last_checked_at, last_error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mirror_id) DO UPDATE SET
                    name = excluded.name,
                    provider = excluded.provider,
                    status = excluded.status,
                    latency_ms = excluded.latency_ms,
                    consecutive_failures = excluded.consecutive_failures,
                    cooldown_until = excluded.cooldown_until,
                    last_checked_at = excluded.last_checked_at,
                    last_error = excluded.last_error
                """,
                (
                    mirror_id,
                    name,
                    provider,
                    status,
                    max(0, int(latency_ms)),
                    fails,
                    cooldown_until,
                    now,
                    err_clean,
                ),
            )
            self._conn.commit()
        return MirrorHealthRecord(
            mirror_id=mirror_id,
            name=name,
            provider=provider,
            status=status,
            latency_ms=max(0, int(latency_ms)),
            consecutive_failures=fails,
            cooldown_until=cooldown_until,
            last_checked_at=now,
            last_error=err_clean,
        )

    def list_mirror_health(self) -> dict[str, MirrorHealthRecord]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT mirror_id, name, provider, status, latency_ms,
                       consecutive_failures, cooldown_until, last_checked_at, last_error
                FROM mirror_health
                """
            ).fetchall()
        out: dict[str, MirrorHealthRecord] = {}
        for r in rows:
            rec = MirrorHealthRecord(
                mirror_id=str(r["mirror_id"]),
                name=str(r["name"]),
                provider=str(r["provider"]),
                status=str(r["status"]),
                latency_ms=int(r["latency_ms"]),
                consecutive_failures=int(r["consecutive_failures"]),
                cooldown_until=int(r["cooldown_until"]),
                last_checked_at=int(r["last_checked_at"]),
                last_error=str(r["last_error"]),
            )
            out[rec.mirror_id] = rec
        return out

    # ── Local Vault Index ──────────────────────────────────────────────────

    def replace_vault_tracks(self, rows: list[dict[str, Any]]) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM vault_tracks")
            self._conn.executemany(
                """
                INSERT INTO vault_tracks (
                    path, spotify_uri, isrc, title, artists, album,
                    duration_sec, codec, bits_per_sample, sample_rate,
                    bitrate_kbps, is_lossless, file_size, mtime_ns, playlist_hint
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        str(r.get("path") or ""),
                        str(r.get("spotify_uri") or ""),
                        str(r.get("isrc") or ""),
                        str(r.get("title") or ""),
                        str(r.get("artists") or ""),
                        str(r.get("album") or ""),
                        int(r.get("duration_sec") or 0),
                        str(r.get("codec") or ""),
                        int(r.get("bits_per_sample") or 0),
                        int(r.get("sample_rate") or 0),
                        int(r.get("bitrate_kbps") or 0),
                        1 if r.get("is_lossless") else 0,
                        int(r.get("file_size") or 0),
                        int(r.get("mtime_ns") or 0),
                        str(r.get("playlist_hint") or ""),
                    )
                    for r in rows
                ],
            )
            self._conn.commit()

    def query_vault_tracks(
        self,
        *,
        search: str = "",
        format_filter: str = "all",
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        clean_q = (search or "").strip().lower()
        if clean_q:
            like = f"%{clean_q}%"
            clauses.append(
                "(LOWER(title) LIKE ? OR LOWER(artists) LIKE ? OR LOWER(album) LIKE ? OR LOWER(isrc) LIKE ?)"
            )
            params.extend([like, like, like, like])
        fmt = (format_filter or "all").strip().lower()
        if fmt == "flac" or fmt == "lossless":
            clauses.append("is_lossless = 1")
        elif fmt == "m4a" or fmt == "lossy":
            clauses.append("is_lossless = 0")

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(2000, int(limit))))
        with self._lock:
            rows = self._conn.execute(
                f"""
                SELECT path, spotify_uri, isrc, title, artists, album,
                       duration_sec, codec, bits_per_sample, sample_rate,
                       bitrate_kbps, is_lossless, file_size, mtime_ns, playlist_hint
                FROM vault_tracks
                {where_sql}
                ORDER BY is_lossless DESC, LOWER(artists) ASC, LOWER(title) ASC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [
            {
                "path": str(r["path"]),
                "spotify_uri": str(r["spotify_uri"]),
                "isrc": str(r["isrc"]),
                "title": str(r["title"]),
                "artists": str(r["artists"]),
                "album": str(r["album"]),
                "duration_sec": int(r["duration_sec"]),
                "codec": str(r["codec"]),
                "bits_per_sample": int(r["bits_per_sample"]),
                "sample_rate": int(r["sample_rate"]),
                "bitrate_kbps": int(r["bitrate_kbps"]),
                "is_lossless": bool(r["is_lossless"]),
                "file_size": int(r["file_size"]),
                "playlist_hint": str(r["playlist_hint"]),
            }
            for r in rows
        ]

    def vault_stats(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total_tracks,
                    SUM(CASE WHEN is_lossless = 1 THEN 1 ELSE 0 END) AS lossless_tracks,
                    COALESCE(SUM(file_size), 0) AS total_bytes
                FROM vault_tracks
                """
            ).fetchone()
        total = int(row["total_tracks"] or 0) if row else 0
        lossless = int(row["lossless_tracks"] or 0) if row else 0
        total_bytes = int(row["total_bytes"] or 0) if row else 0
        return {
            "total_tracks": total,
            "lossless_tracks": lossless,
            "lossy_tracks": max(0, total - lossless),
            "lossless_pct": round((lossless / total) * 100) if total > 0 else 0,
            "total_bytes": total_bytes,
        }


def default_cache_db() -> LocalCacheDB:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    return LocalCacheDB(CACHE_DB_FILE)
