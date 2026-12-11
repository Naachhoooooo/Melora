import { Env } from "../types";

const enc = new TextEncoder();
const NONCE_RE = /^[a-fA-F0-9_-]{16,64}$/;

export function b64ToBytes(b64: string): Uint8Array {
  const norm = b64.replace(/-/g, "+").replace(/_/g, "/");
  const pad = norm.length % 4 === 0 ? "" : "=".repeat(4 - (norm.length % 4));
  const bin = atob(norm + pad);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

export function bytesToB64Url(bytes: Uint8Array): string {
  let bin = "";
  for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]!);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

export async function sha256Hex(data: string | Uint8Array): Promise<string> {
  const bytes = typeof data === "string" ? enc.encode(data) : data;
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return [...new Uint8Array(digest)]
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
}

/** Constant-time string comparison hashing both inputs first to prevent length leaks. */
export async function timingSafeEqualStr(provided: string, expected: string): Promise<boolean> {
  if (!provided || !expected) return false;
  const [providedHash, expectedHash] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(provided)),
    crypto.subtle.digest("SHA-256", enc.encode(expected)),
  ]);
  return crypto.subtle.timingSafeEqual(providedHash, expectedHash);
}

export function randomHex(byteLen = 16): string {
  const buf = new Uint8Array(byteLen);
  crypto.getRandomValues(buf);
  return [...buf].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export async function verifyEd25519Signature(
  publicKeyB64: string,
  signatureB64: string,
  message: string
): Promise<boolean> {
  try {
    const pubBytes = b64ToBytes(publicKeyB64);
    const sigBytes = b64ToBytes(signatureB64);
    if (pubBytes.length !== 32 || sigBytes.length !== 64) return false;
    const key = await crypto.subtle.importKey(
      "raw",
      pubBytes,
      { name: "Ed25519" },
      false,
      ["verify"]
    );
    return await crypto.subtle.verify("Ed25519", key, sigBytes, enc.encode(message));
  } catch {
    return false;
  }
}

export interface VerifiedNodeRequest {
  keyId: string;
  bodyText: string;
  trustedUntil: number | null;
}

export async function verifySignedNodeRequest(
  env: Env,
  req: Request
): Promise<{ ok: true; data: VerifiedNodeRequest } | { ok: false; status: number; error: string }> {
  const keyId = req.headers.get("X-Node-KeyId") ?? "";
  const tsStr = req.headers.get("X-Node-Timestamp") ?? "";
  const nonce = req.headers.get("X-Node-Nonce") ?? "";
  const sigB64 = req.headers.get("X-Node-Signature") ?? "";

  if (!keyId || !tsStr || !nonce || !sigB64) {
    return { ok: false, status: 401, error: "Missing signature headers" };
  }

  if (!/^\d+$/.test(tsStr)) {
    return { ok: false, status: 401, error: "Invalid timestamp" };
  }
  const ts = Number(tsStr);
  const now = Math.floor(Date.now() / 1000);
  if (!Number.isFinite(ts) || Math.abs(now - ts) > 30) {
    return { ok: false, status: 401, error: "Timestamp skew exceeded (>30s)" };
  }
    if (!NONCE_RE.test(nonce)) {
      return { ok: false, status: 401, error: "Invalid nonce" };
    }

    const keyRow = await env.DB.prepare(
      "SELECT key_id, public_key_b64, revoked_at, trusted_until FROM node_keys WHERE key_id = ?"
    )
      .bind(keyId)
      .first<{ key_id: string; public_key_b64: string; revoked_at: number | null; trusted_until: number | null }>();

    if (!keyRow || keyRow.revoked_at !== null) {
      return { ok: false, status: 401, error: "Unknown or revoked node key" };
    }

    const bodyText = await req.text();
    const bodyHash = await sha256Hex(bodyText);
    const url = new URL(req.url);
    const pathWithQuery = `${url.pathname}${url.search}`;
    const canonical = `${req.method.toUpperCase()}\n${pathWithQuery}\n${tsStr}\n${nonce}\n${bodyHash}`;

    // Verify cryptographic signature BEFORE mutating auth_nonces to block unauthenticated D1 write spam
    const valid = await verifyEd25519Signature(keyRow.public_key_b64, sigB64, canonical);
    if (!valid) {
      return { ok: false, status: 401, error: "Invalid Ed25519 signature" };
    }

    try {
      await env.DB.prepare(
        "INSERT INTO auth_nonces (nonce, purpose, expires_at) VALUES (?, 'node_sig', ?)"
      )
        .bind(nonce, now + 90)
        .run();
    } catch {
      return { ok: false, status: 401, error: "Replay nonce detected" };
    }

    return {
      ok: true,
      data: {
        keyId,
        bodyText,
        trustedUntil: keyRow.trusted_until ?? null,
      },
    };
  }

  export interface SessionClaims {
    sid: string;
    kid: string;
    exp: number;
  }

  async function importHmacKey(secret: string): Promise<CryptoKey> {
    return crypto.subtle.importKey(
      "raw",
      enc.encode(secret),
      { name: "HMAC", hash: "SHA-256" },
      false,
      ["sign", "verify"]
    );
  }

  export async function signSessionJwt(secret: string, claims: SessionClaims): Promise<string> {
    const header = bytesToB64Url(enc.encode(JSON.stringify({ alg: "HS256", typ: "JWT" })));
    const payload = bytesToB64Url(enc.encode(JSON.stringify(claims)));
    const input = `${header}.${payload}`;
    const key = await importHmacKey(secret);
    const sig = new Uint8Array(await crypto.subtle.sign("HMAC", key, enc.encode(input)));
    return `${input}.${bytesToB64Url(sig)}`;
  }

  export async function verifySessionJwt(
    secret: string,
    token: string
  ): Promise<SessionClaims | null> {
    try {
      const parts = token.split(".");
      if (parts.length !== 3) return null;
      const [header, payload, sigB64] = parts as [string, string, string];
      const key = await importHmacKey(secret);
      const ok = await crypto.subtle.verify(
        "HMAC",
        key,
        b64ToBytes(sigB64),
        enc.encode(`${header}.${payload}`)
      );
      if (!ok) return null;
      const claims = JSON.parse(new TextDecoder().decode(b64ToBytes(payload))) as SessionClaims;
      const now = Math.floor(Date.now() / 1000);
      if (!claims.sid || !claims.kid || claims.exp <= now) return null;
      return claims;
    } catch {
      return null;
    }
  }
