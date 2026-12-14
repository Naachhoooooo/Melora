# Melora v2.2 — Engineering & Production Codebase Rules

These rules govern all changes across the **Melora v2.2** split-plane repository (`worker/` + `node/`). Both components share strict security, Telegram Bot API, and Cloudflare Workers Free Tier invariants.

## 1. Split-Plane Architecture Invariants

- **Strict Responsibility Split**:
  - `worker/` (Cloudflare Workers + D1): Control plane ONLY. Handles Telegram webhooks, emoji-free bot UI menus, zero-decompression Exportify ZIP central-directory inspection, 3-tier D1 quota circuit breaker, serverless Cloud Soft Rebuild workflows, D1 metadata/job queue state, and signed `/api/node/*` endpoints. **Never** run audio matching, `yt-dlp`, `ffmpeg`, media transcoding, or large file streaming inside the Worker.
  - `node/` (Python 3.12+ Local Media Node): Heavy execution plane ONLY. Runs Priority-0 local library scanning/upgrades, optional plugin providers, `ytmusicapi` + `rapidfuzz` matching, `yt-dlp` M4A download, SSRF-checked direct URL fetches, `ffmpeg` 320x320/640x640 JPEG cover normalization, `mutagen` rich MP4 tagging, SHA-256 verified GitHub Releases auto-updating, and Telegram Bot API media uploads (`#backend` indexing + 10-track Frontend bundles + surgical `editMessageMedia`).
- **Zero-Trust Credential Model**:
  - `BOT_TOKEN`, `TG_WEBHOOK_SECRET`, `JWT_SECRET`, and `OWNER_ID` live strictly in Cloudflare Worker Secrets (Dashboard Variables & Secrets / `wrangler secret put`) — **never** in `wrangler.jsonc`, `node/config.json`, or source files.
  - Local node Ed25519 private keys live strictly in the OS keyring (`melora-node-ed25519` via `keyring`); `BOT_TOKEN` and session JWTs live strictly in RAM (`SessionVault`) and are never written to disk or logged (`repr()` must redact secrets).
  - Non-secret node config (`~/.melora/config.json`) stores only `worker_url`, `key_id`, `hostname`, and local preferences (`cookies_*`, `local_library_*`, `auto_upgrade_local_lossless`, `sync_local_playlists`, `write_m3u8`, `enable_musicbrainz_enrichment`, `prefetch_depth`, `github_repo`, `auto_check_updates`).
- **Single-Owner Authorization**:
  - All Telegram updates (`message`, `callback_query`, `message_reaction`) must enforce `ctx.from?.id === Number(env.OWNER_ID)` in middleware before touching D1 state.
  - Note: Owner must not enable Telegram's "Remain Anonymous" admin toggle in linked Frontend/Backend supergroups (`ctx.from.id` becomes `1087968824`).
- **Emoji-Free Minimal UI**:
  - Never add decorative UI emojis to Telegram inline buttons, menu headers, status cards, changelogs, forum topics (color-only), CLI output, or Tkinter Desktop GUI widgets. Native Telegram `message_reaction` emojis are permitted strictly for `/random` scoring in `worker/src/bot/commands/random.ts`.

## 2. Cross-Plane Contract Rules (`worker/` <-> `node/`)

- **Signed Request Canonical Format**:
  - Every `/api/node/*` call must carry `X-Node-KeyId`, `X-Node-Timestamp`, `X-Node-Nonce`, and `X-Node-Signature` (Ed25519 over `${METHOD}\n${pathname}\n${ts}\n${nonce}\n${sha256_hex(body)}`).
  - Keep `worker/src/auth/ed25519.ts` and `node/src/melora_node/auth.py` in lockstep whenever changing canonical headers, path/query signing, or nonce TTLs.
  - On HTTP retries in `WorkerClient`, **always** regenerate `X-Node-Timestamp`, `X-Node-Nonce`, and `X-Node-Signature` per attempt — never reuse a nonce across retries because `auth_nonces` rejects replays.
- **Canonical Identifiers**:
  - `playlists.slug` is always lowercase filename (`<name>.csv`). Normalize slugs at API boundaries (`toLowerCase()` / `.lower()`).
  - `tracks.spotify_uri` is the immutable primary key; `playlist_tracks` tracks `(playlist_slug, position)` 0-based order with `bundle_index = floor(position / 10)`.
- **Telegram Bot API Hard Limits**:
  - Downloads via `getFile` are capped at **20 MB** (enforce `<= 19 MB` guard on both `.zip` and `.csv` uploads, and `<= 20 MB` on Telegram audio overrides).
  - Audio uploads (`sendAudio`) are capped at **50 MB** (enforce `MAX_UPLOAD_BYTES = 48 MB` and `MAX_THUMB_BYTES = 195 KB`).
  - Per-group message rate limit is **20 msg/min** (enforce isolated dual sliding-window buckets: Frontend `20 / 64.0s` and Backend `19 / 60.5s`).
  - Bot `deleteMessages` cannot delete messages **>= 48h old** (enforce `DELETE_WINDOW_SEC = 47 * 3600` buffer, use surgical `editMessageMedia` for <=10 in-place swaps, and fall back to Zero-Downtime Topic Rotation via `createForumTopic` with final name & mood color -> pin `Syncing...` header -> publish -> commit D1 -> `deleteForumTopic` old -> edit pinned header to `Last Synced`).
  - Inline keyboard `callback_data` must stay **<= 64 bytes** (store transient payloads in `ui_state` keyed by short random hex IDs).
  - HTML messages must stay **<= 4096 chars** (escape all dynamic text via `esc()` / `html.escape()`; split multi-section changelogs strictly on safe boundaries).

## 3. Code Quality & Change Verification

- **Schema & API Sync**: Any change to `worker/migrations/` must update `worker/src/types.ts`, `worker/src/db/queries.ts`, and affected payloads in `node/src/melora_node/api_client.py` + `node/src/melora_node/engine/`.
- **Pre-Deploy Checks**:
  - Run `npm run typecheck` in `worker/` before every `wrangler deploy`.
  - Apply D1 migrations (`npm run db:migrate:local` then `npm run db:migrate:remote`) before deploying Worker code that depends on new columns/tables.
  - Validate Python syntax/imports (`python -m compileall node/src`) after editing `node/`.
- **No Unhandled Failures**:
  - Wrap JSON parsing, external `fetch` calls (with `AbortSignal.timeout`), and Telegram API calls with explicit error handling and clean user/log feedback; never swallow silent failures on critical state transitions.
