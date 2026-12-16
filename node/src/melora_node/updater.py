"""GitHub Releases update checker and SHA-256 verified installer launcher for Melora Node."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from .config import CONFIG_DIR, DEFAULT_GITHUB_REPO, normalize_github_repo

_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([A-Za-z0-9_.-]+))?$")
_ALLOWED_ASSET_HOSTS = frozenset(
    {
        "github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "github-releases.githubusercontent.com",
    }
)
_CACHE_TTL_SEC = 900.0
_UPDATE_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}


def clear_update_cache() -> None:
    """Clear in-memory GitHub release check cache (useful in tests)."""
    _UPDATE_CACHE.clear()


def parse_semver(raw: str) -> tuple[tuple[int, int, int], bool]:
    """Parse tag/version like 'v3.0.1' or '3.0.1-rc1' -> ((major, minor, patch), is_prerelease)."""
    cleaned = (raw or "").strip()
    m = _SEMVER_RE.match(cleaned)
    if not m:
        return (0, 0, 0), False
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return (major, minor, patch), bool(m.group(4))


def normalize_version_string(raw: str) -> str:
    (maj, min_, pat), pre = parse_semver(raw)
    if (maj, min_, pat) == (0, 0, 0):
        return (raw or "").strip().lstrip("v")
    cleaned = (raw or "").strip().lstrip("v")
    return cleaned if pre else f"{maj}.{min_}.{pat}"


def is_newer_version(latest: str, current: str) -> bool:
    """Return True if `latest` is strictly newer than `current`."""
    latest_ver, latest_pre = parse_semver(latest)
    curr_ver, curr_pre = parse_semver(current)
    if latest_ver == (0, 0, 0) or curr_ver == (0, 0, 0):
        return False
    if latest_ver != curr_ver:
        return latest_ver > curr_ver
    # 3.0.1 > 3.0.1-rc1
    return curr_pre and not latest_pre


def validate_github_asset_url(raw_url: str) -> str:
    cleaned = (raw_url or "").strip()
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host:
        raise ValueError("Release asset URL must use https://")
    if host not in _ALLOWED_ASSET_HOSTS and not host.endswith(".githubusercontent.com"):
        raise ValueError(f"Blocked non-GitHub release asset host: {host}")
    return cleaned


def classify_release_assets(assets: list[dict[str, Any]]) -> dict[str, str]:
    out = {
        "windows_exe": "",
        "linux_appimage": "",
        "linux_deb": "",
        "android_apk": "",
        "sha256_sums": "",
    }
    for item in assets:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        url = str(item.get("browser_download_url") or "")
        if not name or not url:
            continue
        try:
            safe_url = validate_github_asset_url(url)
        except ValueError:
            continue
        lower = name.lower()
        if lower.endswith(".exe") and not out["windows_exe"]:
            out["windows_exe"] = safe_url
        elif lower.endswith(".appimage") and not out["linux_appimage"]:
            out["linux_appimage"] = safe_url
        elif lower.endswith(".deb") and not out["linux_deb"]:
            out["linux_deb"] = safe_url
        elif lower.endswith(".apk") and not out["android_apk"]:
            out["android_apk"] = safe_url
        elif lower == "sha256sums.txt" and not out["sha256_sums"]:
            out["sha256_sums"] = safe_url
    return out


async def check_github_release_update(
    github_repo: str,
    current_version: str,
    *,
    force: bool = False,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Fetch latest GitHub Release metadata for `owner/repo` with a 15-minute cache."""
    repo = normalize_github_repo(github_repo) or DEFAULT_GITHUB_REPO
    cache_key = (repo, current_version)
    now = time.monotonic()

    if not force:
        cached = _UPDATE_CACHE.get(cache_key)
        if cached and (now - cached[0]) < _CACHE_TTL_SEC:
            return dict(cached[1])

    fallback_release_url = f"https://github.com/{repo}/releases/latest"
    base_result: dict[str, Any] = {
        "ok": True,
        "repo": repo,
        "current_version": normalize_version_string(current_version),
        "latest_version": normalize_version_string(current_version),
        "tag_name": f"v{normalize_version_string(current_version)}",
        "update_available": False,
        "release_name": "",
        "release_url": fallback_release_url,
        "release_notes": "",
        "published_at": "",
        "checked_at": int(time.time()),
        "assets": {
            "windows_exe": "",
            "linux_appimage": "",
            "linux_deb": "",
            "android_apk": "",
            "sha256_sums": "",
        },
        "error": "",
    }

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        timeout=httpx.Timeout(6.0),
        follow_redirects=True,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"Melora-Node/{current_version}",
        },
    )

    try:
        resp = await client.get(f"https://api.github.com/repos/{repo}/releases/latest")
        if resp.status_code == 404:
            res = {
                **base_result,
                "ok": False,
                "error": f"No published GitHub releases found for {repo}",
            }
            _UPDATE_CACHE[cache_key] = (now, res)
            return dict(res)
        if resp.status_code == 403:
            res = {
                **base_result,
                "ok": False,
                "error": "GitHub API rate limit reached; try again later",
            }
            return dict(res)
        if resp.status_code >= 400:
            res = {
                **base_result,
                "ok": False,
                "error": f"GitHub release check failed (HTTP {resp.status_code})",
            }
            return dict(res)

        data = resp.json()
        tag_name = str(data.get("tag_name") or "").strip()
        latest_ver = normalize_version_string(tag_name) or normalize_version_string(current_version)
        html_url = str(data.get("html_url") or fallback_release_url).strip()
        try:
            html_url = validate_github_asset_url(html_url)
        except ValueError:
            html_url = fallback_release_url

        raw_assets = data.get("assets") if isinstance(data.get("assets"), list) else []
        assets = classify_release_assets(raw_assets)
        notes = str(data.get("body") or "").strip()
        if len(notes) > 2000:
            notes = notes[:1997] + "..."

        res = {
            **base_result,
            "ok": True,
            "latest_version": latest_ver,
            "tag_name": tag_name or f"v{latest_ver}",
            "update_available": is_newer_version(tag_name or latest_ver, current_version),
            "release_name": str(data.get("name") or tag_name or f"v{latest_ver}"),
            "release_url": html_url,
            "release_notes": notes,
            "published_at": str(data.get("published_at") or ""),
            "assets": assets,
            "error": "",
        }
        _UPDATE_CACHE[cache_key] = (now, res)
        return dict(res)
    except Exception as exc:
        msg = str(exc) or exc.__class__.__name__
        return {
            **base_result,
            "ok": False,
            "error": f"Could not check updates: {msg}",
        }
    finally:
        if owns_client:
            await client.aclose()


def _parse_sha256sums(text: str) -> dict[str, str]:
    sums: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        digest, fname = parts[0].lower(), parts[1].lstrip("*").strip()
        if len(digest) == 64 and all(c in "0123456789abcdef" for c in digest):
            sums[Path(fname).name] = digest
    return sums


def _pick_desktop_asset_url(assets: dict[str, str], platform_name: str) -> str:
    if platform_name.startswith("win"):
        return assets.get("windows_exe") or ""
    if platform_name.startswith("linux"):
        return assets.get("linux_appimage") or assets.get("linux_deb") or ""
    return ""


async def download_and_launch_update(
    github_repo: str,
    current_version: str,
    *,
    platform_name: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    launch: bool = True,
) -> dict[str, Any]:
    """Download the matching desktop installer, verify SHA-256 if published, and launch it."""
    plat = (platform_name or sys.platform).lower()
    info = await check_github_release_update(
        github_repo,
        current_version,
        force=True,
        http_client=http_client,
    )
    if not info.get("ok"):
        return {
            "ok": False,
            "launched": False,
            "sha256_verified": False,
            "file_path": "",
            "fallback_url": info.get("release_url") or f"https://github.com/{DEFAULT_GITHUB_REPO}/releases/latest",
            "message": info.get("error") or "Unable to reach GitHub Releases.",
        }

    assets = dict(info.get("assets") or {})
    asset_url = _pick_desktop_asset_url(assets, plat)
    if not asset_url:
        return {
            "ok": False,
            "launched": False,
            "sha256_verified": False,
            "file_path": "",
            "fallback_url": str(info.get("release_url") or ""),
            "message": "No direct installer asset found for this platform; open GitHub Releases.",
        }

    safe_asset_url = validate_github_asset_url(asset_url)
    filename = Path(urlparse(safe_asset_url).path).name or "melora-node-update"
    safe_tag = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(info.get("tag_name") or "latest")).strip("_") or "latest"
    dest_dir = CONFIG_DIR / "updates" / safe_tag
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / filename
    tmp_path = dest_dir / f".{filename}.part"

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(
        timeout=httpx.Timeout(60.0),
        follow_redirects=True,
        headers={"User-Agent": f"Melora-Node/{current_version}"},
    )

    try:
        expected_sha256 = ""
        sums_url = str(assets.get("sha256_sums") or "")
        if sums_url:
            try:
                sums_resp = await client.get(validate_github_asset_url(sums_url))
                if sums_resp.status_code == 200:
                    expected_sha256 = _parse_sha256sums(sums_resp.text).get(filename, "")
            except Exception:
                expected_sha256 = ""

        hasher = hashlib.sha256()
        async with client.stream("GET", safe_asset_url) as resp:
            if resp.status_code >= 400:
                raise RuntimeError(f"Download failed with HTTP {resp.status_code}")
            with tmp_path.open("wb") as fh:
                async for chunk in resp.aiter_bytes(chunk_size=131072):
                    if chunk:
                        hasher.update(chunk)
                        fh.write(chunk)

        actual_sha256 = hasher.hexdigest().lower()
        sha_verified = False
        if expected_sha256:
            if actual_sha256 != expected_sha256:
                tmp_path.unlink(missing_ok=True)
                raise RuntimeError(
                    f"SHA-256 verification failed for {filename} (expected {expected_sha256[:12]}..., got {actual_sha256[:12]}...)"
                )
            sha_verified = True

        tmp_path.replace(dest_path)
        if filename.lower().endswith(".appimage"):
            os.chmod(dest_path, 0o755)

        launched = False
        if launch:
            launched = _launch_installer(dest_path, plat)

        return {
            "ok": True,
            "launched": launched,
            "sha256_verified": sha_verified,
            "file_path": str(dest_path),
            "fallback_url": str(info.get("release_url") or ""),
            "message": (
                f"Downloaded {filename}"
                + (" (SHA-256 verified)" if sha_verified else "")
                + (" and launched installer" if launched else "")
            ),
        }
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        return {
            "ok": False,
            "launched": False,
            "sha256_verified": False,
            "file_path": "",
            "fallback_url": str(info.get("release_url") or ""),
            "message": str(exc) or "Failed to download update installer.",
        }
    finally:
        if owns_client:
            await client.aclose()


def _launch_installer(dest_path: Path, platform_name: str) -> bool:
    try:
        if platform_name.startswith("win"):
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
            subprocess.Popen(
                [str(dest_path)],
                creationflags=flags,
                close_fds=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        if platform_name.startswith("linux"):
            if dest_path.suffix.lower() == ".appimage":
                subprocess.Popen(
                    [str(dest_path)],
                    start_new_session=True,
                    close_fds=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
            subprocess.Popen(
                ["xdg-open", str(dest_path)],
                start_new_session=True,
                close_fds=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
    except Exception:
        return False
    return False
