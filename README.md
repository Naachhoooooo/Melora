<div align="center">

# ♫ Melora

**Split-plane Spotify-to-Telegram music archiver and playlist synchronizer.**

[![Version](https://img.shields.io/badge/version-v2.1.0-0F172A?style=flat-square)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-15803D?style=flat-square)](LICENSE)
[![Cloudflare Workers](https://img.shields.io/badge/Cloudflare%20Workers-Free%20Tier-F38020?style=flat-square&logo=cloudflare&logoColor=white)](worker/)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-1D4ED8?style=flat-square&logo=python&logoColor=white)](node/)
[![Desktop](https://img.shields.io/badge/Desktop-Windows%20%7C%20macOS%20%7C%20Linux-475569?style=flat-square)](../../releases)

<br />

[![Deploy to Cloudflare](https://deploy.workers.cloudflare.com/button)](https://deploy.workers.cloudflare.com/?url=https://github.com/YOUR_USERNAME/melora/tree/main/worker)

[Architecture](ARCHITECTURE.md) · [Deploy Worker](#deployment-cloudflare-worker) · [Desktop App & CLI](#melora-node-desktop-app--cli) · [Bot Commands](#telegram-bot-commands) · [Security](SECURITY.md)

</div>

---

## Overview

Melora keeps your Spotify playlists mirrored inside Telegram Forum topics with exact track order, high-resolution artwork, and clean metadata—without paying for a 24/7 VPS.

It splits responsibilities cleanly across two planes:

- **Control Plane (`worker/`)** — An always-on **Cloudflare Worker + D1** backend that stays comfortably inside the **Cloudflare Workers Free Tier**. It handles Telegram webhooks, inline menus, zero-decompression Exportify `.zip` inspection, catalog search, and Ed25519 session authentication.
- **Execution Plane (`node/`)** — A standalone **Python 3.12+ Tkinter desktop application** (and headless `--cli` mode) you launch only when syncing. It runs local library scanning, multi-tier track matching, audio packaging, and rate-limited Telegram uploads.

```mermaid
flowchart LR
    TG["Telegram DM & Forum Supergroups"] <-->|Webhook / Bot API| W["Cloudflare Worker + D1<br/>Control Plane (worker/)"]
    W <-->|Ed25519 Signed HTTPS<br/>1-Tap Approval + RAM Vault| N["Melora Node Desktop App / CLI<br/>Execution Plane (node/)"]
    N -->|Priority-0 Local / YTMusic + yt-dlp| M["M4A / 16-bit ALAC + 320px Cover"]
    N -->|sendAudio / sendMediaGroup| TG
```

For deep design details, signing specs, and module diagrams, see **[ARCHITECTURE.md](ARCHITECTURE.md)**.

---

## Key Features

| Area | Capabilities |
| --- | --- |
| **Serverless Control Plane** | Cloudflare Workers Free Tier + D1 SQLite (FTS5 track search, zero-decompression Exportify ZIP central-directory reader, batched queries, daily cleanup cron) |
| **Zero-Trust Security** | Ed25519 private keys stored strictly in OS Keyring, per-request replay nonces, 1-tap Telegram approval, and a RAM-only `SessionVault` zeroed on disconnect |
| **Desktop App & Headless CLI** | Zero-extra-dependency standard-library `tkinter` + `ttk` desktop product packaged for Windows, macOS, and Linux, plus full `--cli` streaming mode |
| **Priority-0 Local Archive** | Parallel local FLAC/WAV/ALAC/M4A library scanner that packages lossless masters as 16-bit ALAC and optionally mirrors downloads in `flat`, `playlist`, `artist`, or `artist_album` layouts |
| **3-Tier Audio Matching** | Tier 1 exact ISRC (`±5s`) → Tier 2 normalized title/artist fuzzy match → optional Tier 2.5 MusicBrainz ISRC lookup → Tier 3 `#dead-letter` manual URL override |
| **Exact Playlist Fidelity** | 10-track Telegram audio bundles, prefix-preserving tail updates, Safety Fuse + Reorder Guard confirmations, and **Zero-Downtime Topic Rotation** around Telegram's 48-hour delete limit |

---

## Repository Structure

```text
melora/
├── worker/                         # Cloudflare Workers + D1 control plane
│   ├── migrations/                 # D1 SQLite schema & FTS5 migrations (0001–0006)
│   ├── src/
│   │   ├── api/node.ts             # Signed /api/node/* endpoints
│   │   ├── auth/ed25519.ts         # Ed25519 + nonce replay verification
│   │   ├── bot/                    # grammY commands, inline UI, ZIP ingest
│   │   ├── db/queries.ts           # Parameterized D1 queries
│   │   └── utils/zip.ts            # Zero-decompression ZIP central-directory parser
│   ├── test/                       # Vitest + Miniflare integration suite
│   ├── wrangler.jsonc              # Worker deployment config
│   └── wrangler.example.jsonc      # Clean template for new forks
├── node/                           # Python 3.12+ Desktop App & CLI execution plane
│   ├── src/melora_node/
│   │   ├── gui/                    # Tkinter + ttk desktop app, dialogs, thread-safe bridge
│   │   ├── engine/                 # Modular engine (runner, job_handlers, sync_pipeline, models, local_lib, matcher, media, bundler, tg_upload)
│   │   ├── api_client.py           # Signed HTTP/2 Worker client & /health probe
│   │   ├── auth.py                 # OS Keyring Ed25519 + RAM-only SessionVault
│   │   └── cli.py                  # Typer CLI & desktop launcher
│   ├── packaging/                  # Cross-platform PyInstaller spec & entrypoint
│   └── tests/                      # Headless pytest suite
├── .github/workflows/              # CI (Worker + Node) & multi-OS GitHub Releases
├── ARCHITECTURE.md                 # Split-plane architecture & protocol specification
├── CHANGELOG.md                    # Semantic version history
├── CONTRIBUTING.md                 # Contribution & verification guidelines
└── SECURITY.md                     # Zero-trust security model & disclosure policy
```

---

## Deployment (Cloudflare Worker)

> **Before deploying**: Create a Telegram bot with [@BotFather](https://t.me/BotFather) to get your `BOT_TOKEN`, and get your numeric Telegram user ID (`OWNER_ID`) via [@userinfobot](https://t.me/userinfobot).

### Option 1 — One-Click Deploy to Cloudflare (Recommended)

Click the button below to clone `worker/`, provision your D1 database, enter your Worker secrets in the Cloudflare Dashboard, and enable automatic Git deployments:

[![Deploy to Cloudflare](https://deploy.workers.cloudflare.com/button)](https://deploy.workers.cloudflare.com/?url=https://github.com/YOUR_USERNAME/melora/tree/main/worker)

> **Fork maintainers**: Replace `YOUR_USERNAME/melora` in the button URL above with your GitHub repository path.

### Option 2 — GitHub Auto-Deploy via Cloudflare Workers Builds

If you prefer connecting your own fork manually in the Cloudflare Dashboard:

1. Fork this repository and copy `worker/wrangler.example.jsonc` to `worker/wrangler.jsonc` (set your D1 `database_id`).
2. In **Cloudflare Dashboard → Workers & Pages → Create → Import a repository**:
   - **Root directory**: `worker`
   - **Build command**: `npm ci`
   - **Deploy command**: `npm run deploy:migrate` *(applies pending D1 migrations idempotently, then deploys)*
3. Add the required secrets in **Worker Settings → Variables and Secrets** (never commit secrets to `wrangler.jsonc`):

| Variable / Secret | Required | Description |
| --- | --- | --- |
| `BOT_TOKEN` | Yes | Telegram bot token from `@BotFather` |
| `OWNER_ID` | Yes | Your numeric Telegram user ID (strict single-owner gate) |
| `TG_WEBHOOK_SECRET` | Yes | Random URL-safe string (`openssl rand -hex 24`) |
| `JWT_SECRET` | Yes | Random 32+ byte secret (`openssl rand -hex 32`) |
| `SETUP_SECRET` | Recommended | Protects the one-time `POST /setup` webhook registration route |
| `BOT_INFO` | Optional (`vars`) | Cached JSON `result` from Telegram `getMe` to avoid cold-start lookups |

### Option 3 — Manual Wrangler CLI Deploy

```bash
cd worker
npm ci
npx wrangler d1 create melora-db        # Paste returned database_id into wrangler.jsonc
npx wrangler secret put BOT_TOKEN
npx wrangler secret put OWNER_ID
npx wrangler secret put TG_WEBHOOK_SECRET
npx wrangler secret put JWT_SECRET
npx wrangler secret put SETUP_SECRET
npm run deploy:migrate
```

### Register the Telegram Webhook

Once deployed, call `POST /setup` once to register the webhook, bot commands, and default supergroup administrator rights:

```bash
curl -X POST "https://<your-worker>.workers.dev/setup" \
  -H "X-Setup-Secret: <YOUR_SETUP_SECRET>"
```

Verify health at any time:

```bash
curl "https://<your-worker>.workers.dev/health"
# {"ok":true}
```

---

## Melora Node (Desktop App & CLI)

### Prerequisites

- **`ffmpeg`** installed and available on your system `PATH`
- **Deno** (recommended) or **Node.js** on `PATH` for `yt-dlp` YouTube JS extraction

### Option A — Download Standalone Desktop App

Download the latest release for **Windows (`x64`)**, **macOS (`arm64`)**, or **Linux (`x64`)** from **[GitHub Releases](../../releases)** and verify the archive against `SHA256SUMS.txt`.

### Option B — Install from Source (Python 3.12+)

```bash
cd node
python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows (PowerShell):
.venv\Scripts\Activate.ps1

pip install -e .
melora-node
```

> **Linux users**: Ensure your Python installation includes Tk (`sudo apt install python3-tk` on Debian/Ubuntu) to launch the desktop UI, or use `melora-node --cli` on headless servers.

### First-Run Pairing

1. Launch **Melora Node** (`melora-node`) and click **Pair Worker & Generate Key**.
2. Enter your Cloudflare Worker URL (`https://<your-worker>.workers.dev`) and click **Test `/health`**.
3. Click **Generate Ed25519 Key & Save** — the private key is saved in your OS Keyring and non-secret settings go to `~/.melora/config.json`.
4. Copy the generated public key line and register it in Telegram DM:
   **`/server` → Manage Public Keys → Register Public Key**.
5. Click **Connect** and tap **`[ Approve ]`** in Telegram DM to unlock the RAM-only session vault.

---

## Telegram Setup & Daily Workflow

1. Create two Telegram supergroups with **Topics** enabled:
   - **Frontend Group**: Holds one clean Forum topic per Spotify playlist.
   - **Backend Group**: Holds `#ingest`, `#backend`, `#changelog`, and `#dead-letter` topics.
2. Open Telegram DM with your bot and run **`/config`** to link both supergroups and auto-create the Backend topics.
   > **Important**: Keep Telegram's **"Remain Anonymous"** admin toggle **disabled** on your profile in both supergroups so Telegram forwards your real `OWNER_ID`.
3. Export your Spotify playlists using [Exportify](https://exportify.net/) (`.zip` or single `.csv`, `<= 19 MB`).
4. Send the export file to the bot (or directly into `#ingest`) and select which playlists to queue.
5. Open **Melora Node**, click **Connect**, tap **Approve** in Telegram, and monitor live download/upload progress until the queue drains cleanly.

---

## Telegram Bot Commands

| Command | Scope | Description |
| --- | --- | --- |
| `/start` | DM | Open system overview (or bind supergroup via deep link) |
| `/config` | DM | Link and verify Frontend & Backend supergroups and topics |
| `/settings` | DM | Configure removal policy, Safety Fuse, Reorder Guard, rename check, changelog output |
| `/filters` | DM | Manage Exportify filename ignore patterns |
| `/playlists` | DM | Inspect synced playlists, sizes, rename topics, trigger soft/hard rebuilds |
| `/server` | DM | Manage Ed25519 public keys, approve sessions, pause/resume/abort/shutdown active node |
| `/status` | DM | View catalog totals, queue status, and connected node telemetry |
| `/find <query>` | DM / Group | Full-text search across indexed `#backend` tracks |
| `/cancel` | DM | Cancel an active text input prompt |

---

## CLI & Configuration Reference

```bash
melora-node                       # Launch Tkinter desktop app (default)
melora-node gui --watch           # Launch desktop app with Watch Mode enabled
melora-node --cli                 # Headless CLI (Drain & Exit)
melora-node --cli --watch         # Headless CLI (stay connected & poll for jobs)
melora-node init                  # Interactive CLI Worker pairing + Ed25519 keygen
melora-node key                   # Print Ed25519 public key registration string
melora-node --version             # Show installed version
```

Configure non-secret node preferences (`~/.melora/config.json`) via the desktop **Settings** dialog or CLI:

```bash
melora-node config \
  --cookies-file ~/cookies.txt \
  --library-dir ~/Music \
  --library-layout artist_album \
  --prefetch-depth 3 \
  --musicbrainz
```

| Flag | Values | Description |
| --- | --- | --- |
| `--cookies-file` | Path | Netscape `cookies.txt` for YouTube Music sign-in challenges |
| `--cookies-browser` | `chrome`, `firefox`, `edge`, `brave`, `safari` | Read cookies directly from a local browser profile |
| `--clear-cookies` | Flag | Remove stored cookie configuration |
| `--library-dir` | Directory | Priority-0 local music folder (scanned in parallel before YouTube) |
| `--library-layout` | `flat`, `playlist`, `artist`, `artist_album` | Folder structure when mirroring archived audio locally |
| `--prefetch-depth` | `1`–`4` (default `2`) | Concurrent tracks matched & prepared ahead of Telegram upload |
| `--musicbrainz` / `--no-musicbrainz` | Toggle | Enable Tier 2.5 MusicBrainz ISRC alias fallback |

---

## Development, Testing & Releases

```bash
# Control Plane (Cloudflare Worker)
cd worker
npm ci
npm run typecheck
npm test

# Execution Plane (Python Local Media Node)
cd ../node
pip install -e ".[dev]"
python -m compileall -q src
pytest -v
```

### Publishing a Desktop Release

Pushing a version tag triggers `.github/workflows/release.yml`, which compiles standalone **Windows, macOS, and Linux** PyInstaller bundles and publishes them with `SHA256SUMS.txt` to GitHub Releases:

```bash
git tag v2.1.0
git push origin v2.1.0
```

---

## Security & Contributing

- **Security**: Review [SECURITY.md](SECURITY.md) for the zero-trust credential model and private vulnerability reporting instructions.
- **Contributing**: See [CONTRIBUTING.md](CONTRIBUTING.md) for split-plane invariants and PR verification steps.
- **Changelog**: Track all releases in [CHANGELOG.md](CHANGELOG.md).

## License

Licensed under the [MIT License](LICENSE).
