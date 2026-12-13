# Security Policy

## Security Architecture

Melora is engineered around a strict **zero-trust split-plane model**:

1. **Worker Secrets Stay on Cloudflare**: `BOT_TOKEN`, `OWNER_ID`, `TG_WEBHOOK_SECRET`, `JWT_SECRET`, and `SETUP_SECRET` live exclusively in Cloudflare Worker Secrets (Dashboard → Settings → Variables and Secrets) and are never committed to `wrangler.jsonc` or source control.
2. **Single-Owner Telegram Enforcement**: Every Telegram webhook update verifies `X-Telegram-Bot-Api-Secret-Token` and enforces `ctx.from.id === OWNER_ID` before accessing D1 state.
3. **Asymmetric Ed25519 Node Authentication**: Every `/api/node/*` request is signed with an Ed25519 private key stored strictly in the host OS Keyring (`keyring`). Each request carries a fresh timestamp and 16-byte random nonce validated against D1 `auth_nonces` to prevent replay attacks.
4. **Ephemeral RAM-Only Session Vault**: Connecting a local node requires explicit 1-tap approval in Telegram DM. The short-lived `session_jwt` and `BOT_TOKEN` are held strictly in RAM (`SessionVault`), redacted from `__repr__`/logs, and zeroed on disconnect or crash.
5. **Safe Media Execution**: External tools (`ffmpeg`) execute with explicit argument lists (`shell=False`) and timeouts. Staging files under `~/.melora/staging/` are purged on startup and shutdown.

## Reporting a Vulnerability

If you discover a security issue, **please do not open a public GitHub issue**. Instead, report it privately via GitHub Security Advisories (**Security → Advisories → Report a vulnerability**) or contact the repository maintainer directly with:

- Affected component (`worker/` or `node/`) and version
- Reproduction steps or proof of concept
- Suggested mitigation (if known)

We will acknowledge reports promptly and coordinate a fix before public disclosure.
