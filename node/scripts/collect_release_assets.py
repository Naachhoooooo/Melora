#!/usr/bin/env python3
"""Collect built Tauri v2 desktop installers into `release-assets/` cross-platform."""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

_ALLOWED_SUFFIXES = (".exe", ".msi", ".deb", ".appimage")


def _normalized_name(src: Path, target_label: str) -> str:
    suffix_lower = src.suffix.lower()
    if suffix_lower == ".exe":
        return f"Melora-Node-{target_label}-setup.exe"
    if suffix_lower == ".msi":
        return f"Melora-Node-{target_label}.msi"
    if suffix_lower == ".deb":
        return f"Melora-Node-{target_label}.deb"
    if suffix_lower == ".appimage":
        return f"Melora-Node-{target_label}.AppImage"
    return src.name.replace(" ", "-")


def collect_assets(target_dir: Path, out_dir: Path, target_label: str) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    discovered: list[Path] = []

    if target_dir.is_dir():
        for path in sorted(target_dir.rglob("*")):
            if not path.is_file():
                continue
            parts_lower = [part.lower() for part in path.parts]
            if "bundle" not in parts_lower:
                continue
            name_lower = path.name.lower()
            if not name_lower.endswith(_ALLOWED_SUFFIXES):
                continue
            if name_lower == "uninstall.exe":
                continue
            discovered.append(path)

    if not discovered:
        print(f"No desktop installer artifacts found under: {target_dir}")
        if target_dir.is_dir():
            print("Diagnostic directory listing (up to depth 4):")
            base_depth = len(target_dir.parts)
            for item in sorted(target_dir.rglob("*")):
                if len(item.parts) - base_depth <= 4:
                    print(f"  - {item}")
        raise SystemExit(1)

    copied: list[Path] = []
    for src in discovered:
        dest_name = _normalized_name(src, target_label) if target_label else src.name.replace(" ", "-")
        dest = out_dir / dest_name
        shutil.copy2(src, dest)
        size_mb = dest.stat().st_size / (1024 * 1024)
        print(f"Collected: {src} -> {dest} ({size_mb:.1f} MB)")
        copied.append(dest)

    return copied


def main() -> None:
    parser = argparse.ArgumentParser(description="Collect Tauri v2 release installers")
    parser.add_argument("--target", default="", help="Matrix target label (e.g. windows-x64, linux-x64)")
    parser.add_argument(
        "--tauri-target-dir",
        default="desktop/src-tauri/target",
        help="Path to src-tauri Cargo target directory",
    )
    parser.add_argument(
        "--out-dir",
        default="release-assets",
        help="Output staging directory",
    )
    args = parser.parse_args()

    collect_assets(
        target_dir=Path(args.tauri_target_dir).resolve(),
        out_dir=Path(args.out_dir).resolve(),
        target_label=args.target.strip(),
    )


if __name__ == "__main__":
    main()
