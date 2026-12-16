#!/usr/bin/env python3
"""Harden generated Tauri v2 Android scaffolding before Gradle APK compilation."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path


def _find_sdkmanager(sdk_root: Path) -> Path | None:
    on_path = shutil.which("sdkmanager")
    if on_path:
        return Path(on_path)
    cmdline_dir = sdk_root / "cmdline-tools"
    if cmdline_dir.is_dir():
        found = sorted(cmdline_dir.glob("*/bin/sdkmanager"))
        if found:
            return found[-1]
    return None


def _sync_gradle_sdk_and_ndk(android_dir: Path) -> None:
    gradle_files = [
        p
        for name in ("app/build.gradle.kts", "app/build.gradle", "build.gradle.kts", "build.gradle")
        if (p := android_dir / name).is_file()
    ]
    combined = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in gradle_files)

    compile_sdk = re.findall(r"compileSdk(?:Version)?\s*[=\s]\s*(\d+)", combined)
    target_sdk = re.findall(r"targetSdk(?:Version)?\s*[=\s]\s*(\d+)", combined)
    ndk_versions = re.findall(r'ndkVersion\s*[=\s]\s*["\']([0-9.]+)["\']', combined)
    build_tools = re.findall(r'buildToolsVersion\s*[=\s]\s*["\']([0-9.]+)["\']', combined)

    print(
        "Detected Android Gradle config:",
        f"compileSdk={compile_sdk or ['default']}",
        f"targetSdk={target_sdk or ['default']}",
        f"ndkVersion={ndk_versions or ['default']}",
        f"buildTools={build_tools or ['default']}",
    )

    sdk_root_raw = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or ""
    if not sdk_root_raw:
        return
    sdk_root = Path(sdk_root_raw)
    if not sdk_root.is_dir():
        return

    needed_pkgs: list[str] = []
    for api in compile_sdk:
        if not (sdk_root / "platforms" / f"android-{api}").is_dir():
            needed_pkgs.append(f"platforms;android-{api}")
        if not (sdk_root / "build-tools" / f"{api}.0.0").is_dir():
            needed_pkgs.append(f"build-tools;{api}.0.0")
    for bt in build_tools:
        if not (sdk_root / "build-tools" / bt).is_dir():
            needed_pkgs.append(f"build-tools;{bt}")
    for ndk_ver in ndk_versions:
        if not (sdk_root / "ndk" / ndk_ver).is_dir():
            needed_pkgs.append(f"ndk;{ndk_ver}")

    if needed_pkgs:
        sdkmanager = _find_sdkmanager(sdk_root)
        if sdkmanager:
            print(f"Installing missing SDK packages via {sdkmanager}: {needed_pkgs}")
            subprocess.run(
                [str(sdkmanager), f"--sdk_root={sdk_root}", "--install", *needed_pkgs],
                check=True,
            )

    if ndk_versions:
        pinned_ndk = sdk_root / "ndk" / ndk_versions[0]
        github_env = os.environ.get("GITHUB_ENV", "").strip()
        if pinned_ndk.is_dir() and github_env:
            with Path(github_env).open("a", encoding="utf-8") as fh:
                fh.write(f"ANDROID_NDK_HOME={pinned_ndk}\n")
                fh.write(f"NDK_HOME={pinned_ndk}\n")
            print(f"Updated NDK_HOME / ANDROID_NDK_HOME to {pinned_ndk}")


def _harden_gradle_properties(android_dir: Path) -> None:
    props_path = android_dir / "gradle.properties"
    lines = (
        props_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        if props_path.is_file()
        else []
    )
    filtered = [line for line in lines if not line.strip().startswith("org.gradle.jvmargs=")]
    filtered.append("org.gradle.jvmargs=-Xmx3g -XX:MaxMetaspaceSize=512m -Dfile.encoding=UTF-8")
    props_path.write_text("\n".join(filtered).strip() + "\n", encoding="utf-8")
    print(f"Updated {props_path} with CI-safe JVM heap settings")


def _patch_manifest(android_dir: Path) -> None:
    manifest = android_dir / "app" / "src" / "main" / "AndroidManifest.xml"
    if not manifest.is_file():
        print(f"Warning: {manifest} not found")
        return
    text = manifest.read_text(encoding="utf-8")
    if "usesCleartextTraffic" not in text:
        patched, count = re.subn(
            r"<application\b",
            '<application android:usesCleartextTraffic="true"',
            text,
            count=1,
        )
        if count == 0:
            raise RuntimeError(f"Could not find <application tag in {manifest}")
        manifest.write_text(patched, encoding="utf-8")
        print(f"Enabled android:usesCleartextTraffic in {manifest}")


def prepare(android_dir: Path) -> None:
    gradlew = android_dir / "gradlew"
    if gradlew.is_file():
        mode = gradlew.stat().st_mode
        gradlew.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        print(f"Marked {gradlew} executable")

    _sync_gradle_sdk_and_ndk(android_dir)
    _harden_gradle_properties(android_dir)
    _patch_manifest(android_dir)


def main() -> None:
    parser = argparse.ArgumentParser(description="Prepare Tauri v2 Android scaffolding for CI build")
    parser.add_argument(
        "--android-dir",
        default="src-tauri/gen/android",
        help="Path to generated Tauri Android directory",
    )
    args = parser.parse_args()
    prepare(Path(args.android_dir).resolve())


if __name__ == "__main__":
    main()
