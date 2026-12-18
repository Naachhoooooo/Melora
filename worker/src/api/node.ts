import { Hono, type Context } from "hono";
import { InlineKeyboard } from "grammy";
import { Env, NodeSessionRow } from "../types";
import {
  randomHex,
  signSessionJwt,
  verifySessionJwt,
  verifySignedNodeRequest,
} from "../auth/ed25519";
import {
  getControlSettings,
  getGroupConfig,
  getIgnoreFilters,
  getSyncSettings,
  getUiState,
  KEY_TRUST_TTL_SEC,
  listPlaylists,
  nowSec,
  saveUiState,
  setSetting,
} from "../db/queries";
import {
  extractD1Meta,
  getQuotaStatus,
  maybeSendQuotaAlert,
  recordD1Usage,
} from "../db/quota";
import { ensureSchemaReady } from "../db/schema_guard";
import { logInfo, logWarn } from "../utils/log";
import { createBot } from "../bot/bot";
import {
  formatLiveRelativeTime,
  type FrontendReportSection,
  renderFrontendReleaseHtml,
  upsertFrontendLobbyCard,
  upsertPlaylistHeaderCard,
} from "../bot/headers";
import {
  esc,
  formatFileSize,
  menuHeader,
  renderProgressBar,
  renderStageChecklist,
  resolveSyncCardTargets,
  type StageStep,
} from "../bot/ui";

const HARD_REBUILD_ROTATE_STEPS: readonly StageStep[] = [
  { key: "downloading", label: "Downloading" },
  { key: "converting", label: "Converting" },
  { key: "uploading", label: "Uploading" },
  { key: "creating_topic", label: "New Topic Creation" },
  { key: "rotating_topic", label: "Topic Rotation" },
  { key: "deleting_old_topic", label: "Old Topic Deletion" },
];

const HARD_REBUILD_INPLACE_STEPS: readonly StageStep[] = [
  { key: "downloading", label: "Downloading" },
  { key: "converting", label: "Converting" },
  { key: "uploading", label: "Uploading" },
  { key: "clearing_messages", label: "Clearing Existing Messages" },
  { key: "republishing", label: "Republishing Tracks" },
  { key: "updating_header", label: "Updating Pinned Header" },
];

const SOFT_REBUILD_ROTATE_STEPS: readonly StageStep[] = [
  { key: "creating_topic", label: "New Topic Creation" },
  { key: "rotating_topic", label: "Topic Rotation" },
  { key: "deleting_old_topic", label: "Old Topic Deletion" },
];

const SOFT_REBUILD_INPLACE_STEPS: readonly StageStep[] = [
  { key: "clearing_messages", label: "Clearing Existing Messages" },
  { key: "republishing", label: "Republishing Tracks" },
  { key: "updating_header", label: "Updating Pinned Header" },
];

const BACKEND_ROTATION_STEPS: readonly StageStep[] = [
  { key: "creating_backend_topic", label: "New #backend Topic Creation" },
  { key: "migrating_backend", label: "Migrating Active Archive" },
  { key: "switching_backend_topic", label: "Switching #backend Pointer" },
  { key: "deleting_old_backend_topic", label: "Deleting Old #backend Topic" },
];

function isRotationModePayload(payloadJson: string | null | undefined): boolean {
  if (!payloadJson) return false;
  try {
    const parsed = JSON.parse(payloadJson) as { rotation_mode?: unknown };
    return parsed.rotation_mode === "rotate";
  } catch {
    return false;
  }
}

function resolveRebuildStepsAndPhase(
  jobType: string,
  payloadJson: string | null | undefined,
  rawPhase: string | undefined,
  rawStage: string | undefined
): { steps: readonly StageStep[]; activePhase: string } {
  const explicit = (rawPhase ?? "").trim().toLowerCase();
  const low = (rawStage ?? "").toLowerCase();

  let useRotate = isRotationModePayload(payloadJson);
  if (
    explicit === "clearing_messages" ||
    explicit === "republishing" ||
    explicit === "updating_header"
  ) {
    useRotate = false;
  } else if (
    explicit === "creating_topic" ||
    explicit === "rotating_topic" ||
    explicit === "deleting_old_topic"
  ) {
    useRotate = true;
  } else if (
    low.includes("clearing existing") ||
    low.includes("republishing tracks") ||
    low.includes("pinned header")
  ) {
    useRotate = false;
  } else if (
    low.includes("new topic") ||
    low.includes("topic rotation") ||
    low.includes("old topic deletion")
  ) {
    useRotate = true;
  }

  const steps =
    jobType === "hard_rebuild"
      ? useRotate
        ? HARD_REBUILD_ROTATE_STEPS
        : HARD_REBUILD_INPLACE_STEPS
      : useRotate
        ? SOFT_REBUILD_ROTATE_STEPS
        : SOFT_REBUILD_INPLACE_STEPS;

  const validKeys = new Set(steps.map((s) => s.key));
  if (explicit && validKeys.has(explicit)) {
    return { steps, activePhase: explicit };
  }

  if (useRotate) {
    if (low.includes("deleting old") || low.includes("old topic deletion") || low.includes("cleanup")) {
      return { steps, activePhase: "deleting_old_topic" };
    }
    if (low.includes("rotat") || low.includes("publishing")) {
      return { steps, activePhase: "rotating_topic" };
    }
    if (low.includes("new topic") || low.includes("creating topic")) {
      return { steps, activePhase: "creating_topic" };
    }
  } else {
    if (low.includes("header")) return { steps, activePhase: "updating_header" };
    if (low.includes("republish") || low.includes("publishing")) {
      return { steps, activePhase: "republishing" };
    }
    if (low.includes("clearing")) return { steps, activePhase: "clearing_messages" };
  }

  if (jobType === "hard_rebuild") {
    if (low.includes("upload")) return { steps, activePhase: "uploading" };
    if (low.includes("convert") || low.includes("alac") || low.includes("tag") || low.includes("encod")) {
      return { steps, activePhase: "converting" };
    }
    return { steps, activePhase: "downloading" };
  }
  return { steps, activePhase: useRotate ? "creating_topic" : "clearing_messages" };
}

function resolveBackendRotationPhase(
  rawPhase: string | undefined,
  rawStage: string | undefined
): string {
  const explicit = (rawPhase ?? "").trim().toLowerCase();
  if (BACKEND_ROTATION_STEPS.some((s) => s.key === explicit)) return explicit;
  const low = (rawStage ?? "").toLowerCase();
  if (low.includes("delet")) return "deleting_old_backend_topic";
  if (low.includes("switch") || low.includes("pointer")) return "switching_backend_topic";
  if (low.includes("migrat")) return "migrating_backend";
  return "creating_backend_topic";
}

const SESSION_TTL_SEC = 4 * 3600;
const LEASE_TTL_SEC = 180;
const MAX_TRACK_COMMIT_BATCH = 250;
const MAX_PLAYLIST_TRACKS = 10_000;

export const nodeApi = new Hono<{ Bindings: Env }>();

function scheduleBackground(c: Context<{ Bindings: Env }>, task: Promise<unknown>): void {
  const safeTask = task.catch((err: unknown) => {
    logWarn("background_task_failed", { error: String(err).slice(0, 180) });
  });
  try {
    c.executionCtx.waitUntil(safeTask);
  } catch {
    void safeTask;
  }
}

function parseJsonBody<T>(raw: string, fallbackEmpty = false): T | null {
  if (!raw.trim()) {
    return (fallbackEmpty ? {} : null) as T | null;
  }
  try {
    const parsed = JSON.parse(raw) as unknown;
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
      return null;
    }
    return parsed as T;
  } catch {
    return null;
  }
}

function isNonNegSafeInt(v: unknown): v is number {
  return typeof v === "number" && Number.isSafeInteger(v) && v >= 0;
}

async function requireActiveSession(
  env: Env,
  req: Request
): Promise<
  | { ok: true; session: NodeSessionRow; bodyText: string }
  | { ok: false; status: number; error: string }
> {
  const sigCheck = await verifySignedNodeRequest(env, req);
  if (!sigCheck.ok) return sigCheck;
  await ensureSchemaReady(env.DB);

  const authHeader = req.headers.get("Authorization") ?? "";
  const token = authHeader.startsWith("Bearer ") ? authHeader.slice(7).trim() : "";
  if (!token) return { ok: false, status: 401, error: "Missing session token" };

  const claims = await verifySessionJwt(env.JWT_SECRET, token);
  if (!claims || claims.kid !== sigCheck.data.keyId) {
    return { ok: false, status: 401, error: "Invalid or expired session JWT" };
  }

  const session = await env.DB.prepare("SELECT * FROM node_sessions WHERE session_id = ?")
    .bind(claims.sid)
    .first<NodeSessionRow>();

  if (!session || session.status !== "approved" || session.expires_at <= nowSec()) {
    return { ok: false, status: 401, error: "Session revoked or expired" };
  }

  return { ok: true, session, bodyText: sigCheck.data.bodyText };
}

// 1. Request a 1-tap Telegram-approved session
nodeApi.post("/session/request", async (c) => {
  const sig = await verifySignedNodeRequest(c.env, c.req.raw);
  if (!sig.ok) return c.json({ error: sig.error }, sig.status as 401);
  await ensureSchemaReady(c.env.DB);

  const body = parseJsonBody<{ hostname?: string; mode?: string }>(sig.data.bodyText, true);
  if (!body) return c.json({ error: "Invalid JSON body" }, 400);

  const hostname = String(body.hostname ?? "unknown-host").slice(0, 64);
  const mode = body.mode === "watch" ? "watch" : "drain";
  const ip = c.req.header("CF-Connecting-IP") ?? "local";
  const now = nowSec();
  const sid = `ses_${randomHex(6)}`;
  const expiresAt = now + SESSION_TTL_SEC;
  const isTrusted = sig.data.trustedUntil !== null && sig.data.trustedUntil > now;

  if (isTrusted) {
    const prevSession = await c.env.DB.prepare(
      "SELECT ip_address, hostname FROM node_sessions WHERE key_id = ? AND status IN ('approved','revoked') ORDER BY created_at DESC LIMIT 1"
    )
      .bind(sig.data.keyId)
      .first<{ ip_address: string; hostname: string }>();

    const nextTrust = now + KEY_TRUST_TTL_SEC;
    await c.env.DB.batch([
      c.env.DB.prepare(
        "INSERT INTO node_sessions (session_id, key_id, hostname, ip_address, mode, status, approval_msg_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?, 'approved', NULL, ?, ?)"
      ).bind(sid, sig.data.keyId, hostname, ip, mode, expiresAt, now),
      c.env.DB.prepare(
        "UPDATE node_keys SET trusted_until = ? WHERE key_id = ? AND revoked_at IS NULL"
      ).bind(nextTrust, sig.data.keyId),
    ]);

    const ipChanged =
      Boolean(prevSession) &&
      prevSession!.ip_address !== "local" &&
      ip !== "local" &&
      prevSession!.ip_address !== ip;

    logInfo("trusted_session_auto_approved", {
      keyId: sig.data.keyId,
      sessionId: sid,
      hostname,
      ipChanged,
    });

    if (ipChanged) {
      const bot = createBot(c.env);
      const alertHtml = [
        ...menuHeader(
          ["Melora Security", "Trusted Key New IP"],
          "<i>A 7-day trusted Ed25519 key connected from a new IP address.</i>"
        ),
        `<b>Key</b> · <code>${esc(sig.data.keyId)}</code>`,
        `<b>Host</b> · <code>${esc(hostname)}</code>`,
        `<b>IP</b> · <code>${esc(prevSession!.ip_address)}</code> -> <code>${esc(ip)}</code>`,
        "<i>If unexpected, revoke this key immediately via /server -> Public Keys.</i>",
      ].join("\n");
      scheduleBackground(
        c,
        bot.api.sendMessage(Number(c.env.OWNER_ID), alertHtml, { parse_mode: "HTML" })
      );
    }

    return c.json({
      session_id: sid,
      status: "approved",
      expires_at: expiresAt,
      trusted_until: nextTrust,
    });
  }

  const bot = createBot(c.env);
  const html = [
    ...menuHeader(
      ["Melora Server", "Session Request"],
      "<i>A verified Ed25519 key is requesting an active session.</i>"
    ),
    `<b>Host</b> · <code>${esc(hostname)}</code>`,
    `<b>IP</b> · <code>${esc(ip)}</code>`,
    `<b>Key</b> · <code>${esc(sig.data.keyId)}</code>`,
    `<b>Mode</b> · <code>${mode === "watch" ? "Watch" : "Drain & Exit"}</code>`,
    "<b>Trust Window</b> · <code>7 days idle</code>",
  ].join("\n");
  const kb = new InlineKeyboard()
    .text("Approve", `srv:app:${sid}`)
    .text("Deny", `srv:den:${sid}`);

  const sent = await bot.api.sendMessage(Number(c.env.OWNER_ID), html, {
    parse_mode: "HTML",
    reply_markup: kb,
  });

  await c.env.DB.prepare(
    "INSERT INTO node_sessions (session_id, key_id, hostname, ip_address, mode, status, approval_msg_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?)"
  )
    .bind(sid, sig.data.keyId, hostname, ip, mode, sent.message_id, expiresAt, now)
    .run();

  return c.json({ session_id: sid, status: "pending", expires_at: expiresAt });
});

// 2. Poll approval status — unlocks RAM-only session JWT + BOT_TOKEN once approved and unexpired
nodeApi.get("/session/poll", async (c) => {
  const sig = await verifySignedNodeRequest(c.env, c.req.raw);
  if (!sig.ok) return c.json({ error: sig.error }, sig.status as 401);
  await ensureSchemaReady(c.env.DB);

  const sid = c.req.query("session_id") ?? "";
  if (!sid) return c.json({ error: "Missing session_id" }, 400);

  const row = await c.env.DB.prepare("SELECT * FROM node_sessions WHERE session_id = ?")
    .bind(sid)
    .first<NodeSessionRow>();

  if (!row || row.key_id !== sig.data.keyId) {
    return c.json({ error: "Session not found" }, 404);
  }
  if (row.expires_at <= nowSec()) {
    return c.json({ status: "expired" });
  }
  if (row.status === "pending") {
    return c.json({ status: "pending" });
  }
  if (row.status !== "approved") {
    return c.json({ status: row.status });
  }

  const now = nowSec();
  const claim = await c.env.DB.prepare(
    "UPDATE node_sessions SET claimed_at = ? WHERE session_id = ? AND status = 'approved' AND claimed_at IS NULL AND expires_at > ?"
  )
    .bind(now, row.session_id, now)
    .run();
  if (!claim.meta.changes) {
    return c.json({ error: "Session credentials already claimed" }, 409);
  }

  const jwt = await signSessionJwt(c.env.JWT_SECRET, {
    sid: row.session_id,
    kid: row.key_id,
    exp: row.expires_at,
  });

  return c.json({
    status: "approved",
    session_jwt: jwt,
    bot_token: c.env.BOT_TOKEN,
    expires_at: row.expires_at,
  });
});

// 3. End session cleanly on shutdown
nodeApi.post("/session/end", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const now = nowSec();
  await c.env.DB.batch([
    c.env.DB.prepare(
      "UPDATE node_sessions SET status = 'revoked', pending_cmd = NULL, last_heartbeat = ? WHERE session_id = ?"
    ).bind(now, auth.session.session_id),
    c.env.DB.prepare(
      "UPDATE node_keys SET trusted_until = ? WHERE key_id = ? AND revoked_at IS NULL AND trusted_until IS NOT NULL"
    ).bind(now + KEY_TRUST_TTL_SEC, auth.session.key_id),
  ]);

  return c.json({ ok: true });
});

// 4. Bootstrap full control state in a single call
nodeApi.get("/bootstrap", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const [{ groups, settings }, filters, playlists] = await Promise.all([
    getControlSettings(c.env.DB),
    getIgnoreFilters(c.env.DB),
    listPlaylists(c.env.DB),
  ]);

  return c.json({
    groups,
    settings,
    filters,
    playlists,
  });
});

// 5. Fetch current playlist_tracks + cached track metadata via single coalesced D1 batch
nodeApi.post("/state/playlist", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody<{
    slug?: string;
    uris?: string[];
    include_cached?: boolean;
  }>(auth.bodyText, true);
  if (!body) return c.json({ error: "Invalid JSON body" }, 400);

  const slug = typeof body.slug === "string" ? body.slug.trim().toLowerCase() : "";
  const playlistTracks = slug
    ? (
        await c.env.DB.prepare(
          "SELECT position, spotify_uri, frontend_msg_id, bundle_index, posted_at FROM playlist_tracks WHERE playlist_slug = ? ORDER BY position ASC"
        )
          .bind(slug)
          .all<{
            position: number;
            spotify_uri: string;
            frontend_msg_id: number;
            bundle_index: number;
            posted_at: number;
          }>()
      ).results
    : [];

  type CachedTrackPayload = {
    backend_file_id: string;
    backend_msg_id: number;
    file_size_bytes: number;
    title: string;
    artists: string;
    album: string | null;
    isrc: string | null;
    duration_ms: number;
    yt_video_id: string | null;
    match_source: string;
    updated_at: number;
  };
  const cachedTracks: Record<string, CachedTrackPayload> = {};

  const uriSet = new Set<string>(
    Array.isArray(body.uris)
      ? body.uris.filter((u): u is string => typeof u === "string" && u.length > 0)
      : []
  );
  for (const pt of playlistTracks) uriSet.add(pt.spotify_uri);
  const uris = [...uriSet];

  const chunkStmts: D1PreparedStatement[] = [];
  for (let i = 0; i < uris.length; i += 80) {
    const chunk = uris.slice(i, i + 80);
    const placeholders = chunk.map(() => "?").join(",");
    chunkStmts.push(
      c.env.DB.prepare(
        `SELECT spotify_uri, backend_file_id, backend_msg_id, file_size_bytes, title, artists, album, isrc, duration_ms, yt_video_id, match_source, updated_at FROM tracks WHERE spotify_uri IN (${placeholders})`
      ).bind(...chunk)
    );
  }

  for (let b = 0; b < chunkStmts.length; b += 40) {
    const batchResults = await c.env.DB.batch(chunkStmts.slice(b, b + 40));
    for (const res of batchResults) {
      const rows = (res.results ?? []) as (CachedTrackPayload & { spotify_uri: string })[];
      for (const r of rows) {
        cachedTracks[r.spotify_uri] = {
          backend_file_id: r.backend_file_id,
          backend_msg_id: r.backend_msg_id,
          file_size_bytes: r.file_size_bytes,
          title: r.title,
          artists: r.artists,
          album: r.album,
          isrc: r.isrc,
          duration_ms: r.duration_ms,
          yt_video_id: r.yt_video_id,
          match_source: r.match_source,
          updated_at: r.updated_at,
        };
      }
    }
  }

  return c.json({ playlist_tracks: playlistTracks, cached_tracks: cachedTracks });
});

// 5b. Resolve all active Frontend playlist references for a batch of upgraded track URIs
nodeApi.post("/state/track-refs", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody<{
    uris?: string[];
    exclude_slug?: string | null;
  }>(auth.bodyText, true);
  if (!body || !Array.isArray(body.uris)) {
    return c.json({ error: "Invalid track-refs payload" }, 400);
  }

  const excludeSlug =
    typeof body.exclude_slug === "string" && body.exclude_slug.trim()
      ? body.exclude_slug.trim().toLowerCase()
      : null;
  const uris = [
    ...new Set(
      body.uris.filter((u): u is string => typeof u === "string" && u.trim().length > 0)
    ),
  ];
  if (uris.length === 0) return c.json({ refs: [] });

  type TrackRefRow = {
    playlist_slug: string;
    display_name: string;
    frontend_thread_id: number;
    position: number;
    spotify_uri: string;
    frontend_msg_id: number;
    bundle_index: number;
    posted_at: number;
  };

  const refs: TrackRefRow[] = [];
  const stmts: D1PreparedStatement[] = [];
  for (let i = 0; i < uris.length; i += 80) {
    const chunk = uris.slice(i, i + 80);
    const placeholders = chunk.map(() => "?").join(",");
    stmts.push(
      c.env.DB.prepare(
        `SELECT pt.playlist_slug, p.display_name, p.frontend_thread_id, pt.position, pt.spotify_uri, pt.frontend_msg_id, pt.bundle_index, pt.posted_at
         FROM playlist_tracks pt
         JOIN playlists p ON p.slug = pt.playlist_slug
         WHERE p.status = 'active' AND p.frontend_thread_id IS NOT NULL AND pt.spotify_uri IN (${placeholders})`
      ).bind(...chunk)
    );
  }

  for (let b = 0; b < stmts.length; b += 40) {
    const batchRes = await c.env.DB.batch(stmts.slice(b, b + 40));
    for (const res of batchRes) {
      const rows = (res.results ?? []) as TrackRefRow[];
      for (const r of rows) {
        if (excludeSlug && r.playlist_slug.toLowerCase() === excludeSlug) continue;
        refs.push(r);
      }
    }
  }

  return c.json({ refs });
});

// 5c. Stamp playlist_tracks.posted_at after surgical cross-playlist editMessageMedia upgrades
nodeApi.post("/playlist/touch-refs", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody<{
    updates?: { playlist_slug: string; position: number; posted_at: number }[];
  }>(auth.bodyText);
  if (!body || !Array.isArray(body.updates) || body.updates.length > 250) {
    return c.json({ error: "Invalid touch-refs payload" }, 400);
  }

  const stmts: D1PreparedStatement[] = [];
  for (const u of body.updates) {
    if (
      !u ||
      typeof u.playlist_slug !== "string" ||
      !u.playlist_slug.trim() ||
      !isNonNegSafeInt(u.position) ||
      !isNonNegSafeInt(u.posted_at)
    ) {
      return c.json({ error: "Malformed update in touch-refs payload" }, 400);
    }
    stmts.push(
      c.env.DB.prepare(
        "UPDATE playlist_tracks SET posted_at = ? WHERE playlist_slug = ? AND position = ?"
      ).bind(u.posted_at, u.playlist_slug.trim().toLowerCase(), u.position)
    );
  }

  for (let i = 0; i < stmts.length; i += 100) {
    await c.env.DB.batch(stmts.slice(i, i + 100));
  }
  return c.json({ ok: true, count: stmts.length });
});

// 6. Lease next queued job atomically
nodeApi.post("/lease", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const [settings, quota] = await Promise.all([
    getSyncSettings(c.env.DB),
    getQuotaStatus(c.env.DB),
  ]);
  if (settings.queuePaused) {
    return c.json({ job: null, paused: true });
  }
  if (quota.level === "red") {
    scheduleBackground(c, maybeSendQuotaAlert(c.env, quota));
    return c.json({
      job: null,
      quota_paused: true,
      resets_in_sec: quota.resetsInSec,
    });
  }

  const now = nowSec();
  await c.env.DB.batch([
    c.env.DB.prepare("UPDATE node_sessions SET last_heartbeat = ? WHERE session_id = ?").bind(
      now,
      auth.session.session_id
    ),
    c.env.DB.prepare(
      "UPDATE jobs SET status = 'failed', lease_expires = NULL, updated_at = ? WHERE status IN ('leased','running','paused') AND COALESCE(json_extract(payload_json, '$.executor'), 'node') = 'worker' AND lease_expires IS NOT NULL AND lease_expires < ?"
    ).bind(now, now),
    c.env.DB.prepare(
      "UPDATE jobs SET status = 'queued', lease_expires = NULL, updated_at = ? WHERE status IN ('leased','running','paused') AND COALESCE(json_extract(payload_json, '$.executor'), 'node') != 'worker' AND lease_expires IS NOT NULL AND lease_expires < ?"
    ).bind(now, now),
  ]);

  // Dual-plane Frontend lock: pause node leasing while a Cloud Workflow Soft Rebuild is publishing
  const cloudActive = await c.env.DB.prepare(
    "SELECT id FROM jobs WHERE status = 'running' AND json_extract(payload_json, '$.executor') = 'worker' AND (lease_expires IS NULL OR lease_expires > ?) LIMIT 1"
  )
    .bind(now)
    .first<{ id: number }>();
  if (cloudActive) {
    return c.json({ job: null, cloud_busy: true, active_cloud_job_id: cloudActive.id });
  }

  const candidate = await c.env.DB.prepare(
    "SELECT id, type, ingest_file_id, ingest_msg_id, payload_json FROM jobs WHERE status = 'queued' AND COALESCE(json_extract(payload_json, '$.executor'), 'node') != 'worker' ORDER BY created_at ASC LIMIT 1"
  ).first<{
    id: number;
    type: string;
    ingest_file_id: string | null;
    ingest_msg_id: number | null;
    payload_json: string;
  }>();

  if (!candidate) return c.json({ job: null });

  const claimed = await c.env.DB.prepare(
    "UPDATE jobs SET status = 'running', lease_expires = ?, updated_at = ? WHERE id = ? AND status = 'queued'"
  )
    .bind(now + LEASE_TTL_SEC, now, candidate.id)
    .run();

  if ((claimed.meta.changes ?? 0) === 0) {
    return c.json({ job: null });
  }

  return c.json({
    job: {
      id: candidate.id,
      type: candidate.type,
      ingest_file_id: candidate.ingest_file_id,
      ingest_msg_id: candidate.ingest_msg_id,
      payload: JSON.parse(candidate.payload_json),
    },
  });
});

// 7. Heartbeat + diff-gated live progress card edit + adaptive heartbeat interval
nodeApi.post("/heartbeat", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody<{
    job_id?: number;
    progress?: {
      playlist: string;
      playlist_idx: number;
      playlist_total: number;
      queued_playlists?: number;
      stage: string;
      phase?: string;
      track?: string;
      eta_label?: string;
      done: number;
      total: number;
      cached: number;
      uploaded: number;
      removed: number;
      failed: number;
      paused?: boolean;
      pause_reason?: string;
    };
  }>(auth.bodyText, true);
  if (!body) return c.json({ error: "Invalid JSON body" }, 400);

  const now = nowSec();
  const pendingCmd = auth.session.pending_cmd;

  let prevJob: {
    type: string;
    status: string;
    ingest_msg_id: number | null;
    payload_json: string | null;
    progress_json: string | null;
  } | null = null;
  if (typeof body.job_id === "number" && Number.isSafeInteger(body.job_id)) {
    prevJob = await c.env.DB.prepare(
      "SELECT type, status, ingest_msg_id, payload_json, progress_json FROM jobs WHERE id = ?"
    )
      .bind(body.job_id)
      .first<{
        type: string;
        status: string;
        ingest_msg_id: number | null;
        payload_json: string | null;
        progress_json: string | null;
      }>();
  }

  const nextProgressJson = body.progress ? JSON.stringify(body.progress) : null;
  const stmts: D1PreparedStatement[] = [
    c.env.DB.prepare(
      "UPDATE node_sessions SET last_heartbeat = ?, pending_cmd = NULL WHERE session_id = ?"
    ).bind(now, auth.session.session_id),
    c.env.DB.prepare(
      "UPDATE node_keys SET trusted_until = ? WHERE key_id = ? AND revoked_at IS NULL AND trusted_until IS NOT NULL AND trusted_until < ?"
    ).bind(now + KEY_TRUST_TTL_SEC, auth.session.key_id, now + KEY_TRUST_TTL_SEC - 21600),
  ];

  if (
    typeof body.job_id === "number" &&
    prevJob &&
    (prevJob.status === "running" || prevJob.status === "paused" || prevJob.status === "leased")
  ) {
    stmts.push(
      c.env.DB.prepare(
        "UPDATE jobs SET lease_expires = ?, progress_json = COALESCE(?, progress_json), updated_at = ? WHERE id = ? AND status IN ('running','paused','leased')"
      ).bind(now + LEASE_TTL_SEC, nextProgressJson, now, body.job_id)
    );
  }
  const [hbBatchRes, quota] = await Promise.all([
    c.env.DB.batch(stmts),
    getQuotaStatus(c.env.DB),
  ]);
  const hbDelta = extractD1Meta(hbBatchRes);
  if (hbDelta.rowsWritten >= 25 || hbDelta.rowsRead >= 500) {
    scheduleBackground(c, recordD1Usage(c.env.DB, hbDelta));
  }
  if (quota.level !== "green") {
    scheduleBackground(c, maybeSendQuotaAlert(c.env, quota));
  }

  const progressChanged =
    Boolean(nextProgressJson) && nextProgressJson !== (prevJob?.progress_json ?? null);
  if (
    !quota.suppressCardEdits &&
    typeof body.job_id === "number" &&
    body.progress &&
    progressChanged &&
    prevJob?.ingest_msg_id &&
    (prevJob.status === "running" || prevJob.status === "paused")
  ) {
    const jobId = body.job_id;
    const pr = body.progress;
    const jobSnapshot = prevJob;
    const editTask = (async () => {
      const cfg = await getGroupConfig(c.env.DB);
      const targets = resolveSyncCardTargets(
        jobSnapshot.payload_json,
        cfg.backendChatId,
        jobSnapshot.ingest_msg_id
      );
      if (targets.length === 0) return;

      const isPaused = Boolean(pr.paused) || jobSnapshot.status === "paused";
      const stageLabel = (pr.stage ?? "").trim() || "Working";
      const trackLabel = (pr.track ?? "").trim();
      const etaLine = pr.eta_label?.trim() ? pr.eta_label.trim() : "Calculating...";
      const pauseReason =
        typeof pr.pause_reason === "string" ? pr.pause_reason.trim().slice(0, 180) : "";

      let cardLines: string[];
      if (jobSnapshot.type === "hard_rebuild") {
        const { steps, activePhase } = resolveRebuildStepsAndPhase(
          "hard_rebuild",
          jobSnapshot.payload_json,
          pr.phase,
          stageLabel
        );
        cardLines = [
          `<b>Hard Rebuild${isPaused ? " · Paused" : ""}</b>`,
          `<b>Playlist</b> · <code>${esc(pr.playlist)}</code>`,
          ...renderStageChecklist(steps, activePhase),
          "",
          `<b>Stage</b> · <code>${esc(stageLabel)}</code>`,
          ...(trackLabel ? [`<b>Track</b> · <code>${esc(trackLabel)}</code>`] : []),
          `<code>${renderProgressBar(pr.done, pr.total)}</code> · <code>${pr.done} / ${pr.total}</code>`,
          `<b>ETA</b> · <code>${esc(etaLine)}</code>`,
        ];
        if (isPaused && pauseReason) {
          cardLines.push(`<b>Notice</b> · <i>${esc(pauseReason)}</i>`);
        }
        cardLines.push(
          "",
          `<b>Uploaded</b> · <code>${pr.uploaded}</code> · <b>Failed</b> · <code>${pr.failed}</code>`
        );
      } else if (jobSnapshot.type === "soft_rebuild") {
        const { steps, activePhase } = resolveRebuildStepsAndPhase(
          "soft_rebuild",
          jobSnapshot.payload_json,
          pr.phase,
          stageLabel
        );
        cardLines = [
          `<b>Soft Rebuild${isPaused ? " · Paused" : ""}</b>`,
          `<b>Playlist</b> · <code>${esc(pr.playlist)}</code>`,
          ...renderStageChecklist(steps, activePhase),
          "",
          `<b>Stage</b> · <code>${esc(stageLabel)}</code>`,
          `<code>${renderProgressBar(pr.done, pr.total)}</code> · <code>${pr.done} / ${pr.total}</code>`,
          `<b>ETA</b> · <code>${esc(etaLine)}</code>`,
        ];
        if (isPaused && pauseReason) {
          cardLines.push(`<b>Notice</b> · <i>${esc(pauseReason)}</i>`);
        }
      } else if (jobSnapshot.type === "rotate_backend") {
        const activePhase = resolveBackendRotationPhase(pr.phase, stageLabel);
        cardLines = [
          `<b>#backend Rotation${isPaused ? " · Paused" : ""}</b>`,
          ...renderStageChecklist(BACKEND_ROTATION_STEPS, activePhase),
          "",
          `<b>Stage</b> · <code>${esc(stageLabel)}</code>`,
          ...(trackLabel ? [`<b>Track</b> · <code>${esc(trackLabel)}</code>`] : []),
          `<code>${renderProgressBar(pr.done, pr.total)}</code> · <code>${pr.done} / ${pr.total}</code>`,
          `<b>ETA</b> · <code>${esc(etaLine)}</code>`,
        ];
        if (isPaused && pauseReason) {
          cardLines.push(`<b>Notice</b> · <i>${esc(pauseReason)}</i>`);
        }
        cardLines.push(
          "",
          `<b>Migrated</b> · <code>${pr.uploaded}</code> · <b>Failed</b> · <code>${pr.failed}</code>`
        );
      } else {
        const remainingPlaylists =
          typeof pr.queued_playlists === "number"
            ? Math.max(0, pr.queued_playlists)
            : Math.max(0, (pr.playlist_total ?? 0) - (pr.playlist_idx ?? 0));
        cardLines = [
          `<b>Sync ${isPaused ? "· Paused" : "in Progress"}</b>`,
          `<b>Playlist</b> · <code>${esc(pr.playlist)}</code>`,
          `<b>Queued</b> · <code>${remainingPlaylists} playlist${remainingPlaylists === 1 ? "" : "s"}</code>`,
          `<b>Stage</b> · <code>${esc(stageLabel)}</code>`,
          ...(trackLabel ? [`<b>Track</b> · <code>${esc(trackLabel)}</code>`] : []),
          `<code>${renderProgressBar(pr.done, pr.total)}</code> · <code>${pr.done} / ${pr.total}</code>`,
          `<b>ETA</b> · <code>${esc(etaLine)}</code>`,
        ];
        if (isPaused && pauseReason) {
          cardLines.push(`<b>Notice</b> · <i>${esc(pauseReason)}</i>`);
        }
        cardLines.push(
          "",
          `<b>Cached</b> · <code>${pr.cached}</code> · <b>Uploaded</b> · <code>${pr.uploaded}</code>`,
          `<b>Removed</b> · <code>${pr.removed}</code> · <b>Failed</b> · <code>${pr.failed}</code>`
        );
      }

      const html = cardLines.join("\n");
      const kb = new InlineKeyboard()
        .text(isPaused ? "Resume" : "Pause", `job:${isPaused ? "resume" : "pause"}:${jobId}`)
        .text("Abort Run", `job:abort:${jobId}`);
      const bot = createBot(c.env);
      await Promise.all(
        targets.map((t) =>
          bot.api
            .editMessageText(t.chatId, t.msgId, html, {
              parse_mode: "HTML",
              reply_markup: kb,
            })
            .catch((err: unknown) => {
              const msg = String(err);
              if (!msg.includes("message is not modified")) {
                logWarn("heartbeat_card_edit_failed", {
                  jobId,
                  chatId: t.chatId,
                  error: msg.slice(0, 140),
                });
              }
            })
        )
      );
    })();
    scheduleBackground(c, editTask);
  }

  return c.json({
    ok: true,
    command: pendingCmd,
    heartbeat_interval_sec: quota.recommendedHeartbeatSec,
    quota_level: quota.level,
  });
});

// 8. Commit newly indexed #backend tracks in validated, safe batches
nodeApi.post("/commit/tracks", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody<{
    tracks?: {
      spotify_uri: string;
      isrc: string | null;
      title: string;
      artists: string;
      album: string | null;
      duration_ms: number;
      yt_video_id: string | null;
      backend_file_id: string;
      backend_msg_id: number;
      file_size_bytes: number;
      match_source: string;
    }[];
  }>(auth.bodyText);
  if (!body || !Array.isArray(body.tracks) || body.tracks.length > MAX_TRACK_COMMIT_BATCH) {
    return c.json({ error: "Invalid tracks payload" }, 400);
  }

  for (const t of body.tracks) {
    if (
      !t ||
      typeof t !== "object" ||
      typeof t.spotify_uri !== "string" ||
      !t.spotify_uri.trim() ||
      typeof t.title !== "string" ||
      typeof t.artists !== "string" ||
      typeof t.backend_file_id !== "string" ||
      !t.backend_file_id.trim() ||
      !isNonNegSafeInt(t.backend_msg_id) ||
      !isNonNegSafeInt(t.duration_ms) ||
      !isNonNegSafeInt(t.file_size_bytes) ||
      typeof t.match_source !== "string"
    ) {
      return c.json({ error: "Malformed track entry in tracks payload" }, 400);
    }
  }

  const now = nowSec();
  const stmts: D1PreparedStatement[] = body.tracks.map((t) =>
    c.env.DB.prepare(
      `INSERT INTO tracks (spotify_uri, isrc, title, artists, album, duration_ms, yt_video_id, backend_file_id, backend_msg_id, file_size_bytes, match_source, updated_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
       ON CONFLICT(spotify_uri) DO UPDATE SET
         isrc = excluded.isrc,
         title = excluded.title,
         artists = excluded.artists,
         album = excluded.album,
         duration_ms = excluded.duration_ms,
         yt_video_id = excluded.yt_video_id,
         backend_file_id = excluded.backend_file_id,
         backend_msg_id = excluded.backend_msg_id,
         file_size_bytes = excluded.file_size_bytes,
         match_source = excluded.match_source,
         updated_at = excluded.updated_at`
    ).bind(
      t.spotify_uri,
      t.isrc ?? null,
      t.title,
      t.artists,
      t.album ?? null,
      t.duration_ms,
      t.yt_video_id ?? null,
      t.backend_file_id,
      t.backend_msg_id,
      t.file_size_bytes,
      t.match_source,
      now
    )
  );

  const uniqueUris = [...new Set(body.tracks.map((t) => t.spotify_uri))];
  for (let i = 0; i < uniqueUris.length; i += 80) {
    const chunk = uniqueUris.slice(i, i + 80);
    const placeholders = chunk.map(() => "?").join(",");
    stmts.push(
      c.env.DB.prepare(
        `UPDATE dead_letter SET status = 'resolved' WHERE status IN ('open', 'queued') AND spotify_uri IN (${placeholders})`
      ).bind(...chunk)
    );
  }

  let rowsRead = 0;
  let rowsWritten = 0;
  let dbSizeBytes = 0;
  for (let i = 0; i < stmts.length; i += 100) {
    const batchRes = await c.env.DB.batch(stmts.slice(i, i + 100));
    const m = extractD1Meta(batchRes);
    rowsRead += m.rowsRead;
    rowsWritten += m.rowsWritten;
    if (m.dbSizeBytes > dbSizeBytes) dbSizeBytes = m.dbSizeBytes;
  }
  if (rowsWritten > 0 || rowsRead > 0) {
    scheduleBackground(
      c,
      recordD1Usage(c.env.DB, { rowsRead, rowsWritten, dbSizeBytes }, { force: true }).then(
        async () => {
          const q = await getQuotaStatus(c.env.DB);
          await maybeSendQuotaAlert(c.env, q);
        }
      )
    );
  }
  return c.json({ ok: true, count: body.tracks.length });
});

// 8b. Paginated active #backend track list for #backend topic rotation
nodeApi.post("/backend/tracks", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody<{ cursor_uri?: string | null; limit?: number }>(auth.bodyText, true);
  if (!body) return c.json({ error: "Invalid JSON body" }, 400);

  const cursorUri =
    typeof body.cursor_uri === "string" && body.cursor_uri.trim() ? body.cursor_uri.trim() : null;
  const limit =
    typeof body.limit === "number" && Number.isSafeInteger(body.limit) && body.limit > 0
      ? Math.min(250, body.limit)
      : 200;

  let total: number | undefined;
  if (!cursorUri) {
    const cnt = await c.env.DB.prepare(
      "SELECT COUNT(*) AS cnt FROM tracks WHERE backend_file_id != ''"
    ).first<{ cnt: number }>();
    total = Number(cnt?.cnt ?? 0);
  }

  const res = await c.env.DB.prepare(
    `SELECT t.spotify_uri, t.isrc, t.title, t.artists, t.album, t.duration_ms, t.yt_video_id,
            t.backend_file_id, t.backend_msg_id, t.file_size_bytes, t.match_source,
            (
              SELECT p.display_name
              FROM playlist_tracks pt
              JOIN playlists p ON p.slug = pt.playlist_slug
              WHERE pt.spotify_uri = t.spotify_uri
              ORDER BY pt.position ASC
              LIMIT 1
            ) AS playlist_name
     FROM tracks t
     WHERE t.backend_file_id != '' AND (? IS NULL OR t.spotify_uri > ?)
     ORDER BY t.spotify_uri ASC
     LIMIT ?`
  )
    .bind(cursorUri, cursorUri, limit)
    .all<{
      spotify_uri: string;
      isrc: string | null;
      title: string;
      artists: string;
      album: string | null;
      duration_ms: number;
      yt_video_id: string | null;
      backend_file_id: string;
      backend_msg_id: number;
      file_size_bytes: number;
      match_source: string;
      playlist_name: string | null;
    }>();

  const tracks = res.results ?? [];
  const nextCursor = tracks.length > 0 ? tracks[tracks.length - 1]!.spotify_uri : null;
  return c.json({
    tracks,
    ...(total !== undefined ? { total } : {}),
    has_more: tracks.length === limit,
    next_cursor: nextCursor,
  });
});

// 8c. Switch active #backend topic ID after rotating #backend archive
nodeApi.post("/backend/topic", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody<{ topic_backend?: number }>(auth.bodyText);
  if (!body || !isNonNegSafeInt(body.topic_backend) || body.topic_backend <= 0) {
    return c.json({ error: "Invalid topic_backend" }, 400);
  }

  await setSetting(c.env.DB, "topic_backend", String(body.topic_backend));
  return c.json({ ok: true, topic_backend: body.topic_backend });
});

// 9. Commit playlist metadata + ordered bundle pointers (supports incremental tail-only updates)
nodeApi.post("/commit/playlist", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody<{
    slug?: string;
    previous_slug?: string | null;
    display_name?: string;
    frontend_thread_id?: number;
    header_msg_id?: number | null;
    status?: "active" | "archived";
    csv_sha256?: string | null;
    total_size_bytes?: number;
    replace_from_position?: number | null;
    track_count?: number;
    notify?: boolean;
    stats?: {
      cached?: number;
      uploaded?: number;
      removed?: number;
      failed?: number;
    };
    tracks?: {
      position: number;
      spotify_uri: string;
      frontend_msg_id: number;
      bundle_index: number;
      posted_at: number;
    }[];
  }>(auth.bodyText);

  if (
    !body ||
    typeof body.slug !== "string" ||
    !body.slug.trim() ||
    typeof body.display_name !== "string" ||
    typeof body.frontend_thread_id !== "number" ||
    !Number.isSafeInteger(body.frontend_thread_id) ||
    !Array.isArray(body.tracks) ||
    body.tracks.length > MAX_PLAYLIST_TRACKS
  ) {
    return c.json({ error: "Invalid playlist commit payload" }, 400);
  }

  for (const pt of body.tracks) {
    if (
      !pt ||
      typeof pt !== "object" ||
      !isNonNegSafeInt(pt.position) ||
      typeof pt.spotify_uri !== "string" ||
      !pt.spotify_uri.trim() ||
      !isNonNegSafeInt(pt.frontend_msg_id) ||
      !isNonNegSafeInt(pt.bundle_index) ||
      !isNonNegSafeInt(pt.posted_at)
    ) {
      return c.json({ error: "Malformed track pointer in playlist commit" }, 400);
    }
  }

  const slug = body.slug.trim().toLowerCase();
  const prevSlug =
    typeof body.previous_slug === "string" && body.previous_slug.trim()
      ? body.previous_slug.trim().toLowerCase()
      : null;

  const replaceFrom =
    !prevSlug && isNonNegSafeInt(body.replace_from_position) ? body.replace_from_position : null;
  const effectiveTrackCount =
    replaceFrom !== null
      ? isNonNegSafeInt(body.track_count)
        ? body.track_count
        : replaceFrom + body.tracks.length
      : body.tracks.length;

  const now = nowSec();
  const status = body.status === "archived" ? "archived" : "active";
  const headerMsgId =
    isNonNegSafeInt(body.header_msg_id) && body.header_msg_id > 0 ? body.header_msg_id : null;

  let inheritedDesc: string | null = null;
  let inheritedIcon: string | null = null;
  const headStmts: D1PreparedStatement[] = [];
  if (prevSlug && prevSlug !== slug) {
    const prevMeta = await c.env.DB.prepare(
      "SELECT description, icon_custom_emoji_id FROM playlists WHERE slug = ?"
    )
      .bind(prevSlug)
      .first<{ description: string | null; icon_custom_emoji_id: string | null }>();
    inheritedDesc = prevMeta?.description ?? null;
    inheritedIcon = prevMeta?.icon_custom_emoji_id ?? null;
    headStmts.push(
      c.env.DB.prepare("DELETE FROM playlists WHERE slug = ?").bind(prevSlug),
      c.env.DB.prepare(
        "UPDATE dead_letter SET playlist_slug = ? WHERE playlist_slug = ? AND status IN ('open', 'queued')"
      ).bind(slug, prevSlug)
    );
  }
  headStmts.push(
    c.env.DB.prepare(
      "UPDATE playlists SET frontend_thread_id = NULL WHERE frontend_thread_id = ? AND slug != ?"
    ).bind(body.frontend_thread_id, slug),
    c.env.DB.prepare(
      `INSERT INTO playlists (slug, display_name, description, icon_custom_emoji_id, frontend_thread_id, header_msg_id, status, last_csv_sha256, track_count, total_size_bytes, last_synced_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
       ON CONFLICT(slug) DO UPDATE SET
         display_name = excluded.display_name,
         description = COALESCE(playlists.description, excluded.description),
         icon_custom_emoji_id = COALESCE(playlists.icon_custom_emoji_id, excluded.icon_custom_emoji_id),
         frontend_thread_id = excluded.frontend_thread_id,
         header_msg_id = CASE
           WHEN excluded.header_msg_id IS NOT NULL THEN excluded.header_msg_id
           WHEN excluded.frontend_thread_id != playlists.frontend_thread_id THEN NULL
           ELSE playlists.header_msg_id
         END,
         status = excluded.status,
         last_csv_sha256 = CASE WHEN excluded.last_csv_sha256 = '' THEN NULL ELSE COALESCE(excluded.last_csv_sha256, playlists.last_csv_sha256) END,
         track_count = excluded.track_count,
         total_size_bytes = excluded.total_size_bytes,
         last_synced_at = excluded.last_synced_at`
    ).bind(
      slug,
      body.display_name,
      inheritedDesc,
      inheritedIcon,
      body.frontend_thread_id,
      headerMsgId,
      status,
      body.csv_sha256 ?? null,
      effectiveTrackCount,
      isNonNegSafeInt(body.total_size_bytes) ? body.total_size_bytes : 0,
      now
    ),
    replaceFrom !== null
      ? c.env.DB.prepare(
          "DELETE FROM playlist_tracks WHERE playlist_slug = ? AND position >= ?"
        ).bind(slug, replaceFrom)
      : c.env.DB.prepare("DELETE FROM playlist_tracks WHERE playlist_slug = ?").bind(slug)
  );

  const ROWS_PER_INSERT = 16;
  const trackStmts: D1PreparedStatement[] = [];
  for (let i = 0; i < body.tracks.length; i += ROWS_PER_INSERT) {
    const chunk = body.tracks.slice(i, i + ROWS_PER_INSERT);
    const placeholders = chunk.map(() => "(?, ?, ?, ?, ?, ?)").join(",");
    const bindArgs: (string | number)[] = [];
    for (const pt of chunk) {
      bindArgs.push(
        slug,
        pt.position,
        pt.spotify_uri,
        pt.frontend_msg_id,
        pt.bundle_index,
        pt.posted_at
      );
    }
    trackStmts.push(
      c.env.DB.prepare(
        `INSERT OR REPLACE INTO playlist_tracks (playlist_slug, position, spotify_uri, frontend_msg_id, bundle_index, posted_at) VALUES ${placeholders}`
      ).bind(...bindArgs)
    );
  }

  const resolveDlStmt = c.env.DB.prepare(
    "UPDATE dead_letter SET status = 'resolved' WHERE playlist_slug = ? AND status IN ('open', 'queued') AND spotify_uri IN (SELECT spotify_uri FROM playlist_tracks WHERE playlist_slug = ?)"
  ).bind(slug, slug);

  const allStmts = [...headStmts, ...trackStmts, resolveDlStmt];
  let rowsRead = 0;
  let rowsWritten = 0;
  let dbSizeBytes = 0;
  const absorb = (res: D1Result<unknown> | D1Result<unknown>[]) => {
    const m = extractD1Meta(res);
    rowsRead += m.rowsRead;
    rowsWritten += m.rowsWritten;
    if (m.dbSizeBytes > dbSizeBytes) dbSizeBytes = m.dbSizeBytes;
  };
  if (allStmts.length <= 200) {
    absorb(await c.env.DB.batch(allStmts));
  } else {
    absorb(await c.env.DB.batch(headStmts));
    for (let i = 0; i < trackStmts.length; i += 200) {
      absorb(await c.env.DB.batch(trackStmts.slice(i, i + 200)));
    }
    absorb(await resolveDlStmt.run());
  }

  scheduleBackground(
    c,
    (async () => {
      if (rowsWritten > 0 || rowsRead > 0) {
        await recordD1Usage(c.env.DB, { rowsRead, rowsWritten, dbSizeBytes }, { force: true });
        const q = await getQuotaStatus(c.env.DB);
        await maybeSendQuotaAlert(c.env, q);
      }
      const bot = createBot(c.env);
      await upsertPlaylistHeaderCard(bot, c.env, slug, { allowCreateOnExisting: false });
      await upsertFrontendLobbyCard(bot, c.env, { allowCreate: false });
    })()
  );

  if (body.notify) {
    const displayName = body.display_name;
    const totalSize = isNonNegSafeInt(body.total_size_bytes) ? body.total_size_bytes : 0;
    const stats = body.stats;
    const notifyTask = (async () => {
      const { groups: cfg, settings } = await getControlSettings(c.env.DB);
      if (!cfg.backendChatId || !cfg.topicOpsLogs || settings.changelogOutput === "silent") {
        return;
      }
      const details: string[] = [];
      if (stats) {
        if (typeof stats.cached === "number" && stats.cached > 0)
          details.push(`Cached: ${stats.cached}`);
        if (typeof stats.uploaded === "number" && stats.uploaded > 0)
          details.push(`Uploaded: ${stats.uploaded}`);
        if (typeof stats.removed === "number" && stats.removed > 0)
          details.push(`Removed: ${stats.removed}`);
        if (typeof stats.failed === "number" && stats.failed > 0)
          details.push(`Failed: ${stats.failed}`);
      }
      const lines = [
        `<b>Playlist Complete · ${esc(displayName)}</b>`,
        `<b>Tracks</b> · <code>${effectiveTrackCount} synced</code> · <b>Size</b> · <code>${esc(formatFileSize(totalSize))}</code>`,
      ];
      if (details.length > 0) {
        lines.push(`<b>Run</b> · <code>${esc(details.join(" · "))}</code>`);
      }
      try {
        const bot = createBot(c.env);
        await bot.api.sendMessage(cfg.backendChatId, lines.join("\n"), {
          message_thread_id: cfg.topicOpsLogs,
          parse_mode: "HTML",
        });
      } catch (err) {
        logWarn("playlist_notify_failed", { slug, err: String(err) });
      }
    })();
    scheduleBackground(c, notifyTask);
  }
  return c.json({ ok: true });
});

// 9b. Surgical row-level patch for in-place editMessageMedia updates
nodeApi.post("/playlist/patch-tracks", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody<{
    slug?: string;
    display_name?: string;
    csv_sha256?: string | null;
    total_size_bytes?: number;
    notify?: boolean;
    stats?: {
      cached?: number;
      uploaded?: number;
      removed?: number;
      failed?: number;
    };
    patches?: {
      position: number;
      spotify_uri: string;
      posted_at: number;
    }[];
  }>(auth.bodyText);

  if (
    !body ||
    typeof body.slug !== "string" ||
    !body.slug.trim() ||
    !Array.isArray(body.patches) ||
    body.patches.length === 0 ||
    body.patches.length > 50
  ) {
    return c.json({ error: "Invalid playlist patch payload" }, 400);
  }

  for (const pt of body.patches) {
    if (
      !pt ||
      typeof pt !== "object" ||
      !isNonNegSafeInt(pt.position) ||
      typeof pt.spotify_uri !== "string" ||
      !pt.spotify_uri.trim() ||
      !isNonNegSafeInt(pt.posted_at)
    ) {
      return c.json({ error: "Malformed patch entry in playlist patch payload" }, 400);
    }
  }

  const slug = body.slug.trim().toLowerCase();
  const now = nowSec();
  const stmts: D1PreparedStatement[] = [
    c.env.DB.prepare(
      `UPDATE playlists SET
         display_name = COALESCE(?, display_name),
         last_csv_sha256 = CASE WHEN ? = '' THEN NULL ELSE COALESCE(?, last_csv_sha256) END,
         total_size_bytes = COALESCE(?, total_size_bytes),
         last_synced_at = ?
       WHERE slug = ?`
    ).bind(
      typeof body.display_name === "string" && body.display_name.trim() ? body.display_name : null,
      body.csv_sha256 ?? null,
      body.csv_sha256 ?? null,
      isNonNegSafeInt(body.total_size_bytes) ? body.total_size_bytes : null,
      now,
      slug
    ),
    ...body.patches.map((pt) =>
      c.env.DB.prepare(
        "UPDATE playlist_tracks SET spotify_uri = ?, posted_at = ? WHERE playlist_slug = ? AND position = ?"
      ).bind(pt.spotify_uri, pt.posted_at, slug, pt.position)
    ),
  ];

  const batchRes = await c.env.DB.batch(stmts);
  const delta = extractD1Meta(batchRes);
  scheduleBackground(
    c,
    (async () => {
      if (delta.rowsWritten > 0 || delta.rowsRead > 0) {
        await recordD1Usage(c.env.DB, delta, { force: delta.rowsWritten >= 10 });
      }
      const bot = createBot(c.env);
      await upsertPlaylistHeaderCard(bot, c.env, slug, { allowCreateOnExisting: false });
      await upsertFrontendLobbyCard(bot, c.env, { allowCreate: false });
      if (body.notify && typeof body.display_name === "string") {
        const { groups: cfg, settings } = await getControlSettings(c.env.DB);
        if (cfg.backendChatId && cfg.topicOpsLogs && settings.changelogOutput !== "silent") {
          const lines = [
            `<b>Playlist Updated In-Place · ${esc(body.display_name)}</b>`,
            `<b>Swapped</b> · <code>${body.patches!.length} track${body.patches!.length === 1 ? "" : "s"}</code> · <b>Size</b> · <code>${esc(formatFileSize(isNonNegSafeInt(body.total_size_bytes) ? body.total_size_bytes : 0))}</code>`,
          ];
          await bot.api
            .sendMessage(cfg.backendChatId, lines.join("\n"), {
              message_thread_id: cfg.topicOpsLogs,
              parse_mode: "HTML",
            })
            .catch(() => {});
        }
      }
    })()
  );

  return c.json({ ok: true, patched: body.patches.length });
});

// 10. Update removed playlist status (archive / delete policy)
nodeApi.post("/playlist/status", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody<{ slug?: string; action?: "archive" | "delete" }>(auth.bodyText);
  if (
    !body ||
    typeof body.slug !== "string" ||
    !["archive", "delete"].includes(body.action ?? "")
  ) {
    return c.json({ error: "Invalid playlist status payload" }, 400);
  }
  const slug = body.slug.trim().toLowerCase();
  if (body.action === "archive") {
    await c.env.DB.prepare("UPDATE playlists SET status = 'archived' WHERE slug = ?")
      .bind(slug)
      .run();
  } else {
    await c.env.DB.batch([
      c.env.DB.prepare("DELETE FROM playlists WHERE slug = ?").bind(slug),
      c.env.DB.prepare(
        "UPDATE dead_letter SET status = 'ignored' WHERE playlist_slug = ? AND status = 'open'"
      ).bind(slug),
    ]);
  }
  return c.json({ ok: true });
});

// 11. Report dead-letter failure (deduplicated per playlist + track) & post card in #dead-letter
nodeApi.post("/dead-letter", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody<{
    playlist_slug?: string;
    playlist_name?: string;
    spotify_uri?: string;
    title?: string;
    artists?: string;
    isrc?: string | null;
    duration_ms?: number;
    reason?: string;
  }>(auth.bodyText);
  if (
    !body ||
    typeof body.playlist_slug !== "string" ||
    typeof body.spotify_uri !== "string" ||
    typeof body.title !== "string" ||
    typeof body.artists !== "string"
  ) {
    return c.json({ error: "Invalid dead-letter payload" }, 400);
  }

  const slug = body.playlist_slug.trim().toLowerCase();
  const reason = (body.reason ?? "Match failed").slice(0, 240);
  const existing = await c.env.DB.prepare(
    "SELECT id, dl_msg_id FROM dead_letter WHERE playlist_slug = ? AND spotify_uri = ? AND status IN ('open','queued') LIMIT 1"
  )
    .bind(slug, body.spotify_uri)
    .first<{ id: number; dl_msg_id: number | null }>();

  let dlId: number;
  let deduplicated = false;

  if (existing) {
    dlId = existing.id;
    deduplicated = true;
    await c.env.DB.prepare("UPDATE dead_letter SET reason = ?, status = 'open' WHERE id = ?")
      .bind(reason, existing.id)
      .run();
    if (existing.dl_msg_id !== null) {
      return c.json({ ok: true, dead_letter_id: dlId, deduplicated: true });
    }
  } else {
    const now = nowSec();
    const ins = await c.env.DB.prepare(
      "INSERT INTO dead_letter (playlist_slug, spotify_uri, title, artists, isrc, duration_ms, reason, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?)"
    )
      .bind(
        slug,
        body.spotify_uri,
        body.title,
        body.artists,
        body.isrc ?? null,
        body.duration_ms ?? 0,
        reason,
        now
      )
      .run();
    dlId = Number(ins.meta.last_row_id);
  }

  const cfg = await getGroupConfig(c.env.DB);
  if (cfg.backendChatId && cfg.topicDeadLetter) {
    const durSec = Math.round((body.duration_ms ?? 0) / 1000);
    const dur = `${String(Math.floor(durSec / 60)).padStart(2, "0")}:${String(durSec % 60).padStart(2, "0")}`;
    const html = [
      `<b>Match Failed · ${esc(body.playlist_name ?? slug)}</b>`,
      `<b>Track</b> · <code>${esc(body.title)}</code> — <i>${esc(body.artists)}</i>`,
      `<b>ISRC</b> · <code>${esc(body.isrc ?? "None")}</code> · <b>Duration</b> · <code>${dur}</code>`,
      `<b>Reason</b> · <code>${esc(reason)}</code>`,
      "",
      "<i>Reply directly to this message with a YouTube URL, direct download link, or audio file to override.</i>",
    ].join("\n");
    const kb = new InlineKeyboard()
      .text("Retry Match", `dl:ret:${dlId}`)
      .text("Ignore Track", `dl:ign:${dlId}`);

    try {
      const bot = createBot(c.env);
      const sent = await bot.api.sendMessage(cfg.backendChatId, html, {
        message_thread_id: cfg.topicDeadLetter,
        parse_mode: "HTML",
        reply_markup: kb,
      });
      await c.env.DB.prepare("UPDATE dead_letter SET dl_msg_id = ? WHERE id = ?")
        .bind(sent.message_id, dlId)
        .run();
    } catch (err) {
      logWarn("dead_letter_card_send_failed", {
        dlId,
        slug,
        error: String(err).slice(0, 140),
      });
    }
  }

  return c.json({ ok: true, dead_letter_id: dlId, ...(deduplicated ? { deduplicated: true } : {}) });
});

// 12. Request human-in-the-loop confirmation
nodeApi.post("/confirm/request", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody<{
    kind?: string;
    playlist?: string;
    message_html?: string;
    ok_label?: string;
    skip_label?: string;
    alt_label?: string;
  }>(auth.bodyText);
  if (
    !body ||
    typeof body.kind !== "string" ||
    !body.kind ||
    typeof body.playlist !== "string" ||
    !body.playlist ||
    typeof body.message_html !== "string" ||
    !body.message_html ||
    body.message_html.length > 4096 ||
    typeof body.ok_label !== "string" ||
    !body.ok_label ||
    typeof body.skip_label !== "string" ||
    !body.skip_label
  ) {
    return c.json({ error: "Invalid confirmation payload" }, 400);
  }

  const confirmId = randomHex(5);
  await saveUiState(
    c.env.DB,
    `cfm_${confirmId}`,
    "confirm",
    { kind: body.kind.slice(0, 64), playlist: body.playlist.slice(0, 128) },
    86400
  );

  const cfg = await getGroupConfig(c.env.DB);
  const bot = createBot(c.env);
  const kb = new InlineKeyboard().text(body.ok_label.slice(0, 64), `cfm:ok:${confirmId}`);
  if (body.alt_label) kb.text(body.alt_label.slice(0, 64), `cfm:alt:${confirmId}`);
  kb.text(body.skip_label.slice(0, 64), `cfm:skip:${confirmId}`);

  if (cfg.backendChatId && cfg.topicOpsLogs) {
    await bot.api.sendMessage(cfg.backendChatId, body.message_html, {
      message_thread_id: cfg.topicOpsLogs,
      parse_mode: "HTML",
      reply_markup: kb,
    });
  }

  return c.json({ confirm_id: confirmId });
});

nodeApi.get("/confirm/poll", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const confirmId = c.req.query("confirm_id") ?? "";
  if (!confirmId) return c.json({ error: "Missing confirm_id" }, 400);
  const state = await getUiState<{ decision?: string }>(c.env.DB, `cfm_${confirmId}`);
  return c.json({ decision: state?.decision ?? null });
});

// 12b. Emit actionable operational alert (e.g., YouTube anti-bot pause / cookie expiry) to #ops-logs
nodeApi.post("/alert", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody<{
    kind?: string;
    title?: string;
    detail?: string;
    job_id?: number | null;
  }>(auth.bodyText);
  if (
    !body ||
    typeof body.title !== "string" ||
    !body.title.trim() ||
    typeof body.detail !== "string" ||
    !body.detail.trim()
  ) {
    return c.json({ error: "Invalid alert payload" }, 400);
  }

  const title = body.title.trim().slice(0, 96);
  const detail = body.detail.trim().slice(0, 1000);
  const jobId = isNonNegSafeInt(body.job_id) && body.job_id > 0 ? body.job_id : null;
  const kind = typeof body.kind === "string" ? body.kind.trim().slice(0, 32) : "notice";

  const cfg = await getGroupConfig(c.env.DB);
  const html = [
    ...menuHeader(["Melora Node", title]),
    esc(detail),
    ...(kind === "bot_check"
      ? [
          "",
          "<i>Refresh cookies via</i> <code>melora-node config --cookies-file &lt;path&gt;</code> <i>or</i> <code>--cookies-browser firefox</code><i>, then tap Resume.</i>",
        ]
      : []),
  ].join("\n");
  const kb =
    jobId !== null && kind === "bot_check"
      ? new InlineKeyboard()
          .text("Resume Process", `job:resume:${jobId}`)
          .text("Abort Run", `job:abort:${jobId}`)
      : undefined;

  const bot = createBot(c.env);
  const targetChat =
    cfg.backendChatId && cfg.topicOpsLogs ? cfg.backendChatId : Number(c.env.OWNER_ID);
  const threadOpt =
    cfg.backendChatId && cfg.topicOpsLogs ? { message_thread_id: cfg.topicOpsLogs } : {};
  await bot.api
    .sendMessage(targetChat, html, {
      ...threadOpt,
      parse_mode: "HTML",
      ...(kb ? { reply_markup: kb } : {}),
    })
    .catch((err: unknown) => {
      logWarn("node_alert_send_failed", { kind, error: String(err).slice(0, 140) });
    });

  return c.json({ ok: true });
});

// 13. Mark job complete idempotently & emit clean HTML <blockquote expandable> changelog
nodeApi.post("/job/complete", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody<{
    job_id?: number;
    status?: "done" | "aborted" | "failed";
    elapsed_label?: string;
    summary?: { cached: number; uploaded: number; removed: number; failed: number };
    changelog_html?: string;
    frontend_report?: FrontendReportSection[];
    dead_letter_resolved_id?: number | null;
    stale_backend_48h_count?: number;
  }>(auth.bodyText);

  if (
    !body ||
    typeof body.job_id !== "number" ||
    !["done", "aborted", "failed"].includes(body.status ?? "") ||
    !body.summary
  ) {
    return c.json({ error: "Invalid completion payload" }, 400);
  }

  const now = nowSec();
  const stmts: D1PreparedStatement[] = [
    c.env.DB.prepare(
      "UPDATE jobs SET status = ?, lease_expires = NULL, updated_at = ? WHERE id = ? AND status NOT IN ('done','failed','cancelled') AND NOT (status = 'aborted' AND lease_expires IS NULL)"
    ).bind(body.status, now, body.job_id),
  ];
  if (body.dead_letter_resolved_id) {
    stmts.push(
      c.env.DB.prepare("UPDATE dead_letter SET status = 'resolved' WHERE id = ?").bind(
        body.dead_letter_resolved_id
      )
    );
  }
  const results = await c.env.DB.batch(stmts);
  if ((results[0]?.meta?.changes ?? 0) === 0) {
    return c.json({ ok: true, already_completed: true });
  }

  const [{ groups: cfg, settings }, jobRow] = await Promise.all([
    getControlSettings(c.env.DB),
    c.env.DB.prepare("SELECT type, ingest_msg_id, payload_json, progress_json FROM jobs WHERE id = ?")
      .bind(body.job_id)
      .first<{
        type: string;
        ingest_msg_id: number | null;
        payload_json: string | null;
        progress_json: string | null;
      }>(),
  ]);

  const bot = createBot(c.env);
  const targets = resolveSyncCardTargets(
    jobRow?.payload_json,
    cfg.backendChatId,
    jobRow?.ingest_msg_id
  );

  if (targets.length > 0) {
    const statusDot =
      body.status === "done"
        ? "● Complete"
        : body.status === "aborted"
          ? "◐ Aborted"
          : "○ Failed";
    const jobTitle =
      jobRow?.type === "hard_rebuild"
        ? "Hard Rebuild"
        : jobRow?.type === "soft_rebuild"
          ? "Soft Rebuild"
          : jobRow?.type === "rotate_backend"
            ? "#backend Rotation"
            : "Melora › Ingest";

    let lastPhase: string | undefined;
    let lastStage: string | undefined;
    if (jobRow?.progress_json) {
      try {
        const parsedProg = JSON.parse(jobRow.progress_json) as {
          phase?: unknown;
          stage?: unknown;
        };
        if (typeof parsedProg.phase === "string") lastPhase = parsedProg.phase;
        if (typeof parsedProg.stage === "string") lastStage = parsedProg.stage;
      } catch {
        // ignore malformed progress_json
      }
    }

    const doneSteps =
      body.status === "done" &&
      (jobRow?.type === "hard_rebuild" || jobRow?.type === "soft_rebuild")
        ? renderStageChecklist(
            resolveRebuildStepsAndPhase(jobRow.type, jobRow.payload_json, lastPhase, lastStage)
              .steps,
            null,
            { allDone: true }
          )
        : body.status === "done" && jobRow?.type === "rotate_backend"
          ? renderStageChecklist(BACKEND_ROTATION_STEPS, null, { allDone: true })
          : [];

    const stale48h =
      body.status === "done" &&
      isNonNegSafeInt(body.stale_backend_48h_count) &&
      body.stale_backend_48h_count > 0
        ? body.stale_backend_48h_count
        : 0;

    const deltaLine =
      jobRow?.type === "rotate_backend"
        ? `<b>Migrated</b> · <code>${body.summary.uploaded} active · ${body.summary.failed} failed</code>`
        : `<b>Delta</b> · <code>${body.summary.cached} cached · ${body.summary.uploaded} uploaded · ${body.summary.removed} removed · ${body.summary.failed} failed</code>`;

    const cardLines = [
      `<b>${jobTitle}</b>`,
      `<code>${statusDot} · ${esc(body.elapsed_label ?? "0s")}</code>`,
      ...doneSteps,
      "",
      deltaLine,
    ];
    if (stale48h > 0) {
      cardLines.push(
        `<b>Backend Archive</b> · <code>${stale48h} superseded file${stale48h === 1 ? "" : "s"} &gt;=48h kept in #backend</code>`
      );
    }
    cardLines.push(`<b>Finished</b> · ${formatLiveRelativeTime(now)}`);
    const finalCard = cardLines.join("\n");
    const replyMarkup =
      stale48h > 0
        ? new InlineKeyboard().text("Rotate #backend Topic", "cfg:rbe:card")
        : undefined;

    await Promise.all(
      targets.map((t) =>
        bot.api
          .editMessageText(t.chatId, t.msgId, finalCard, {
            parse_mode: "HTML",
            ...(replyMarkup ? { reply_markup: replyMarkup } : {}),
          })
          .catch((err: unknown) => {
            logWarn("final_card_edit_failed", {
              jobId: body.job_id,
              chatId: t.chatId,
              error: String(err).slice(0, 140),
            });
          })
      )
    );
  }

  if (body.changelog_html && settings.changelogOutput !== "silent") {
    const chunks = splitHtmlSafely(body.changelog_html, 3900);
    if (cfg.backendChatId && cfg.topicOpsLogs) {
      for (const chunk of chunks) {
        await bot.api
          .sendMessage(cfg.backendChatId, chunk, {
            message_thread_id: cfg.topicOpsLogs,
            parse_mode: "HTML",
          })
          .catch((err: unknown) => {
            logWarn("changelog_send_failed", {
              target: "ops-logs",
              error: String(err).slice(0, 140),
            });
          });
      }
    }
    if (
      settings.changelogOutput === "both" &&
      cfg.frontendChatId &&
      body.status === "done" &&
      Array.isArray(body.frontend_report) &&
      body.frontend_report.length > 0
    ) {
      const plRows = (
        await c.env.DB.prepare(
          "SELECT slug, frontend_thread_id FROM playlists WHERE frontend_thread_id IS NOT NULL"
        ).all<{ slug: string; frontend_thread_id: number }>()
      ).results;
      const threadMap = new Map<string, number>();
      for (const r of plRows) threadMap.set(r.slug.toLowerCase(), r.frontend_thread_id);

      const feHtml = renderFrontendReleaseHtml(
        cfg.frontendChatId,
        body.frontend_report,
        threadMap,
        now
      );
      if (feHtml) {
        const feChunks = splitHtmlSafely(feHtml, 3900);
        for (const chunk of feChunks) {
          await bot.api
            .sendMessage(cfg.frontendChatId, chunk, {
              parse_mode: "HTML",
              disable_notification: true,
              link_preview_options: { is_disabled: true },
            })
            .catch((err: unknown) => {
              logWarn("changelog_send_failed", {
                target: "frontend",
                error: String(err).slice(0, 140),
              });
            });
        }
      }
    }
  }

  return c.json({ ok: true });
});

export function splitHtmlSafely(html: string, maxLen: number): string[] {
  if (html.length <= maxLen) return [html];
  const sections = html.split("\n\n");
  const rawChunks: string[] = [];
  let cur = "";

  const pushChunk = (text: string): void => {
    if (!text) return;
    if (text.length <= maxLen) {
      rawChunks.push(text);
      return;
    }
    const lines = text.split("\n");
    const limit = Math.max(64, maxLen - 38);
    let part = "";
    let inBq = false;

    const updateBqState = (line: string, prev: boolean): boolean => {
      const lastOpen = line.lastIndexOf("<blockquote");
      const lastClose = line.lastIndexOf("</blockquote>");
      if (lastOpen === -1 && lastClose === -1) return prev;
      return lastOpen > lastClose;
    };

    for (const rawLine of lines) {
      const line =
        rawLine.length > limit
          ? `${rawLine.slice(0, limit - 1).replace(/&[a-z#0-9]*$/i, "")}…`
          : rawLine;
      const candidate = part ? `${part}\n${line}` : line;
      if (candidate.length > limit && part) {
        rawChunks.push(inBq ? `${part}</blockquote>` : part);
        part = inBq && !line.includes("<blockquote") ? `<blockquote expandable>${line}` : line;
      } else {
        part = candidate;
      }
      inBq = updateBqState(line, inBq);
    }
    if (part) {
      rawChunks.push(inBq ? `${part}</blockquote>` : part);
    }
  };

  for (const sec of sections) {
    if ((cur + "\n\n" + sec).length > maxLen && cur) {
      pushChunk(cur);
      cur = sec;
    } else {
      cur = cur ? `${cur}\n\n${sec}` : sec;
    }
  }
  if (cur) pushChunk(cur);
  return rawChunks;
}
