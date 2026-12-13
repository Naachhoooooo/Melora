# Melora Architecture

Melora v2.1 uses a strict **split-plane architecture** to combine 24/7 serverless Telegram availability on the **Cloudflare Workers Free Tier** with local, on-demand audio processing on the operator's computer.

---

## 1. System Topology

```mermaid
flowchart TB
    subgraph TG["Telegram Platform"]
        DM["Owner DM<br/>Commands · Approvals · Alerts"]
        FE["Frontend Supergroup<br/>1 Forum Topic per Playlist<br/>(10-track Audio Bundles)"]
        BE["Backend Supergroup<br/>#ingest · #backend · #changelog · #dead-letter"]
    end

    subgraph CF["Control Plane · worker/ (Cloudflare Workers + D1)"]
        HTTP["Hono HTTP Router<br/>/telegram/webhook · /api/node/* · /setup · /health"]
        BOT["grammY Bot Engine<br/>Single-Owner Gate · Inline Menus"]
        ZIP["Zero-Decompression ZIP Reader<br/>Central Directory Parser (<=19 MB)"]
        AUTH["Ed25519 Verifier + Nonce Replay Guard"]
        D1[("Cloudflare D1 (SQLite + FTS5)<br/>playlists · tracks · playlist_tracks<br/>jobs · node_keys · sessions · auth_nonces")]
    end

    subgraph LOCAL["Execution Plane · node/ (Python 3.12+ Desktop App & CLI)"]
        GUI["Tkinter + ttk Desktop App<br/>Thread-Safe NodeController Queue Bridge"]
        RUNNER["Async Engine<br/>runner · job_handlers · sync_pipeline · models"]
        LIB["Priority-0 Local Scanner<br/>Parallel ThreadPoolExecutor (FLAC/WAV/ALAC/M4A)"]
        MATCH["3-Tier Audio Matcher<br/>ISRC -> Fuzzy -> MusicBrainz -> #dead-letter"]
        MEDIA["Media Pipeline<br/>yt-dlp + ffmpeg 320x320 Cover + Mutagen"]
        UPLOAD["Telegram Media Client<br/>Dual 19 rpm Buckets + Topic Rotation"]
        KEYRING[("OS Keyring<br/>Ed25519 Private Key")]
        VAULT["RAM-Only SessionVault<br/>session_jwt + BOT_TOKEN"]
    end

    DM <-->|Webhook / Bot API| HTTP
    BE <-->|Webhook / Bot API| HTTP
    HTTP --> BOT
    BOT --> ZIP
    HTTP --> AUTH
    BOT <--> D1
    AUTH <--> D1

    GUI <--> RUNNER
    RUNNER <-->|Signed HTTP/2 + Bearer JWT| AUTH
    RUNNER --> KEYRING
    RUNNER --> VAULT
    RUNNER --> LIB
    RUNNER --> MATCH
    RUNNER --> MEDIA
    RUNNER --> UPLOAD
    UPLOAD -->|sendAudio / sendMediaGroup| BE
    UPLOAD -->|sendMediaGroup / Forum Topics| FE
```

---

## 2. Plane Responsibilities & Hard Boundaries

| Boundary | Control Plane (`worker/`) | Execution Plane (`node/`) |
| --- | --- | --- |
| **Runtime** | Cloudflare Workers Free Tier (10 ms CPU, 128 MB RAM) | Operator desktop (Windows / macOS / Linux, Python 3.12+) |
| **Always On** | Yes (serverless webhook + daily cleanup cron) | No (manual launch, Drain & Exit or optional Watch Mode) |
| **Persistent State** | Cloudflare D1 SQLite (`0001`–`0006` migrations) | Non-secret `~/.melora/config.json` + OS Keyring private key |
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
        Node->>Worker: POST /api/node/commit/tracks & /api/node/commit/playlist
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

- **Zero-Decompression Exportify ZIP Inspection (`src/utils/zip.ts`)**: Reads only the ZIP End of Central Directory (EOCD) and Central Directory headers to list `.csv` entries and filter ignored playlists inside Cloudflare's Free Tier CPU budget—never inflating payload bytes in the Worker.
- **Concurrent Ingest Lookups (`src/bot/ingest.ts`)**: Coalesces `listPlaylists` and `getActiveIgnorePatterns` via `Promise.all` before rendering the inline playlist picker.
- **Compact Callback Payloads (`src/db/queries.ts`)**: Telegram restricts `callback_data` to `<= 64 bytes`. Transient picker and confirmation state is stored in `ui_state` keyed by short random hex tokens and garbage-collected by the daily cron (`0 3 * * *`).
- **Full-Text Track Search (`migrations/0002_fts_and_indexes.sql`)**: FTS5 virtual table indexes `#backend` tracks for instant `/find <query>` lookups from Telegram DM.

---

## 5. Execution Plane Internals (`node/`)

### Modular Engine (`src/melora_node/engine/`)

| Module | Responsibility |
| --- | --- |
| `runner.py` | `NodeRunner` session lifecycle, job leasing, 10s/25s heartbeats, remote commands (`PAUSE`, `RESUME`, `ABORT_JOB`, `SHUTDOWN`), clean teardown |
| `job_handlers.py` | `sync`, `soft_rebuild`, `hard_rebuild`, and `override` job orchestration; parallelized rename detection (`asyncio.gather` bounded by `Semaphore(4)`); removal policies |
| `sync_pipeline.py` | Per-playlist track resolution, configurable lookahead prefetch (`1–4` tracks), bounded background local backfill queue (`maxsize=32`), batched D1 track commits (every 10 tracks or 15s) |
| `models.py` | `LiveSnapshot`, `RunEvent`, human-readable byte/ETA/speed formatters, and Telegram HTML caption builder |
| `local_lib.py` | Thread-safe Priority-0 local library scanner (parallel `ThreadPoolExecutor` over uncached audio files) and crash-safe atomic archive writer (`flat`, `playlist`, `artist`, `artist_album`) |
| `matcher.py` | Tier 1 exact ISRC (`±5s`) → Tier 2 normalized title/artist `rapidfuzz` (`>= 78%`) → optional Tier 2.5 MusicBrainz ISRC alias fallback → Tier 3 `#dead-letter` escalation |
| `media.py` | Native M4A download via `yt-dlp` (Deno-first / Node.js fallback), parallel cover fetch + `ffmpeg` 320x320 JPEG normalization (`<= 195 KB`), lossless 16-bit ALAC packaging, `mutagen` MP4 tagging (`<= 48 MB`) |
| `bundler.py` | Prefix-preserving 10-track bundle diffing (`(first_diff // 10) * 10`) and **Zero-Downtime Topic Rotation** when edits touch messages older than Telegram's 47-hour safe deletion window |
| `tg_upload.py` | Isolated dual sliding-window rate limiters (`<= 19 req/min` each for Frontend and Backend) with multipart stream rewinding on retries |

### Desktop UI Threading Model (`src/melora_node/gui/`)

Tkinter widgets must only be mutated from the main GUI thread. `NodeController` (`gui/bridge.py`) owns a single background daemon thread running an `asyncio` event loop and communicates exclusively through a thread-safe `queue.Queue[UiMessage]` polled every `60ms` by `MeloraDesktopApp` (`gui/app.py`):

- Zero blocking network or `ffmpeg` calls on the UI thread
- Immutable point-in-time `LiveSnapshot` copies prevent cross-thread races
- Window close (`WM_DELETE_WINDOW`) triggers graceful shutdown, revokes the active Worker session, zeros `SessionVault`, and purges `~/.melora/staging/`

---

## 6. Telegram Bot API Constraints Enforced

| Telegram Limit | Melora Enforcement |
| --- | --- |
| `getFile` download <= 20 MB | Rejects `.zip` / `.csv` ingest files > 19 MB |
| `sendAudio` upload <= 50 MB | `MAX_UPLOAD_BYTES = 48 MB`, `MAX_THUMB_BYTES = 195 KB` |
| Group rate limit <= 20 msg/min | Dual isolated `GroupRateLimiter(max_per_minute=19)` buckets |
| `deleteMessages` < 48 hours old | `DELETE_WINDOW_SEC = 47 * 3600` + Zero-Downtime Topic Rotation |
| Inline `callback_data` <= 64 bytes | Short hex IDs backed by D1 `ui_state` |
| HTML message <= 4096 chars | Escaped dynamic text + safe section chunking for changelogs |
