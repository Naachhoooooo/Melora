<div align="center">

# ♫ Melora

**Split-plane Spotify-to-Telegram lossless music archiver, catalog vault, and playlist synchronizer.**

[![Version](https://img.shields.io/badge/version-v3.0.0-0F172A?style=flat-square)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-15803D?style=flat-square)](LICENSE)
[![Cloudflare Workers](https://img.shields.io/badge/Cloudflare%20Workers-Free%20Tier-F38020?style=flat-square&logo=cloudflare&logoColor=white)](worker/)
[![Melora Node](https://img.shields.io/badge/Melora%20Node-Windows%20%7C%20Linux%20%7C%20Android-1D4ED8?style=flat-square)](https://github.com/Naachhoooooo/melora/releases/latest)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-374151?style=flat-square)](node/)

<br />

[![Deploy to Cloudflare](https://deploy.workers.cloudflare.com/button)](https://deploy.workers.cloudflare.com/?url=https://github.com/Naachhoooooo/melora/tree/main/worker)

[Overview](#overview) · [Who Uses Melora](#built-for-archivists-hobbyists--power-users) · [Architecture](#architecture) · [Deploy Worker](#deployment-cloudflare-worker) · [Melora Node](#melora-node-desktop-android--cli) · [Commands](#telegram-bot-commands)

</div>

---

## Overview

Melora keeps your Spotify playlists mirrored inside Telegram Forum topics with exact track order, pinned showcase headers, high-resolution artwork, and lossless audio—without paying for a 24/7 VPS.

It splits responsibilities cleanly across a serverless **Control Plane** on Cloudflare Workers and an **Execution Plane** (**Melora Node**) you run only when adding or refreshing audio:

- **Control Plane (`worker/`)** — An always-on **Cloudflare Worker + D1** backend engineered for the **Cloudflare Workers Free Tier** with a 3-tier D1 daily quota circuit breaker. Handles Telegram webhooks, emoji-free inline menus, zero-decompression Exportify `.zip` inspection, serverless **Cloud Soft Rebuilds**, `/random` discovery weighted by native Telegram reactions, full-text catalog search, and Ed25519 session authentication.
- **Execution Engine (`node/`)** — A **Python 3.11+ Hybrid Lossless Engine & authenticated local sidecar** that resolves Spotify tracks across streaming catalogs (Songlink/Odesli + ISRC), downloads verified native `.flac` masters via zero-config lossless mirrors or optional official accounts (Tidal/Qobuz/Deezer stored in OS Keyring) with automatic YouTube Music fallback, saves tagged `.flac` masters locally, and encodes **16-bit / 44.1 kHz ALAC `.m4a`** (`<= 48 MB`) for Telegram delivery.
- **Melora Node Apps (`desktop/`)** — Native **Windows**, **Linux**, and **Android** apps built with **Tauri v2 + React + TypeScript + Tailwind CSS v4** that bundle the runtime, supervise the sidecar over an authenticated localhost HTTP + SSE bridge, verify Ed25519 sessions with 1-tap Telegram approval, and silently check for updates on launch.

---

## Built for Archivists, Hobbyists & Power Users

| Persona | How Melora Fits |
| --- | --- |
| **Music Archivists** | Preserves verified native `.flac` masters in a searchable local vault (`~/.melora/v3/vault`) with full ID3/Vorbis/MP4 tagging and artwork while mirroring a permanent, ordered Telegram `#backend` library. |
| **Audiophile Hobbyists** | Prioritizes lossless sources automatically (Vault → Official Tidal/Qobuz/Deezer accounts → Health-checked mirrors) and tracks library codec composition (`% ALAC · % AAC`), runtime, and average file size per playlist. |
| **Power Users & Self-Hosters** | Runs your always-on bot control plane on Cloudflare Workers Free Tier, auto-deploys schema migrations via Git, and connects desktop/mobile nodes over Ed25519-signed sessions with zero plain-text credentials stored on servers. |

---

## Architecture

```mermaid
flowchart LR
    TG["Telegram DM & Forum Supergroups"] <-->|Webhook / Bot API| W["Cloudflare Worker + D1<br/>Control Plane (worker/)"]
    W <-->|Ed25519 Signed HTTPS<br/>1-Tap Approval + RAM Vault| N["Melora Node v3.0<br/>Desktop / Android (desktop/) + Engine (node/)"]
    N -->|Hybrid Lossless Engine<br/>Vault / Official Accounts / Mirrors / YTM Fallback| M["Local Native FLAC Vault<br/>+ 16-bit ALAC M4A (<= 48 MB)"]
    N -->|sendAudio / sendMediaGroup / editMessageMedia| TG
```

For protocol specifications and zero-trust threat modeling, see **[ARCHITECTURE.md](ARCHITECTURE.md)** and **[SECURITY.md](SECURITY.md)**.

---

## Key Features

| Area | Capabilities |
| --- | --- |
| **Zero-Config Lossless Acquisition** | Automatic cross-platform ID resolution (Songlink + Deezer ISRC cached in SQLite), built-in health-checked lossless mirror pool with adaptive circuit breaker, optional HTTPS JSON manifest, and automatic fallback to YouTube Music (`ytmusicapi` + `yt-dlp`) |
| **Optional Official Accounts** | Sign in directly with **Tidal** (OAuth Device Code), **Qobuz**, or **Deezer**—credentials are stored strictly in your OS Keyring and prioritized automatically ahead of public mirrors |
| **Dual FLAC / ALAC Pipeline** | Saves verified, richly tagged **native `.flac`** masters locally while encoding **16-bit / 44.1 kHz ALAC `.m4a`** (`<= 48 MB`, stepping down to `320k–128k` AAC only when a long track exceeds Telegram Bot API upload limits) |
| **Cloud Soft Rebuild & Topic Rotation** | Republishes playlists in exact Spotify order directly from archived Backend audio in the cloud—refreshing topics in place under 47 hours or cleanly rotating topics and preserving your custom topic emoji at 47h+ |
| **Cross-Platform Melora Node** | Prebuilt installers for **Windows**, **Linux**, and **Android** with silent background release checks, manual in-app **Install Update** / **Download APK**, 4 uncluttered views (**Sync**, **Sources**, **Library**, **Settings**), and Light/Dark themes |
| **Zero-Trust Security** | Ed25519 private keys & streaming tokens live in OS Keyring; Telegram `BOT_TOKEN` & ephemeral session JWTs live strictly in RAM; localhost sidecar enforces per-launch 256-bit Bearer tokens |

---

## Repository Structure

```text
melora/
├── worker/                         # Cloudflare Workers + D1 control plane
│   ├── migrations/                 # D1 SQLite schema, FTS5, quota, headers, reactions, icons (0001–0011)
│   ├── src/                        # Signed /api/node/* routes, Ed25519 auth, grammY bot, workflows
│   └── test/                       # Vitest + Miniflare integration suite
├── node/                           # Python 3.11+ Hybrid Lossless Engine & authenticated sidecar
│   ├── src/melora_node/
│   │   ├── engine/
│   │   │   ├── lossless/           # CrossPlatformResolver, MirrorPool, OfficialAccountPool, FLAC verifier
│   │   │   └── ...                 # Dual FLAC/ALAC media pipeline, vault indexer, bundler, Telegram uploader
│   │   ├── sidecar.py              # Authenticated 127.0.0.1 HTTP + SSE sidecar + update checker
│   │   ├── cache.py                # Parameterized SQLite cache (resolved IDs, mirror health, vault index)
│   │   ├── auth.py                 # OS Keyring Ed25519 + provider credentials + RAM-only SessionVault
│   │   ├── config.py               # Clean v3 configuration (~/.melora/v3/config.json)
│   │   └── cli.py                  # Headless Typer CLI & sidecar launcher
│   └── tests/                      # Pytest unit & security suite
├── desktop/                        # Tauri v2 + React + TypeScript + Tailwind v4 app (Windows / Linux / Android)
│   ├── src/                        # Sync, Sources, Library, Settings, Onboarding views & NodeBridge
│   └── src-tauri/                  # Rust Tauri v2 host, sidecar supervisor, updater, tray icon
├── .github/workflows/              # CI (Worker + Desktop + Node) & multi-OS Tauri Release builds
├── ARCHITECTURE.md                 # Split-plane architecture & protocol specification
├── CHANGELOG.md                    # Semantic version history
├── CONTRIBUTING.md                 # Contribution & verification guidelines
└── SECURITY.md                     # Zero-trust security model & disclosure policy
```

---

## Deployment (Cloudflare Worker)

> **Prerequisites before deploying:**
> 1. Create a Telegram bot with [@BotFather](https://t.me/BotFather) to obtain `BOT_TOKEN`.
> 2. Get your numeric Telegram user ID (`OWNER_ID`) via [@userinfobot](https://t.me/userinfobot).
> 3. Generate three random 32+ character secrets (`TG_WEBHOOK_SECRET`, `JWT_SECRET`, `SETUP_SECRET`), e.g. with `openssl rand -hex 32`.

### Option 1 — One-Click Deploy to Cloudflare

[![Deploy to Cloudflare](https://deploy.workers.cloudflare.com/button)](https://deploy.workers.cloudflare.com/?url=https://github.com/Naachhoooooo/melora/tree/main/worker)

Cloudflare automatically clones `worker/`, creates a fresh `melora-db` D1 database, runs migrations, and prompts you for secrets.

#### Configuring Secrets Manually in Cloudflare Workers Settings

If you skip or want to rotate secrets later in the Cloudflare Dashboard:

1. Open **Cloudflare Dashboard → Compute (Workers & Pages) → melora → Settings → Variables and Secrets**.
2. Add each secret as an **Encrypted Secret** (click **+ Add → Secret**):

| Secret Name | Value |
| --- | --- |
| `BOT_TOKEN` | Telegram bot token from `@BotFather` |
| `OWNER_ID` | Your numeric Telegram user ID |
| `TG_WEBHOOK_SECRET` | Random 32+ character token for Telegram webhook verification |
| `JWT_SECRET` | Random 32+ character secret for signing Melora Node session JWTs |
| `SETUP_SECRET` | *(Optional)* One-time secret protecting `POST /setup` (set once if you use `/setup`; Cloudflare reuses saved secrets across all future builds) |

3. Save and deploy the updated secret bindings, then run the one-time webhook registration step below. (Cloudflare retains and reuses all saved secrets on subsequent Git deploys automatically.)

---

### Option 2 — Git-Connected Cloudflare Workers Builds (Auto-Deploy + D1 Migrations on Every Commit)

Connect your fork or repository directly to Cloudflare Workers Builds so every push to `main` typechecks, applies D1 schema migrations, and deploys automatically:

1. In **Cloudflare Dashboard → Compute (Workers & Pages) → Create → Import a repository**, select your GitHub repository (`Naachhoooooo/melora` or your fork).
2. Set the build configuration:

| Setting | Value |
| --- | --- |
| **Production branch** | `main` |
| **Root directory** | `worker` |
| **Build command** | `npm ci && npm run typecheck` |
| **Deploy command** | `npx wrangler d1 migrations apply melora-db --remote && npx wrangler deploy` |

3. Under **Settings → Bindings**, confirm your D1 database (`melora-db`) is bound to **`DB`** (create it once in **Storage & Databases → D1** if needed).
4. Add the encrypted secrets listed in Option 1 once under **Settings → Variables and Secrets** (`SETUP_SECRET` is optional after webhook setup). Cloudflare preserves and reuses them automatically on every future commit build.
5. Every subsequent commit to `main` automatically verifies TypeScript types, runs any new `worker/migrations/*.sql` files against `DB`, and deploys the Worker.

---

### Option 3 — Manual Wrangler CLI Deploy

```bash
cd worker
npm ci
npx wrangler d1 create melora-db        # Add database_id in wrangler.jsonc (or Cloudflare Dashboard)
npx wrangler secret put BOT_TOKEN
npx wrangler secret put OWNER_ID
npx wrangler secret put TG_WEBHOOK_SECRET
npx wrangler secret put JWT_SECRET
npx wrangler secret put SETUP_SECRET
npm run deploy:migrate
```

---

### One-Time Webhook & Supergroup Setup

After your Worker is live, register the Telegram webhook once:

```bash
curl -X POST "https://<your-worker>.workers.dev/setup" \
  -H "X-Setup-Secret: <YOUR_SETUP_SECRET>"
```

Then open your bot in Telegram DM:
1. Run `/start` to verify the Worker responds.
2. Create two Telegram **Forum Supergroups** (enable *Topics* in group settings, promote your bot as Admin with Topic & Message permissions):
   - **Backend Supergroup** — your archival audio catalog (`#backend`, `#ops-logs`, `#ingest`, `#dead-letter`)
   - **Frontend Supergroup** — your user-facing playlist showcase topics
3. Run `/config` in DM to link both supergroups and finish provisioning.
4. Send an [Exportify](https://exportify.net/) `.csv` or `.zip` export to your bot in DM to queue a sync.

---

## Melora Node (Desktop, Android & CLI)

Melora Node handles downloading, lossless verification, local `.flac` vault indexing, ALAC encoding, and Telegram media uploading—keeping your Cloudflare Worker completely free of heavy media workloads.

### Prebuilt Installers & Auto-Updates

Download the latest release from **[GitHub Releases](https://github.com/Naachhoooooo/melora/releases/latest)**:

- **Windows**: `Melora-Node-windows-x64-setup.exe` (bundles the standalone Python engine + LGPL `ffmpeg`)
- **Linux**: `Melora-Node-linux-x64.AppImage` (bundles Python engine + LGPL `ffmpeg`) or `Melora-Node-linux-x64.deb` (bundles Python engine and depends on `ffmpeg` via `apt`)
- **Android**: `Melora-Node-android-arm64.apk` (thin remote companion app—no local `ffmpeg` or Python required)

> **Silent Update Checks**: On launch, Melora Node quietly checks `github.com/Naachhoooooo/melora` for newer releases (configurable in **Settings → Updates**). When an update is available, click **Install Update** on desktop (or **Download APK** on Android).

### Local Prerequisites (CLI / Source Builds Only)

- **`ffmpeg`** installed and available on your system `PATH` (automatically bundled in Windows `.exe` and Linux `.AppImage`, and auto-installed via `apt` for `.deb`)
- **Python 3.11+** (only required when running the headless CLI or building from source)

### Pair Melora Node with Your Worker

1. Open **Melora Node** (Desktop or Android).
2. On first launch, paste your Worker URL (`https://<your-worker>.workers.dev`) and copy the generated `Ed25519` public key.
3. In Telegram DM, run `/server` → **Add Node Public Key** and paste the key.
4. Click **Connect** in Melora Node and tap **Approve Session** inside Telegram DM.
5. In **Sync**, process queued playlists (or click **Rebuild** / **Sync**) and monitor live progress in **Library** and Telegram `#ingest`.

### Build from Source & Headless CLI

```bash
# 1. Install the Python Execution Engine
cd node
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\Activate.ps1
pip install -e .

# 2. Run the Desktop App (Dev / Native)
cd ../desktop
npm ci
npm run dev                    # Browser preview on http://localhost:3000
npx @tauri-apps/cli@2 dev      # Native Tauri v2 desktop app with Python sidecar
npx @tauri-apps/cli@2 build    # Production Windows / Linux installer
```

#### Headless CLI Reference

```bash
melora-node init               # Pair Cloudflare Worker & generate Ed25519 key in OS Keyring
melora-node key                # Print Ed25519 public key line for Telegram /server
melora-node                    # Run headless sync (drain queue & exit)
melora-node --watch            # Stay connected & poll for incoming processes
melora-node sources --probe    # Probe lossless mirror pool & inspect connected accounts
melora-node vault --rescan     # Rescan local FLAC vault (~/.melora/v3/vault)
melora-node sidecar            # Start authenticated 127.0.0.1 HTTP + SSE sidecar
```

---

## Telegram Bot Commands

| Command | Scope | Description |
| --- | --- | --- |
| `/start` | DM | Open system overview (or bind supergroup via deep link) |
| `/config` | DM | Link and verify Frontend & Backend supergroups, topics, and Lobby Index |
| `/settings` | DM | Configure removal policy, Safety Fuse, Reorder Guard, rename check, rich metadata |
| `/filters` | DM | Manage Exportify filename ignore patterns |
| `/playlists` | DM | View catalog totals (tracks, runtime, size, avg, ALAC/AAC mix), edit icons, run **Cloud Soft Rebuild** or **Hard Rebuild** |
| `/random` | DM / Group | Play a random `#backend` track weighted by native Telegram reactions |
| `/server` | DM | Manage Ed25519 public keys, approve sessions, pause/resume/abort active Melora Node processes |
| `/status` | DM | View catalog totals, D1 daily quota usage, queue status, and Melora Node telemetry |
| `/find <query>` | DM / Group | Full-text search across indexed `#backend` tracks |

---

## Development & Testing

```bash
# Control Plane (Cloudflare Worker + Miniflare D1 Suite)
cd worker && npm ci && npm run typecheck && npm test

# Desktop UI (React + TypeScript + Vite)
cd desktop && npm ci && npm run typecheck && npm run build

# Execution Plane (Python Lossless Engine)
cd node && pip install -e ".[dev]" && python -m compileall -q src tests && pytest -v
```

---

## Contributing & Security

- Read **[CONTRIBUTING.md](CONTRIBUTING.md)** for branch guidelines and verification checks.
- Review **[SECURITY.md](SECURITY.md)** before reporting vulnerabilities or modifying signing/session flows.

## License

Licensed under the [MIT License](LICENSE).
