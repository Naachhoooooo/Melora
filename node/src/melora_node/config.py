"""Non-secret local node configuration (~/.melora/config.json)."""

from __future__ import annotations

import json
import socket
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlparse

CONFIG_DIR = Path.home() / ".melora"
CONFIG_FILE = CONFIG_DIR / "config.json"
STAGING_ROOT = CONFIG_DIR / "staging"
VALID_LIBRARY_LAYOUTS = ("flat", "playlist", "artist", "artist_album")


MIN_PREFETCH_DEPTH = 1
MAX_PREFETCH_DEPTH = 4
DEFAULT_PREFETCH_DEPTH = 2


def _validate_worker_url(raw_url: str) -> str:
    cleaned = raw_url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            f"Invalid worker_url '{raw_url}'. Expected an http:// or https:// URL."
        )
    return cleaned


@dataclass
class NodeConfig:
    worker_url: str
    key_id: str
    hostname: str
    cookies_browser: str | None = None
    cookies_file: str | None = None
    local_library_dir: str | None = None
    mirror_local_library: bool = True
    local_library_layout: str = "flat"
    enable_musicbrainz_enrichment: bool = False
    prefetch_depth: int = DEFAULT_PREFETCH_DEPTH

    def __post_init__(self) -> None:
        self.worker_url = _validate_worker_url(self.worker_url)
        if self.local_library_layout not in VALID_LIBRARY_LAYOUTS:
            self.local_library_layout = "flat"
        try:
            depth = int(self.prefetch_depth)
        except (TypeError, ValueError):
            depth = DEFAULT_PREFETCH_DEPTH
        self.prefetch_depth = max(MIN_PREFETCH_DEPTH, min(MAX_PREFETCH_DEPTH, depth))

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
        local_dir = str(raw.get("local_library_dir") or "").strip() or None
        mirror_raw = raw.get("mirror_local_library")
        mirror = True if mirror_raw is None else bool(mirror_raw)
        layout = str(raw.get("local_library_layout") or "flat").strip().lower()
        mb_enrich = bool(raw.get("enable_musicbrainz_enrichment", False))
        prefetch_raw = raw.get("prefetch_depth", DEFAULT_PREFETCH_DEPTH)
        return cls(
            worker_url=str(raw["worker_url"]),
            key_id=str(raw["key_id"]),
            hostname=str(raw.get("hostname") or socket.gethostname()),
            cookies_browser=browser,
            cookies_file=cookie_path,
            local_library_dir=local_dir,
            mirror_local_library=mirror,
            local_library_layout=layout,
            enable_musicbrainz_enrichment=mb_enrich,
            prefetch_depth=prefetch_raw,
        )

    def save(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        defaults = {
            "mirror_local_library": True,
            "local_library_layout": "flat",
            "enable_musicbrainz_enrichment": False,
            "prefetch_depth": DEFAULT_PREFETCH_DEPTH,
        }
        payload = {
            k: v
            for k, v in asdict(self).items()
            if v is not None and not (k in defaults and v == defaults[k])
        }
        CONFIG_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
