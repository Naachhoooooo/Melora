# Changelog

All notable changes to Melora are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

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
