<div align="center">

# Melora

**Split-plane Spotify-to-Telegram music archiver and playlist synchronizer.**

[![Version](https://img.shields.io/badge/version-v2.3.2-0F172A?style=flat-square)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-15803D?style=flat-square)](LICENSE)
[![Cloudflare Workers](https://img.shields.io/badge/Cloudflare%20Workers-Free%20Tier-F38020?style=flat-square&logo=cloudflare&logoColor=white)](worker/)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-1D4ED8?style=flat-square&logo=python&logoColor=white)](node/)
[![Desktop](https://img.shields.io/badge/Desktop-Windows%20%7C%20Linux-475569?style=flat-square)](../../releases)

<br />

[![Deploy to Cloudflare](https://deploy.workers.cloudflare.com/button)](https://deploy.workers.cloudflare.com/?url=https://github.com/YOUR_USERNAME/melora/tree/main/worker)

[Architecture](ARCHITECTURE.md) · [Deploy Worker](#deployment-cloudflare-worker) · [Desktop App & CLI](#melora-node-desktop-app--cli) · [Auto-Updater](#auto-updater--shipping-releases) · [Bot Commands](#telegram-bot-commands) · [Security](SECURITY.md)

</div>

---

## Overview

Melora keeps your Spotify playlists mirrored inside Telegram Forum topics with exact track order, pinned showcase headers, high-resolution artwork, and clean metadata—without paying for a 24/7 VPS.

It splits responsibilities cleanly across two planes:

- **Control Plane (`worker/`)** — An always-on **Cloudflare Worker + D1** backend engineered for the **Cloudflare Workers Free Tier** with a 3-tier D1 daily quota circuit breaker. It handles Telegram webhooks, emoji-free Swiss-minimal inline menus, zero-decompression Exportify `.zip` inspection, serverless Cloud Soft Rebuilds, `/random` discovery powered by native Telegram reactions, catalog search, and Ed25519 session authentication.
- **Execution Plane (`node/`)** — A standalone **Python 3.12+ Tkinter desktop application** (and headless `--cli` mode) with a **SHA-256 verified GitHub Releases auto-updater**. Launch it only when syncing to run parallel local library scanning, quality auto-upgrades, multi-tier track matching, audio packaging, and rate-limited Telegram uploads.

```mermaid
flowchart LR
    TG["Telegram DM & Forum Supergroups"] <-->|Webhook / Bot API| W["Cloudflare Worker + D1<br/>Control Plane (worker/)"]
    W <-->|Ed25519 Signed HTTPS<br/>1-Tap Approval + RAM Vault| N["Melora Node Desktop App / CLI<br/>Execution Plane (node/)"]
    N -->|Priority-0 Local / Plugins / YTMusic + yt-dlp| M["M4A / 16-bit ALAC + HD Cover + Rich Tags"]
    N -->|sendAudio / sendMediaGroup / editMessageMedia| TG
    N -.->|SHA-256 Verified Releases| GH["GitHub Releases"]
```

For deep design details, signing specs, and module diagrams, see **[ARCHITECTURE.md](ARCHITECTURE.md)**.

---

## Key Features

| Area | Capabilities |
| --- | --- |
| **Serverless Control Plane** | Cloudflare Workers Free Tier + D1 SQLite (FTS5 track search, zero-decompression Exportify ZIP central-directory reader, 3-tier D1 quota circuit breaker, serverless Cloud Soft Rebuild Workflow, daily cleanup cron) |
| **Zero-Trust Security** | Ed25519 private keys stored strictly in OS Keyring, per-request replay nonces, 1-tap Telegram approval, SSRF-checked direct URL overrides, and a RAM-only `SessionVault` zeroed on disconnect |
| **Desktop App & Auto-Updater** | Zero-extra-dependency standard-library `tkinter` + `ttk` desktop product packaged for Windows and Linux with HiDPI auto-fitting dialogs, in-app Ed25519 key rotation, Plugins folder UI, headless `--cli` mode, and startup GitHub Releases update checking with strict `SHA256SUMS.txt` verification |
| **Persistent Local Cache & Watch Folder** | Cross-run local cache (`~/.melora/cache` by default) storing deduplicated canonical audio in `.cache/`, ordered hardlinked `<Playlist Name>/` folders, a unified root `melora.json` manifest, an optional read-only Priority-0 **Lossless Watch Folder**, and automatic replacement whenever higher-quality audio is found |
| **Audiophile Packaging & External Providers** | High-fidelity `.m4a` packaging up to **48 MB** (`< 50 MB` Telegram `sendAudio` bot upload limit): preserves full-length **16-bit ALAC** (up to ~7.5 min / 48 MB) with adaptive `320k -> 128k` AAC fallback; Priority-0 local/watch folders → shell-safe **Custom External CLI Provider** (`shell=False`) & `~/.melora/plugins/*.py` → Tier 1 ISRC → Tier 2 YTMusic → Tier 2.5 MusicBrainz → Tier 2.8 `yt-dlp` YouTube search & download-time fallback → Tier 3 `#dead-letter` override |
| **Exact Playlist Fidelity** | 10-track Telegram audio bundles, surgical in-place `editMessageMedia` swaps (<=10 tracks), pinned Message #1 playlist header cards, Frontend Lobby index, Safety Fuse + Reorder Guard, and Zero-Downtime Topic Rotation |
| **Discovery & Minimal UI** | Emoji-free minimal UI across every button, header, menu, and desktop screen, paired with `/random` discovery weighted by native Telegram message reactions |

---

## Repository Structure

```text
melora/
├── worker/                         # Cloudflare Workers + D1 control plane
│   ├── migrations/                 # D1 SQLite schema, FTS5, quota, headers, reactions, & custom icons (0001–0011)
│   ├── src/
│   │   ├── api/node.ts             # Signed /api/node/* endpoints
│   │   ├── auth/ed25519.ts         # Ed25519 + nonce replay verification
│   │   ├── bot/                    # grammY commands (/random, /find, /playlists, etc.), headers, topics, ingest
│   │   ├── db/                     # Parameterized D1 queries, cold-start schema self-healing, & quota circuit breaker
│   │   ├── workflows/              # Serverless Cloud Soft Rebuild Workflow
│   │   └── utils/zip.ts            # Zero-decompression ZIP central-directory parser
│   ├── test/                       # Vitest + Miniflare integration suite
│   ├── wrangler.jsonc              # Worker deployment config
│   └── wrangler.example.jsonc      # Clean template for new forks
├── node/                           # Python 3.12+ Desktop App & CLI execution plane
│   ├── src/melora_node/
│   │   ├── gui/                    # Tkinter + ttk desktop app, settings/update dialogs, thread-safe bridge
│   │   ├── engine/                 # Modular engine (runner, job_handlers, sync_pipeline, models, local_lib, matcher, media, bundler, tg_upload, topics, providers/)
│   │   ├── updater.py              # Verified GitHub Releases auto-updater (SemVer + SHA-256 + safe swap)
│   │   ├── api_client.py           # Signed HTTP/2 Worker client, quota error handling, & /health probe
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

1. Fork this repository and copy `worker/wrangler.example.jsonc` to `worker/wrangler.jsonc` (set your D1 `database_id`).
2. In **Cloudflare Dashboard → Workers & Pages → Create → Import a repository**:
   - **Root directory**: `worker`
   - **Build command**: `npm ci`
   - **Deploy command**: `npm run deploy:migrate` *(applies pending D1 migrations `0001`–`0011` idempotently before deploying; even if left on default `npx wrangler deploy`, the Worker automatically self-heals missing additive v2.2+ columns/tables on cold start)*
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

Once deployed, call `POST /setup` once to register the webhook (including `message_reaction` updates), bot commands, and default supergroup administrator rights:

```bash
curl -X POST "https://<your-worker>.workers.dev/setup" \
  -H "X-Setup-Secret: <YOUR_SETUP_SECRET>"
```

Verify health at any time:

```bash
curl "https://<your-worker>.workers.dev/health"
# {"ok":true,"service":"melora-worker"}
```

---

## Melora Node (Desktop App & CLI)

### Prerequisites

- **`ffmpeg`** installed and available on your system `PATH`
- **Deno** (recommended) or **Node.js** on `PATH` for `yt-dlp` YouTube JS extraction

### Option A — Download Standalone Desktop App

Download the latest release for **Windows (`x64`)** or **Linux (`x64`)** from **[GitHub Releases](../../releases)** and verify the archive against `SHA256SUMS.txt`.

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

## Auto-Updater & Shipping Releases

### Enabling Automatic Release Checks

Configure your GitHub repository once in **Settings → Updates Repo** or via CLI:

```bash
melora-node config --github-repo YOUR_USERNAME/melora --auto-update
```

On startup (or whenever you click **Updates** or run `melora-node update`), Melora Node:

1. Queries `https://api.github.com/repos/<owner>/<repo>/releases/latest` over HTTPS and compares SemVer versions.
2. Prompts you with the new version and release notes before downloading anything.
3. Downloads `SHA256SUMS.txt` and the matching OS archive (`windows-x64.zip` or `linux-x64.tar.gz`), verifying an exact SHA-256 match and blocking path traversal/symlinks during extraction.
4. For standalone PyInstaller binaries, schedules a clean post-exit swap and relaunch; for Python source installs, prints the exact `git pull && pip install -e ./node` command.

### Building & Publishing a Release

Push a SemVer git tag (or trigger **Actions → Release Melora Node Desktop → Run workflow** in GitHub):

```bash
git tag v2.3.2
git push origin v2.3.2
```

`.github/workflows/release.yml` automatically builds standalone PyInstaller bundles for Windows (`x64`) and Linux (`x64`) with pip caching and fast multithreaded archiving, generates `SHA256SUMS.txt`, and publishes `Melora Node <tag>` to GitHub Releases.

To build locally on your own machine:

```bash
cd node
pip install -e ".[packaging]"
pyinstaller --clean --noconfirm packaging/melora_node.spec
# Output: node/dist/MeloraNode/
```

---

## Telegram Setup & Daily Workflow

1. Create two Telegram supergroups with **Topics** enabled:
   - **Frontend Group**: Holds one clean Forum topic per Spotify playlist (plus a pinned Lobby Index in General).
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
| `/config` | DM | Link and verify Frontend & Backend supergroups, topics, and Lobby Index |
| `/settings` | DM | Configure removal policy, Safety Fuse, Reorder Guard, rename check, rich metadata, changelog output |
| `/filters` | DM | Manage Exportify filename ignore patterns |
| `/playlists` | DM | Inspect synced playlists, sizes, descriptions, rename topics, trigger Cloud Soft Rebuild or Local Hard Rebuild |
| `/random` | DM / Group | Play a random `#backend` track weighted by your native Telegram message reactions |
| `/server` | DM | Manage Ed25519 public keys, approve sessions, pause/resume/abort/shutdown active node |
| `/status` | DM | View catalog totals, D1 daily quota usage, queue status, and connected node telemetry |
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
melora-node update --check        # Check GitHub Releases without installing
melora-node update                # Prompt, verify SHA-256, and install latest release
melora-node --version             # Show installed version
```

Configure non-secret node preferences (`~/.melora/config.json`) via the desktop **Settings** dialog or CLI:

```bash
melora-node config \
  --cookies-file ~/cookies.txt \
  --library-dir ~/Music \
  --library-layout vault \
  --auto-upgrade \
  --sync-playlists \
  --prefetch-depth 3 \
  --github-repo YOUR_USERNAME/melora \
  --auto-update
```

| Flag | Values | Description |
| --- | --- | --- |
| `--cookies-file` | Path | Netscape `cookies.txt` for YouTube Music sign-in challenges (validated on save) |
| `--cookies-browser` | `chrome`, `firefox`, `edge`, `brave`, `safari` | Read cookies directly from a local browser profile |
| `--clear-cookies` | Flag | Remove stored cookie configuration |
| `--library-dir` | Directory | Persistent local cache root (defaults to `~/.melora/cache`, scanned at Priority 0 before YouTube) |
| `--watch-dir` | Directory | Optional read-only lossless watch folder scanned at Priority 0 alongside your local cache (pass `""` to clear) |
| `--library-layout` | `playlist`, `flat`, `artist`, `artist_album`, `vault` | Cache folder structure (`playlist` default; stores canonical audio in `.cache/` + hardlinked playlist folders) |
| `--auto-upgrade` / `--no-auto-upgrade` | Toggle | Auto-replace cached local & `#backend` tracks whenever higher-quality audio is found (enabled by default) |
| `--sync-playlists` / `--no-sync-playlists` | Toggle | Maintain ordered hardlinked `<Playlist Name>/` folders + root `melora.json` manifest (enabled by default) |
| `--m3u8` / `--no-m3u8` | Toggle | Generate portable `.m3u8` files alongside local playlist folders |
| `--provider-cmd` | Command template | Optional shell-safe (`shell=False`) external CLI audio provider supporting `{spotify_url}`, `{uri}`, `{track_id}`, `{isrc}`, `{title}`, `{artist}`, `{album}`, `{out_dir}` (pass `""` to clear) |
| `--provider-timeout` | `30`–`600` (default `120`) | Per-track timeout in seconds for the external CLI audio provider |
| `--prefetch-depth` | `1`–`4` (default `2`) | Concurrent tracks matched & prepared ahead of Telegram upload |
| `--musicbrainz` / `--no-musicbrainz` | Toggle | Enable Tier 2.5 MusicBrainz ISRC alias fallback |
| `--github-repo` | `owner/repo` | GitHub repository used for verified release update checks |
| `--auto-update` / `--no-auto-update` | Toggle | Check GitHub Releases on startup and prompt before installing |

---

## Development & Testing

```bash
# Control Plane (Cloudflare Worker)
cd worker
npm ci
npm run db:migrate:local
npm run typecheck
npm test

# Execution Plane (Python Local Media Node)
cd ../node
pip install -e ".[dev]"
python -m compileall -q src
pytest -v
```

---

## Security & Contributing

- **Security**: Review [SECURITY.md](SECURITY.md) for the zero-trust credential model and private vulnerability reporting instructions.
- **Contributing**: See [CONTRIBUTING.md](CONTRIBUTING.md) for split-plane invariants and PR verification steps.
- **Changelog**: Track all releases in [CHANGELOG.md](CHANGELOG.md).

## License

Licensed under the [MIT License](LICENSE).
