# Melora

**Split-plane Spotify-to-Telegram music archiver and playlist synchronizer.**

Melora separates lightweight bot orchestration from heavy audio processing so your Telegram bot stays online 24/7 on the **Cloudflare Workers Free Tier** while media matching, packaging, and uploads run strictly on demand from a standalone **Python Tkinter desktop app** (or headless CLI).

---

## Architecture

```mermaid
flowchart LR
    TG[Telegram DM & Supergroups] <-->|Webhook / Bot API| W[Cloudflare Worker + D1<br/>Control Plane]
    W <-->|Ed25519 Signed HTTPS<br/>1-Tap Approval + RAM Vault| N[Melora Node Desktop App / CLI<br/>Execution Plane]
    N -->|Priority 0 Local / YTMusic + yt-dlp| M[M4A / 16-bit ALAC + 320px Cover]
    N -->|sendAudio / sendMediaGroup| TG
```

| Plane | Directory | Stack | Responsibility |
| --- | --- | --- | --- |
| **Control Plane** | `worker/` | Cloudflare Workers, D1, Hono, grammY, TypeScript | Always-on Telegram UI, zero-decompression Exportify ZIP inspection, D1 catalog & job queue, Ed25519 verification |
| **Execution Plane** | `node/` | Python 3.12+, Tkinter + ttk, Typer, `ytmusicapi`, `yt-dlp`, `mutagen`, `ffmpeg` | Desktop control app & CLI, Priority-0 local library scanner, 3-tier matching, audio packaging, rate-limited Telegram media uploads |

---

## Highlights

- **Zero-Trust Pairing & Ephemeral Vault**: Private Ed25519 keys live strictly in your OS Keyring. Starting a session requires 1-tap approval in Telegram DM; the temporary `session_jwt` and `BOT_TOKEN` exist only in RAM and are zeroed on disconnect.
- **Standalone Desktop Product + Headless CLI**: Built on Python's standard-library `tkinter` + `ttk` with zero extra GUI dependencies, shipped as native Windows, macOS, and Linux binaries via GitHub Releases alongside a `--cli` headless mode.
- **Cloudflare Workers Free Tier Ready**: Zero-decompression ZIP central-directory parsing, batched D1 queries, and incremental tail writes fit comfortably inside Cloudflare Free Tier CPU and memory budgets.
- **Exact Playlist Fidelity**: Groups tracks into 10-track Telegram audio bundles, preserves unchanged prefixes, and falls back to **Zero-Downtime Topic Rotation** whenever Telegram's 48-hour message deletion cutoff is reached.
- **Priority-0 Local Library & 3-Tier Matching**: Checks your local FLAC/WAV/ALAC/M4A library in parallel first (packaging lossless masters as 16-bit ALAC), then resolves via YouTube Music ISRC, fuzzy metadata scoring, optional Tier 2.5 MusicBrainz ISRC lookup, or `#dead-letter` manual override.

---

## Repository Layout

```text
.
├── worker/                   # Cloudflare Worker + D1 control plane (auto-deploy root)
│   ├── migrations/           # D1 SQLite migrations (0001–0006)
│   ├── src/                  # Bot commands, ZIP parser, Ed25519 auth, D1 queries
│   ├── test/                 # Vitest + Miniflare integration suite
│   ├── wrangler.jsonc        # Deployment config
│   └── wrangler.example.jsonc# Clean starter template for forks
├── node/                     # Python 3.12+ Local Media Node (Desktop App + CLI)
│   ├── src/melora_node/
│   │   ├── gui/              # Tkinter + ttk desktop app, dialogs, thread-safe bridge
│   │   ├── engine/           # Modular pipeline (runner, sync_pipeline, job_handlers, models, matcher, media, bundler, local_lib)
│   │   ├── api_client.py     # Signed HTTP/2 Worker client + /health probe
│   │   ├── auth.py           # OS Keyring Ed25519 + RAM-only SessionVault
│   │   └── cli.py            # Typer CLI & desktop launcher
│   ├── packaging/            # Cross-platform PyInstaller spec & entrypoint
│   └── tests/                # Headless pytest suite
└── .github/workflows/        # CI (Worker + Node) and multi-OS GitHub Releases
```

---

## Quick Start

### 1. Deploy the Cloudflare Worker (`worker/`)

Melora is designed to auto-deploy straight from GitHub using **Cloudflare Workers Builds** (Free Tier).

1. **Fork or clone** this repository.
2. **Create a D1 database** in your Cloudflare dashboard (or via `npx wrangler d1 create melora-db`).
3. If you are setting up a fresh fork, copy `worker/wrangler.example.jsonc` to `worker/wrangler.jsonc` and fill in your D1 `database_id` (and optionally `BOT_INFO`).
4. **Apply D1 migrations**:
   ```bash
   cd worker
   npm ci
   npm run db:migrate:remote
   ```
5. **Connect GitHub Auto-Deploy in Cloudflare Dashboard**:
   - **Workers & Pages → Create → Import a repository**
   - Set **Root directory** to `worker`
   - Build command: `npm ci` (or leave default)
   - Deploy command: `npx wrangler deploy`
6. **Add Secrets in Cloudflare Worker Settings → Variables and Secrets** (never commit secrets to `wrangler.jsonc`):
   - `BOT_TOKEN` — Telegram bot token from `@BotFather`
   - `OWNER_ID` — Your numeric Telegram user ID
   - `TG_WEBHOOK_SECRET` — Random URL-safe secret string
   - `JWT_SECRET` — Random 32+ byte secret string
   - `SETUP_SECRET` *(optional)* — Protects the one-time `/setup-webhook` endpoint
7. **Register the Telegram webhook**:
   Visit `https://<your-worker>.workers.dev/setup-webhook` (include `?secret=<SETUP_SECRET>` if configured) or run `/setup` once deployed.

> **Important Telegram Admin Setting**: In both linked supergroups, keep **"Remain Anonymous" disabled** on your admin profile so Telegram forwards your real user ID (`OWNER_ID`).

---

### 2. Install & Run Melora Node (`node/`)

#### Option A — Download Standalone Desktop App (Recommended)

Download the latest archive for **Windows (`x64`)**, **macOS (`arm64`)**, or **Linux (`x64`)** from **[GitHub Releases](../../releases)** and verify with `SHA256SUMS.txt`.

Ensure **`ffmpeg`** is installed and available on your system `PATH` (plus **Deno** or **Node.js** for `yt-dlp` YouTube JS extraction).

#### Option B — Run from Source (Python 3.12+)

```bash
cd node
python -m venv .venv
# Linux / macOS: source .venv/bin/activate
# Windows:       .venv\Scripts\activate
pip install -e .
melora-node
```

On first launch, click **Pair Worker & Generate Key**:
1. Enter your Cloudflare Worker URL and click **Test `/health`**.
2. Click **Generate Ed25519 Key & Save** (private key is saved in your OS Keyring).
3. Copy the public key line and register it in Telegram DM: **`/server → Manage Public Keys → Register Public Key`**.
4. Click **Connect** and tap **`[ Approve ]`** in Telegram DM.

---

## Daily Workflow

1. Link your two Telegram supergroups (with Topics enabled) using `/link_frontend` and `/link_backend` (set up `#ingest`, `#backend`, `#changelog`, and `#dead-letter` topics via `/config`).
2. Export your Spotify playlists with [Exportify](https://exportify.net/) (`.zip` or `.csv`).
3. Drop the archive into your `#ingest` topic and choose which playlists to sync.
4. Open **Melora Node**, click **Connect**, and tap **Approve** in Telegram.
5. Watch live transfer progress, pause/resume or abort safely, and disconnect automatically when the queue drains (or keep **Watch Mode** enabled).

---

## CLI Reference

Melora Node includes a full headless CLI for servers and automation:

```bash
melora-node                         # Launch Tkinter desktop app
melora-node gui --watch             # Launch desktop app with Watch Mode enabled
melora-node --cli                   # Run headless Drain & Exit mode
melora-node --cli --watch           # Run headless Watch mode
melora-node init                    # Pair Worker and generate OS-Keyring Ed25519 key
melora-node key                     # Print public key registration string
melora-node config \
  --cookies-file ~/cookies.txt \
  --library-dir ~/Music \
  --library-layout artist_album \
  --prefetch-depth 3 \
  --musicbrainz                     # View or update ~/.melora/config.json
melora-node --version               # Print version
```

---

## Development & Testing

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

### Creating a Release

Tagging a version triggers `.github/workflows/release.yml` to build Windows, macOS, and Linux desktop archives with `SHA256SUMS.txt`:

```bash
git tag v2.1.0
git push origin v2.1.0
```

---

## Security

See [SECURITY.md](SECURITY.md) for the zero-trust credential model, replay protection details, and vulnerability reporting instructions.

## License

MIT — see [LICENSE](LICENSE).
