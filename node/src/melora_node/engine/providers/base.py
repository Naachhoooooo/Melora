"""AudioProvider protocol and safe local plugin discovery (~/.melora/plugins/*.py)."""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from ...config import CONFIG_DIR, NodeConfig
from ..matcher import MatchResult
from ..media import PreparedMedia, TransferProgress
from ..parser import CsvTrack

PLUGINS_DIR = CONFIG_DIR / "plugins"


@dataclass(frozen=True)
class ProviderHit:
    match: MatchResult
    media: PreparedMedia


@runtime_checkable
class AudioProvider(Protocol):
    """Contract for optional local audio providers placed in ~/.melora/plugins/*.py."""

    name: str

    def fetch(
        self,
        job_id: int,
        track: CsvTrack,
        on_progress: Callable[[TransferProgress], None] | None = None,
    ) -> ProviderHit | None:
        """Return a prepared M4A/ALAC ProviderHit for `track`, or None to fall through."""
        ...


def load_external_providers(
    cfg: NodeConfig,
    *,
    plugins_dir: Path | None = None,
) -> list[AudioProvider]:
    """
    Load the optional configured External CLI provider plus user AudioProvider plugins
    under `~/.melora/plugins/*.py`.

    Each plugin file may expose a `create_provider(cfg: NodeConfig) -> AudioProvider | None`
    factory. Invalid or failing plugins are skipped safely so core Melora sync never crashes.
    """
    loaded: list[AudioProvider] = []
    ext_cmd = str(getattr(cfg, "external_cli_command", "") or "").strip()
    if ext_cmd:
        from .cli_provider import ExternalCliProvider

        timeout_s = int(getattr(cfg, "external_cli_timeout_sec", 120) or 120)
        loaded.append(ExternalCliProvider(ext_cmd, timeout_sec=timeout_s))

    root = plugins_dir if plugins_dir is not None else PLUGINS_DIR
    if not root.is_dir():
        return loaded

    for py_file in sorted(root.glob("*.py")):
        if py_file.name.startswith("_"):
            continue
        mod_name = f"melora_plugin_{py_file.stem}"
        try:
            spec = importlib.util.spec_from_file_location(mod_name, py_file)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            factory: Any = getattr(mod, "create_provider", None)
            if callable(factory):
                prov = factory(cfg)
                if prov is not None and isinstance(prov, AudioProvider):
                    loaded.append(prov)
        except Exception:
            continue
    return loaded
