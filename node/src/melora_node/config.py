"""Clean-slate Melora Node v3.0 non-secret configuration (~/.melora/v3/config.json)."""

from __future__ import annotations

import json
import re
import socket
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SCHEMA_VERSION = 3
CONFIG_DIR = Path.home() / ".melora" / "v3"
CONFIG_FILE = CONFIG_DIR / "config.json"
CACHE_DB_FILE = CONFIG_DIR / "cache.db"
STAGING_ROOT = CONFIG_DIR / "staging"

MIN_PREFETCH_DEPTH = 1
MAX_PREFETCH_DEPTH = 4
DEFAULT_PREFETCH_DEPTH = 2

VALID_THEMES = ("system", "light", "dark")
VALID_SOURCES = ("accounts", "mirrors", "ytm")
DEFAULT_SOURCE_PRIORITY: tuple[str, ...] = ("accounts", "mirrors", "ytm")

_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
DEFAULT_GITHUB_REPO = "Naachhoooooo/melora"


def default_vault_dir() -> Path:
    """Return the default canonical FLAC vault directory (~/.melora/v3/vault)."""
    return CONFIG_DIR / "vault"


def validate_worker_url(raw_url: str) -> str:
    cleaned = (raw_url or "").strip().rstrip("/")
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            f"Invalid worker_url '{raw_url}'. Expected an http:// or https:// URL."
        )
    return cleaned


def validate_manifest_url(raw_url: str | None) -> str:
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("Mirror manifest URL must use https:// with a valid hostname.")
    return cleaned


def normalize_github_repo(raw_repo: str | None) -> str:
    cleaned = (raw_repo or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith(("https://github.com/", "http://github.com/")):
        cleaned = urlparse(cleaned).path.strip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    cleaned = cleaned.strip("/")
    return cleaned if _GITHUB_REPO_RE.match(cleaned) else ""


def normalize_source_priority(raw: list[str] | tuple[str, ...] | None) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in raw or DEFAULT_SOURCE_PRIORITY:
        token = str(item).strip().lower()
        if token in VALID_SOURCES and token not in seen:
            seen.add(token)
            ordered.append(token)
    for fallback in DEFAULT_SOURCE_PRIORITY:
        if fallback not in seen:
            ordered.append(fallback)
    return ordered


@dataclass
class NodeConfig:
    """Melora Node v3.0 configuration (strict schema_version=3, no v2 shims)."""

    worker_url: str
    key_id: str
    device_name: str
    vault_dir: str = field(default_factory=lambda: str(default_vault_dir()))
    mirror_playlists: bool = True
    write_m3u8: bool = False
    lossless_enabled: bool = True
    mirror_manifest_url: str = ""
    source_priority: list[str] = field(default_factory=lambda: list(DEFAULT_SOURCE_PRIORITY))
    auto_upgrade_lossless: bool = True
    prefetch_depth: int = DEFAULT_PREFETCH_DEPTH
    enable_musicbrainz: bool = False
    cookies_browser: str | None = None
    cookies_file: str | None = None
    theme: str = "system"
    minimize_to_tray: bool = True
    github_repo: str = DEFAULT_GITHUB_REPO
    auto_check_updates: bool = True
    schema_version: int = SCHEMA_VERSION

    @property
    def hostname(self) -> str:
        """Worker protocol alias for device_name."""
        return self.device_name

    def __post_init__(self) -> None:
        self.schema_version = SCHEMA_VERSION
        self.worker_url = validate_worker_url(self.worker_url)
        self.key_id = str(self.key_id).strip()
        if not self.key_id:
            raise ValueError("key_id must not be empty.")
        self.device_name = (self.device_name or "").strip() or socket.gethostname()
        vault_clean = (self.vault_dir or "").strip()
        self.vault_dir = str(Path(vault_clean).expanduser()) if vault_clean else str(default_vault_dir())
        self.mirror_manifest_url = validate_manifest_url(self.mirror_manifest_url)
        self.source_priority = normalize_source_priority(self.source_priority)
        try:
            depth = int(self.prefetch_depth)
        except (TypeError, ValueError):
            depth = DEFAULT_PREFETCH_DEPTH
        self.prefetch_depth = max(MIN_PREFETCH_DEPTH, min(MAX_PREFETCH_DEPTH, depth))
        self.cookies_browser = (self.cookies_browser or "").strip() or None
        self.cookies_file = (self.cookies_file or "").strip() or None
        self.theme = self.theme if self.theme in VALID_THEMES else "system"
        self.github_repo = normalize_github_repo(self.github_repo) or DEFAULT_GITHUB_REPO

    @classmethod
    def exists(cls) -> bool:
        return CONFIG_FILE.is_file()

    @classmethod
    def load(cls) -> NodeConfig:
        if not CONFIG_FILE.is_file():
            raise FileNotFoundError(
                f"Melora Node v3 is not paired yet ({CONFIG_FILE} missing)."
            )
        raw: dict[str, Any] = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if raw.get("schema_version") != SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported config schema version {raw.get('schema_version')!r}; expected {SCHEMA_VERSION}."
            )
        return cls(
            worker_url=str(raw["worker_url"]),
            key_id=str(raw["key_id"]),
            device_name=str(raw.get("device_name") or socket.gethostname()),
            vault_dir=str(raw.get("vault_dir") or default_vault_dir()),
            mirror_playlists=bool(raw.get("mirror_playlists", True)),
            write_m3u8=bool(raw.get("write_m3u8", False)),
            lossless_enabled=bool(raw.get("lossless_enabled", True)),
            mirror_manifest_url=str(raw.get("mirror_manifest_url") or ""),
            source_priority=list(raw.get("source_priority") or DEFAULT_SOURCE_PRIORITY),
            auto_upgrade_lossless=bool(raw.get("auto_upgrade_lossless", True)),
            prefetch_depth=int(raw.get("prefetch_depth", DEFAULT_PREFETCH_DEPTH)),
            enable_musicbrainz=bool(raw.get("enable_musicbrainz", False)),
            cookies_browser=raw.get("cookies_browser"),
            cookies_file=raw.get("cookies_file"),
            theme=str(raw.get("theme") or "system"),
            minimize_to_tray=bool(raw.get("minimize_to_tray", True)),
            github_repo=str(raw.get("github_repo") or DEFAULT_GITHUB_REPO),
            auto_check_updates=bool(raw.get("auto_check_updates", True)),
        )

    def to_public_dict(self) -> dict[str, Any]:
        return asdict(self)

    def save(self) -> None:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        payload = self.to_public_dict()
        tmp = CONFIG_FILE.with_name(f".{CONFIG_FILE.name}.tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(CONFIG_FILE)
