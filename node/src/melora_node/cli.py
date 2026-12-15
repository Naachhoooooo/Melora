"""CLI and Desktop launcher entrypoint for melora-node."""

from __future__ import annotations

import asyncio
import socket
import time
from pathlib import Path

import typer

from . import __version__
from .api_client import WorkerClient
from .auth import Ed25519KeyStore, SessionVault
from .config import (
    MAX_PREFETCH_DEPTH,
    MAX_PROVIDER_TIMEOUT_SEC,
    MIN_PREFETCH_DEPTH,
    MIN_PROVIDER_TIMEOUT_SEC,
    VALID_LIBRARY_LAYOUTS,
    NodeConfig,
    _normalize_github_repo,
    default_cache_dir,
)
from .engine.media import detect_js_runtimes, purge_all_staging, validate_cookies_file
from .engine.providers import list_plugin_files, validate_cli_command
from .engine.runner import NodeRunner, RunEvent
from .updater import (
    apply_staged_update,
    check_for_update,
    download_and_stage_update,
    is_frozen_binary,
)

app = typer.Typer(
    name="melora-node",
    help=f"Melora v{__version__} Manual Local Media Node (Zero-Trust Ed25519 + Tkinter Desktop App & CLI)",
    no_args_is_help=False,
)


def _start_desktop_gui(*, watch: bool) -> None:
    try:
        from .gui.app import launch_gui
    except ModuleNotFoundError as exc:
        typer.echo(
            f"Tkinter desktop UI is unavailable ({exc}). "
            "Install Python Tk support (e.g. python3-tk) or run headless with `melora-node --cli`.",
            err=True,
        )
        raise typer.Exit(code=1) from exc

    try:
        launch_gui(watch_mode=watch)
    except Exception as exc:
        if "no display" in str(exc).lower() or "couldn't connect to display" in str(exc).lower():
            typer.echo(
                "No graphical display detected. Run headless with `melora-node --cli`.",
                err=True,
            )
            raise typer.Exit(code=1) from exc
        raise


@app.command("gui")
def cmd_gui(
    watch: bool = typer.Option(False, "--watch", "-w", help="Start desktop app with Watch Mode enabled"),
) -> None:
    """Launch the Melora Node Tkinter desktop application."""
    _start_desktop_gui(watch=watch)


@app.command("init")
def cmd_init(
    worker_url: str = typer.Option(
        ...,
        prompt="Cloudflare Worker URL (https://... or http://127.0.0.1:8787)",
    ),
    label: str = typer.Option(socket.gethostname(), prompt="Node label"),
) -> None:
    """Generate an Ed25519 keypair in your OS Keyring and print the public key for /server."""
    key_id, pub_b64 = Ed25519KeyStore.generate_and_store()
    cfg = NodeConfig(
        worker_url=worker_url.strip().rstrip("/"),
        key_id=key_id,
        hostname=label.strip() or socket.gethostname(),
        local_library_dir=str(default_cache_dir()),
    )
    cfg.save()

    runtimes = list(detect_js_runtimes().keys()) or ["none detected (install deno or node)"]
    typer.echo("")
    typer.echo(f"MELORA NODE v{__version__} · Initialized")
    typer.echo("──────────────────────────────────────────────────────────")
    typer.echo(f"Worker URL   {cfg.worker_url}")
    typer.echo(f"Local Cache  {cfg.local_library_dir} ({cfg.local_library_layout})")
    typer.echo(f"JS Runtime   {', '.join(runtimes)}")
    typer.echo("Private Key  Stored securely in OS Keyring")
    typer.echo("")
    typer.echo(
        "Paste this line into Telegram -> /server -> Manage Public Keys -> Register Public Key:"
    )
    typer.echo(f"{key_id} {pub_b64} {cfg.hostname}")
    typer.echo("")


@app.command("key")
def cmd_key() -> None:
    """Display the registered public key string for /server."""
    cfg = NodeConfig.load()
    pub_b64 = Ed25519KeyStore(cfg.key_id).public_key_b64()
    typer.echo(f"{cfg.key_id} {pub_b64} {cfg.hostname}")


@app.command("config")
def cmd_config(
    cookies_file: str | None = typer.Option(
        None, "--cookies-file", help="Path to Netscape cookies.txt for YouTube auth"
    ),
    cookies_browser: str | None = typer.Option(
        None, "--cookies-browser", help="Browser name for cookies (e.g. firefox, chrome, edge)"
    ),
    clear_cookies: bool = typer.Option(
        False, "--clear-cookies", help="Clear stored cookies_file and cookies_browser"
    ),
    library_dir: str | None = typer.Option(
        None,
        "--library-dir",
        help="Persistent local cache & playlist folder root (defaults to ~/.melora/cache)",
    ),
    watch_dir: str | None = typer.Option(
        None,
        "--watch-dir",
        help="Optional read-only Lossless Watch Folder scanned at Priority 0 (pass '' to clear)",
    ),
    library_layout: str | None = typer.Option(
        None,
        "--library-layout",
        help=f"Cache folder layout (default playlist): {', '.join(VALID_LIBRARY_LAYOUTS)}",
    ),
    auto_upgrade: bool | None = typer.Option(
        None,
        "--auto-upgrade/--no-auto-upgrade",
        help="Automatically replace cached tracks when higher-quality audio is found",
    ),
    sync_playlists: bool | None = typer.Option(
        None,
        "--sync-playlists/--no-sync-playlists",
        help="Maintain ordered hardlinked local playlist folders + root melora.json manifest",
    ),
    m3u8: bool | None = typer.Option(
        None,
        "--m3u8/--no-m3u8",
        help="Generate portable .m3u8 playlist files alongside local folders",
    ),
    provider_cmd: str | None = typer.Option(
        None,
        "--provider-cmd",
        help="Custom external CLI audio provider template using {spotify_url}/{isrc}/{title}/{artist}/{out_dir} (pass '' to clear)",
    ),
    provider_timeout: int | None = typer.Option(
        None,
        "--provider-timeout",
        help=f"External CLI provider timeout in seconds ({MIN_PROVIDER_TIMEOUT_SEC}-{MAX_PROVIDER_TIMEOUT_SEC})",
    ),
    musicbrainz: bool | None = typer.Option(
        None,
        "--musicbrainz/--no-musicbrainz",
        help="Enable Tier 2.5 MusicBrainz ISRC alias fallback",
    ),
    prefetch_depth: int | None = typer.Option(
        None,
        "--prefetch-depth",
        help=f"Lookahead track prefetch concurrency ({MIN_PREFETCH_DEPTH}-{MAX_PREFETCH_DEPTH})",
    ),
    github_repo: str | None = typer.Option(
        None,
        "--github-repo",
        help="GitHub repository ('owner/repo') for checking official releases",
    ),
    auto_update: bool | None = typer.Option(
        None,
        "--auto-update/--no-auto-update",
        help="Check GitHub Releases on startup and prompt before installing",
    ),
) -> None:
    """View or update local node settings in ~/.melora/config.json safely."""
    cfg = NodeConfig.load()
    changed = False

    if clear_cookies:
        cfg.cookies_file = None
        cfg.cookies_browser = None
        changed = True
    if cookies_file is not None:
        resolved = Path(cookies_file).expanduser().resolve()
        ok_ck, msg_ck = validate_cookies_file(resolved)
        if not ok_ck:
            typer.echo(f"Warning: {msg_ck}", err=True)
            if not resolved.is_file():
                raise typer.Exit(code=1)
        cfg.cookies_file = str(resolved)
        cfg.cookies_browser = None
        changed = True
    if cookies_browser is not None:
        cfg.cookies_browser = cookies_browser.strip() or None
        cfg.cookies_file = None
        changed = True
    if library_dir is not None:
        cleaned_dir = library_dir.strip()
        cfg.local_library_dir = str(Path(cleaned_dir).expanduser()) if cleaned_dir else None
        changed = True
    if watch_dir is not None:
        cleaned_watch = watch_dir.strip()
        cfg.lossless_watch_dir = str(Path(cleaned_watch).expanduser()) if cleaned_watch else None
        changed = True
    if library_layout is not None:
        norm_layout = library_layout.strip().lower()
        if norm_layout not in VALID_LIBRARY_LAYOUTS:
            typer.echo(
                f"Error: invalid layout '{library_layout}'. Choose from: {', '.join(VALID_LIBRARY_LAYOUTS)}",
                err=True,
            )
            raise typer.Exit(code=1)
        cfg.local_library_layout = norm_layout
        changed = True
    if auto_upgrade is not None:
        cfg.auto_upgrade_local_lossless = auto_upgrade
        changed = True
    if sync_playlists is not None:
        cfg.sync_local_playlists = sync_playlists
        changed = True
    if m3u8 is not None:
        cfg.write_m3u8 = m3u8
        changed = True
    if provider_cmd is not None:
        cleaned_cmd = provider_cmd.strip()
        if cleaned_cmd:
            ok_cmd, msg_cmd = validate_cli_command(cleaned_cmd)
            if not ok_cmd:
                typer.echo(f"Warning: {msg_cmd}", err=True)
                if "Invalid command syntax" in msg_cmd:
                    raise typer.Exit(code=1)
        cfg.external_cli_command = cleaned_cmd
        changed = True
    if provider_timeout is not None:
        if not (MIN_PROVIDER_TIMEOUT_SEC <= provider_timeout <= MAX_PROVIDER_TIMEOUT_SEC):
            typer.echo(
                f"Error: --provider-timeout must be between {MIN_PROVIDER_TIMEOUT_SEC} and {MAX_PROVIDER_TIMEOUT_SEC}.",
                err=True,
            )
            raise typer.Exit(code=1)
        cfg.external_cli_timeout_sec = provider_timeout
        changed = True
    if musicbrainz is not None:
        cfg.enable_musicbrainz_enrichment = musicbrainz
        changed = True
    if prefetch_depth is not None:
        if not (MIN_PREFETCH_DEPTH <= prefetch_depth <= MAX_PREFETCH_DEPTH):
            typer.echo(
                f"Error: --prefetch-depth must be between {MIN_PREFETCH_DEPTH} and {MAX_PREFETCH_DEPTH}.",
                err=True,
            )
            raise typer.Exit(code=1)
        cfg.prefetch_depth = prefetch_depth
        changed = True
    if github_repo is not None:
        cleaned_repo = github_repo.strip()
        if not cleaned_repo:
            cfg.github_repo = ""
            changed = True
        else:
            norm_repo = _normalize_github_repo(cleaned_repo)
            if not norm_repo:
                typer.echo(
                    f"Error: invalid GitHub repo '{github_repo}'. Use 'owner/repo'.",
                    err=True,
                )
                raise typer.Exit(code=1)
            cfg.github_repo = norm_repo
            changed = True
    if auto_update is not None:
        cfg.auto_check_updates = auto_update
        changed = True

    if changed:
        cfg.save()

    runtimes = ", ".join(detect_js_runtimes().keys()) or "none detected (install deno or node)"
    plugins = list_plugin_files()
    typer.echo(f"Worker URL    {cfg.worker_url}")
    typer.echo(f"Key ID        {cfg.key_id}")
    typer.echo(f"Hostname      {cfg.hostname}")
    typer.echo(f"JS Runtime    {runtimes}")
    typer.echo(f"Cookies File  {cfg.cookies_file or 'none'}")
    typer.echo(f"Cookies Brws  {cfg.cookies_browser or 'none'}")
    typer.echo(f"Cache Dir     {cfg.local_library_dir or 'disabled'} ({cfg.local_library_layout})")
    typer.echo(f"Watch Dir     {cfg.lossless_watch_dir or 'none'}")
    typer.echo(f"Auto Upgrade  {'enabled' if cfg.auto_upgrade_local_lossless else 'disabled'}")
    typer.echo(f"Sync Folders  {'enabled' if cfg.sync_local_playlists else 'disabled'} (m3u8: {'on' if cfg.write_m3u8 else 'off'})")
    typer.echo(
        f"Provider CLI  {cfg.external_cli_command or 'none'} "
        f"(timeout: {cfg.external_cli_timeout_sec}s)"
    )
    typer.echo(f"Plugins       {len(plugins)} active (~/.melora/plugins)")
    typer.echo(f"MusicBrainz   {'enabled' if cfg.enable_musicbrainz_enrichment else 'disabled'}")
    typer.echo(f"Prefetch      {cfg.prefetch_depth} track(s)")
    typer.echo(f"GitHub Repo   {cfg.github_repo or 'not configured'}")
    typer.echo(f"Auto Update   {'enabled' if cfg.auto_check_updates else 'disabled'}")


@app.command("update")
def cmd_update(
    check_only: bool = typer.Option(
        False, "--check", help="Only check for a newer GitHub Release without installing"
    ),
    repo: str | None = typer.Option(
        None, "--repo", help="GitHub repository ('owner/repo'); defaults to configured github_repo"
    ),
    yes: bool = typer.Option(
        False, "--yes", "-y", help="Skip interactive confirmation prompt before installing"
    ),
) -> None:
    """Check GitHub Releases for a newer version of Melora Node and install with SHA-256 verification."""
    target_repo = (repo or "").strip()
    if not target_repo and NodeConfig.exists():
        try:
            target_repo = NodeConfig.load().github_repo
        except Exception:
            target_repo = ""

    if not target_repo:
        typer.echo(
            "No GitHub repository configured. Set one with `melora-node config --github-repo owner/repo` "
            "or pass `--repo owner/repo`.",
            err=True,
        )
        raise typer.Exit(code=1)

    try:
        info = check_for_update(target_repo, current_version=__version__)
    except Exception as exc:
        typer.echo(f"Update check failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(f"Repository       {info.repo}")
    typer.echo(f"Current Version  v{info.current_version}")
    typer.echo(f"Latest Release   v{info.latest_version} ({info.tag_name})")

    if not info.is_update_available:
        typer.echo("You are already running the latest version.")
        raise typer.Exit(code=0)

    typer.echo(f"Release Page     {info.html_url}")
    if info.asset_name:
        mb = info.asset_size / (1024 * 1024) if info.asset_size > 0 else 0.0
        typer.echo(f"Platform Asset   {info.asset_name} ({mb:.1f} MB)")
    else:
        typer.echo("Platform Asset   none published for this OS/architecture")

    if check_only:
        raise typer.Exit(code=0)

    if not is_frozen_binary():
        typer.echo("")
        typer.echo(
            "Running from a Python source/editable install. Update with:\n"
            "  git pull && pip install -e ./node"
        )
        raise typer.Exit(code=0)

    if not yes:
        confirmed = typer.confirm(
            f"Download, verify SHA-256, and install v{info.latest_version}?",
            default=True,
        )
        if not confirmed:
            typer.echo("Update cancelled.")
            raise typer.Exit(code=0)

    def _on_prog(done: int, total: int) -> None:
        if total > 0 and done == total:
            typer.echo(f"Downloaded {done / (1024 * 1024):.1f} MB — verifying SHA-256...")

    try:
        staged = download_and_stage_update(info, on_progress=_on_prog)
        typer.echo(f"SHA-256 verified ({staged.sha256[:16]}...)")
        result = apply_staged_update(staged)
        typer.echo(result.message)
    except Exception as exc:
        typer.echo(f"Update installation failed: {exc}", err=True)
        raise typer.Exit(code=1) from exc


async def _run_plain(cfg: NodeConfig, watch: bool) -> list[str]:
    keystore = Ed25519KeyStore(cfg.key_id)
    vault = SessionVault()
    worker = WorkerClient(cfg, keystore, vault)
    try:
        req = await worker.request_session("watch" if watch else "drain")
        sid = str(req["session_id"])
        typer.echo(f"Session {sid} requested. Tap [ Approve ] in Telegram DM...")

        t0 = time.monotonic()
        while True:
            if time.monotonic() - t0 >= 300:
                typer.echo("Session approval timed out (300s).")
                raise typer.Exit(code=1)
            poll = await worker.poll_session(sid)
            st = poll.get("status")
            if st == "approved":
                vault.unlock(
                    sid,
                    str(poll["session_jwt"]),
                    str(poll["bot_token"]),
                    int(poll["expires_at"]),
                )
                break
            if st in ("denied", "revoked", "expired"):
                typer.echo(f"Session {st}.")
                raise typer.Exit(code=1)
            await asyncio.sleep(2.0)

        def _log(ev: RunEvent) -> None:
            typer.echo(f"{ev.timestamp}  {ev.kind:<7}  {ev.message}")

        runner = NodeRunner(worker, vault, watch_mode=watch, on_event=_log)
        try:
            await runner.run()
            return list(runner.snapshot.completed_jobs)
        finally:
            await runner.close()
    except BaseException:
        await worker.aclose()
        vault.clear()
        raise


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    watch: bool = typer.Option(False, "--watch", "-w", help="Stay connected after draining queue"),
    cli_mode: bool = typer.Option(
        False,
        "--cli",
        "--plain",
        help="Run headless monochrome CLI mode instead of the Tkinter desktop app",
    ),
    version: bool = typer.Option(False, "--version", "-V", help="Print melora-node version and exit"),
) -> None:
    """Start Melora Local Media Node (launches Tkinter desktop app by default; use --cli for headless)."""
    if version:
        typer.echo(f"melora-node {__version__}")
        raise typer.Exit(code=0)

    if ctx.invoked_subcommand is not None:
        return

    if not cli_mode:
        _start_desktop_gui(watch=watch)
        return

    cfg = NodeConfig.load()
    started = time.monotonic()
    lines: list[str] = []

    try:
        lines = asyncio.run(_run_plain(cfg, watch=watch))
    except KeyboardInterrupt:
        lines = ["Interrupted by user"]
    except typer.Exit:
        purge_all_staging()
        raise

    freed = purge_all_staging()
    elapsed = int(time.monotonic() - started)
    m, s = divmod(elapsed, 60)
    typer.echo("")
    typer.echo(f"MELORA NODE v{__version__} · Session Closed ({m}m {s:02d}s)")
    typer.echo("──────────────────────────────────────────────────────────")
    if lines:
        for line in lines:
            typer.echo(line)
    else:
        typer.echo("No jobs executed.")
    typer.echo(f"Cleanup   staging/ purged ({freed} B freed) · RAM secrets zeroed · Session revoked")


if __name__ == "__main__":
    app()
