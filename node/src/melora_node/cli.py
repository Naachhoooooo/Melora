"""Clean-slate Melora Node v3.0 headless CLI and sidecar launcher."""

from __future__ import annotations

import asyncio
import socket
import time
from pathlib import Path

import typer

from . import __version__
from .api_client import WorkerClient
from .auth import Ed25519KeyStore, ProviderCredentialStore, SessionVault
from .cache import default_cache_db
from .config import (
    MAX_PREFETCH_DEPTH,
    MIN_PREFETCH_DEPTH,
    NodeConfig,
    default_vault_dir,
    normalize_github_repo,
    validate_manifest_url,
    validate_worker_url,
)
from .engine.local_lib import LocalLibraryIndex
from .engine.lossless.mirrors import MirrorPool
from .engine.media import detect_js_runtimes, purge_all_staging, validate_cookies_file
from .engine.runner import NodeRunner, RunEvent
from .sidecar import run_sidecar

app = typer.Typer(
    name="melora-node",
    help=f"Melora Node v{__version__} · Hybrid Lossless Audio Engine (Headless CLI & Tauri Sidecar)",
    no_args_is_help=False,
)


@app.command("init")
def cmd_init(
    worker_url: str = typer.Option(
        ...,
        prompt="Cloudflare Worker URL (https://... or http://127.0.0.1:8787)",
    ),
    device_name: str = typer.Option(socket.gethostname(), prompt="Device name"),
) -> None:
    """Generate an Ed25519 keypair in your OS Keyring and print the public key for Telegram /server."""
    try:
        clean_url = validate_worker_url(worker_url)
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    key_id, pub_b64 = Ed25519KeyStore.generate_and_store()
    cfg = NodeConfig(
        worker_url=clean_url,
        key_id=key_id,
        device_name=device_name.strip() or socket.gethostname(),
        vault_dir=str(default_vault_dir()),
    )
    cfg.save()

    runtimes = list(detect_js_runtimes().keys()) or ["none detected"]
    typer.echo("")
    typer.echo(f"MELORA NODE v{__version__} · Paired")
    typer.echo("──────────────────────────────────────────────────────────")
    typer.echo(f"Worker URL   {cfg.worker_url}")
    typer.echo(f"FLAC Vault   {cfg.vault_dir}")
    typer.echo(f"Lossless     enabled ({' -> '.join(cfg.source_priority)})")
    typer.echo(f"JS Runtime   {', '.join(runtimes)}")
    typer.echo("Private Key  Stored in OS Keyring")
    typer.echo("")
    typer.echo(
        "Paste this line into Telegram -> /server -> Manage Public Keys -> Register Public Key:"
    )
    typer.echo(f"{key_id} {pub_b64} {cfg.device_name}")
    typer.echo("")


@app.command("key")
def cmd_key() -> None:
    """Print the registered public key string for Telegram /server."""
    cfg = NodeConfig.load()
    pub_b64 = Ed25519KeyStore(cfg.key_id).public_key_b64()
    typer.echo(f"{cfg.key_id} {pub_b64} {cfg.device_name}")


@app.command("config")
def cmd_config(
    vault_dir: str | None = typer.Option(
        None,
        "--vault-dir",
        help="Canonical local FLAC vault directory (defaults to ~/.melora/v3/vault)",
    ),
    lossless: bool | None = typer.Option(
        None,
        "--lossless/--no-lossless",
        help="Enable automatic hybrid lossless FLAC sourcing before YouTube fallback",
    ),
    manifest_url: str | None = typer.Option(
        None,
        "--manifest-url",
        help="Optional HTTPS JSON mirror manifest URL (pass '' to use built-in pool only)",
    ),
    auto_upgrade: bool | None = typer.Option(
        None,
        "--auto-upgrade/--no-auto-upgrade",
        help="Replace lower-quality vault tracks when verified FLAC becomes available",
    ),
    mirror_playlists: bool | None = typer.Option(
        None,
        "--mirror-playlists/--no-mirror-playlists",
        help="Maintain ordered hardlinked playlist folders inside the vault",
    ),
    m3u8: bool | None = typer.Option(
        None,
        "--m3u8/--no-m3u8",
        help="Generate portable .m3u8 playlist files alongside mirrored folders",
    ),
    musicbrainz: bool | None = typer.Option(
        None,
        "--musicbrainz/--no-musicbrainz",
        help="Enable MusicBrainz ISRC enrichment fallback for YouTube matching",
    ),
    prefetch_depth: int | None = typer.Option(
        None,
        "--prefetch-depth",
        help=f"Lookahead track prefetch concurrency ({MIN_PREFETCH_DEPTH}-{MAX_PREFETCH_DEPTH})",
    ),
    cookies_file: str | None = typer.Option(
        None, "--cookies-file", help="Optional Netscape cookies.txt for YouTube fallback"
    ),
    cookies_browser: str | None = typer.Option(
        None, "--cookies-browser", help="Optional browser name for YouTube fallback cookies"
    ),
    clear_cookies: bool = typer.Option(
        False, "--clear-cookies", help="Clear stored cookies_file and cookies_browser"
    ),
    github_repo: str | None = typer.Option(
        None, "--github-repo", help="GitHub repository ('owner/repo') for release checks"
    ),
) -> None:
    """Inspect or update Melora Node v3.0 configuration (~/.melora/v3/config.json)."""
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
    if vault_dir is not None:
        cleaned_dir = vault_dir.strip()
        cfg.vault_dir = str(Path(cleaned_dir).expanduser()) if cleaned_dir else str(default_vault_dir())
        changed = True
    if lossless is not None:
        cfg.lossless_enabled = lossless
        changed = True
    if manifest_url is not None:
        try:
            cfg.mirror_manifest_url = validate_manifest_url(manifest_url)
        except ValueError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(code=1) from exc
        changed = True
    if auto_upgrade is not None:
        cfg.auto_upgrade_lossless = auto_upgrade
        changed = True
    if mirror_playlists is not None:
        cfg.mirror_playlists = mirror_playlists
        changed = True
    if m3u8 is not None:
        cfg.write_m3u8 = m3u8
        changed = True
    if musicbrainz is not None:
        cfg.enable_musicbrainz = musicbrainz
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
            norm = normalize_github_repo(cleaned_repo)
            if not norm:
                typer.echo(f"Error: invalid GitHub repo '{github_repo}'. Use 'owner/repo'.", err=True)
                raise typer.Exit(code=1)
            cfg.github_repo = norm
            changed = True

    if changed:
        cfg.save()

    accounts = ProviderCredentialStore().status_summary()
    connected_accounts = [k for k, v in accounts.items() if v.get("connected")]
    runtimes = ", ".join(detect_js_runtimes().keys()) or "none detected"

    typer.echo(f"Worker URL       {cfg.worker_url}")
    typer.echo(f"Device Name      {cfg.device_name} ({cfg.key_id})")
    typer.echo(f"FLAC Vault       {cfg.vault_dir}")
    typer.echo(f"Lossless Engine  {'enabled' if cfg.lossless_enabled else 'disabled'} ({' -> '.join(cfg.source_priority)})")
    typer.echo(f"Mirror Manifest  {cfg.mirror_manifest_url or 'built-in pool'}")
    typer.echo(f"Official Accts   {', '.join(connected_accounts) if connected_accounts else 'none'}")
    typer.echo(f"Auto Upgrade     {'enabled' if cfg.auto_upgrade_lossless else 'disabled'}")
    typer.echo(f"Mirror Folders   {'enabled' if cfg.mirror_playlists else 'disabled'} (m3u8: {'on' if cfg.write_m3u8 else 'off'})")
    typer.echo(f"MusicBrainz      {'enabled' if cfg.enable_musicbrainz else 'disabled'}")
    typer.echo(f"Prefetch Depth   {cfg.prefetch_depth}")
    typer.echo(f"YouTube Cookies  {cfg.cookies_file or cfg.cookies_browser or 'none'}")
    typer.echo(f"JS Runtime       {runtimes}")


@app.command("sources")
def cmd_sources(
    probe: bool = typer.Option(False, "--probe", help="Actively probe all configured lossless mirrors"),
) -> None:
    """Inspect lossless mirror pool health and connected official accounts."""
    cache = default_cache_db()
    manifest_url = ""
    if NodeConfig.exists():
        try:
            manifest_url = NodeConfig.load().mirror_manifest_url
        except Exception:
            manifest_url = ""

    pool = MirrorPool(cache, manifest_url=manifest_url)
    try:
        rows = pool.probe_all() if probe else pool.get_status_snapshot()
    finally:
        pool.close()
        cache.close()

    typer.echo("Lossless Mirrors")
    typer.echo("──────────────────────────────────────────────────────────")
    for r in rows:
        lat = f"{r['latency_ms']} ms" if r["latency_ms"] > 0 else "-"
        typer.echo(f"{r['name']:<24} {r['provider']:<7} {r['status']:<10} {lat:>8}")

    accounts = ProviderCredentialStore().status_summary()
    typer.echo("")
    typer.echo("Optional Official Accounts (OS Keyring)")
    typer.echo("──────────────────────────────────────────────────────────")
    for prov, info in accounts.items():
        st = f"Connected ({info['label']})" if info["connected"] else "Not connected"
        typer.echo(f"{prov.title():<12} {st}")


@app.command("vault")
def cmd_vault(
    rescan: bool = typer.Option(False, "--rescan", help="Rescan the local FLAC vault and refresh SQLite index"),
) -> None:
    """Inspect or rescan the local FLAC vault."""
    cfg = NodeConfig.load()
    cache = default_cache_db()
    try:
        if rescan:
            root = Path(cfg.vault_dir).expanduser()
            root.mkdir(parents=True, exist_ok=True)
            index = LocalLibraryIndex.scan(root)
            rows = index.export_index_rows(root)
            cache.replace_vault_tracks(rows)
            typer.echo(f"Rescanned {len(rows)} tracks in {root}")
        stats = cache.vault_stats()
        size_mb = stats["total_bytes"] / (1024 * 1024)
        typer.echo(
            f"Vault: {stats['total_tracks']} tracks · "
            f"{stats['lossless_tracks']} FLAC · {stats['lossy_tracks']} M4A · "
            f"{size_mb:.1f} MB ({cfg.vault_dir})"
        )
    finally:
        cache.close()


@app.command("sidecar")
def cmd_sidecar(
    host: str = typer.Option("127.0.0.1", "--host", help="Bind interface (default 127.0.0.1)"),
    port: int = typer.Option(0, "--port", help="TCP port (0 = ephemeral)"),
    token: str | None = typer.Option(
        None, "--token", help="Explicit Bearer token (>= 16 chars) for Android Companion / Termux"
    ),
    allow_remote: bool = typer.Option(
        False, "--allow-remote", help="Allow binding to non-loopback interfaces (e.g. 0.0.0.0)"
    ),
    token_stdin: bool = typer.Option(
        False, "--token-stdin", help="Read per-launch Bearer token from stdin (TOKEN=<hex>)"
    ),
    emit_token: bool = typer.Option(
        False, "--emit-token", help="Include generated token in stdout JSON handshake"
    ),
) -> None:
    """Run the authenticated HTTP + SSE sidecar server for Melora desktop and Android apps."""
    asyncio.run(
        run_sidecar(
            host=host,
            port=port,
            token=token,
            token_stdin=token_stdin,
            emit_token=emit_token,
            allow_remote=allow_remote,
        )
    )


async def _run_headless(cfg: NodeConfig, watch: bool) -> list[str]:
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
    version: bool = typer.Option(False, "--version", "-V", help="Print melora-node version and exit"),
) -> None:
    """Run Melora Node v3.0 in headless CLI mode (use the Tauri desktop app for the graphical UI)."""
    if version:
        typer.echo(f"melora-node {__version__}")
        raise typer.Exit(code=0)

    if ctx.invoked_subcommand is not None:
        return

    cfg = NodeConfig.load()
    started = time.monotonic()
    lines: list[str] = []

    try:
        lines = asyncio.run(_run_headless(cfg, watch=watch))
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
