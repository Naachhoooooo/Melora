"""Non-secret local node configuration (~/.melora/config.json)."""

from __future__ import annotations

import json
import re
import socket
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlparse

CONFIG_DIR = Path.home() / ".melora"
CONFIG_FILE = CONFIG_DIR / "config.json"
STAGING_ROOT = CONFIG_DIR / "staging"
VALID_LIBRARY_LAYOUTS = ("playlist", "flat", "artist", "artist_album", "vault")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

MIN_PREFETCH_DEPTH = 1
MAX_PREFETCH_DEPTH = 4
DEFAULT_PREFETCH_DEPTH = 2

MIN_PROVIDER_TIMEOUT_SEC = 30
MAX_PROVIDER_TIMEOUT_SEC = 600
DEFAULT_PROVIDER_TIMEOUT_SEC = 120


def default_cache_dir() -> Path:
    """Return the default persistent local cache root (~/.melora/cache)."""
    return CONFIG_DIR / "cache"


def _validate_worker_url(raw_url: str) -> str:
    cleaned = raw_url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            f"Invalid worker_url '{raw_url}'. Expected an http:// or https:// URL."
        )
    return cleaned


def _normalize_github_repo(raw_repo: str | None) -> str:
    cleaned = (raw_repo or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith(("https://github.com/", "http://github.com/")):
        cleaned = urlparse(cleaned).path.strip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    cleaned = cleaned.strip("/")
    if not _GITHUB_REPO_RE.match(cleaned):
        return ""
    return cleaned


@dataclass
class NodeConfig:
    worker_url: str
    key_id: str
    hostname: str
    cookies_browser: str | None = None
    cookies_file: str | None = None
    local_library_dir: str | None = None
    lossless_watch_dir: str | None = None
    mirror_local_library: bool = True
    local_library_layout: str = "playlist"
    enable_musicbrainz_enrichment: bool = False
    prefetch_depth: int = DEFAULT_PREFETCH_DEPTH
    auto_upgrade_local_lossless: bool = True
    sync_local_playlists: bool = True
    write_m3u8: bool = False
    external_cli_command: str = ""
    external_cli_timeout_sec: int = DEFAULT_PROVIDER_TIMEOUT_SEC
    github_repo: str = ""
    auto_check_updates: bool = True

    def __post_init__(self) -> None:
        self.worker_url = _validate_worker_url(self.worker_url)
        if self.local_library_layout not in VALID_LIBRARY_LAYOUTS:
            self.local_library_layout = "playlist"
        try:
            depth = int(self.prefetch_depth)
        except (TypeError, ValueError):
            depth = DEFAULT_PREFETCH_DEPTH
        self.prefetch_depth = max(MIN_PREFETCH_DEPTH, min(MAX_PREFETCH_DEPTH, depth))
        self.lossless_watch_dir = (self.lossless_watch_dir or "").strip() or None
        self.external_cli_command = (self.external_cli_command or "").strip()
        try:
            timeout_s = int(self.external_cli_timeout_sec)
        except (TypeError, ValueError):
            timeout_s = DEFAULT_PROVIDER_TIMEOUT_SEC
        self.external_cli_timeout_sec = max(
            MIN_PROVIDER_TIMEOUT_SEC, min(MAX_PROVIDER_TIMEOUT_SEC, timeout_s)
        )
        self.github_repo = _normalize_github_repo(self.github_repo)

    @classmethod
    def exists(cls) -> bool:
        return CONFIG_FILE.exists()

    @classmethod
    def load(cls) -> NodeConfig:
        if not CONFIG_FILE.exists():
            raise FileNotFoundError(
                f"Melora node is not initialized ({CONFIG_FILE} missing). Run `melora-node init` first."
            )
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
        browser = str(raw.get("cookies_browser") or "").strip() or None
        cookie_path = str(raw.get("cookies_file") or "").strip() or None
        if "local_library_dir" in raw:
            local_dir = str(raw.get("local_library_dir") or "").strip() or None
        else:
            local_dir = str(default_cache_dir())
        watch_dir = str(raw.get("lossless_watch_dir") or "").strip() or None
        mirror_raw = raw.get("mirror_local_library")
        mirror = True if mirror_raw is None else bool(mirror_raw)
        layout = str(raw.get("local_library_layout") or "playlist").strip().lower()
        mb_enrich = bool(raw.get("enable_musicbrainz_enrichment", False))
        prefetch_raw = raw.get("prefetch_depth", DEFAULT_PREFETCH_DEPTH)
        auto_up_raw = raw.get("auto_upgrade_local_lossless")
        auto_up = True if auto_up_raw is None else bool(auto_up_raw)
        sync_pl_raw = raw.get("sync_local_playlists")
        sync_pl = True if sync_pl_raw is None else bool(sync_pl_raw)
        write_m3u8 = bool(raw.get("write_m3u8", False))
        ext_cmd = str(raw.get("external_cli_command") or "").strip()
        ext_timeout = raw.get("external_cli_timeout_sec", DEFAULT_PROVIDER_TIMEOUT_SEC)
        github_repo = str(raw.get("github_repo") or "").strip()
        auto_check_raw = raw.get("auto_check_updates")
        auto_check = True if auto_check_raw is None else bool(auto_check_raw)
        return cls(
            worker_url=str(raw["worker_url"]),
            key_id=str(raw["key_id"]),
            hostname=str(raw.get("hostname") or socket.gethostname()),
            cookies_browser=browser,
            cookies_file=cookie_path,
            local_library_dir=local_dir,
            lossless_watch_dir=watch_dir,
            mirror_local_library=mirror,
            local_library_layout=layout,
            enable_musicbrainz_enrichment=mb_enrich,
            prefetch_depth=prefetch_raw,
            auto_upgrade_local_lossless=auto_up,
            sync_local_playlists=sync_pl,
            write_m3u8=write_m3u8,
            external_cli_command=ext_cmd,
            external_cli_timeout_sec=ext_timeout,
            github_repo=github_repo,
            auto_check_updates=auto_check,
        )

    def save(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        defaults: dict[str, object] = {
            "mirror_local_library": True,
            "local_library_layout": "playlist",
            "enable_musicbrainz_enrichment": False,
            "prefetch_depth": DEFAULT_PREFETCH_DEPTH,
            "auto_upgrade_local_lossless": True,
            "sync_local_playlists": True,
            "write_m3u8": False,
            "external_cli_command": "",
            "external_cli_timeout_sec": DEFAULT_PROVIDER_TIMEOUT_SEC,
            "github_repo": "",
            "auto_check_updates": True,
        }
        payload: dict[str, object] = {}
        for k, v in asdict(self).items():
            if k == "local_library_dir":
                payload[k] = "" if v is None else v
                continue
            if v is not None and not (k in defaults and v == defaults[k]):
                payload[k] = v
        CONFIG_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
