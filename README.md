# Melora v2.0

A split-plane **Spotify-to-Telegram music synchronization platform** pairing a 24/7 **Cloudflare Workers + D1 Control Plane** (`worker/`) with a zero-trust **Python Local Media Node** (`node/`).

Export your Spotify playlists via [Exportify](https://exportify.net/), drop the `.zip` archive or `.csv` into your Telegram bot/group, approve your computer in 1 tap, and Melora matches tracks, fetches AAC M4A audio with album artwork and metadata tags, indexes every file once in a Backend vault topic, and builds ordered 10-track Frontend playlist topics.

---

## Architecture

```mermaid
flowchart LR
    TG["Telegram Bot / Topics<br/>(#ingest · #backend · #ops-logs · #dead-letter · Frontend)"] <-->|Webhook + Bot API| W["Cloudflare Worker + D1<br/>(Control Plane · Free Tier)"]
    W <-->|"Ed25519 + 1-Time JWT Claim<br/>(/api/node/*)"| N["Local Media Node (Python 3.12+)<br/>(ytmusicapi · rapidfuzz · yt-dlp · ffmpeg · mutagen)"]
    N -->|Audio + 10-Track Bundles| TG
```

- **Control Plane (`worker/`)**: TypeScript, Hono, grammY, and Cloudflare D1 SQLite (with FTS5 track search and daily cleanup Cron).
  - Handles Telegram webhooks, inline menus (`/status`, `/config`, `/settings`, `/filters`, `/playlists`, `/server`, `/find`, `/cancel`), zero-decompression Exportify ZIP scanning (including ZIP64, `< 1 ms` CPU), job queue state, and signed `/api/node/*` routes.
  - Designed strictly for **Cloudflare Workers Free Tier** limits (`10 ms` CPU budget, `128 MB` RAM, cached `BOT_INFO` to avoid cold-start `getMe()` calls).
- **Execution Plane (`node/`)**: Python 3.12+ CLI with a live Textual terminal dashboard.
  - Ed25519 private key stored in the OS keyring (`melora-node-ed25519`); `BOT_TOKEN` and session JWTs live strictly in RAM (`SessionVault`) and are never saved on disk.
  - 3-tier matching (`"ISRC"` quoted YouTube Music lookup, normalized `rapidfuzz` multi-query scoring with hijack guards, and `#dead-letter` YouTube URL reply overrides).
  - Native M4A audio preference (`>= 128 kbps`, else `256 kbps` AAC fallback), `ffmpeg` `+faststart`, embedded `640x640` HD cover art + `320x320` Telegram thumbnails, ISRC tagging, and Zero-Downtime Topic Rotation for Telegram's 48-hour deletion window.

---

## 1. Deploy Control Plane on Cloudflare Workers (Free Tier)

### Prerequisites
- A Cloudflare account (Free Tier is sufficient)
- Node.js 20+ and a Telegram bot token from [@BotFather](https://t.me/BotFather)
- Your numeric Telegram user ID (from e.g. [@userinfobot](https://t.me/userinfobot))

### Provision D1 & Secrets

```powershell
cd worker
npm ci
npx wrangler login

# 1. Create the D1 database and paste the returned database_id into worker/wrangler.jsonc
npx wrangler d1 create melora-db

# 2. Apply all SQL migrations to remote D1
npm run db:migrate:remote

# 3. Fetch bot metadata cleanly into wrangler.jsonc -> vars.BOT_INFO
#    (Eliminates cold-start getMe() calls; replace the result JSON string)
curl -s "https://api.telegram.org/bot<BOT_TOKEN>/getMe"
npx wrangler types
npm run typecheck

# 4. Set encrypted Worker secrets (never commit these to git)
npx wrangler secret put BOT_TOKEN
npx wrangler secret put OWNER_ID
npx wrangler secret put TG_WEBHOOK_SECRET
npx wrangler secret put JWT_SECRET
npx wrangler secret put SETUP_SECRET

# 5. Deploy Worker
npm run deploy
```

<details>
<summary>Bash / Linux / macOS deployment commands</summary>

```bash
cd worker
npm ci
npx wrangler login
npx wrangler d1 create melora-db
npm run db:migrate:remote
# Update database_id and vars.BOT_INFO in worker/wrangler.jsonc
npx wrangler types
npm run typecheck
npx wrangler secret put BOT_TOKEN
npx wrangler secret put OWNER_ID
npx wrangler secret put TG_WEBHOOK_SECRET
npx wrangler secret put JWT_SECRET
npx wrangler secret put SETUP_SECRET
npm run deploy
```

</details>

### Register the Telegram Webhook (One-Time)

PowerShell:
```powershell
$headers = @{ "X-Setup-Secret" = "<YOUR_SETUP_SECRET>" }
Invoke-RestMethod -Method Post -Uri "https://<your-worker-url>/setup" -Headers $headers
```

Bash:
```bash
curl -fsS -X POST "https://<your-worker-url>/setup" \
  -H "X-Setup-Secret: <YOUR_SETUP_SECRET>"
```

After initial webhook registration, optionally remove `SETUP_SECRET` to disable `/setup`:
```powershell
npx wrangler secret delete SETUP_SECRET
```

### Automating Deployments from GitHub (Cloudflare Workers Builds)
You can connect your GitHub repository directly in the Cloudflare Dashboard (**Workers & Pages → Settings → Builds & Git**):
- **Root directory**: `worker`
- **Build command**: `npm ci && npm run typecheck`
- **Deploy command**: `npx wrangler d1 migrations apply melora-db --remote && npx wrangler deploy`

### Custom Domain & WAF Hardening (Recommended for Production)
- Bind a proxied custom domain in `worker/wrangler.jsonc` and set `"workers_dev": false` so your Worker isn't exposed on a public `*.workers.dev` subdomain.
- Add a Cloudflare WAF Custom Rule allowing `/telegram/webhook` only from Telegram's webhook IP ranges (`149.154.160.0/20`, `91.108.4.0/22`) and rate-limiting `/api/node/*`.

---

## 2. Install & Pair the Local Media Node (`node/`)

Prerequisites: **Python 3.12+**, **`ffmpeg`**, and **`deno`** (or **`node`**) available on `PATH`.

```powershell
cd node
python -m venv .venv
.\.venv\Scripts\Activate.ps1    # Linux/macOS: source .venv/bin/activate
pip install -e .

# Generate an Ed25519 keypair in your OS keyring and save non-secret config
melora-node init
```

1. Copy the public-key line printed by `melora-node init`.
2. Open your bot DM in Telegram, run `/server` → **Public Keys** → **Register Key**, and paste it.

---

## 3. Link Telegram Groups & Sync

1. Create two Telegram supergroups with **Topics enabled**:
   - **Frontend**: Showcase playlists for listening/sharing.
   - **Backend**: Processing & audio archive vault.
   - Ensure your owner Telegram account does **not** enable *"Remain Anonymous"* in admin settings (otherwise Telegram masks `from.id`).
2. In Bot DM, run `/config` → **Link Frontend** and **Link Backend**. Melora checks permissions and creates `#backend`, `#ingest`, `#ops-logs`, and `#dead-letter`.
3. Drop an Exportify `.zip` archive (or `.csv`) into `#ingest` or DM. Toggle the playlists you want and tap **Queue Sync**.
4. Run `melora-node` (drain-and-exit) or `melora-node --watch` locally and tap **Approve** in Telegram (trusted for 7 days of sliding inactivity).

---

## 4. Local Development & Testing

### Run Local Worker + Polling Bridge (No Public Tunnel Needed)
```powershell
cd worker
npm ci
Copy-Item .dev.vars.example .dev.vars   # fill local test secrets
npm run db:migrate:local
npm run dev                             # http://127.0.0.1:8787
```

In a second terminal:
```powershell
cd worker
npm run dev:poll
```

### Automated Test Suites
```powershell
# Worker (TypeScript + Vitest + Miniflare D1)
cd worker
npm run typecheck
npm test

# Local Media Node (Python + pytest)
cd node
pip install -e ".[dev]"
python -m compileall -q src
pytest -v
```

---

## License

Released under the [MIT License](LICENSE). Contributions welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).
