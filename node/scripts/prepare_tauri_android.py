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


def _version_sort_key(text: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", text))


def _find_platform_dir(sdk_root: Path, api: str) -> Path | None:
    platforms_dir = sdk_root / "platforms"
    if not platforms_dir.is_dir():
        return None
    exact = platforms_dir / f"android-{api}"
    if exact.is_dir():
        return exact
    dotted = platforms_dir / f"android-{api}.0"
    if dotted.is_dir():
        return dotted
    matches = sorted(
        (p for p in platforms_dir.glob(f"android-{api}.*") if p.is_dir()),
        key=lambda p: _version_sort_key(p.name),
    )
    return matches[-1] if matches else None


def _ensure_platform_alias(sdk_root: Path, api: str) -> Path | None:
    platforms_dir = sdk_root / "platforms"
    exact = platforms_dir / f"android-{api}"
    if exact.is_dir():
        return exact
    target = _find_platform_dir(sdk_root, api)
    if not target:
        return None
    try:
        exact.symlink_to(target.name, target_is_directory=True)
        print(f"Linked {exact} -> {target.name}")
    except OSError:
        shutil.copytree(target, exact, dirs_exist_ok=True)
        print(f"Copied {target} -> {exact}")
    return exact


def _find_build_tools_for_api(sdk_root: Path, api: str) -> Path | None:
    bt_dir = sdk_root / "build-tools"
    if not bt_dir.is_dir():
        return None
    exact = bt_dir / f"{api}.0.0"
    if exact.is_dir():
        return exact
    matches = sorted(
        (p for p in bt_dir.glob(f"{api}.*") if p.is_dir()),
        key=lambda p: _version_sort_key(p.name),
    )
    return matches[-1] if matches else None


def _highest_installed_api(sdk_root: Path) -> str | None:
    platforms_dir = sdk_root / "platforms"
    if not platforms_dir.is_dir():
        return None
    apis: list[tuple[int, str]] = []
    for entry in platforms_dir.iterdir():
        if not entry.is_dir():
            continue
        m = re.fullmatch(r"android-(\d+)(?:\.\d+)?", entry.name)
        if m:
            apis.append((int(m.group(1)), m.group(1)))
    if not apis:
        return None
    apis.sort()
    return apis[-1][1]


def _list_available_sdk_packages(sdkmanager: Path, sdk_root: Path) -> set[str]:
    proc = subprocess.run(
        [str(sdkmanager), f"--sdk_root={sdk_root}", "--list"],
        input="y\n" * 64,
        capture_output=True,
        text=True,
        check=False,
    )
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    pkgs: set[str] = set()
    for line in output.splitlines():
        col = line.split("|", 1)[0].strip()
        if ";" in col and " " not in col and not col.startswith("-"):
            pkgs.add(col)
    return pkgs


def _resolve_package_id(
    available: set[str],
    candidates: list[str],
    *,
    prefix: str | None = None,
    strict_available: bool = True,
) -> str | None:
    if available:
        for cand in candidates:
            if cand in available:
                return cand
        if prefix:
            matches = sorted(
                (p for p in available if p.startswith(prefix)),
                key=_version_sort_key,
            )
            if matches:
                return matches[-1]
        return None if strict_available else candidates[0]
    return candidates[0]


def _rewrite_gradle_sdk_versions(gradle_files: list[Path], fallback_api: str) -> None:
    for gf in gradle_files:
        text = gf.read_text(encoding="utf-8", errors="ignore")
        updated = re.sub(
            r"(compileSdk(?:Version)?\s*[=\s(]\s*)\d+",
            rf"\g<1>{fallback_api}",
            text,
        )
        updated = re.sub(
            r"(targetSdk(?:Version)?\s*[=\s(]\s*)(\d+)",
            lambda m: f"{m.group(1)}{fallback_api if int(m.group(2)) > int(fallback_api) else m.group(2)}",
            updated,
        )
        if updated != text:
            gf.write_text(updated, encoding="utf-8")
            print(f"Aligned Gradle compileSdk/targetSdk in {gf} to {fallback_api}")


def _sync_gradle_sdk_and_ndk(android_dir: Path) -> str | None:
    gradle_files = [
        p
        for name in ("app/build.gradle.kts", "app/build.gradle", "build.gradle.kts", "build.gradle")
        if (p := android_dir / name).is_file()
    ]
    combined = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in gradle_files)

    compile_sdk = re.findall(r"compileSdk(?:Version)?\s*[=\s(]\s*(\d+)", combined)
    target_sdk = re.findall(r"targetSdk(?:Version)?\s*[=\s(]\s*(\d+)", combined)
    ndk_versions = re.findall(r'ndkVersion\s*[=\s]\s*["\']([0-9.]+)["\']', combined)
    build_tools = re.findall(r'buildToolsVersion\s*[=\s]\s*["\']([0-9.]+)["\']', combined)

    print(
        "Detected Android Gradle config:",
        f"compileSdk={compile_sdk or ['default']}",
        f"targetSdk={target_sdk or ['default']}",
        f"ndkVersion={ndk_versions or ['default']}",
        f"buildTools={build_tools or ['default']}",
    )

    active_compile_sdk = compile_sdk[0] if compile_sdk else None
    sdk_root_raw = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or ""
    if not sdk_root_raw:
        return active_compile_sdk
    sdk_root = Path(sdk_root_raw)
    if not sdk_root.is_dir():
        return active_compile_sdk

    missing_apis = [api for api in compile_sdk if _ensure_platform_alias(sdk_root, api) is None]
    missing_api_bt = [api for api in compile_sdk if _find_build_tools_for_api(sdk_root, api) is None]
    missing_explicit_bt = [bt for bt in build_tools if not (sdk_root / "build-tools" / bt).is_dir()]
    missing_ndks = [ndk for ndk in ndk_versions if not (sdk_root / "ndk" / ndk).is_dir()]

    if missing_apis or missing_api_bt or missing_explicit_bt or missing_ndks:
        sdkmanager = _find_sdkmanager(sdk_root)
        if sdkmanager:
            available = _list_available_sdk_packages(sdkmanager, sdk_root)
            to_install: list[str] = []
            for api in missing_apis:
                pkg = _resolve_package_id(
                    available,
                    [f"platforms;android-{api}", f"platforms;android-{api}.0"],
                    prefix=f"platforms;android-{api}.",
                )
                if pkg and pkg not in to_install:
                    to_install.append(pkg)
            for api in missing_api_bt:
                pkg = _resolve_package_id(
                    available,
                    [f"build-tools;{api}.0.0"],
                    prefix=f"build-tools;{api}.",
                )
                if pkg and pkg not in to_install:
                    to_install.append(pkg)
            for bt in missing_explicit_bt:
                pkg = f"build-tools;{bt}"
                if (not available or pkg in available) and pkg not in to_install:
                    to_install.append(pkg)
            for ndk_ver in missing_ndks:
                pkg = f"ndk;{ndk_ver}"
                if (not available or pkg in available) and pkg not in to_install:
                    to_install.append(pkg)

            if to_install:
                print(f"Installing missing SDK packages via {sdkmanager}: {to_install}")
                subprocess.run(
                    [str(sdkmanager), f"--sdk_root={sdk_root}", "--licenses"],
                    input="y\n" * 64,
                    text=True,
                    check=False,
                )
                res = subprocess.run(
                    [str(sdkmanager), f"--sdk_root={sdk_root}", "--install", *to_install],
                    input="y\n" * 64,
                    text=True,
                    check=False,
                )
                if res.returncode != 0:
                    print(
                        f"Warning: sdkmanager --install exited with {res.returncode}; "
                        "checking locally installed SDK platforms..."
                    )

            for api in compile_sdk:
                _ensure_platform_alias(sdk_root, api)

    if active_compile_sdk and _find_platform_dir(sdk_root, active_compile_sdk) is None:
        fallback_api = _highest_installed_api(sdk_root)
        if fallback_api:
            print(
                f"Platform android-{active_compile_sdk} unavailable; "
                f"falling back to installed android-{fallback_api}"
            )
            _rewrite_gradle_sdk_versions(gradle_files, fallback_api)
            _ensure_platform_alias(sdk_root, fallback_api)
            active_compile_sdk = fallback_api
        else:
            raise RuntimeError(
                f"Required Android platform android-{active_compile_sdk} is missing and no fallback platform exists under {sdk_root / 'platforms'}"
            )

    if ndk_versions:
        pinned_ndk = sdk_root / "ndk" / ndk_versions[0]
        github_env = os.environ.get("GITHUB_ENV", "").strip()
        if pinned_ndk.is_dir() and github_env:
            with Path(github_env).open("a", encoding="utf-8") as fh:
                fh.write(f"ANDROID_NDK_HOME={pinned_ndk}\n")
                fh.write(f"NDK_HOME={pinned_ndk}\n")
            print(f"Updated NDK_HOME / ANDROID_NDK_HOME to {pinned_ndk}")

    return active_compile_sdk


def _harden_gradle_properties(android_dir: Path, active_compile_sdk: str | None = None) -> None:
    props_path = android_dir / "gradle.properties"
    lines = (
        props_path.read_text(encoding="utf-8", errors="ignore").splitlines()
        if props_path.is_file()
        else []
    )
    filtered = [
        line
        for line in lines
        if not line.strip().startswith("org.gradle.jvmargs=")
        and not line.strip().startswith("android.suppressUnsupportedCompileSdk=")
    ]
    filtered.append("org.gradle.jvmargs=-Xmx3g -XX:MaxMetaspaceSize=512m -Dfile.encoding=UTF-8")
    if active_compile_sdk and active_compile_sdk.isdigit() and int(active_compile_sdk) >= 35:
        filtered.append(f"android.suppressUnsupportedCompileSdk={active_compile_sdk}")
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

    active_compile_sdk = _sync_gradle_sdk_and_ndk(android_dir)
    _harden_gradle_properties(android_dir, active_compile_sdk)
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
