
"""CLI entrypoint for melora-node (init, key, default drain, --watch, --plain)."""

from __future__ import annotations

import asyncio
import socket
import time

import typer

from .api_client import WorkerClient
from .auth import Ed25519KeyStore, SessionVault
from .config import NodeConfig
from .engine.media import detect_js_runtimes, purge_all_staging
from .engine.runner import NodeRunner, RunEvent
from .tui.app import MeloraNodeApp

app = typer.Typer(
    name="melora-node",
    help="Melora v2.0 Manual Local Media Node (Zero-Trust Ed25519 + Textual TUI)",
    no_args_is_help=False,
)


@app.command("init")
def cmd_init(
    worker_url: str = typer.Option(..., prompt="Cloudflare Worker URL (https://... or http://127.0.0.1:8787)"),
    label: str = typer.Option(socket.gethostname(), prompt="Node label"),
) -> None:
    """Generate an Ed25519 keypair in your OS Keyring and print the public key for /server."""
    key_id, pub_b64 = Ed25519KeyStore.generate_and_store()
    cfg = NodeConfig(
        worker_url=worker_url.strip().rstrip("/"),
        key_id=key_id,
        hostname=label.strip() or socket.gethostname(),
    )
    cfg.save()

    runtimes = list(detect_js_runtimes().keys()) or ["none detected (install deno or node)"]
    typer.echo("")
    typer.echo("MELORA NODE · Initialized")
    typer.echo("──────────────────────────────────────────────────────────")
    typer.echo(f"Worker URL   {cfg.worker_url}")
    typer.echo(f"JS Runtime   {', '.join(runtimes)}")
    typer.echo("Private Key  Stored securely in OS Keyring")
    typer.echo("")
    typer.echo("Paste this line into Telegram -> /server -> Manage Public Keys -> Register Public Key:")
    typer.echo(f"{key_id} {pub_b64} {cfg.hostname}")
    typer.echo("")


@app.command("key")
def cmd_key() -> None:
    """Display the registered public key string for /server."""
    cfg = NodeConfig.load()
    pub_b64 = Ed25519KeyStore(cfg.key_id).public_key_b64()
    typer.echo(f"{cfg.key_id} {pub_b64} {cfg.hostname}")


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
    plain: bool = typer.Option(False, "--plain", help="Disable Textual TUI and stream monochrome logs"),
) -> None:
    """Start Melora Local Media Node (defaults to Drain & Exit mode with Textual TUI)."""
    if ctx.invoked_subcommand is not None:
        return

    cfg = NodeConfig.load()
    started = time.monotonic()
    lines: list[str] = []

    try:
        if plain:
            lines = asyncio.run(_run_plain(cfg, watch=watch))
        else:
            tui = MeloraNodeApp(cfg, watch_mode=watch)
            lines = tui.run() or []
    except KeyboardInterrupt:
        lines = ["Interrupted by user"]
    except typer.Exit:
        purge_all_staging()
        raise

    freed = purge_all_staging()
    elapsed = int(time.monotonic() - started)
    m, s = divmod(elapsed, 60)
    typer.echo("")
    typer.echo(f"MELORA NODE · Session Closed ({m}m {s:02d}s)")
    typer.echo("──────────────────────────────────────────────────────────")
    if lines:
        for line in lines:
            typer.echo(line)
    else:
        typer.echo("No jobs executed.")
    typer.echo(f"Cleanup   staging/ purged ({freed} B freed) · RAM secrets zeroed · Session revoked")


if __name__ == "__main__":
    app()
