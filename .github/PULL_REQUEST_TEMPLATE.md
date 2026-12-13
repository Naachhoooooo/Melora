## Summary

- What changed and why?

## Component Scope

- [ ] `worker/` (Cloudflare Worker + D1)
- [ ] `node/` (Python Local Media Node / Tkinter Desktop App)
- [ ] `.github/` or Documentation

## Verification Checklist

- [ ] `worker/`: `npm run typecheck` and `npm test` pass
- [ ] `node/`: `python -m compileall -q src` and `pytest -v` pass
- [ ] No secrets, tokens, or personal chat IDs committed
- [ ] Split-plane invariants (`AGENTS.md`) preserved
