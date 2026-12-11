"""Non-secret local node configuration (~/.melora/config.json)."""

from __future__ import annotations

import json
import socket
from dataclasses import asdict, dataclass
from pathlib import Path

CONFIG_DIR = Path.home() / ".melora"
CONFIG_FILE = CONFIG_DIR / "config.json"
STAGING_ROOT = CONFIG_DIR / "staging"


@dataclass
class NodeConfig:
    worker_url: str
    key_id: str
    hostname: str
    cookies_browser: str | None = None
    cookies_file: str | None = None
    local_library_dir: str | None = None
    mirror_local_library: bool = True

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
        return cls(
            worker_url=str(raw["worker_url"]).rstrip("/"),
            key_id=str(raw["key_id"]),
            hostname=str(raw.get("hostname") or socket.gethostname()),
            cookies_browser=browser,
            cookies_file=cookie_path,
            local_library_dir=local_dir,
            mirror_local_library=mirror,
        )

    def save(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        payload = {
            k: v
            for k, v in asdict(self).items()
            if v is not None and not (k == "mirror_local_library" and v is True)
        }
        CONFIG_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
