# Contributing to Melora

Thank you for contributing to Melora! Because Melora splits its **Control Plane** (`worker/`) and **Execution Plane** (`node/`), keep these repository invariants in mind before opening a pull request.

## Repository Structure

- `worker/` — Cloudflare Worker (TypeScript, Hono, grammY, D1 SQLite)
- `node/` — Local Media Node (Python 3.12+, Tkinter + ttk desktop app, Typer CLI, `ytmusicapi`, `yt-dlp`, `mutagen`)

## Key Engineering Rules

1. **Keep the Split Plane Strict**:
   - Never run media downloading, `yt-dlp`, `ffmpeg`, or heavy archive decompression inside `worker/`.
   - Keep `BOT_TOKEN` and secrets out of `wrangler.jsonc`, `.dev.vars.example`, and node config files (`~/.melora/config.json`).
2. **Cryptographic Contract Lockstep**:
   - Any changes to `/api/node/*` signature headers, canonical signing strings, or nonce TTLs must update both `worker/src/auth/ed25519.ts` and `node/src/melora_node/auth.py` together.
3. **Database Schema Sync**:
   - New SQL migrations in `worker/migrations/` must update `worker/src/types.ts`, `worker/src/db/queries.ts`, and affected client payloads in `node/src/melora_node/api_client.py` and `node/src/melora_node/engine/`.
4. **Conventional Commit Headers**:
   - Use concise, descriptive commit headers following [Conventional Commits](https://www.conventionalcommits.org/) (for example: `feat(node): add Tkinter desktop app`, `fix(worker): coalesce ZIP ingest D1 queries`).

## Verification Before Submitting a PR

Run all checks locally:

```bash
# Worker checks
cd worker
npm ci
npm run typecheck
npm test

# Node checks (requires Python 3.12+ and ffmpeg on PATH)
cd ../node
pip install -e ".[dev]"
python -m compileall -q src
pytest -v
```
