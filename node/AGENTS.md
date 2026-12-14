# Melora Local Node (`node/`) — Python Execution Engine Rules

All code under `node/` runs on the operator's local machine (Python 3.12+) under manual 1-tap Telegram approval. It performs all CPU-, disk-, and bandwidth-intensive media work so the Cloudflare Worker stays inside Free Tier limits.

## 1. Security & Secrets Hygiene

- **Zero Disk Secrets**: Never write `BOT_TOKEN`, `session_jwt`, or raw Ed25519 private keys to `~/.melora/config.json`, logs, UI snapshots, or staging files.
- **Lifecycle Cleanup**: Always invoke `purge_all_staging()` and `SessionVault.clear()` + `worker.end_session()` in `finally` blocks on normal exit, abort, or unhandled exception (`cli.py`, `engine/runner.py`, `gui/bridge.py`, `gui/app.py`).
- **Subprocess Safety**: Always invoke `ffmpeg` with explicit argument lists (`shell=False`), timeouts, and `CREATE_NO_WINDOW` on Windows (`src/melora_node/engine/media.py`).

## 2. Worker API Client & Resiliency (`api_client.py`)

- **Fresh Signatures on Retries**: If retrying transient HTTP 5xx/network failures in `WorkerClient._request`, recompute `sign_headers(...)` (fresh timestamp + fresh 16-byte hex nonce) on every attempt. Never retry a failed request with stale `X-Node-Nonce`.
- **Single-Pass Reads & Timeouts**: Keep `httpx.AsyncClient` timeouts explicit. Prefer single round-trips (e.g., avoid duplicate `/api/node/state/playlist` calls during rebuilds).
- **Heartbeat Discipline (`engine/runner.py`, `engine/sync_pipeline.py`, `engine/job_handlers.py`)**:
  - Maintain `<= 10s–15s` heartbeats during active jobs so the 180s lease does not expire, while avoiding redundant progress card spam when state/counts have not changed.
  - Stop or flush `_heartbeat_loop` cleanly before calling `worker.complete_job()` so an in-flight heartbeat cannot overwrite the final `#ingest` status card.

## 3. Media Pipeline, Matching & Telegram Upload Rules

- **Matching (`engine/matcher.py`)**:
  - Preserve the 3-tier pipeline: Tier 1 exact ISRC (`±5s` duration check) -> Tier 2 normalized title + artist `rapidfuzz` (`>= 78.0%` gate, bad-keyword blocklist, `±15s` tolerance) -> Tier 3 `#dead-letter` escalation.
  - Never pass fabricated metadata (such as hardcoded `duration_ms=180000` or stripped `isrc=None`) into `TrackMatcher` during `hard_rebuild`; fetch authoritative track metadata from D1 (`tracks` table).
- **Downloads & Tagging (`engine/media.py`)**:
  - Prefer zero-transcode native M4A (`bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio`) with Deno-first / Node.js fallback `js_runtimes`.
  - Resolve actual downloaded file path reliably (checking `requested_downloads` filepath fallback before `prepare_filename`), enforce `MAX_UPLOAD_BYTES = 48 MB`, scale cover art to `320x320` JPEG `<= 195 KB`, and embed MP4 atoms + cover via `mutagen`.
- **Telegram Uploads (`engine/tg_upload.py`)**:
  - Keep dual sliding-window `GroupRateLimiter` buckets strictly isolated between Frontend (`20 / 64.0s`) and Backend (`19 / 60.5s`).
  - On `multipart/form-data` retries (`sendAudio` on 429/5xx), **always rewind or reopen** `audio` and `thumbnail` file streams (`seek(0)`) before each attempt so retries never upload 0-byte files.
  - Keep Frontend bundles strictly `<= 10` items via `sendMediaGroup` (or `sendAudio` for tail of 1) with empty `caption: ""` so Telegram renders clean album-grouped playlists.
- **Prefix-Match, Surgical Edits & Topic Rotation (`engine/bundler.py`, `engine/runner.py`)**:
  - Keep unchanged 10-track prefix bundles intact; align rewrites to `(first_diff // 10) * 10`.
  - When playlist length is unchanged and `<= 10` positions differ, use surgical `editMessageMedia` + `/api/node/playlist/patch-tracks` (bypasses Telegram's 48h delete cutoff).
  - Any deletion touching a message `>= 47h` old (`DELETE_WINDOW_SEC = 47 * 3600`) must use Zero-Downtime Topic Rotation (`<Name> (Syncing)` -> pin header -> publish -> `deleteForumTopic` -> rename).
  - Honor all D1 `/settings` policies (`removalPolicy`, `massRemovalFuse`, `changelogOutput`, `renameCheck`, `reorderGuard`, `richMetadata`) consistently across sync, rebuild, and override flows.
- **Auto-Updater & Direct URL Safety (`updater.py`, `engine/media.py`)**:
  - Never download or extract release archives without HTTPS GitHub host validation, exact `SHA256SUMS.txt` digest verification (`hmac.compare_digest`), and zip-slip / tar path-traversal confinement.
  - Validate every direct audio override URL against private/loopback/link-local/reserved IP ranges before fetching and after redirects.
