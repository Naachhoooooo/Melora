import { Hono } from "hono";
import { InlineKeyboard } from "grammy";
import { Env, NodeSessionRow } from "../types";
import {
  randomHex,
  signSessionJwt,
  verifySessionJwt,
  verifySignedNodeRequest,
} from "../auth/ed25519";
import {
  getGroupConfig,
  getIgnoreFilters,
  getSyncSettings,
  getUiState,
  KEY_TRUST_TTL_SEC,
  listPlaylists,
  nowSec,
  saveUiState,
} from "../db/queries";
import { logWarn } from "../utils/log";
import { createBot } from "../bot/bot";
import { esc, formatFileSize, menuHeader, renderProgressBar } from "../bot/ui";

const SESSION_TTL_SEC = 4 * 3600;
const LEASE_TTL_SEC = 180;

export const nodeApi = new Hono<{ Bindings: Env }>();

function resolveCardChatId(
  payloadJson: string | null | undefined,
  fallbackChatId: number | null
): number | null {
  if (payloadJson) {
    try {
      const parsed = JSON.parse(payloadJson) as { card_chat_id?: unknown };
      if (typeof parsed.card_chat_id === "number" && Number.isSafeInteger(parsed.card_chat_id)) {
        return parsed.card_chat_id;
      }
    } catch {
      // Ignore malformed payload JSON and fall back cleanly
    }
  }
  return fallbackChatId;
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

async function requireActiveSession(
  env: Env,
  req: Request
): Promise<
  | { ok: true; session: NodeSessionRow; bodyText: string }
  | { ok: false; status: number; error: string }
> {
  const sigCheck = await verifySignedNodeRequest(env, req);
  if (!sigCheck.ok) return sigCheck;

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
    const nextTrust = now + KEY_TRUST_TTL_SEC;
    await c.env.DB.batch([
      c.env.DB.prepare(
        "INSERT INTO node_sessions (session_id, key_id, hostname, ip_address, mode, status, approval_msg_id, expires_at, created_at) VALUES (?, ?, ?, ?, ?, 'approved', NULL, ?, ?)"
      ).bind(sid, sig.data.keyId, hostname, ip, mode, expiresAt, now),
      c.env.DB.prepare(
        "UPDATE node_keys SET trusted_until = ? WHERE key_id = ? AND revoked_at IS NULL"
      ).bind(nextTrust, sig.data.keyId),
    ]);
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

  // Atomic one-time claim so BOT_TOKEN + session JWT cannot be re-fetched on an already-claimed session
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

  const [groups, settings, filters, playlists] = await Promise.all([
    getGroupConfig(c.env.DB),
    getSyncSettings(c.env.DB),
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

// 5. Fetch current playlist_tracks + cached track metadata for URIs or entire playlist
nodeApi.post("/state/playlist", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody < {
    slug?: string;
    uris?: string[];
  include_cached ?: boolean;
}> (auth.bodyText, true);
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

const cachedTracks: Record<
  string,
    {
  backend_file_id: string;
  backend_msg_id: number;
  file_size_bytes: number;
  title: string;
  artists: string;
  album: string | null;
  isrc: string | null;
  duration_ms: number;
  yt_video_id: string | null;
  updated_at: number;
}
  > = { };

const uriSet = new Set<string>(Array.isArray(body.uris) ? body.uris.filter((u) => typeof u === "string") : []);
if (body.include_cached || uriSet.size === 0) {
  for (const pt of playlistTracks) uriSet.add(pt.spotify_uri);
}
const uris = [...uriSet];

// Safe chunks of <= 80 bound params (below D1's 100-param ceiling)
for (let i = 0; i < uris.length; i += 80) {
  const chunk = uris.slice(i, i + 80);
  const placeholders = chunk.map(() => "?").join(",");
  const res = await c.env.DB.prepare(
      `SELECT spotify_uri, backend_file_id, backend_msg_id, file_size_bytes, title, artists, album, isrc, duration_ms, yt_video_id, updated_at FROM tracks WHERE spotify_uri IN (${placeholders})`
  )
    .bind(...chunk)
    .all<{
      spotify_uri: string;
      backend_file_id: string;
      backend_msg_id: number;
      file_size_bytes: number;
      title: string;
      artists: string;
      album: string | null;
      isrc: string | null;
      duration_ms: number;
      yt_video_id: string | null;
      updated_at: number;
    }>();
  for (const r of res.results) {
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
      updated_at: r.updated_at,
    };
  }
}

return c.json({ playlist_tracks: playlistTracks, cached_tracks: cachedTracks });
});

// 6. Lease next queued job atomically
nodeApi.post("/lease", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const settings = await getSyncSettings(c.env.DB);
  if (settings.queuePaused) {
    return c.json({ job: null, paused: true });
  }

  const now = nowSec();
  await c.env.DB.batch([
    c.env.DB.prepare("UPDATE node_sessions SET last_heartbeat = ? WHERE session_id = ?").bind(
      now,
      auth.session.session_id
    ),
    c.env.DB.prepare(
      "UPDATE jobs SET status = 'queued', lease_expires = NULL, updated_at = ? WHERE status IN ('leased','running','paused') AND lease_expires IS NOT NULL AND lease_expires < ?"
    ).bind(now, now),
  ]);

  const candidate = await c.env.DB.prepare(
    "SELECT id, type, ingest_file_id, ingest_msg_id, payload_json FROM jobs WHERE status = 'queued' ORDER BY created_at ASC LIMIT 1"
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

// 7. Heartbeat + diff-gated live progress card edit + remote command delivery
nodeApi.post("/heartbeat", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody < {
    job_id?: number;
    progress?: {
      playlist: string;
      playlist_idx: number;
      playlist_total: number;
      queued_playlists?: number;
      stage: string;
      track?: string;
      eta_label?: string;
      done: number;
      total: number;
      cached: number;
      uploaded: number;
      removed: number;
      failed: number;
      paused?: boolean;
    };
}> (auth.bodyText, true);
if (!body) return c.json({ error: "Invalid JSON body" }, 400);

const now = nowSec();
const pendingCmd = auth.session.pending_cmd;

let prevJob: {
  status: string;
  ingest_msg_id: number | null;
  payload_json: string | null;
  progress_json: string | null;
} | null = null;
if (typeof body.job_id === "number") {
  prevJob = await c.env.DB.prepare(
    "SELECT status, ingest_msg_id, payload_json, progress_json FROM jobs WHERE id = ?"
  )
    .bind(body.job_id)
    .first<{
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
  await c.env.DB.batch(stmts);

    // Only edit Telegram progress card when job is active and progress actually changed
    const progressChanged =
      Boolean(nextProgressJson) && nextProgressJson !== (prevJob?.progress_json ?? null);
    if (
      typeof body.job_id === "number" &&
      body.progress &&
      progressChanged &&
      prevJob?.ingest_msg_id &&
      (prevJob.status === "running" || prevJob.status === "paused")
    ) {
      const cfg = await getGroupConfig(c.env.DB);
      const cardChatId = resolveCardChatId(prevJob.payload_json, cfg.backendChatId);
        if (cardChatId) {
          const pr = body.progress;
          const isPaused = Boolean(pr.paused) || prevJob.status === "paused";
          const remainingPlaylists =
            typeof pr.queued_playlists === "number"
              ? Math.max(0, pr.queued_playlists)
              : Math.max(0, (pr.playlist_total ?? 0) - (pr.playlist_idx ?? 0));
          const runningLabel = pr.track?.trim() ? pr.track.trim() : pr.stage;
          const etaLine = pr.eta_label?.trim() ? pr.eta_label.trim() : "Calculating...";
          const html = [
            `<b>Sync ${isPaused ? "Paused" : "in Progress"} · Job #${body.job_id}</b>`,
            `<b>Playlist</b> · <code>${esc(pr.playlist)}</code>`,
            `<b>Queued</b> · <code>${remainingPlaylists} playlist${remainingPlaylists === 1 ? "" : "s"}</code>`,
            `<b>Running</b> · <code>${esc(runningLabel)}</code>`,
            `<code>${renderProgressBar(pr.done, pr.total)}</code> · <code>${pr.done} / ${pr.total}</code>`,
            `<b>ETA</b> · <code>${esc(etaLine)}</code>`,
            "",
            `<b>Cached</b> · <code>${pr.cached}</code> · <b>Uploaded</b> · <code>${pr.uploaded}</code>`,
            `<b>Removed</b> · <code>${pr.removed}</code> · <b>Failed</b> · <code>${pr.failed}</code>`,
          ].join("\n");
          const kb = new InlineKeyboard()
            .text(isPaused ? "Resume" : "Pause", `job:${isPaused ? "resume" : "pause"}:${body.job_id}`)
            .text("Abort Run", `job:abort:${body.job_id}`);
          const bot = createBot(c.env);
          await bot.api
        .editMessageText(cardChatId, prevJob.ingest_msg_id, html, {
              parse_mode: "HTML",
              reply_markup: kb,
            })
        .catch((err: unknown) => {
                  const msg = String(err);
                  if (!msg.includes("message is not modified")) {
                    logWarn("heartbeat_card_edit_failed", { jobId: body.job_id, error: msg.slice(0, 140) });
                  }
                });
            }
  }

        return c.json({ ok: true, command: pendingCmd });
      });

      // 8. Commit newly indexed #backend tracks in safe batches
      nodeApi.post("/commit/tracks", async (c) => {
        const auth = await requireActiveSession(c.env, c.req.raw);
        if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody < {
      notify?: boolean;
      stats?: {
        cached?: number;
        uploaded?: number;
        removed?: number;
        failed?: number;
      };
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
      }> (auth.bodyText);
      if (!body || !Array.isArray(body.tracks)) {
        return c.json({ error: "Invalid tracks payload" }, 400);
      }

      const now = nowSec();
  const stmts: D1PreparedStatement[] = [];
  for (const t of body.tracks) {
    stmts.push(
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
        t.isrc,
        t.title,
        t.artists,
        t.album,
        t.duration_ms,
        t.yt_video_id,
        t.backend_file_id,
        t.backend_msg_id,
        t.file_size_bytes,
        t.match_source,
        now
      ),
      c.env.DB.prepare(
        "UPDATE dead_letter SET status = 'resolved' WHERE spotify_uri = ? AND status IN ('open', 'queued')"
      ).bind(t.spotify_uri)
    );
  }

        for (let i = 0; i < stmts.length; i += 100) {
          await c.env.DB.batch(stmts.slice(i, i + 100));
        }
        return c.json({ ok: true, count: body.tracks.length });
      });

      // 9. Commit playlist metadata + ordered bundle pointers (with chunked batching & rename migration)
      nodeApi.post("/commit/playlist", async (c) => {
        const auth = await requireActiveSession(c.env, c.req.raw);
        if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody < {
          slug?: string;
          previous_slug?: string | null;
          display_name?: string;
          frontend_thread_id?: number;
          status?: "active" | "archived";
          csv_sha256?: string | null;
          total_size_bytes?: number;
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
      }> (auth.bodyText);

      if (
        !body ||
        typeof body.slug !== "string" ||
        !body.slug.trim() ||
        typeof body.display_name !== "string" ||
        typeof body.frontend_thread_id !== "number" ||
        !Array.isArray(body.tracks)
      ) {
        return c.json({ error: "Invalid playlist commit payload" }, 400);
      }

      const slug = body.slug.trim().toLowerCase();
      const prevSlug =
        typeof body.previous_slug === "string" && body.previous_slug.trim()
          ? body.previous_slug.trim().toLowerCase()
          : null;
      const now = nowSec();
  const status = body.status === "archived" ? "archived" : "active";

      const headStmts: D1PreparedStatement[] = [];
      if (prevSlug && prevSlug !== slug) {
        // Migrate renamed playlist cleanly without losing historical references
        headStmts.push(c.env.DB.prepare("DELETE FROM playlists WHERE slug = ?").bind(prevSlug));
      }
      headStmts.push(
        c.env.DB.prepare(
          `INSERT INTO playlists (slug, display_name, frontend_thread_id, status, last_csv_sha256, track_count, total_size_bytes, last_synced_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
       ON CONFLICT(slug) DO UPDATE SET
         display_name = excluded.display_name,
         frontend_thread_id = excluded.frontend_thread_id,
         status = excluded.status,
         last_csv_sha256 = CASE WHEN excluded.last_csv_sha256 = '' THEN NULL ELSE COALESCE(excluded.last_csv_sha256, playlists.last_csv_sha256) END,
         track_count = excluded.track_count,
         total_size_bytes = excluded.total_size_bytes,
         last_synced_at = excluded.last_synced_at`
        ).bind(
          slug,
          body.display_name,
          body.frontend_thread_id,
          status,
          body.csv_sha256 ?? null,
          body.tracks.length,
          body.total_size_bytes ?? 0,
          now
        ),
      c.env.DB.prepare("DELETE FROM playlist_tracks WHERE playlist_slug = ?").bind(slug)
  );

  const trackStmts = body.tracks.map((pt) =>
          c.env.DB.prepare(
            "INSERT INTO playlist_tracks (playlist_slug, position, spotify_uri, frontend_msg_id, bundle_index, posted_at) VALUES (?, ?, ?, ?, ?, ?)"
          ).bind(slug, pt.position, pt.spotify_uri, pt.frontend_msg_id, pt.bundle_index, pt.posted_at)
        );

        if (trackStmts.length <= 199) {
          await c.env.DB.batch([
            ...headStmts,
            ...trackStmts,
            c.env.DB.prepare(
              "UPDATE dead_letter SET status = 'resolved' WHERE playlist_slug = ? AND status IN ('open', 'queued') AND spotify_uri IN (SELECT spotify_uri FROM playlist_tracks WHERE playlist_slug = ?)"
            ).bind(slug, slug),
          ]);
        } else {
          await c.env.DB.batch(headStmts);
          for (let i = 0; i < trackStmts.length; i += 200) {
            await c.env.DB.batch(trackStmts.slice(i, i + 200));
          }
        await c.env.DB.prepare(
          "UPDATE dead_letter SET status = 'resolved' WHERE playlist_slug = ? AND status IN ('open', 'queued') AND spotify_uri IN (SELECT spotify_uri FROM playlist_tracks WHERE playlist_slug = ?)"
        )
          .bind(slug, slug)
          .run();
      }

      if (body.notify) {
        const [cfg, settings] = await Promise.all([
          getGroupConfig(c.env.DB),
          getSyncSettings(c.env.DB),
        ]);
        if (cfg.backendChatId && cfg.topicOpsLogs && settings.changelogOutput !== "silent") {
          const stats = body.stats;
          const details: string[] = [];
          if (stats) {
            if (typeof stats.cached === "number" && stats.cached > 0) {
              details.push(`Cached: ${stats.cached}`);
            }
            if (typeof stats.uploaded === "number" && stats.uploaded > 0) {
              details.push(`Uploaded: ${stats.uploaded}`);
            }
            if (typeof stats.removed === "number" && stats.removed > 0) {
              details.push(`Removed: ${stats.removed}`);
            }
            if (typeof stats.failed === "number" && stats.failed > 0) {
              details.push(`Failed: ${stats.failed}`);
            }
          }
          const lines = [
            `<b>Playlist Complete · ${esc(body.display_name)}</b>`,
            `<b>Tracks</b> · <code>${body.tracks.length} synced</code> · <b>Size</b> · <code>${esc(formatFileSize(body.total_size_bytes ?? 0))}</code>`,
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
        }
      }
      return c.json({ ok: true });
      });

      // 10. Update removed playlist status (archive / delete policy)
      nodeApi.post("/playlist/status", async (c) => {
        const auth = await requireActiveSession(c.env, c.req.raw);
        if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

        const body = parseJsonBody<{ slug?: string; action?: "archive" | "delete" }>(auth.bodyText);
        if (!body || typeof body.slug !== "string" || !["archive", "delete"].includes(body.action ?? "")) {
          return c.json({ error: "Invalid playlist status payload" }, 400);
        }
        const slug = body.slug.trim().toLowerCase();
        if (body.action === "archive") {
          await c.env.DB.prepare("UPDATE playlists SET status = 'archived' WHERE slug = ?").bind(slug).run();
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

    if (existing) {
      await c.env.DB.prepare("UPDATE dead_letter SET reason = ? WHERE id = ?")
        .bind(reason, existing.id)
        .run();
      return c.json({ ok: true, dead_letter_id: existing.id, deduplicated: true });
    }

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
    const dlId = Number(ins.meta.last_row_id);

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
        "<i>Reply directly to this message with a YouTube or YouTube Music URL to override.</i>",
      ].join("\n");
      const kb = new InlineKeyboard()
        .text("Retry Match", `dl:ret:${dlId}`)
        .text("Ignore Track", `dl:ign:${dlId}`);

      const bot = createBot(c.env);
      const sent = await bot.api.sendMessage(cfg.backendChatId, html, {
        message_thread_id: cfg.topicDeadLetter,
        parse_mode: "HTML",
        reply_markup: kb,
      });
      await c.env.DB.prepare("UPDATE dead_letter SET dl_msg_id = ? WHERE id = ?")
        .bind(sent.message_id, dlId)
        .run();
    }

    return c.json({ ok: true, dead_letter_id: dlId });
  });

  // 12. Request human-in-the-loop confirmation
  nodeApi.post("/confirm/request", async (c) => {
    const auth = await requireActiveSession(c.env, c.req.raw);
    if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody < {
      kind?: string;
      playlist?: string;
      message_html?: string;
      ok_label?: string;
      skip_label?: string;
      alt_label?: string;
  }> (auth.bodyText);
  if (
    !body ||
    !body.kind ||
    !body.playlist ||
    !body.message_html ||
    !body.ok_label ||
    !body.skip_label
  ) {
    return c.json({ error: "Invalid confirmation payload" }, 400);
  }

  const confirmId = randomHex(5);
  await saveUiState(
    c.env.DB,
    `cfm_${confirmId}`,
    "confirm",
    { kind: body.kind, playlist: body.playlist },
    86400
  );

  const cfg = await getGroupConfig(c.env.DB);
  const bot = createBot(c.env);
  const kb = new InlineKeyboard().text(body.ok_label, `cfm:ok:${confirmId}`);
  if (body.alt_label) kb.text(body.alt_label, `cfm:alt:${confirmId}`);
  kb.text(body.skip_label, `cfm:skip:${confirmId}`);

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

// 13. Mark job complete & emit clean HTML <blockquote expandable> changelog
nodeApi.post("/job/complete", async (c) => {
  const auth = await requireActiveSession(c.env, c.req.raw);
  if (!auth.ok) return c.json({ error: auth.error }, auth.status as 401);

  const body = parseJsonBody<{
    job_id?: number;
    status?: "done" | "aborted" | "failed";
    elapsed_label?: string;
    summary?: { cached: number; uploaded: number; removed: number; failed: number };
    changelog_html?: string;
    dead_letter_resolved_id?: number | null;
  }>(auth.bodyText);

  if (
    !body ||
    typeof body.job_id !== "number" ||
    !["done", "aborted", "failed"].includes(body.status ?? "") ||
    !body.summary
  ) {
    return c.json({ error: "Invalid completion payload" }, 400);
  }

  const stmts: D1PreparedStatement[] = [
    c.env.DB.prepare(
      "UPDATE jobs SET status = ?, lease_expires = NULL, updated_at = ? WHERE id = ?"
    ).bind(body.status, nowSec(), body.job_id),
  ];
  if (body.dead_letter_resolved_id) {
    stmts.push(
      c.env.DB.prepare("UPDATE dead_letter SET status = 'resolved' WHERE id = ?").bind(
        body.dead_letter_resolved_id
      )
    );
  }
  await c.env.DB.batch(stmts);

  const [cfg, settings, jobRow] = await Promise.all([
    getGroupConfig(c.env.DB),
    getSyncSettings(c.env.DB),
    c.env.DB.prepare("SELECT ingest_msg_id, payload_json FROM jobs WHERE id = ?")
      .bind(body.job_id)
      .first<{ ingest_msg_id: number | null; payload_json: string | null }>(),
  ]);

  const bot = createBot(c.env);
  const cardChatId = resolveCardChatId(jobRow?.payload_json, cfg.backendChatId);

  if (jobRow?.ingest_msg_id && cardChatId) {
    const finalCard = [
      `<b>Sync ${body.status === "done" ? "Complete" : body.status === "aborted" ? "Aborted" : "Failed"} · Job #${body.job_id}</b>`,
      `<code>${esc(body.elapsed_label ?? "0s")}</code> · <code>${body.summary.cached}</code> cached · <code>${body.summary.uploaded}</code> uploaded · <code>${body.summary.removed}</code> removed · <code>${body.summary.failed}</code> failed`,
    ].join("\n");
    await bot.api
      .editMessageText(cardChatId, jobRow.ingest_msg_id, finalCard, {
        parse_mode: "HTML",
      })
      .catch ((err: unknown) => {
      logWarn("final_card_edit_failed", {
        jobId: body.job_id,
        error: String(err).slice(0, 140),
      });
    });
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
          .catch ((err: unknown) => {
        logWarn("changelog_send_failed", {
          target: "ops-logs",
          error: String(err).slice(0, 140),
        });
      });
    }
  }
  if (settings.changelogOutput === "both" && cfg.frontendChatId) {
    for (const chunk of chunks) {
      await bot.api
        .sendMessage(cfg.frontendChatId, chunk, { parse_mode: "HTML" })
          .catch ((err: unknown) => {
        logWarn("changelog_send_failed", {
          target: "frontend",
          error: String(err).slice(0, 140),
        });
      });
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
      // Split oversized single section on line boundaries while keeping <blockquote expandable> balanced
      const openBq = text.includes("<blockquote expandable>");
      const lines = text.split("\n");
      let part = "";
      for (const line of lines) {
        const candidate = part ? `${part}\n${line}` : line;
        if (candidate.length > maxLen - 24 && part) {
          const balanced =
            openBq && part.includes("<blockquote") && !part.includes("</blockquote>")
              ? `${part}</blockquote>`
              : part;
          rawChunks.push(balanced);
          part =
            openBq && !line.includes("<blockquote")
              ? `<blockquote expandable>${line}`
              : line;
        } else {
          part = candidate;
        }
      }
      if (part) {
        const balanced =
          openBq && part.includes("<blockquote") && !part.includes("</blockquote>")
            ? `${part}</blockquote>`
            : part;
        rawChunks.push(balanced);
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
