# Changelog

All notable changes to Melora are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [3.0.0] - 2026-12-15

### Added
- **Hybrid Lossless Audio Engine (`node/src/melora_node/engine/lossless/`)**:
  - Automatic cross-platform ID resolution (`CrossPlatformResolver`) via Songlink/Odesli + Deezer ISRC fallback cached in `~/.melora/v3/cache.db`.
  - Zero-config lossless mirror pool (`MirrorPool`) with latency sorting, adaptive exponential circuit breaker, optional HTTPS JSON manifest, and SSRF validation.
  - Optional first-party official accounts (`OfficialAccountPool`) supporting Tidal OAuth Device Code, Qobuz tokens, and Deezer ARL stored strictly in OS Keyring.
  - True lossless integrity verification (`verify_lossless_flac`) enforcing `fLaC` magic header, `>= 16-bit / 44.1 kHz`, duration tolerance, and `ffmpeg` decode checks.
- **Dual FLAC / ALAC Output Pipeline (`node/src/melora_node/engine/media.py`, `local_lib.py`, `sync_pipeline.py`)**:
  - Archives verified, richly tagged native `.flac` masters locally in `~/.melora/v3/vault` while encoding **16-bit / 44.1 kHz ALAC `.m4a`** (`<= 48 MB`, stepping down to AAC only for oversized tracks) for Telegram upload.
- **Tauri v2 + React + Tailwind CSS v4 Desktop App (`desktop/`) & Authenticated Sidecar (`node/src/melora_node/sidecar.py`)**:
  - Clean-slate Swiss-minimal desktop UI with 4 focused screens (**Sync**, **Sources**, **Library**, **Settings**), Light/Dark themes, inline Telegram handshake banner, live SSE progress, collapsible activity drawer, searchable FLAC vault explorer, and native system tray.
  - Loopback-only (`127.0.0.1`) HTTP + SSE Python sidecar authenticated with per-launch 256-bit Bearer tokens passed via stdin and strict non-wildcard origin allowlists.

### Removed
- **Clean-Slate v3.0 Break (Zero v2 Node Backward Compatibility)**:
  - Removed legacy Tkinter GUI (`gui/`), legacy external CLI provider / plugin loader (`engine/providers/`), PyInstaller Tkinter updater (`updater.py`, `node/packaging/`), and v2 config migration shims while keeping Cloudflare Worker (`worker/`) 100% wire-compatible.

## [2.3.2] - 2026-12-15

### Added
- **Shell-Safe Custom External CLI Audio Provider (`node/src/melora_node/engine/providers/cli_provider.py`, `base.py`, `config.py`, `cli.py`)**:
  - Added `ExternalCliProvider` executing user-configured CLI commands strictly with `shell=False` and post-split per-argument placeholder substitution (`{spotify_url}`, `{uri}`, `{track_id}`, `{isrc}`, `{title}`, `{artist}`, `{album}`, `{out_dir}`), preventing command injection from special characters in track metadata.
  - Selects the best produced audio file inside `{out_dir}` (preferring lossless FLAC/WAV/ALAC/AIFF), packages it via Melora's 16-bit ALAC / 48 MB pipeline, and falls back cleanly to YouTube Music and Tier 2.8 `yt-dlp` on non-zero exit, timeout, or miss.
  - Added an inline **Test** button in the desktop **Settings** dialog (`validate_cli_command`) checking command quoting syntax, verifying executable resolution on `PATH` or disk, and displaying a safe dry-run argument preview, plus `melora-node config --provider-cmd` and `--provider-timeout` (`30–600s`).
- **Read-Only Priority-0 Lossless Watch Folder (`node/src/melora_node/engine/local_lib.py`, `runner.py`, `config.py`, `cli.py`, `gui/dialogs.py`)**:
  - Added `lossless_watch_dir` (and `melora-node config --watch-dir`) so any external folder populated with FLAC/WAV/ALAC/AIFF masters is indexed at Priority 0 alongside `~/.melora/cache` without modifying the watch folder.
- **Desktop Plugins Management UI & Sample Plugin Generator (`node/src/melora_node/gui/dialogs.py`, `cli_provider.py`)**:
  - Added an **Audio Plugins** row inside **Settings** showing active `~/.melora/plugins/*.py` count, **Open Plugins Folder**, and **Write Sample Plugin** (writes an inactive `_sample_provider.py.example` template ready to customize).
- **In-App Ed25519 Key Rotation (`node/src/melora_node/gui/dialogs.py`, `gui/app.py`)**:
  - Added a **Generate New Key** button directly inside the **Public Key** dialog (with confirmation prompt) to rotate the OS-Keyring Ed25519 keypair and update `~/.melora/config.json` without leaving the desktop app.

### Fixed
- **HiDPI Dialog Clipping on Windows/Linux Scaling (`node/src/melora_node/gui/dialogs.py`)**:
  - Replaced fixed pixel heights and non-resizable dialog locks with content-driven auto-sizing (`winfo_reqwidth()` / `winfo_reqheight()` clamped to the active monitor work area + `resizable(True, True)`) across `SetupDialog`, `SettingsDialog`, `PublicKeyDialog`, and `UpdateDialog` so bottom action buttons such as **Generate Ed25519 Key & Save** and **Save Settings** are never clipped at 125%–200% DPI scaling.

## [2.3.1] - 2026-12-14

### Changed
- **50 MB Telegram Bot Upload Ceiling & Full-Length 16-Bit ALAC (`node/src/melora_node/engine/media.py`, `tg_upload.py`, `sync_pipeline.py`)**:
  - Raised `MAX_UPLOAD_BYTES` to **48 MB** (strictly under Telegram's 50 MB bot `sendAudio` upload limit) while decoupling `MAX_BOT_GETFILE_BYTES = 19 MB` strictly for Telegram's separate 20 MB `getFile` download cap.
  - Raised `ALAC_SKIP_DURATION_SEC` from `180s` to `450s` (~7.5 minutes) and aligned the ALAC byte budget with the full 48 MB upload ceiling so studio lossless masters (FLAC, WAV, ALAC, AIFF, and direct lossless URLs) upload as true **16-bit/44.1kHz ALAC (`.m4a`)**, falling back smoothly through the adaptive `320k -> 256k -> 192k -> 160k -> 128k` AAC ladder only when lossless exceeds 48 MB.
  - Increased Telegram upload HTTP timeout from `120s` to `300s` (with pre-upload 48 MB guard) so 20–48 MB lossless uploads complete reliably on slower residential uplinks.
  - Updated `#backend` -> local backfill to skip tracks `> 19 MB` cleanly (respecting Telegram's 20 MB `getFile` download limit) and emit one concise per-playlist summary note while reusing `#backend` `file_id`s seamlessly in Telegram and relying on the persistent `~/.melora/cache` copy on the uploading machine.

## [2.3.0] - 2026-12-14

### Added
- **Audiophile `.m4a` Packaging Targeting 10–15 MB (`<= 19 MB` Bot-Safe Ceiling) (`node/src/melora_node/engine/media.py`)**:
  - Enforced `MAX_BOT_SAFE_BYTES = 19 MB` (strictly under Telegram's 20 MB bot `getFile` limit) and `TARGET_AUDIO_MAX_BYTES = 15 MB` across local lossless transcoding and YouTube packaging.
  - Preserves 16-bit ALAC (`.m4a`) whenever lossless audio fits `<= 15 MB`, and encodes larger lossless masters or high-bitrate non-AAC streams using an adaptive AAC bitrate ladder (`320k -> 256k -> 192k -> 160k -> 128k`) so high-fidelity tracks land cleanly in the 10–15 MB target window while never exceeding 19 MB.
  - Upgraded `yt-dlp` audio stream preference to select `>= 256k` M4A first, then `>= 160k` Opus/WebM transcoded cleanly to high-bitrate AAC `.m4a`, then `>= 128k` M4A copy.
- **Tier 2.8 `yt-dlp` YouTube Search & Download-Time Alternate Fallback (`node/src/melora_node/engine/matcher.py`, `node/src/melora_node/engine/sync_pipeline.py`)**:
  - Added `TrackMatcher` Tier 2.8 fallback querying YouTube via `yt-dlp` (`ytsearch5`) whenever YouTube Music tiers miss, reusing Melora's duration, version-token, and fuzzy title/artist scoring.
  - Added automatic download-time recovery (`find_ytdlp_fallback`) in both prefetch and foreground sync paths so an unavailable/blocked primary YouTube Music video automatically retries with an alternate YouTube match before dead-lettering.
- **Persistent Cross-Run Local Cache, Automatic Higher-Quality Replacement, & Root `melora.json` Manifest (`node/src/melora_node/engine/local_lib.py`, `config.py`, `runner.py`, `gui/dialogs.py`, `cli.py`)**:
  - Enabled persistent local caching by default (`~/.melora/cache`, `playlist` layout, `auto_upgrade_local_lossless = True`) so tracks survive across runs and never need re-downloading.
  - Stores deduplicated canonical audio in `<cache_root>/.cache/`, maintains ordered hardlinked `<cache_root>/<Playlist Name>/001 - Artist - Title.<ext>` folders, and writes a unified root `<cache_root>/melora.json` manifest (schema v2) tracking both `"cache"` track quality metadata and `"playlists"` memberships.
  - Automatically replaces lower-quality cached copies (both lossy -> lossless and lower -> higher bitrate) without ever downgrading lossless or higher-quality files.

### Changed
- **Fast Windows & Linux Release Pipeline (`.github/workflows/release.yml`, `node/packaging/melora_node.spec`)**:
  - Scoped automated desktop release builds strictly to **Windows (`windows-x64`)** and **Linux (`linux-x64`)** (removing slow macOS runner queue delays).
  - Replaced eager `collect_submodules("yt_dlp.extractor")` (~1,800 module imports at spec time) with static `yt_dlp` extractor hidden imports in `melora_node.spec`, added GitHub Actions `pip` caching (`--prefer-binary`), multithreaded Windows `7z` compression, workflow concurrency cancellation, and explicit job timeouts (`20m` build / `10m` publish).

## [2.2.3] - 2026-12-14

### Added
- **Automatic Worker D1 Schema Self-Healing (`worker/src/db/schema_guard.ts`, `worker/src/index.ts`, `worker/src/api/node.ts`, `worker/src/workflows/soft_rebuild.ts`)**:
  - Added an isolate-cached, single-flight cold-start schema guard (`ensureSchemaReady`) that checks additive v2.2+ D1 columns (`playlists.header_msg_id`, `playlists.description`, `playlists.icon_custom_emoji_id`), tables (`d1_usage_daily`, `track_reactions`), and indexes (`idx_pt_fe_msg`) in a single read-only metadata batch.
  - Automatically repairs any missing additive schema elements with idempotent `ALTER TABLE` (tolerating concurrent `duplicate column name` races) and `CREATE TABLE/INDEX IF NOT EXISTS` statements, logging a structured `schema_self_healed` event so GitHub-connected Cloudflare auto-deploys never crash with `no such column` or `no such table` errors.
  - Incurs **0 D1 writes** on healthy databases and **0 D1 reads/writes** on warm isolate requests, clears cached state on transient D1 failures for clean retries, and keeps `/health` completely D1-free.

### Changed
- **Documentation & Release Defaults (`README.md`, `.github/workflows/release.yml`)**:
  - Documented both Cloudflare Workers Builds' recommended `npm run deploy:migrate` deploy command and the new automatic cold-start self-healing safety net; updated default `workflow_dispatch` release tag to `v2.2.3`.

## [2.2.2] - 2026-12-14

### Added
- **Smart 48-Hour Deletion Gate for Cloud Soft Rebuild (`worker/src/workflows/soft_rebuild.ts`, `worker/src/bot/commands/playlists.ts`)**:
  - Cloud Soft Rebuild now checks existing `playlist_tracks.posted_at` against Telegram's 47-hour safe deletion window. Playlists whose messages are all under 47 hours old rebuild **in place** inside the same topic via `deleteMessages` + fresh 10-track bundles—preserving the topic, custom icon, pinned header, and topic deep link (with automatic fallback to topic rotation if Telegram rejects any deletion).
  - The `/playlists → Soft Rebuild` confirmation screen previews whether the run will execute `In-Place (<47h)` or `Topic Rotation (48h+ gate)`.
- **Persistent Custom Topic Icons via Auto-Capture & `Set Icon` (`worker/migrations/0011_topic_custom_icons.sql`, `worker/src/bot/bot.ts`, `worker/src/bot/commands/playlists.ts`, `node/src/melora_node/engine/`)**:
  - Added `playlists.icon_custom_emoji_id` D1 column (migration `0011`) to remember user-chosen Telegram topic icons across 48h+ topic rotations on both Cloud Soft Rebuild and Local Media Node.
  - Added a `message:forum_topic_edited` listener in the Frontend supergroup to automatically capture custom topic icon changes made directly in Telegram.
  - Added a **Set Icon** / **Clear Icon** button inside `/playlists → <Playlist>` supporting both Telegram Premium `custom_emoji` entities and standard emojis resolved via `getForumTopicIconStickers()`, immediately applying and persisting the icon.

### Changed
- **GitHub Release Naming (`.github/workflows/release.yml`)**:
  - Updated automated GitHub Release titles to `Melora Node <tag>` (e.g., `Melora Node v2.2.2`).

## [2.2.1] - 2026-12-14

### Fixed
- **Telegram iOS Stuck `(Syncing)` Topic Title & Yellow Icon Lock (`worker/src/workflows/soft_rebuild.ts`, `node/src/melora_node/engine/bundler.py`)**:
  - Replacement topics during Cloud Soft Rebuild and Local Media Node Zero-Downtime Topic Rotation are now created directly with the playlist's final clean display name and mood color (Blue/Red/Purple) instead of `<Name> (Syncing)` in Yellow.
  - Eliminated the post-cutover `editForumTopic` rename call, preventing Telegram iOS from caching stale `(Syncing)` titles indefinitely and eliminating noisy `"Melora changed the topic name..."` service messages.
- **Skipped GitHub Release Job on Manual `workflow_dispatch` Runs (`.github/workflows/release.yml`)**:
  - Switched the `publish` job condition from `github.event.inputs.publish_release == true` (string vs. boolean mismatch) to GitHub Actions' typed `inputs.publish_release` context, standardized `inputs.tag_name`, and pinned `target_commitish: ${{ github.sha }}` so manual release runs publish cleanly to the exact built commit.

### Changed
- **In-Header Syncing Status (`worker/src/bot/headers.ts`, `node/src/melora_node/engine/models.py`, `node/src/melora_node/engine/tg_upload.py`)**:
  - Message #1's pinned playlist header card now displays `Status · Syncing...` while replacement bundles are publishing, then updates cleanly in place to `Last Synced · <tg-time>` once D1 commits and cutover completes.

## [2.2.0] - 2026-12-14

### Added
- **Verified GitHub Releases Auto-Updater (`node/src/melora_node/updater.py`)**:
  - Checks GitHub Releases on desktop startup (configurable via `github_repo` and `auto_check_updates`) and prompts before installing via the new `UpdateDialog` (plus a manual **Updates** header button and `melora-node update [--check] [--repo owner/repo]` CLI command).
  - Enforces HTTPS-only GitHub download hosts, strict SHA-256 verification against `SHA256SUMS.txt` using constant-time comparison, zip-slip / tar path-traversal confinement, and safe OS-specific swap-and-relaunch scripts for frozen PyInstaller builds (with `git pull && pip install -e ./node` guidance for source installs).
- **3-Tier Cloudflare D1 Free Tier Circuit Breaker (`worker/src/db/quota.ts`, migration `0008`)**:
  - Tracks daily D1 row reads/writes and database size across `green` / `yellow` / `red` tiers with adaptive heartbeat intervals (`20s` / `45s` / `60s`), automatic progress-card throttling, HTTP `503 quota_exceeded` signaling, and `/status` quota diagnostics.
- **Cloud Soft Rebuild Workflow (`worker/src/workflows/soft_rebuild.ts`)**:
  - Serverless Cloudflare Workflow executing zero-downtime Frontend Soft Rebuilds directly from `#backend` `file_id`s with a dual-plane lock (`cloud_busy`) preventing concurrent local node leasing conflicts.
- **Pinned Showcase Headers & Frontend Lobby Index (`worker/src/bot/headers.ts`, migrations `0008`–`0009`)**:
  - Automatic Message #1 pinned playlist stat cards (tracks, runtime, size, quality mix, live `<tg-time>` sync timestamp) and a pinned Frontend Lobby index with direct deep links to every active playlist topic.
- **Discovery & Native Telegram Reactions (`worker/src/bot/commands/random.ts`, migration `0010`)**:
  - Added `/random` weighted discovery across `#backend` tracks using native Telegram `message_reaction` scoring (`track_reactions`) with instant play/reroll controls.
- **Local Library Quality Auto-Upgrade, `vault` Layout, & Playlist Sync (`node/src/melora_node/engine/local_lib.py`)**:
  - Compares local master quality (lossless FLAC/WAV/ALAC/AIFF or high-bitrate lossy) against cached `#backend` tracks (`auto_upgrade_local_lossless`), upgrades `#backend`, and fans out updates across all affected Frontend playlists in place via `editMessageMedia`.
  - Added `vault` archive layout, ordered hardlinked playlist folders tracked by a unified `melora.json` manifest, and optional `.m3u8` export.
- **Surgical In-Place `editMessageMedia` Updates (`bundler.py`, `/api/node/playlist/patch-tracks`)**:
  - Swaps up to 10 changed tracks in place without triggering full topic rotation or hitting Telegram's 48-hour delete cutoff.
- **External Audio Provider Plugin Hook (`node/src/melora_node/engine/providers/`)**:
  - Safe optional plugin loader discovering `AudioProvider` modules in `~/.melora/plugins/*.py`.
- **Direct Audio URL & Telegram File Overrides (`media.py`, `ingest.ts`, `job_handlers.py`)**:
  - Supports replying to `#dead-letter` or `#backend` tracks with a direct HTTPS audio link (protected by SSRF/private-IP validation) or an uploaded audio file (with cloud hot-swap for Telegram files `<= 20 MB`).
- **Rich MP4 Metadata Tagging & Cookie Validation (`parser.py`, `media.py`)**:
  - Parses Exportify genre, record label, copyright, and BPM/tempo fields into MP4 atoms when `richMetadata` is enabled; validates Netscape `cookies.txt` YouTube auth tokens and expiry.

### Changed
- **Emoji-Free Minimal UI Across Bot & Desktop App**:
  - Removed all decorative UI emojis from Telegram inline buttons, command headers, status cards, changelogs, forum topics (color-only `topics.ts` / `topics.py`), CLI output, and Tkinter Desktop GUI while preserving native Telegram `message_reaction` emoji scoring for `/random`.
- **Frontend Rate Limiter Tuning**: Updated Frontend sliding-window bucket to `20 slots / 64.0s` so back-to-back 10-track `sendMediaGroup` bundles publish smoothly while absorbing clock skew.
- **Release Workflow & Packaging**: Updated `node/packaging/melora_node.spec` hiddenimports and `.github/workflows/release.yml` to support publishing Windows, macOS, and Linux bundles + `SHA256SUMS.txt` on both tag pushes (`v*`) and manual `workflow_dispatch`.
- **Migrations**: Added D1 migrations `0007_maintenance_indexes.sql`, `0008_header_and_quota.sql`, `0009_v25_showcase_and_metadata.sql`, and `0010_reactions_and_random.sql`.

## [2.1.0] - 2026-12-13

### Added
- **Tkinter Desktop Application (`melora-node` / `melora-node gui`)**: Clean, accessible standard-library `tkinter` + `ttk` desktop product with zero extra GUI dependencies, first-run Worker `/health` check & Ed25519 pairing wizard, Settings editor, Public Key copy dialog, live dual progress bars, and filterable/exportable event log.
- **Multi-OS GitHub Releases & CI**: Added `.github/workflows/ci.yml` (Worker typecheck + Vitest, Python compileall + pytest) and `.github/workflows/release.yml` building standalone PyInstaller bundles for Windows (`x64`), macOS (`arm64`), and Linux (`x64`) with `SHA256SUMS.txt`.
- **Configurable Lookahead Depth**: Added `prefetch_depth` (`1–4`, default `2`) in `NodeConfig`, Settings dialog, and `melora-node config --prefetch-depth`.
- **Open-Source Starter Config & Docs**: Added `worker/wrangler.example.jsonc`, `SECURITY.md`, `CHANGELOG.md`, and GitHub Issue / PR templates.

### Changed
- **Modular Python Sync Engine**: Decomposed `node/src/melora_node/engine/runner.py` into `models.py`, `sync_pipeline.py`, `job_handlers.py`, and `runner.py` while preserving backward-compatible exports.
- **Engine & Worker Parallelism**:
  - Parallelized uncached audio tag inspection in `LocalLibraryIndex.scan()` with a bounded `ThreadPoolExecutor`.
  - Parallelized missing-playlist state lookups in `_detect_rename_candidate()` using `asyncio.gather` bounded by `asyncio.Semaphore(4)`.
  - Coalesced Worker ZIP ingest D1 metadata lookups (`listPlaylists` + `getActiveIgnorePatterns`) via `Promise.all`.
- **CLI Entrypoint**: `melora-node` now launches the Tkinter desktop app by default; `--cli` (alias `--plain`) runs headless monochrome terminal streaming.

### Removed
- Removed the `textual` dependency and `node/src/melora_node/tui/` package in favor of the standard-library Tkinter desktop app and headless CLI.

## [2.0.0] - 2026-03-01

### Added
- Split-plane architecture separating the Cloudflare Worker + D1 Control Plane (`worker/`) from the Python 3.12+ Local Media Node (`node/`).
- Zero-trust Ed25519 request signing with replay nonces, OS Keyring private key storage, and 1-tap Telegram approval unlocking a RAM-only `SessionVault`.
- Zero-decompression Exportify ZIP central-directory inspection in Cloudflare Workers.
- Priority-0 local lossless/M4A library indexing, 3-tier YouTube Music matching, 10-track Telegram audio bundles, and Zero-Downtime Topic Rotation for the 48-hour Telegram delete window.
