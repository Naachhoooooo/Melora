"""Unified Hybrid Lossless Audio Engine (Cross-Platform ID -> Accounts/Mirrors -> SSRF Download -> FLAC Verify)."""

from __future__ import annotations

import hashlib
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx

from ...auth import ProviderCredentialStore
from ...cache import LocalCacheDB
from ...config import STAGING_ROOT
from ..media import TransferProgress, _validate_public_http_url
from ..parser import CsvTrack
from .accounts import OfficialAccountPool
from .mirrors import MirrorPool
from .resolver import CrossPlatformResolver
from .verifier import MAX_FLAC_BYTES, VerifiedFlacInfo, verify_lossless_flac


@dataclass(frozen=True)
class LosslessAcquisition:
    flac_path: Path
    work_dir: Path
    provider_name: str  # e.g. "Hi-Fi Tidal Relay A" or "Tidal Account"
    provider_kind: str  # "account" | "mirror"
    info: VerifiedFlacInfo

    def cleanup(self) -> None:
        shutil.rmtree(self.work_dir, ignore_errors=True)


class HybridLosslessEngine:
    """Zero-config hybrid lossless downloader coordinating Songlink/ISRC, accounts, mirrors, and FLAC verification."""

    def __init__(
        self,
        *,
        cache_db: LocalCacheDB | None = None,
        cred_store: ProviderCredentialStore | None = None,
        manifest_url: str = "",
        source_priority: list[str] | None = None,
        enabled: bool = True,
    ) -> None:
        self.enabled = enabled
        self.source_priority = list(source_priority or ("accounts", "mirrors", "ytm"))
        self.cache_db = cache_db
        self.resolver = CrossPlatformResolver(cache_db=cache_db)
        self.accounts = OfficialAccountPool(cred_store=cred_store)
        self.mirrors = MirrorPool(cache_db=cache_db, manifest_url=manifest_url)

    def close(self) -> None:
        self.resolver.close()
        self.accounts.close()
        self.mirrors.close()

    def _download_flac_stream(
        self,
        url: str,
        dest_path: Path,
        on_progress: Callable[[TransferProgress], None] | None = None,
    ) -> None:
        safe_url = _validate_public_http_url(url)
        t0 = time.monotonic()
        downloaded = 0
        with httpx.Client(
            timeout=httpx.Timeout(120.0, connect=20.0),
            follow_redirects=True,
            headers={"User-Agent": "MeloraNode/3.0"},
        ) as client:
            with client.stream("GET", safe_url) as resp:
                resp.raise_for_status()
                _validate_public_http_url(str(resp.url))
                total_bytes = int(resp.headers.get("content-length") or 0)
                if total_bytes > MAX_FLAC_BYTES:
                    raise RuntimeError("FLAC file exceeds 200 MB safety ceiling")
                with dest_path.open("wb") as fh:
                    for chunk in resp.iter_bytes(256 * 1024):
                        if not chunk:
                            continue
                        downloaded += len(chunk)
                        if downloaded > MAX_FLAC_BYTES:
                            raise RuntimeError("FLAC stream exceeded 200 MB safety ceiling")
                        fh.write(chunk)
                        if on_progress is not None:
                            elapsed = max(0.05, time.monotonic() - t0)
                            on_progress(
                                TransferProgress(
                                    phase="download",
                                    done_bytes=downloaded,
                                    total_bytes=total_bytes or downloaded,
                                    speed_bps=downloaded / elapsed,
                                )
                            )

    def acquire(
        self,
        job_id: int,
        track: CsvTrack,
        on_progress: Callable[[TransferProgress], None] | None = None,
    ) -> LosslessAcquisition | None:
        """Attempt to acquire and verify a genuine lossless FLAC file for `track`, or return None for YTM fallback."""
        if not self.enabled:
            return None

        resolved = self.resolver.resolve(track)
        if not resolved.has_any_platform_id:
            return None

        track_hash = hashlib.sha1((track.spotify_uri or track.title).encode("utf-8")).hexdigest()[:12]
        work_dir = STAGING_ROOT / f"job_{job_id}" / f"{track_hash}_flac"

        for tier in self.source_priority:
            if tier == "ytm":
                break
            stream_url: str | None = None
            provider_name = ""
            provider_kind = ""

            if tier == "accounts":
                hit = self.accounts.resolve_stream_url(resolved)
                if hit is not None:
                    stream_url, provider_name = hit
                    provider_kind = "account"
            elif tier == "mirrors":
                hit_m = self.mirrors.resolve_stream_url(resolved)
                if hit_m is not None:
                    stream_url, ep = hit_m
                    provider_name = ep.name
                    provider_kind = "mirror"

            if not stream_url:
                continue

            work_dir.mkdir(parents=True, exist_ok=True)
            flac_path = work_dir / "master.flac"
            try:
                self._download_flac_stream(stream_url, flac_path, on_progress=on_progress)
                verified, _reason = verify_lossless_flac(
                    flac_path,
                    expected_duration_ms=track.duration_ms,
                    run_ffmpeg_check=True,
                )
                if verified is not None:
                    return LosslessAcquisition(
                        flac_path=flac_path,
                        work_dir=work_dir,
                        provider_name=provider_name,
                        provider_kind=provider_kind,
                        info=verified,
                    )
            except Exception:
                pass
            shutil.rmtree(work_dir, ignore_errors=True)

        return None
