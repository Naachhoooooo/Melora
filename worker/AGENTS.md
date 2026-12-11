# Melora Worker (`worker/`) — Cloudflare Workers & D1 Free Tier Rules

All code under `worker/` targets **Cloudflare Workers Free Tier** and **Cloudflare D1 Free Tier**. Treat every CPU millisecond, isolate megabyte, subrequest, and D1 row read/write as a scarce budget.

## 1. Cloudflare Workers Free Tier Constraints

- **CPU Ceiling (`10 ms` per request)**:
  - Never perform ZIP decompression, CSV full-file parsing, or heavy regex backtracking in the Worker. Keep `listZipCsvEntries` (`src/utils/zip.ts`) strictly zero-decompression (EOCD + Central Directory scan only).
  - Use native Web Crypto (`crypto.subtle`) only (`src/auth/ed25519.ts`). Do **not** add pure-JS polyfills or heavy npm dependencies.
  - Keep `BOT_INFO` populated in `wrangler.toml` `[vars]` (real non-zero `id` and `username` from Telegram `getMe`) so grammY skips cold-start `getMe()` HTTP calls.
- **Memory Ceiling (`128 MB` per isolate)**:
  - Telegram `.zip` and `.csv` uploads buffered for validation (`src/bot/ingest.ts`) must enforce `<= 19 MB` size guard before calling `fetch`.
  - Always bound `fetch` requests to `api.telegram.org` with `AbortSignal.timeout(10_000)` and handle failures with user-visible feedback.
  - Avoid building unbounded arrays/SQL batches in memory on `/api/node/commit/*` endpoints.
- **Subrequest (`50` / request) & Daily Request (`100,000` / day) Ceilings**:
  - Never call Telegram APIs inside loops without bounding iteration count.
  - `POST /api/node/heartbeat` must not call `bot.api.editMessageText` unless progress values meaningfully changed or an explicit state transition occurred (avoid redundant `message is not modified` subrequests every 10s).
  - Do not set Paid-only `[limits]` (like `cpu_ms > 10`) in `wrangler.toml`, as deployment on the Free Tier will fail.
- **Observability & Configuration**:
  - Enable both Workers Logs and Traces (`observability.enabled = true`, `observability.logs.enabled = true`, and `observability.traces.enabled = true` — top-level `enabled` alone does not enable traces) with sampling rates suited to Free Tier (0.5 GB/day ingestion, 7-day retention).
  - Emit structured JSON logs (`console.log(JSON.stringify({...}))` / `console.error(JSON.stringify({...}))`). Never log `BOT_TOKEN`, `JWT_SECRET`, `TG_WEBHOOK_SECRET`, `SETUP_SECRET`, or full `Authorization` headers.
  - Keep `compatibility_date` current (`YYYY-MM-DD`, e.g., `2026-12-11` for new deployments) and retain `"nodejs_compat"` in `compatibility_flags`. Prefer `wrangler.jsonc` when updating or migrating Wrangler config.
  - Keep binding types synced with `npx wrangler types` rather than letting a hand-written `Env` interface (`src/types.ts`) drift from Wrangler config.
  - Never use module-level mutable request state, `Math.random()` for tokens/IDs, or unawaited promises outside `ctx.waitUntil()`.

## 2. Cloudflare D1 Free Tier Constraints

- **Quotas**: `5M` rows read/day, `100k` rows written/day, `500 MB` max DB size, `50` D1 queries/invocation (`db.batch()` counts as 1 query), `100` bound parameters per SQL statement, `50 bytes` max `LIKE`/`GLOB` pattern length, `2 MB` max row/BLOB size, `100 KB` max SQL statement length.
- **Query Discipline**:
  - **Every** query must be supported by an index in `migrations/`. Avoid unindexed `LIKE '%...%'` full-table scans on growing tables like `tracks` (migrate `/find` search toward FTS5 or indexed prefix matching; always escape `%` and `_` and keep patterns `<= 50` UTF-8 bytes).
  - Chunk `IN (...)` parameter lists to `<= 80` bound parameters per statement (`src/api/node.ts`).
  - Use `db.batch([...])` to coalesce related reads/writes into 1 D1 invocation round-trip.
  - Do **not** run `DELETE FROM auth_nonces` or `DELETE FROM ui_state` cleanup on every hot `/api/node/*` request if avoidable — prefer a daily Cron Trigger (`[triggers]` `crons`, up to 5 free) or bounded/probabilistic cleanup to preserve daily D1 write quota.
- **Migrations**:
  - Never edit applied migration files (`0001_initial.sql`) after running `db:migrate:remote`. Always add sequential `0002_*.sql`, `0003_*.sql` files.
  - Keep `PRAGMA foreign_keys = ON;` semantics respected in `DELETE` order (`playlist_tracks` before `tracks`/`playlists`).

## 3. Security, Routing & Error Handling

- **Webhook & Setup Isolation (`src/index.ts`)**:
  - `/telegram/webhook` must validate `X-Telegram-Bot-Api-Secret-Token` via `webhookCallback(..., { secretToken: c.env.TG_WEBHOOK_SECRET })` before creating DB queries or processing updates.
  - `POST /setup` should use a dedicated `SETUP_SECRET` (separate from `TG_WEBHOOK_SECRET`), constant-time comparison (`crypto.subtle.timingSafeEqual`), and ideally be disabled/locked after initial setup.
  - Define global `app.onError(...)` and `app.notFound(...)` handlers returning safe JSON without stack traces.
- **Node Auth (`src/auth/ed25519.ts`, `src/api/node.ts`)**:
  - Always verify the Ed25519 signature **before** inserting into `auth_nonces` so unauthenticated requests cannot spam D1 writes.
  - Enforce `expires_at > nowSec()` on `/session/poll`, `/lease`, `/heartbeat`, and `requireActiveSession` — never issue JWTs or `BOT_TOKEN` for expired sessions.
  - Parse all request bodies inside `try/catch` and validate required fields/types (`Array.isArray`, finite numbers, enum literals) returning HTTP `400` on invalid input instead of throwing `500`.
  - Validate `Number.isInteger(id) && id > 0` for all parsed Telegram callback IDs before running D1 statements.
- **Telegram Formatting**:
  - Always use `parse_mode: "HTML"` with `esc()` on every user-controlled or external string (`title`, `artists`, `fileName`, `hostname`, `reason`).
  - Keep `splitHtmlSafely` within Telegram's 4096-char ceiling even when individual sections lack `\n\n`, and never split across open HTML tags (`<b>`, `<code>`, `<blockquote expandable>`).
