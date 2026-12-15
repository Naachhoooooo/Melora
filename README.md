<div align="center">

# Melora

**Split-plane Spotify-to-Telegram lossless music archiver and playlist synchronizer.**

[![Version](https://img.shields.io/badge/version-v3.0.0-0F172A?style=flat-square)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-15803D?style=flat-square)](LICENSE)
[![Cloudflare Workers](https://img.shields.io/badge/Cloudflare%20Workers-Free%20Tier-F38020?style=flat-square&logo=cloudflare&logoColor=white)](worker/)
[![Desktop](https://img.shields.io/badge/Desktop-Tauri%20v2%20%7C%20React-1D4ED8?style=flat-square)](desktop/)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-374151?style=flat-square)](node/)

<br />

[![Deploy to Cloudflare](https://deploy.workers.cloudflare.com/button)](https://deploy.workers.cloudflare.com/?url=https://github.com/YOUR_USERNAME/melora/tree/main/worker)

[Architecture](ARCHITECTURE.md) · [Deploy Worker](#deployment-cloudflare-worker) · [Desktop App & Sidecar](#melora-node-v30-desktop-app--cli) · [Bot Commands](#telegram-bot-commands) · [Security](SECURITY.md)

</div>

---

## Overview

Melora keeps your Spotify playlists mirrored inside Telegram Forum topics with exact track order, pinned showcase headers, high-resolution artwork, and lossless audio—without paying for a 24/7 VPS.

It splits responsibilities cleanly across three modular packages:

- **Control Plane (`worker/`)** — An always-on **Cloudflare Worker + D1** backend engineered for the **Cloudflare Workers Free Tier** with a 3-tier D1 daily quota circuit breaker. Handles Telegram webhooks, emoji-free minimal inline menus, zero-decompression Exportify `.zip` inspection, serverless Cloud Soft Rebuilds, `/random` discovery powered by native Telegram reactions, catalog search, and Ed25519 session authentication.
- **Execution Engine (`node/`)** — A **Python 3.11+ Hybrid Lossless Engine & authenticated local sidecar** that resolves Spotify tracks across streaming catalogs (Songlink/Odesli + ISRC), downloads verified native `.flac` masters automatically via zero-config lossless mirrors or optional official accounts (Tidal/Qobuz/Deezer stored in OS Keyring) with automatic YouTube Music fallback, saves tagged `.flac` masters locally, and encodes **16-bit / 44.1 kHz ALAC `.m4a`** (`<= 48 MB`) for Telegram delivery.
- **Desktop App (`desktop/`)** — A clean, minimal **Tauri v2 + React + TypeScript + Tailwind CSS v4** desktop application supervising the Python sidecar over an authenticated localhost HTTP + SSE bridge with Light/Dark themes and system tray support.

```mermaid
flowchart LR
    TG["Telegram DM & Forum Supergroups"] <-->|Webhook / Bot API| W["Cloudflare Worker + D1<br/>Control Plane (worker/)"]
    W <-->|Ed25519 Signed HTTPS<br/>1-Tap Approval + RAM Vault| N["Melora Node v3.0<br/>Tauri v2 UI (desktop/) + Python Sidecar (node/)"]
    N -->|Hybrid Lossless Engine<br/>Vault / Official Accounts / Mirrors / YTM Fallback| M["Local Native FLAC Vault<br/>+ 16-bit ALAC M4A (<= 48 MB)"]
    N -->|sendAudio / sendMediaGroup / editMessageMedia| TG
```

For protocol specifications and security details, see **[ARCHITECTURE.md](ARCHITECTURE.md)** and **[SECURITY.md](SECURITY.md)**.

---

## Key Features

| Area | Capabilities |
| --- | --- |
| **Zero-Config Lossless Acquisition** | Automatic cross-platform ID resolution (Songlink + Deezer ISRC cached in SQLite), built-in health-checked lossless mirror pool with adaptive circuit breaker, optional HTTPS JSON manifest, and automatic fallback to YouTube Music (`ytmusicapi` + `yt-dlp`) |
| **Optional Official Accounts** | Sign in directly with **Tidal** (OAuth Device Code), **Qobuz**, or **Deezer**—credentials are stored strictly in your OS Keyring and prioritized automatically ahead of public mirrors |
| **Dual FLAC / ALAC Pipeline** | Saves verified, richly tagged **native `.flac`** masters in your local vault (`~/.melora/v3/vault`) while encoding **16-bit / 44.1 kHz ALAC `.m4a`** (`<= 48 MB`, stepping down to `320k–128k` AAC only for extra-long tracks) for Telegram `#backend` and Frontend playback |
| **Minimal Tauri v2 Desktop App** | Native cross-platform shell with 4 uncluttered views (**Sync**, **Sources**, **Library**, **Settings**), Light/Dark Swiss-minimal styling, live SSE progress, collapsible activity drawer, searchable FLAC vault explorer, and system tray support |
| **Serverless Control Plane** | Cloudflare Workers Free Tier + D1 SQLite (FTS5 search, zero-decompression Exportify ZIP central-directory reader, 3-tier D1 quota circuit breaker, serverless Cloud Soft Rebuild Workflow, automatic cold-start schema self-healing) |
| **Zero-Trust Security** | Ed25519 private keys & streaming tokens live strictly in OS Keyring; Telegram `BOT_TOKEN` & session JWTs live strictly in RAM; localhost sidecar enforces per-launch 256-bit Bearer tokens and strict non-wildcard origin allowlists |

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
│   │   ├── sidecar.py              # Authenticated 127.0.0.1 HTTP + SSE sidecar server
│   │   ├── cache.py                # Parameterized SQLite cache (resolved IDs, mirror health, vault index)
│   │   ├── auth.py                 # OS Keyring Ed25519 + provider credentials + RAM-only SessionVault
│   │   ├── config.py               # Clean v3 configuration (~/.melora/v3/config.json)
│   │   └── cli.py                  # Headless Typer CLI & sidecar launcher
│   └── tests/                      # Pytest unit & security suite
├── desktop/                        # Tauri v2 + React + TypeScript + Tailwind v4 desktop app
│   ├── src/                        # Sync, Sources, Library, Settings, Onboarding views & NodeBridge
│   └── src-tauri/                  # Rust Tauri v2 host, sidecar supervisor, stdin token handoff, tray icon
├── .github/workflows/              # CI (Worker + Desktop + Node) & multi-OS Tauri Release builds
├── ARCHITECTURE.md                 # Split-plane architecture & protocol specification
├── CHANGELOG.md                    # Semantic version history
├── CONTRIBUTING.md                 # Contribution & verification guidelines
└── SECURITY.md                     # Zero-trust security model & disclosure policy
```

---

## Deployment (Cloudflare Worker)

> **Before deploying**: Create a Telegram bot with [@BotFather](https://t.me/BotFather) to get your `BOT_TOKEN`, and get your numeric Telegram user ID (`OWNER_ID`) via [@userinfobot](https://t.me/userinfobot).

### Option 1 — One-Click Deploy to Cloudflare

[![Deploy to Cloudflare](https://deploy.workers.cloudflare.com/button)](https://deploy.workers.cloudflare.com/?url=https://github.com/YOUR_USERNAME/melora/tree/main/worker)

### Option 2 — Manual Wrangler CLI Deploy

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

Register the Telegram webhook once after deploying:

```bash
curl -X POST "https://<your-worker>.workers.dev/setup" \
  -H "X-Setup-Secret: <YOUR_SETUP_SECRET>"
```

---

## Melora Node v3.0 (Desktop App & CLI)

### Prerequisites

- **`ffmpeg`** installed and available on your system `PATH`
- **Python 3.11+** (for the local audio sidecar/CLI)
- **Node.js 22+** and **Rust** (only if building the Tauri v2 desktop binary from source)

### Install the Python Engine

```bash
cd node
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\Activate.ps1
pip install -e .
```

### Run the Desktop App (Dev / Build)

```bash
cd desktop
npm ci
npm run dev                    # Browser UI dev server on http://localhost:3000
npx @tauri-apps/cli@2 dev      # Native Tauri v2 desktop app with Python sidecar
npx @tauri-apps/cli@2 build    # Production Windows / macOS / Linux installers
```

### Headless CLI Reference

```bash
melora-node init               # Pair Cloudflare Worker & generate Ed25519 key in OS Keyring
melora-node key                # Print Ed25519 public key line for Telegram /server
melora-node                    # Run headless sync (drain queue & exit)
melora-node --watch            # Stay connected & poll for incoming jobs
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
| `/playlists` | DM | Inspect synced playlists, trigger Cloud Soft Rebuild or Local Hard Rebuild |
| `/random` | DM / Group | Play a random `#backend` track weighted by native Telegram reactions |
| `/server` | DM | Manage Ed25519 public keys, approve sessions, pause/resume/abort active node |
| `/status` | DM | View catalog totals, D1 daily quota usage, queue status, and node telemetry |
| `/find <query>` | DM / Group | Full-text search across indexed `#backend` tracks |

---

## Development & Testing

```bash
# Control Plane (Cloudflare Worker)
cd worker && npm ci && npm run typecheck && npm test

# Desktop UI (React + TypeScript + Vite)
cd desktop && npm ci && npm run typecheck && npm run build

# Execution Plane (Python Lossless Engine)
cd node && pip install -e ".[dev]" && python -m compileall -q src tests && pytest -v
```

## License

Licensed under the [MIT License](LICENSE).
