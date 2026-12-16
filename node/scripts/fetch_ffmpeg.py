#!/usr/bin/env python3
"""Download and verify static LGPL FFmpeg binaries for Tauri v2 externalBin bundling.

Usage:
    python node/scripts/fetch_ffmpeg.py
    python node/scripts/fetch_ffmpeg.py --target x86_64-pc-windows-msvc
"""

from __future__ import annotations

import argparse
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

_WIN64_LGPL_URL = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-lgpl.zip"
_LINUX64_LGPL_URL = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-linux64-lgpl.tar.xz"


def detect_rust_target_triple() -> str:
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


def _download_file(url: str, dest: Path) -> None:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Melora-Node-Release-Builder/3.0"},
    )
    with urllib.request.urlopen(req, timeout=180) as resp, dest.open("wb") as out:
        shutil.copyfileobj(resp, out)


def _extract_ffmpeg(archive_path: Path, is_windows: bool, dest_bin: Path) -> None:
    want_name = "ffmpeg.exe" if is_windows else "ffmpeg"
    if is_windows:
        with zipfile.ZipFile(archive_path, "r") as zf:
            members = [m for m in zf.namelist() if Path(m).name == want_name and "/bin/" in m.replace("\\", "/")]
            if not members:
                raise FileNotFoundError(f"Could not find {want_name} inside {archive_path}")
            with zf.open(members[0], "r") as src, dest_bin.open("wb") as dst:
                shutil.copyfileobj(src, dst)
    else:
        with tarfile.open(archive_path, "r:xz") as tf:
            members = [m for m in tf.getmembers() if m.isfile() and Path(m.name).name == want_name and "/bin/" in m.name]
            if not members:
                raise FileNotFoundError(f"Could not find {want_name} inside {archive_path}")
            src = tf.extractfile(members[0])
            if src is None:
                raise RuntimeError(f"Unable to read {members[0].name} from {archive_path}")
            with src, dest_bin.open("wb") as dst:
                shutil.copyfileobj(src, dst)
        mode = dest_bin.stat().st_mode
        dest_bin.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def verify_lgpl_binary(bin_path: Path) -> None:
    proc = subprocess.run(
        [str(bin_path), "-version"],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    first_lines = "\n".join(proc.stdout.splitlines()[:4])
    if "--enable-gpl" in proc.stdout:
        raise RuntimeError(f"Refusing non-LGPL FFmpeg build (--enable-gpl detected):\n{first_lines}")
    print(f"Verified LGPL binary:\n{first_lines}")


def fetch_ffmpeg(target_triple: str, out_dir: Path) -> Path:
    is_windows = "windows" in target_triple.lower()
    if not is_windows and "linux" not in target_triple.lower():
        raise ValueError(f"Unsupported FFmpeg bundle target triple: {target_triple}")

    exe_ext = ".exe" if is_windows else ""
    url = _WIN64_LGPL_URL if is_windows else _LINUX64_LGPL_URL
    out_dir.mkdir(parents=True, exist_ok=True)
    dest_bin = out_dir / f"ffmpeg-{target_triple}{exe_ext}"

    with tempfile.TemporaryDirectory(prefix="melora-ffmpeg-") as tmp_str:
        archive_name = "ffmpeg.zip" if is_windows else "ffmpeg.tar.xz"
        archive_path = Path(tmp_str) / archive_name
        print(f"Downloading static LGPL FFmpeg from {url}...")
        _download_file(url, archive_path)
        _extract_ffmpeg(archive_path, is_windows, dest_bin)

    verify_lgpl_binary(dest_bin)
    size_mb = dest_bin.stat().st_size / (1024 * 1024)
    print(f"Bundled LGPL FFmpeg ready: {dest_bin} ({size_mb:.1f} MB)")
    return dest_bin


def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch static LGPL FFmpeg for Tauri externalBin")
    parser.add_argument("--target", default="", help="Rust target triple override")
    parser.add_argument(
        "--out-dir",
        default="",
        help="Output directory (defaults to desktop/src-tauri/binaries)",
    )
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[2]
    target = args.target.strip() or detect_rust_target_triple()
    out_dir = Path(args.out_dir).resolve() if args.out_dir else repo_root / "desktop" / "src-tauri" / "binaries"
    fetch_ffmpeg(target, out_dir)


if __name__ == "__main__":
    main()
