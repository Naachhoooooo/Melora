"""Shell-safe External CLI AudioProvider (shell=False) and sample plugin utilities."""

from __future__ import annotations

import hashlib
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable

from ...config import CONFIG_DIR, DEFAULT_PROVIDER_TIMEOUT_SEC, STAGING_ROOT
from ..local_lib import AUDIO_EXTENSIONS, LOSSLESS_EXTENSIONS
from ..matcher import MatchResult
from ..media import PreparedMedia, TransferProgress, prepare_local_media
from ..parser import CsvTrack
from .base import PLUGINS_DIR, ProviderHit

SUPPORTED_CLI_PLACEHOLDERS: tuple[str, ...] = (
    "{spotify_url}",
    "{uri}",
    "{track_id}",
    "{isrc}",
    "{title}",
    "{artist}",
    "{album}",
    "{out_dir}",
)

SAMPLE_PLUGIN_FILENAME = "_sample_provider.py.example"

_SAMPLE_PLUGIN_SOURCE = '''"""Example Melora Node external AudioProvider plugin.

Rename this file to `my_provider.py` (without a leading underscore) inside
`~/.melora/plugins/` to activate it. Melora discovers every non-underscore `.py`
file in `~/.melora/plugins/` exposing `create_provider(cfg)`.

Return a `ProviderHit` wrapping a `PreparedMedia` (from `prepare_local_media`)
to supply lossless/high-bitrate audio, or return `None` to fall through to
YouTube Music and Tier 2.8 yt-dlp automatically.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from melora_node.config import NodeConfig
from melora_node.engine.matcher import MatchResult
from melora_node.engine.media import TransferProgress, prepare_local_media
from melora_node.engine.parser import CsvTrack
from melora_node.engine.providers import ProviderHit


class SampleAudioProvider:
    name = "sample-provider"

    def __init__(self, cfg: NodeConfig) -> None:
        self.cfg = cfg

    def fetch(
        self,
        job_id: int,
        track: CsvTrack,
        on_progress: Callable[[TransferProgress], None] | None = None,
    ) -> ProviderHit | None:
        # Example: look up a local master file by ISRC in a custom archive folder
        if not track.isrc:
            return None
        candidate = Path.home() / "LosslessMasters" / f"{track.isrc}.flac"
        if not candidate.is_file():
            return None
        media = prepare_local_media(
            job_id,
            track,
            candidate,
            on_progress,
            is_lossless=True,
        )
        match = MatchResult(
            video_id="",
            url="",
            source=self.name,
            score=100.0,
            matched_title=candidate.name,
        )
        return ProviderHit(match=match, media=media)


def create_provider(cfg: NodeConfig) -> SampleAudioProvider | None:
    return SampleAudioProvider(cfg)
'''


def _subprocess_flags() -> int:
    if sys.platform == "win32":
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


def _split_command_template(command_template: str) -> list[str]:
    raw = command_template.strip()
    if not raw:
        return []
    is_win = sys.platform == "win32"
    tokens = shlex.split(raw, posix=(not is_win))
    if is_win:
        cleaned: list[str] = []
        for tok in tokens:
            if len(tok) >= 2 and ((tok[0] == '"' and tok[-1] == '"') or (tok[0] == "'" and tok[-1] == "'")):
                cleaned.append(tok[1:-1])
            else:
                cleaned.append(tok)
        return cleaned
    return tokens


def _track_placeholders(track: CsvTrack, out_dir: Path) -> dict[str, str]:
    uri = (track.spotify_uri or "").strip()
    track_id = uri.rsplit(":", 1)[-1] if ":" in uri else uri
    spotify_url = f"https://open.spotify.com/track/{track_id}" if track_id else ""
    return {
        "{spotify_url}": spotify_url,
        "{uri}": uri,
        "{track_id}": track_id,
        "{isrc}": (track.isrc or "").strip(),
        "{title}": (track.title or "").strip(),
        "{artist}": (track.artists or "").strip(),
        "{album}": (track.album or "").strip(),
        "{out_dir}": str(out_dir),
    }


def build_cli_argv(command_template: str, track: CsvTrack, out_dir: Path) -> list[str]:
    """Tokenize `command_template` and substitute placeholders per-argument (shell=False safe)."""
    tokens = _split_command_template(command_template)
    if not tokens:
        return []
    mapping = _track_placeholders(track, out_dir)
    argv: list[str] = []
    for tok in tokens:
        expanded = tok
        for key, val in mapping.items():
            if key in expanded:
                expanded = expanded.replace(key, val)
        argv.append(expanded)
    return argv


def validate_cli_command(command_template: str) -> tuple[bool, str]:
    """Validate command quoting, verify executable presence, and return a sample dry-run preview."""
    raw = (command_template or "").strip()
    if not raw:
        return False, "Enter a CLI command first (or leave blank to disable)."
    try:
        tokens = _split_command_template(raw)
    except ValueError as exc:
        return False, f"Invalid command syntax: {exc}"
    if not tokens:
        return False, "Command is empty."

    exe = tokens[0]
    exe_path = Path(exe).expanduser()
    resolved: str | None = None
    if exe_path.is_file():
        resolved = str(exe_path.resolve())
    else:
        found = shutil.which(exe)
        if found:
            resolved = found

    if not resolved:
        return False, f"Executable '{exe}' not found on PATH or at that file path."

    sample_track = CsvTrack(
        position=0,
        spotify_uri="spotify:track:4cOdK2wGLETKBW3PvgPWqT",
        title="Sample Track",
        artists="Sample Artist",
        album="Sample Album",
        release_year="2025",
        album_image_url="",
        duration_ms=210000,
        isrc="USABC2500001",
    )
    sample_out = CONFIG_DIR / "staging" / "test_out"
    preview_argv = build_cli_argv(raw, sample_track, sample_out)
    preview = " ".join(preview_argv[:6]) + (" ..." if len(preview_argv) > 6 else "")
    has_out_dir = "{out_dir}" in raw
    note = "" if has_out_dir else " (tip: include {out_dir} so Melora captures the output file)"
    return True, f"Executable OK ({Path(resolved).name}) · {preview}{note}"


def _pick_best_audio_file(work_dir: Path) -> Path | None:
    candidates: list[tuple[int, int, Path]] = []
    for p in work_dir.rglob("*"):
        if not p.is_file():
            continue
        if p.name.startswith(".") or p.name.endswith(".tmp") or p.name.endswith(".part"):
            continue
        ext = p.suffix.lower()
        if ext not in AUDIO_EXTENSIONS:
            continue
        try:
            sz = p.stat().st_size
        except OSError:
            continue
        if sz <= 0:
            continue
        prio = 0 if ext in LOSSLESS_EXTENSIONS else 1
        candidates.append((prio, -sz, p))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][2]


class ExternalCliProvider:
    """User-configured external CLI audio provider executing with shell=False into an isolated out_dir."""

    name = "external-cli"

    def __init__(
        self,
        command_template: str,
        *,
        timeout_sec: int = DEFAULT_PROVIDER_TIMEOUT_SEC,
        rich_metadata: bool = True,
    ) -> None:
        self.command_template = command_template.strip()
        self.timeout_sec = max(30, min(600, int(timeout_sec)))
        self.rich_metadata = rich_metadata

    def fetch(
        self,
        job_id: int,
        track: CsvTrack,
        on_progress: Callable[[TransferProgress], None] | None = None,
    ) -> ProviderHit | None:
        if not self.command_template:
            return None
        track_hash = hashlib.sha1((track.spotify_uri or track.title).encode("utf-8")).hexdigest()[:12]
        work_dir = STAGING_ROOT / f"job_{job_id}" / f"{track_hash}_cli"
        work_dir.mkdir(parents=True, exist_ok=True)
        try:
            argv = build_cli_argv(self.command_template, track, work_dir)
            if not argv:
                return None
            proc = subprocess.run(
                argv,
                shell=False,
                check=False,
                timeout=self.timeout_sec,
                cwd=str(work_dir),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_subprocess_flags(),
            )
            best = _pick_best_audio_file(work_dir)
            if proc.returncode != 0 or best is None:
                return None
            is_lossless = best.suffix.lower() in LOSSLESS_EXTENSIONS
            media: PreparedMedia = prepare_local_media(
                job_id,
                track,
                best,
                on_progress,
                is_lossless=is_lossless,
                rich_metadata=self.rich_metadata,
            )
            match = MatchResult(
                video_id="",
                url="",
                source="external_cli",
                score=100.0,
                matched_title=best.name,
            )
            return ProviderHit(match=match, media=media)
        except Exception:
            return None
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)


def list_plugin_files(plugins_dir: Path | None = None) -> list[Path]:
    """Return active non-underscore Python plugin files discovered in `~/.melora/plugins/`."""
    root = plugins_dir if plugins_dir is not None else PLUGINS_DIR
    if not root.is_dir():
        return []
    return sorted(p for p in root.glob("*.py") if not p.name.startswith("_"))


def write_sample_plugin(plugins_dir: Path | None = None) -> Path:
    """Create `~/.melora/plugins/_sample_provider.py.example` safely without affecting active plugins."""
    root = plugins_dir if plugins_dir is not None else PLUGINS_DIR
    root.mkdir(parents=True, exist_ok=True)
    target = root / SAMPLE_PLUGIN_FILENAME
    target.write_text(_SAMPLE_PLUGIN_SOURCE, encoding="utf-8")
    return target
