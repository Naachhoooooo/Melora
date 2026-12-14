"""Verified GitHub Releases auto-updater for Melora Node (SHA-256 + safe archive swap)."""

from __future__ import annotations

import hashlib
import hmac
import os
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from . import __version__
from .config import CONFIG_DIR, _normalize_github_repo

UPDATES_DIR = CONFIG_DIR / "updates"
MAX_RELEASE_ASSET_BYTES = 300 * 1024 * 1024  # 300 MB safety ceiling
_SEMVER_RE = re.compile(
    r"^[vV]?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ALLOWED_RELEASE_HOSTS = (
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "github-releases.githubusercontent.com",
)


@dataclass(frozen=True)
class UpdateInfo:
    repo: str
    current_version: str
    latest_version: str
    tag_name: str
    html_url: str
    release_notes: str
    published_at: str
    asset_name: str | None
    asset_url: str | None
    asset_size: int
    checksums_url: str | None
    is_update_available: bool


@dataclass(frozen=True)
class StagedUpdate:
    version: str
    archive_path: Path
    extract_dir: Path
    sha256: str


@dataclass(frozen=True)
class ApplyResult:
    applied: bool
    relaunch_scheduled: bool
    message: str


def is_frozen_binary() -> bool:
    """Return True when running from a PyInstaller-frozen standalone binary."""
    return bool(getattr(sys, "frozen", False))


def validate_github_repo(raw_repo: str) -> str:
    """Normalize and validate an 'owner/repo' GitHub repository identifier."""
    norm = _normalize_github_repo(raw_repo)
    if not norm:
        raise ValueError(
            f"Invalid GitHub repository '{raw_repo}'. Expected format 'owner/repo'."
        )
    return norm


def parse_version(raw: str) -> tuple[int, int, int, str]:
    """Parse a SemVer string like 'v2.2.0' or '2.2.0-rc.1' into (major, minor, patch, prerelease)."""
    match = _SEMVER_RE.match((raw or "").strip())
    if not match:
        raise ValueError(f"Invalid semantic version: {raw!r}")
    return (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3)),
        match.group(4) or "",
    )


def _prerelease_key(pre: str) -> tuple[tuple[int, int | str], ...]:
    parts: list[tuple[int, int | str]] = []
    for token in pre.split("."):
        if token.isdigit():
            parts.append((0, int(token)))
        else:
            parts.append((1, token))
    return tuple(parts)


def is_newer_version(latest: str, current: str) -> bool:
    """Return True strictly when `latest` is a higher SemVer than `current`."""
    l_maj, l_min, l_pat, l_pre = parse_version(latest)
    c_maj, c_min, c_pat, c_pre = parse_version(current)
    if (l_maj, l_min, l_pat) != (c_maj, c_min, c_pat):
        return (l_maj, l_min, l_pat) > (c_maj, c_min, c_pat)
    if l_pre == c_pre:
        return False
    # Stable release (empty prerelease) is newer than any prerelease of the same version
    if not l_pre:
        return True
    if not c_pre:
        return False
    return _prerelease_key(l_pre) > _prerelease_key(c_pre)


def detect_platform_tag(
    *, system_name: str | None = None, machine_name: str | None = None
) -> str:
    """Return canonical release asset platform tag (e.g. 'windows-x64', 'macos-arm64', 'linux-x64')."""
    sys_low = (system_name or platform.system()).lower()
    mach_low = (machine_name or platform.machine()).lower()
    is_arm = mach_low in ("arm64", "aarch64")
    arch = "arm64" if is_arm else "x64"
    if sys_low.startswith("win"):
        return f"windows-{arch}"
    if sys_low == "darwin":
        return f"macos-{arch}"
    return f"linux-{arch}"


def _validate_release_url(url: str) -> str:
    parsed = urlparse((url or "").strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host:
        raise ValueError(f"Release download URL must use HTTPS: {url!r}")
    if host not in _ALLOWED_RELEASE_HOSTS and not host.endswith(".githubusercontent.com"):
        raise ValueError(f"Refusing download from untrusted host '{host}'")
    return parsed.geturl()


def _select_platform_asset(
    assets: list[dict[str, Any]], platform_tag: str
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Select the matching platform archive asset and SHA256SUMS.txt from GitHub Release assets."""
    checksums_asset: dict[str, Any] | None = None
    candidates: list[dict[str, Any]] = []

    for asset in assets:
        name = str(asset.get("name") or "")
        low = name.lower()
        if low in ("sha256sums.txt", "sha256sums"):
            checksums_asset = asset
            continue
        if platform_tag in low and low.endswith((".zip", ".tar.gz", ".tgz")):
            candidates.append(asset)

    # Fallback on macOS: Apple Silicon can run x64 via Rosetta if arm64 asset is absent
    if not candidates and platform_tag == "macos-arm64":
        for asset in assets:
            low = str(asset.get("name") or "").lower()
            if "macos-x64" in low and low.endswith((".zip", ".tar.gz", ".tgz")):
                candidates.append(asset)

    # Prefer MeloraNode-* / melora-node-* archives
    candidates.sort(
        key=lambda a: (
            0
            if str(a.get("name") or "").lower().startswith(("meloranode", "melora-node"))
            else 1,
            len(str(a.get("name") or "")),
        )
    )
    return (candidates[0] if candidates else None), checksums_asset


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse standard sha256sum / shasum output into {filename: lowercase_hex}."""
    mapping: dict[str, str] = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, fname = parts[0].strip(), parts[1].strip()
        if fname.startswith("*"):
            fname = fname[1:]
        fname = Path(fname).name
        if _SHA256_HEX_RE.match(digest) and fname:
            mapping[fname] = digest.lower()
    return mapping


def compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(256 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def verify_file_sha256(path: Path, expected_hex: str) -> bool:
    clean_expected = (expected_hex or "").strip().lower()
    if not _SHA256_HEX_RE.match(clean_expected):
        return False
    actual = compute_file_sha256(path)
    return hmac.compare_digest(actual, clean_expected)


def _assert_within_dir(dest_root: Path, member_name: str) -> Path:
    if not member_name or "\x00" in member_name:
        raise ValueError(f"Unsafe archive entry name: {member_name!r}")
    norm = member_name.replace("\\", "/")
    if norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise ValueError(f"Absolute path disallowed in archive: {member_name!r}")
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError(f"Path traversal disallowed in archive: {member_name!r}")
    root_res = dest_root.resolve()
    target = (root_res / Path(*parts)).resolve() if parts else root_res
    if target != root_res and not target.is_relative_to(root_res):
        raise ValueError(f"Archive entry escapes target directory: {member_name!r}")
    return target


def safe_extract_archive(archive_path: Path, dest_dir: Path) -> Path:
    """Safely extract .zip or .tar.gz while blocking zip-slip, path traversal, and symlinks."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    low = archive_path.name.lower()

    if low.endswith(".zip"):
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                # Reject Unix symlinks embedded in ZIP external_attr
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    raise ValueError(f"Symlink entry disallowed in ZIP archive: {info.filename!r}")
                target = _assert_within_dir(dest_dir, info.filename)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=256 * 1024)
                if mode & 0o111 and sys.platform != "win32":
                    try:
                        os.chmod(target, (mode & 0o777) or 0o755)
                    except OSError:
                        pass
        return dest_dir

    if low.endswith((".tar.gz", ".tgz")):
        with tarfile.open(archive_path, "r:gz") as tf:
            for member in tf.getmembers():
                if member.issym() or member.islnk() or member.isdev():
                    raise ValueError(f"Special link/device disallowed in tar archive: {member.name!r}")
                target = _assert_within_dir(dest_dir, member.name)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if not member.isfile():
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is None:
                    continue
                with extracted, target.open("wb") as dst:
                    shutil.copyfileobj(extracted, dst, length=256 * 1024)
                if member.mode & 0o111 and sys.platform != "win32":
                    try:
                        os.chmod(target, (member.mode & 0o777) or 0o755)
                    except OSError:
                        pass
        return dest_dir

    raise ValueError(f"Unsupported archive format: {archive_path.name}")


def check_for_update(
    repo: str,
    *,
    current_version: str = __version__,
    timeout: float = 10.0,
    platform_tag: str | None = None,
) -> UpdateInfo:
    """Query GitHub Releases API for the latest release and match this platform's package + SHA256SUMS."""
    clean_repo = validate_github_repo(repo)
    url = f"https://api.github.com/repos/{clean_repo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"melora-node/{current_version}",
    }
    with httpx.Client(timeout=httpx.Timeout(timeout, connect=6.0), follow_redirects=True) as client:
        resp = client.get(url, headers=headers)
        if resp.status_code == 404:
            raise RuntimeError(f"No published GitHub Releases found for {clean_repo}")
        resp.raise_for_status()
        data = resp.json()

    tag_name = str(data.get("tag_name") or "").strip()
    if not tag_name:
        raise RuntimeError("GitHub Release response missing tag_name")
    latest_ver = tag_name.lstrip("vV")
    # Validate SemVer format strictly
    parse_version(latest_ver)

    assets = data.get("assets") if isinstance(data.get("assets"), list) else []
    plat = platform_tag or detect_platform_tag()
    plat_asset, checksums_asset = _select_platform_asset(assets, plat)

    asset_name: str | None = None
    asset_url: str | None = None
    asset_size = 0
    if plat_asset is not None:
        raw_url = str(plat_asset.get("browser_download_url") or "")
        if raw_url:
            asset_url = _validate_release_url(raw_url)
            asset_name = str(plat_asset.get("name") or "")
            asset_size = int(plat_asset.get("size") or 0)

    checksums_url: str | None = None
    if checksums_asset is not None:
        raw_cs = str(checksums_asset.get("browser_download_url") or "")
        if raw_cs:
            checksums_url = _validate_release_url(raw_cs)

    return UpdateInfo(
        repo=clean_repo,
        current_version=current_version,
        latest_version=latest_ver,
        tag_name=tag_name,
        html_url=str(data.get("html_url") or f"https://github.com/{clean_repo}/releases/latest"),
        release_notes=str(data.get("body") or "").strip(),
        published_at=str(data.get("published_at") or ""),
        asset_name=asset_name,
        asset_url=asset_url,
        asset_size=asset_size,
        checksums_url=checksums_url,
        is_update_available=is_newer_version(latest_ver, current_version),
    )


def download_and_stage_update(
    info: UpdateInfo,
    *,
    on_progress: Callable[[int, int], None] | None = None,
    staging_root: Path | None = None,
    timeout: float = 120.0,
) -> StagedUpdate:
    """Download the platform release archive, strictly verify SHA-256 against SHA256SUMS.txt, and safely extract."""
    if not info.asset_url or not info.asset_name:
        raise RuntimeError(
            f"No binary release asset found for platform '{detect_platform_tag()}' in {info.tag_name}."
        )
    if not info.checksums_url:
        raise RuntimeError(
            f"Release {info.tag_name} is missing SHA256SUMS.txt; refusing unverified binary download."
        )

    asset_url = _validate_release_url(info.asset_url)
    checksums_url = _validate_release_url(info.checksums_url)

    root = staging_root if staging_root is not None else UPDATES_DIR
    ver_dir = root / f"v{info.latest_version}"
    if ver_dir.exists():
        shutil.rmtree(ver_dir, ignore_errors=True)
    ver_dir.mkdir(parents=True, exist_ok=True)

    headers = {"User-Agent": f"melora-node/{info.current_version}"}
    with httpx.Client(timeout=httpx.Timeout(timeout, connect=10.0), follow_redirects=True) as client:
        cs_resp = client.get(checksums_url, headers=headers)
        cs_resp.raise_for_status()
        _validate_release_url(str(cs_resp.url))
        checksums = parse_sha256sums(cs_resp.text)

        expected_sha = checksums.get(info.asset_name)
        if not expected_sha:
            raise RuntimeError(
                f"SHA256SUMS.txt does not contain a checksum entry for '{info.asset_name}'."
            )

        archive_path = ver_dir / Path(info.asset_name).name
        hasher = hashlib.sha256()
        downloaded = 0

        try:
            with client.stream("GET", asset_url, headers=headers) as resp:
                resp.raise_for_status()
                _validate_release_url(str(resp.url))
                total = int(resp.headers.get("content-length") or info.asset_size or 0)
                if total > MAX_RELEASE_ASSET_BYTES:
                    raise RuntimeError("Release asset exceeds 300 MB safety ceiling")
                with archive_path.open("wb") as fh:
                    for chunk in resp.iter_bytes(256 * 1024):
                        if not chunk:
                            continue
                        downloaded += len(chunk)
                        if downloaded > MAX_RELEASE_ASSET_BYTES:
                            raise RuntimeError("Release download exceeded 300 MB safety ceiling")
                        hasher.update(chunk)
                        fh.write(chunk)
                        if on_progress is not None:
                            on_progress(downloaded, total or downloaded)
        except Exception:
            archive_path.unlink(missing_ok=True)
            raise

    actual_sha = hasher.hexdigest().lower()
    if not hmac.compare_digest(actual_sha, expected_sha):
        archive_path.unlink(missing_ok=True)
        raise RuntimeError(
            f"SHA-256 verification failed for {info.asset_name}: expected {expected_sha[:16]}..., got {actual_sha[:16]}..."
        )

    extract_dir = ver_dir / "extracted"
    safe_extract_archive(archive_path, extract_dir)
    return StagedUpdate(
        version=info.latest_version,
        archive_path=archive_path,
        extract_dir=extract_dir,
        sha256=actual_sha,
    )


def _find_extracted_install_source(extract_dir: Path) -> Path:
    """Locate the extracted binary directory, .app bundle, or single executable inside extract_dir."""
    entries = [p for p in extract_dir.iterdir() if not p.name.startswith(".")]
    for p in entries:
        if p.is_dir() and p.name.endswith(".app"):
            return p
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return extract_dir


def _resolve_frozen_target() -> tuple[Path, Path]:
    """Return (install_root_to_replace, relaunch_executable_path) for a frozen PyInstaller bundle."""
    exe = Path(sys.executable).resolve()
    if sys.platform == "darwin":
        for parent in exe.parents:
            if parent.suffix == ".app":
                return parent, exe
    # PyInstaller --onedir places executable inside dist/melora-node/
    return exe.parent, exe


def apply_staged_update(staged: StagedUpdate) -> ApplyResult:
    """Schedule a safe post-exit binary swap & relaunch for frozen builds, or guide source installs."""
    if not is_frozen_binary():
        return ApplyResult(
            applied=False,
            relaunch_scheduled=False,
            message=(
                f"Verified v{staged.version} archive staged at {staged.extract_dir}. "
                "Running from source/Python environment — update via `git pull && pip install -e ./node`."
            ),
        )

    src_root = _find_extracted_install_source(staged.extract_dir)
    install_target, relaunch_exe = _resolve_frozen_target()
    pid = os.getpid()
    UPDATES_DIR.mkdir(parents=True, exist_ok=True)

    if sys.platform == "win32":
        script_path = UPDATES_DIR / f"apply_v{staged.version}.ps1"
        ps_src = str(src_root).replace("'", "''")
        ps_dst = str(install_target).replace("'", "''")
        ps_exe = str(relaunch_exe).replace("'", "''")
        script_text = "\n".join(
            [
                "$ErrorActionPreference = 'Stop'",
                f"$targetPid = {pid}",
                "for ($i = 0; $i -lt 60; $i++) {",
                "  if (-not (Get-Process -Id $targetPid -ErrorAction SilentlyContinue)) { break }",
                "  Start-Sleep -Milliseconds 500",
                "}",
                f"$src = '{ps_src}'",
                f"$dst = '{ps_dst}'",
                "Copy-Item -Path (Join-Path $src '*') -Destination $dst -Recurse -Force",
                f"Start-Process -FilePath '{ps_exe}'",
            ]
        )
        script_path.write_text(script_text + "\n", encoding="utf-8")
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(
            subprocess, "DETACHED_PROCESS", 0x00000008
        )
        subprocess.Popen(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script_path),
            ],
            creationflags=flags,
            close_fds=True,
        )
    else:
        script_path = UPDATES_DIR / f"apply_v{staged.version}.sh"
        q_src = shlex.quote(str(src_root))
        q_dst = shlex.quote(str(install_target))
        q_exe = shlex.quote(str(relaunch_exe))
        is_app_bundle = sys.platform == "darwin" and install_target.suffix == ".app"
        copy_block = (
            f"rm -rf {q_dst}.bak\n"
            f"mv {q_dst} {q_dst}.bak\n"
            f"cp -R {q_src} {q_dst}\n"
            f"rm -rf {q_dst}.bak\n"
            f"open {q_dst} >/dev/null 2>&1 &\n"
            if is_app_bundle
            else (
                f"cp -R {q_src}/. {q_dst}/\n"
                f"chmod +x {q_exe} 2>/dev/null || true\n"
                f"nohup {q_exe} >/dev/null 2>&1 &\n"
            )
        )
        script_text = (
            "#!/bin/sh\n"
            "set -e\n"
            f"PID={pid}\n"
            "i=0\n"
            'while kill -0 "$PID" 2>/dev/null && [ "$i" -lt 60 ]; do\n'
            "  sleep 0.5\n"
            "  i=$((i + 1))\n"
            "done\n"
            f"{copy_block}"
        )
        script_path.write_text(script_text, encoding="utf-8")
        os.chmod(script_path, 0o700)
        subprocess.Popen(
            ["/bin/sh", str(script_path)],
            start_new_session=True,
            close_fds=True,
        )

    return ApplyResult(
        applied=True,
        relaunch_scheduled=True,
        message=f"Update v{staged.version} verified and scheduled. Restarting Melora Node...",
    )
