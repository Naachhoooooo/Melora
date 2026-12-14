# Melora Architecture

Melora v2.2 uses a strict **split-plane architecture** to combine 24/7 serverless Telegram availability on the **Cloudflare Workers Free Tier** with local, on-demand audio processing on the operator's computer.

---

## 1. System Topology

```mermaid
flowchart TB
    subgraph TG["Telegram Platform"]
        DM["Owner DM<br/>Commands · Approvals · Alerts · /random"]
        FE["Frontend Supergroup<br/>Lobby Index + 1 Forum Topic per Playlist<br/>(Pinned Header Card + 10-track Audio Bundles)"]
        BE["Backend Supergroup<br/>#ingest · #backend · #changelog · #dead-letter"]
    end

    subgraph CF["Control Plane · worker/ (Cloudflare Workers + D1)"]
        HTTP["Hono HTTP Router<br/>/telegram/webhook · /api/node/* · /setup · /health"]
        BOT["grammY Bot Engine<br/>Single-Owner Gate · Emoji-Free Inline Menus · Reaction Tracking"]
        ZIP["Zero-Decompression ZIP Reader<br/>Central Directory Parser (<=19 MB)"]
        QUOTA["3-Tier D1 Quota Circuit Breaker<br/>green / yellow / red + Adaptive Heartbeats"]
        WF["Cloud Soft Rebuild Workflow<br/>Zero-Downtime Republish from #backend"]
        AUTH["Ed25519 Verifier + Nonce Replay Guard"]
        D1[("Cloudflare D1 (SQLite + FTS5)<br/>playlists · tracks · playlist_tracks · track_reactions<br/>jobs · node_keys · sessions · auth_nonces · d1_quota")]
    end

    subgraph LOCAL["Execution Plane · node/ (Python 3.12+ Desktop App & CLI)"]
        GUI["Tkinter + ttk Desktop App<br/>Thread-Safe NodeController Queue Bridge"]
        UPD["Verified Auto-Updater<br/>GitHub Releases + SHA256SUMS + Safe Archive Swap"]
        RUNNER["Async Engine<br/>runner · job_handlers · sync_pipeline · models"]
        LIB["Priority-0 Local Scanner<br/>Parallel ThreadPoolExecutor + Quality Auto-Upgrade + melora.json"]
        MATCH["3-Tier Audio Matcher + Plugins<br/>Local -> Plugins -> ISRC -> Fuzzy -> MusicBrainz -> #dead-letter"]
        MEDIA["Media Pipeline<br/>yt-dlp + SSRF-Safe Direct URL + ffmpeg Cover + Rich MP4 Tags"]
        UPLOAD["Telegram Media Client<br/>Frontend 20/64s + Backend 19/60.5s + editMessageMedia + Rotation"]
        KEYRING[("OS Keyring<br/>Ed25519 Private Key")]
        VAULT["RAM-Only SessionVault<br/>session_jwt + BOT_TOKEN"]
    end

    DM <-->|Webhook / Bot API| HTTP
    BE <-->|Webhook / Bot API| HTTP
    HTTP --> BOT
    BOT --> ZIP
    BOT --> WF
    HTTP --> AUTH
    BOT <--> D1
    AUTH <--> D1
    QUOTA <--> D1

    GUI <--> RUNNER
    GUI <--> UPD
    RUNNER <-->|Signed HTTP/2 + Bearer JWT| AUTH
    RUNNER --> KEYRING
    RUNNER --> VAULT
    RUNNER --> LIB
    RUNNER --> MATCH
    RUNNER --> MEDIA
    RUNNER --> UPLOAD
    UPLOAD -->|sendAudio / sendMediaGroup| BE
    UPLOAD -->|sendMediaGroup / editMessageMedia / Forum Topics| FE
```

---

## 2. Plane Responsibilities & Hard Boundaries

| Boundary | Control Plane (`worker/`) | Execution Plane (`node/`) |
| --- | --- | --- |
| **Runtime** | Cloudflare Workers Free Tier (10 ms CPU, 128 MB RAM) | Operator desktop (Windows / macOS / Linux, Python 3.12+) |
| **Always On** | Yes (serverless webhook + Cloud Soft Rebuild Workflow + daily cleanup cron) | No (manual launch, Drain & Exit or optional Watch Mode) |
| **Persistent State** | Cloudflare D1 SQLite (`0001`–`0010` migrations) | Non-secret `~/.melora/config.json` + OS Keyring private key |
| **Secrets Stored** | `BOT_TOKEN`, `OWNER_ID`, `TG_WEBHOOK_SECRET`, `JWT_SECRET` | Ed25519 private key in OS Keyring; session tokens in RAM only |
| **Explicitly Forbidden** | `yt-dlp`, `ffmpeg`, audio transcoding, ZIP decompression | Hardcoded bot tokens, unauthenticated endpoints, disk secret writes |

---

## 3. Zero-Trust Pairing & Session Lifecycle

```mermaid
sequenceDiagram
    participant Node as Melora Node (Local)
    participant Worker as Cloudflare Worker + D1
    participant Owner as Owner (Telegram DM)

    Note over Node: Ed25519 private key lives in OS Keyring
    Node->>Worker: POST /api/node/session/request (Ed25519 signed + nonce)
    Worker->>Worker: Verify signature, timestamp skew, and single-use nonce
    Worker->>Owner: Send 1-Tap Session Approval card [Approve] [Deny]
    Owner->>Worker: Tap [Approve]
    Node->>Worker: GET /api/node/session/poll (Ed25519 signed)
    Worker-->>Node: { status: "approved", session_jwt, bot_token, expires_at }
    Note over Node: Unlock RAM-only SessionVault (never written to disk)
    loop Active Session
        Node->>Worker: POST /api/node/lease & /api/node/heartbeat (Ed25519 + JWT)
        Node->>Worker: POST /api/node/commit/tracks, /commit/playlist, /playlist/patch-tracks
    end
    Node->>Worker: POST /api/node/session/end
    Note over Node: Purge ~/.melora/staging/ and zero SessionVault RAM
```

### Canonical Request Signing Contract

Every request to `/api/node/*` includes four headers verified in lockstep between `worker/src/auth/ed25519.ts` and `node/src/melora_node/auth.py`:

- `X-Node-KeyId`: Public key identifier registered via Telegram `/server`
- `X-Node-Timestamp`: Unix epoch seconds (checked against replay skew window)
- `X-Node-Nonce`: 16-byte random hex value recorded in D1 `auth_nonces` (regenerated on every HTTP retry)
- `X-Node-Signature`: Base64 Ed25519 signature over:

```text
<HTTP_METHOD>\n<PATH_AND_QUERY>\n<TIMESTAMP>\n<NONCE>\n<SHA256_HEX(BODY)>
```

---

## 4. Control Plane Internals (`worker/`)

- **3-Tier D1 Quota Circuit Breaker (`src/db/quota.ts`)**: Aggregates D1 `rows_read`, `rows_written`, and `db_size_bytes` per UTC day (`green` -> `yellow` -> `red`). Dynamically lengthens node heartbeat intervals (`20s` / `45s` / `60s`), suppresses non-essential card edits under pressure, and pauses new job leases with HTTP `503 quota_exceeded` before hard D1 exhaustion.
- **Cloud Soft Rebuild Workflow (`src/workflows/soft_rebuild.ts`)**: Republishes an existing playlist directly from cached `#backend` `file_id`s in a durable Cloudflare Workflow while setting a dual-plane `cloud_busy` lock so the local node pauses leasing cleanly.
- **Pinned Showcase Headers & Frontend Lobby (`src/bot/headers.ts`)**: Maintains Message #1 pinned playlist cards (track count, runtime, size, quality ratio, `<tg-time>` sync stamp) and a pinned Frontend Lobby index.
- **Zero-Decompression Exportify ZIP Inspection (`src/utils/zip.ts`)**: Reads only the ZIP EOCD and Central Directory headers to list `.csv` entries and filter ignored playlists inside Cloudflare's Free Tier CPU budget.
- **Native Reaction Discovery (`src/bot/commands/random.ts`)**: Stores native Telegram `message_reaction` events in `track_reactions` and powers weighted `/random` discovery without decorative UI emojis.
- **Full-Text Track Search (`migrations/0002_fts_and_indexes.sql`)**: FTS5 virtual table indexes `#backend` tracks for instant `/find <query>` lookups.

---

## 5. Execution Plane Internals (`node/`)

### Modular Engine (`src/melora_node/engine/`)

| Module | Responsibility |
| --- | --- |
| `runner.py` | `NodeRunner` session lifecycle, job leasing (`quota_paused` / `cloud_busy` aware), adaptive heartbeats, plugin loading, remote commands (`PAUSE`, `RESUME`, `ABORT_JOB`, `SHUTDOWN`), clean teardown |
| `job_handlers.py` | `sync`, `soft_rebuild`, `hard_rebuild`, and `override` (`yt_url`, `direct_url`, `tg_file`) orchestration; parallelized rename detection; cross-playlist upgrade fan-out; removal policies |
| `sync_pipeline.py` | Per-playlist track resolution, configurable lookahead prefetch (`1–4` tracks), local quality auto-upgrades, surgical in-place `editMessageMedia`, pinned header cards, bounded local backfill queue, batched D1 commits |
| `models.py` | `LiveSnapshot`, `RunEvent`, human-readable byte/ETA/speed formatters, pinned playlist header HTML, and `#backend` caption builder |
| `local_lib.py` | Thread-safe Priority-0 local library scanner (parallel `ThreadPoolExecutor` + inode dedupe), quality comparator, `vault` promotion, ordered hardlinked playlist folders, unified `melora.json`, optional `.m3u8` |
| `providers/base.py` | Optional `AudioProvider` plugin protocol and safe discovery under `~/.melora/plugins/*.py` |
| `matcher.py` | Tier 1 exact ISRC (`±5s`) → Tier 2 normalized title/artist `rapidfuzz` (`>= 78%`, zero-duration guard, collab-artist splitting) → optional Tier 2.5 MusicBrainz ISRC alias fallback → Tier 3 `#dead-letter` escalation |
| `media.py` | Native M4A download via `yt-dlp` (Deno-first / Node.js fallback), SSRF/private-IP-checked direct audio URL downloader, Netscape cookie validator, `ffmpeg` 320x320/640x640 JPEG cover normalizer, 16-bit ALAC packaging, rich MP4 tagging (`genre`, `label`, `copyright`, `bpm`) |
| `bundler.py` | Prefix-preserving 10-track bundle diffing, surgical `apply_in_place_edits` (`<= 10` edits via `editMessageMedia`), and crash-safe Zero-Downtime Topic Rotation |
| `tg_upload.py` | Isolated dual sliding-window rate limiters (Frontend `20 / 64.0s`, Backend `19 / 60.5s`) with multipart stream rewinding and color-only forum topic management |

### Verified Auto-Updater (`src/melora_node/updater.py`)

- Validates `github_repo` strictly (`^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$`) and restricts asset downloads to HTTPS GitHub release hosts.
- Compares SemVer tags (`vX.Y.Z`) and requires an exact `SHA256SUMS.txt` match via `hmac.compare_digest` before extracting.
- Rejects absolute paths, `..` traversal, symlinks, and special files in `.zip` and `.tar.gz` archives.
- For frozen PyInstaller binaries, launches an OS-specific swap-and-relaunch helper (`shlex.quote` on POSIX, single-quoted PowerShell paths on Windows) after the app exits cleanly.

### Desktop UI Threading Model (`src/melora_node/gui/`)

Tkinter widgets are mutated strictly on the main GUI thread. `NodeController` (`gui/bridge.py`) runs the `asyncio` session and GitHub update checks on background daemon threads, communicating via a thread-safe `queue.Queue[UiMessage]` polled every `60ms` by `MeloraDesktopApp` (`gui/app.py`).

---

## 6. Telegram Bot API Constraints Enforced

| Telegram Limit | Melora Enforcement |
| --- | --- |
| `getFile` download <= 20 MB | Rejects `.zip` / `.csv` ingest files > 19 MB; cloud hot-swap guards <= 20 MB |
| `sendAudio` upload <= 50 MB | `MAX_UPLOAD_BYTES = 48 MB`, `MAX_THUMB_BYTES = 195 KB` |
| Group rate limit <= 20 msg/min | Isolated `GroupRateLimiter` buckets (Frontend `20 / 64.0s`, Backend `19 / 60.5s`) |
| `deleteMessages` < 48 hours old | `DELETE_WINDOW_SEC = 47 * 3600`, surgical `editMessageMedia`, + Zero-Downtime Topic Rotation |
| Inline `callback_data` <= 64 bytes | Short hex IDs backed by D1 `ui_state` |
| HTML message <= 4096 chars | Escaped dynamic text + safe section/blockquote chunking |
