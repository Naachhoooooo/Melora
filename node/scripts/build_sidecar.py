#!/usr/bin/env python3
"""Build a standalone PyInstaller `melora-sidecar` binary for Tauri v2 externalBin bundling.

Usage:
    python node/scripts/build_sidecar.py
    python node/scripts/build_sidecar.py --target x86_64-unknown-linux-gnu
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

HIDDEN_IMPORTS = [
    "melora_node",
    "melora_node.sidecar",
    "melora_node.updater",
    "melora_node.cli",
    "melora_node.api_client",
    "melora_node.auth",
    "melora_node.cache",
    "melora_node.config",
    "melora_node.engine",
    "melora_node.engine.bundler",
    "melora_node.engine.job_handlers",
    "melora_node.engine.local_lib",
    "melora_node.engine.matcher",
    "melora_node.engine.media",
    "melora_node.engine.models",
    "melora_node.engine.parser",
    "melora_node.engine.runner",
    "melora_node.engine.sync_pipeline",
    "melora_node.engine.tg_upload",
    "melora_node.engine.topics",
    "melora_node.engine.lossless",
    "melora_node.engine.lossless.accounts",
    "melora_node.engine.lossless.engine",
    "melora_node.engine.lossless.mirrors",
    "melora_node.engine.lossless.resolver",
    "melora_node.engine.lossless.verifier",
    "keyring.backends",
    "keyring.backends.Windows",
    "keyring.backends.SecretService",
    "keyring.backends.kwallet",
    "keyring.backends.fail",
    "keyring.backends.chainer",
    "cryptography.hazmat.primitives.asymmetric.ed25519",
    "cryptography.hazmat.backends.openssl",
    "mutagen.flac",
    "mutagen.mp4",
    "mutagen.id3",
    "mutagen.oggvorbis",
    "mutagen.oggopus",
    "ytmusicapi",
    "yt_dlp",
    "rapidfuzz",
    "httpx",
    "httpcore",
    "anyio",
    "h11",
    "certifi",
    "sqlite3",
]

COLLECT_DATA_PACKAGES = [
    "certifi",
    "ytmusicapi",
]


def detect_rust_target_triple() -> str:
    """Resolve the active Rust host target triple via `rustc -vV`."""
    proc = subprocess.run(
        ["rustc", "-vV"],
        check=True,
        capture_output=True,
        text=True,
    )
    match = re.search(r"^host:\s+(\S+)", proc.stdout, flags=re.MULTILINE)
    if not match:
        raise RuntimeError(f"Could not parse host target triple from `rustc -vV`:\n{proc.stdout}")
    return match.group(1).strip()


def build_sidecar(target_triple: str, output_dir: Path) -> Path:
    repo_root = Path(__file__).resolve().parents[2]
    node_src = repo_root / "node" / "src"
    is_windows = "windows" in target_triple.lower() or sys.platform == "win32"
    exe_ext = ".exe" if is_windows else ""

    output_dir.mkdir(parents=True, exist_ok=True)
    dest_path = output_dir / f"melora-sidecar-{target_triple}{exe_ext}"

    with tempfile.TemporaryDirectory(prefix="melora-sidecar-build-") as tmp_str:
        tmp_dir = Path(tmp_str)
        entry_script = tmp_dir / "melora_sidecar_entry.py"
        entry_script.write_text(
            "from melora_node.sidecar import main\n\nif __name__ == '__main__':\n    main()\n",
            encoding="utf-8",
        )

        dist_dir = tmp_dir / "dist"
        work_dir = tmp_dir / "build"

        cmd: list[str] = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            "--onefile",
            "--name",
            "melora-sidecar",
            "--paths",
            str(node_src),
            "--distpath",
            str(dist_dir),
            "--workpath",
            str(work_dir),
            "--specpath",
            str(tmp_dir),
            "--collect-submodules",
            "melora_node",
            "--collect-submodules",
            "keyring.backends",
        ]

        for mod in HIDDEN_IMPORTS:
            cmd.extend(["--hidden-import", mod])

        for pkg in COLLECT_DATA_PACKAGES:
            cmd.extend(["--collect-data", pkg])

        cmd.append(str(entry_script))

        print(f"Building standalone sidecar for target: {target_triple}")
        subprocess.run(cmd, check=True, cwd=str(repo_root))

        built_bin = dist_dir / f"melora-sidecar{exe_ext}"
        if not built_bin.is_file():
            raise FileNotFoundError(f"PyInstaller did not produce expected binary: {built_bin}")

        shutil.copy2(built_bin, dest_path)
        if not is_windows:
            mode = dest_path.stat().st_mode
            dest_path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    size_mb = dest_path.stat().st_size / (1024 * 1024)
    print(f"Bundled sidecar ready: {dest_path} ({size_mb:.1f} MB)")
    return dest_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Build frozen melora-sidecar binary for Tauri v2")
    parser.add_argument(
        "--target",
        default="",
        help="Rust target triple override (defaults to `rustc -vV` host triple)",
    )
    parser.add_argument(
        "--out-dir",
        default="",
        help="Output directory (defaults to desktop/src-tauri/binaries)",
    )
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[2]
    target = args.target.strip() or detect_rust_target_triple()
    out_dir = Path(args.out_dir).resolve() if args.out_dir else repo_root / "desktop" / "src-tauri" / "binaries"
    build_sidecar(target, out_dir)


if __name__ == "__main__":
    main()
