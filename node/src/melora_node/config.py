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

    @classmethod
    def load(cls) -> NodeConfig:
        if not CONFIG_FILE.exists():
            raise FileNotFoundError(
                f"Melora node is not initialized ({CONFIG_FILE} missing). Run `melora-node init` first."
            )
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
        return cls(
            worker_url=str(raw["worker_url"]).rstrip("/"),
            key_id=str(raw["key_id"]),
            hostname=str(raw.get("hostname") or socket.gethostname()),
        )

    def save(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")
