import { parseTopicIconMap } from "../bot/topics";
import {
  DeadLetterRow,
  GroupConfig,
  JobRow,
  NodeKeyRow,
  NodeSessionRow,
  PlaylistRow,
  SyncSettings,
  TrackRow,
} from "../types";

export const KEY_TRUST_TTL_SEC = 7 * 86400;

export function nowSec(): number {
  return Math.floor(Date.now() / 1000);
}

export function parsePositiveInt(raw: string | undefined): number | null {
  if (!raw || !/^\d+$/.test(raw)) return null;
  const n = Number(raw);
  return Number.isSafeInteger(n) && n > 0 ? n : null;
}

export async function getSettingsMap(db: D1Database): Promise<Record<string, string>> {
  const res = await db
    .prepare("SELECT key, value FROM settings")
    .all<{ key: string; value: string }>();
  const map: Record<string, string> = {};
  for (const row of res.results) map[row.key] = row.value;
  return map;
}

export async function setSetting(db: D1Database, key: string, value: string): Promise<void> {
  await db
    .prepare(
      "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at"
    )
    .bind(key, value, nowSec())
    .run();
}

export async function deleteSettings(db: D1Database, keys: string[]): Promise<void> {
  if (!keys.length) return;
  await db.batch(keys.map((k) => db.prepare("DELETE FROM settings WHERE key = ?").bind(k)));
}

export function parseGroupConfig(m: Record<string, string>): GroupConfig {
  const num = (k: string): number | null => (m[k] ? Number(m[k]) : null);
  return {
    frontendChatId: num("frontend_chat_id"),
    frontendTitle: m["frontend_title"] ?? null,
    frontendLobbyMsgId: num("frontend_lobby_msg_id"),
    backendChatId: num("backend_chat_id"),
    backendTitle: m["backend_title"] ?? null,
    topicBackend: num("topic_backend"),
    topicIngest: num("topic_ingest"),
    topicOpsLogs: num("topic_ops_logs"),
    topicDeadLetter: num("topic_dead_letter"),
    topicIcons: parseTopicIconMap(m["topic_icon_map"]),
  };
}

export function parseSyncSettings(m: Record<string, string>): SyncSettings {
  const removal = (m["removal_policy"] ?? "archive") as SyncSettings["removalPolicy"];
  const changelog = (m["changelog_output"] ?? "backend") as SyncSettings["changelogOutput"];
  const pickerDefault = (m["picker_default"] ?? "linked") as SyncSettings["pickerDefault"];
  const audioMetadata = (m["audio_metadata"] ?? "standard") as SyncSettings["audioMetadata"];
  return {
    removalPolicy: ["archive", "delete", "keep"].includes(removal) ? removal : "archive",
    massRemovalFuse: Number(m["mass_removal_fuse"] ?? "50"),
    changelogOutput: ["backend", "both", "silent"].includes(changelog) ? changelog : "backend",
    pickerDefault: ["linked", "all"].includes(pickerDefault) ? pickerDefault : "linked",
    audioMetadata: ["standard", "rich"].includes(audioMetadata) ? audioMetadata : "standard",
    renameCheck: (m["rename_check"] ?? "1") === "1",
    reorderGuard: Number(m["reorder_guard"] ?? "50"),
    builtinFiltersOn: (m["builtin_filters_on"] ?? "1") === "1",
    queuePaused: (m["queue_paused"] ?? "0") === "1",
  };
}

export async function getControlSettings(
  db: D1Database
): Promise<{ groups: GroupConfig; settings: SyncSettings }> {
  const m = await getSettingsMap(db);
  return { groups: parseGroupConfig(m), settings: parseSyncSettings(m) };
}

export async function getGroupConfig(db: D1Database): Promise<GroupConfig> {
  return parseGroupConfig(await getSettingsMap(db));
}

export async function getSyncSettings(db: D1Database): Promise<SyncSettings> {
  return parseSyncSettings(await getSettingsMap(db));
}

export async function getIgnoreFilters(
  db: D1Database
): Promise<{ pattern: string; is_builtin: number; enabled: number }[]> {
  const res = await db
    .prepare(
      "SELECT pattern, is_builtin, enabled FROM ignore_filters ORDER BY is_builtin DESC, pattern ASC"
    )
    .all<{ pattern: string; is_builtin: number; enabled: number }>();
  return res.results;
}

export async function getActiveIgnorePatterns(db: D1Database): Promise<string[]> {
  const settings = await getSyncSettings(db);
  const rows = await getIgnoreFilters(db);
  return rows
    .filter((r) => r.enabled === 1 && (r.is_builtin === 0 || settings.builtinFiltersOn))
    .map((r) => r.pattern);
}

export async function listPlaylists(db: D1Database): Promise<PlaylistRow[]> {
  const res = await db
    .prepare("SELECT * FROM playlists ORDER BY status ASC, display_name COLLATE NOCASE ASC")
    .all<PlaylistRow>();
  return res.results;
}

export async function getPlaylistById(db: D1Database, id: number): Promise<PlaylistRow | null> {
  return db.prepare("SELECT * FROM playlists WHERE id = ?").bind(id).first<PlaylistRow>();
}

export async function getPlaylistBySlug(db: D1Database, slug: string): Promise<PlaylistRow | null> {
  return db
    .prepare("SELECT * FROM playlists WHERE slug = ?")
    .bind(slug.toLowerCase())
    .first<PlaylistRow>();
}

export async function setPlaylistTopicIconByThreadId(
  db: D1Database,
  threadId: number,
  iconCustomEmojiId: string | null
): Promise<boolean> {
  const res = await db
    .prepare("UPDATE playlists SET icon_custom_emoji_id = ? WHERE frontend_thread_id = ?")
    .bind(iconCustomEmojiId && iconCustomEmojiId.trim() ? iconCustomEmojiId.trim() : null, threadId)
    .run();
  return (res.meta?.changes ?? 0) > 0;
}

export async function getLibraryTotals(db: D1Database): Promise<{
  playlistCount: number;
  activeTopicCount: number;
  trackCount: number;
  totalSizeBytes: number;
  pendingJobs: number;
  openDeadLetters: number;
}> {
  const [p, t, j, d] = await db.batch([
    db.prepare(
      "SELECT COUNT(*) AS total, SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active_cnt FROM playlists"
    ),
    db.prepare("SELECT COUNT(*) AS cnt, COALESCE(SUM(file_size_bytes), 0) AS sz FROM tracks"),
    db.prepare(
      "SELECT COUNT(*) AS cnt FROM jobs WHERE status IN ('queued','leased','running','paused','waiting_confirm')"
    ),
    db.prepare("SELECT COUNT(*) AS cnt FROM dead_letter WHERE status = 'open'"),
  ]);
  const pr = (p?.results[0] as { total: number; active_cnt: number | null } | undefined) ?? {
    total: 0,
    active_cnt: 0,
  };
  const tr = (t?.results[0] as { cnt: number; sz: number } | undefined) ?? { cnt: 0, sz: 0 };
  const jr = (j?.results[0] as { cnt: number } | undefined) ?? { cnt: 0 };
  const dr = (d?.results[0] as { cnt: number } | undefined) ?? { cnt: 0 };
  return {
    playlistCount: pr.total,
    activeTopicCount: pr.active_cnt ?? 0,
    trackCount: tr.cnt,
    totalSizeBytes: tr.sz,
    pendingJobs: jr.cnt,
    openDeadLetters: dr.cnt,
  };
}

export async function getPlaylistsOverviewMetrics(db: D1Database): Promise<{
  trackedCount: number;
  totalDurationMs: number;
  losslessCount: number;
}> {
  const row = await db
    .prepare(
      `SELECT
         COUNT(*) AS cnt,
         COALESCE(SUM(t.duration_ms), 0) AS dur_ms,
         SUM(
           CASE
             WHEN t.match_source IN ('local', 'lossless', 'mirror', 'account', 'override')
              AND t.duration_ms > 0
              AND ((t.file_size_bytes * 8.0) / t.duration_ms) >= 450.0
             THEN 1 ELSE 0
           END
         ) AS lossless_cnt
       FROM playlist_tracks pt
       JOIN tracks t ON t.spotify_uri = pt.spotify_uri`
    )
    .first<{ cnt: number; dur_ms: number; lossless_cnt: number | null }>();

  return {
    trackedCount: Number(row?.cnt ?? 0),
    totalDurationMs: Number(row?.dur_ms ?? 0),
    losslessCount: Number(row?.lossless_cnt ?? 0),
  };
}

export async function getPlaylistDetailMetrics(
  db: D1Database,
  slug: string
): Promise<{
  dlCount: number;
  trackedCount: number;
  totalDurationMs: number;
  losslessCount: number;
}> {
  const norm = slug.trim().toLowerCase();
  const [dlRes, aggRes] = await db.batch([
    db
      .prepare("SELECT COUNT(*) AS cnt FROM dead_letter WHERE playlist_slug = ? AND status = 'open'")
      .bind(norm),
    db
      .prepare(
        `SELECT
           COUNT(*) AS cnt,
           COALESCE(SUM(t.duration_ms), 0) AS dur_ms,
           SUM(
             CASE
               WHEN t.match_source IN ('local', 'lossless', 'mirror', 'account', 'override')
                AND t.duration_ms > 0
                AND ((t.file_size_bytes * 8.0) / t.duration_ms) >= 450.0
               THEN 1 ELSE 0
             END
           ) AS lossless_cnt
         FROM playlist_tracks pt
         JOIN tracks t ON t.spotify_uri = pt.spotify_uri
         WHERE pt.playlist_slug = ?`
      )
      .bind(norm),
  ]);

  const dl = (dlRes?.results[0] as { cnt: number } | undefined)?.cnt ?? 0;
  const agg = (aggRes?.results[0] as
    | { cnt: number; dur_ms: number; lossless_cnt: number | null }
    | undefined) ?? { cnt: 0, dur_ms: 0, lossless_cnt: 0 };

  return {
    dlCount: Number(dl),
    trackedCount: Number(agg.cnt ?? 0),
    totalDurationMs: Number(agg.dur_ms ?? 0),
    losslessCount: Number(agg.lossless_cnt ?? 0),
  };
}

function clampQuery(str: string, maxChars = 64): string {
  return str.trim().replace(/\s+/g, " ").slice(0, maxChars);
}

function buildFtsMatchExpr(query: string): string {
  const cleaned = query.replace(/["*^():+\-{}[\]~\\]/g, " ");
  const tokens = cleaned
    .split(/\s+/)
    .map((t) => t.trim())
    .filter(Boolean)
    .slice(0, 6);
  if (tokens.length === 0) return "";
  return tokens.map((t) => `"${t}"*`).join(" ");
}

export async function searchTracks(
  db: D1Database,
  rawQuery: string,
  page: number,
  pageSize = 5
): Promise<{ rows: TrackRow[]; total: number; query: string }> {
  const q = clampQuery(rawQuery, 64);
  if (!q) return { rows: [], total: 0, query: "" };
  const ftsExpr = buildFtsMatchExpr(q);
  if (!ftsExpr) return { rows: [], total: 0, query: q };

  const safePage = Math.max(1, page);
  const offset = (safePage - 1) * pageSize;

  const [countRes, listRes] = await db.batch([
    db.prepare("SELECT COUNT(*) AS cnt FROM tracks_fts WHERE tracks_fts MATCH ?").bind(ftsExpr),
    db
      .prepare(
        "SELECT t.* FROM tracks_fts f JOIN tracks t ON t.rowid = f.rowid WHERE tracks_fts MATCH ? ORDER BY rank, t.title COLLATE NOCASE ASC LIMIT ? OFFSET ?"
      )
      .bind(ftsExpr, pageSize, offset),
  ]);
  const total = ((countRes?.results[0] as { cnt: number } | undefined)?.cnt) ?? 0;
  return { rows: (listRes?.results ?? []) as TrackRow[], total, query: q };
}

export async function getActiveNodeSession(db: D1Database): Promise<NodeSessionRow | null> {
  const now = nowSec();
  return db
    .prepare(
      "SELECT * FROM node_sessions WHERE status = 'approved' AND expires_at > ? ORDER BY last_heartbeat DESC LIMIT 1"
    )
    .bind(now)
    .first<NodeSessionRow>();
}

export async function getLatestNodeSession(db: D1Database): Promise<NodeSessionRow | null> {
  return db
    .prepare(
      "SELECT * FROM node_sessions WHERE status IN ('approved','revoked') ORDER BY created_at DESC LIMIT 1"
    )
    .first<NodeSessionRow>();
}

export async function listNodeKeys(db: D1Database): Promise<NodeKeyRow[]> {
  const res = await db
    .prepare("SELECT * FROM node_keys WHERE revoked_at IS NULL ORDER BY created_at DESC")
    .all<NodeKeyRow>();
  return res.results;
}

export async function saveUiState(
  db: D1Database,
  id: string,
  kind: string,
  payload: unknown,
  ttlSeconds = 3600
): Promise<void> {
  const now = nowSec();
  await db
    .prepare(
      "INSERT INTO ui_state (id, kind, payload_json, expires_at) VALUES (?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET kind = excluded.kind, payload_json = excluded.payload_json, expires_at = excluded.expires_at"
    )
    .bind(id, kind, JSON.stringify(payload), now + ttlSeconds)
    .run();
}

export async function getUiState<T>(db: D1Database, id: string): Promise<T | null> {
  const row = await db
    .prepare("SELECT payload_json, expires_at FROM ui_state WHERE id = ?")
    .bind(id)
    .first<{ payload_json: string; expires_at: number }>();
  if (!row || row.expires_at < nowSec()) return null;
  try {
    return JSON.parse(row.payload_json) as T;
  } catch {
    return null;
  }
}

/** Atomically reads and deletes a ui_state record to prevent double-tap duplicate actions. */
export async function consumeUiState<T>(db: D1Database, id: string): Promise<T | null> {
  const row = await db
    .prepare("DELETE FROM ui_state WHERE id = ? RETURNING payload_json, expires_at")
    .bind(id)
    .first<{ payload_json: string; expires_at: number }>();
  if (!row || row.expires_at < nowSec()) return null;
  try {
    return JSON.parse(row.payload_json) as T;
  } catch {
    return null;
  }
}

export async function deleteUiState(db: D1Database, id: string): Promise<void> {
  await db.prepare("DELETE FROM ui_state WHERE id = ?").bind(id).run();
}

export async function createJob(
  db: D1Database,
  type: JobRow["type"],
  status: string,
  payload: unknown,
  ingestFileId: string | null = null,
  ingestMsgId: number | null = null
): Promise<number> {
  const now = nowSec();
  const res = await db
    .prepare(
      "INSERT INTO jobs (type, status, ingest_file_id, ingest_msg_id, payload_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)"
    )
    .bind(type, status, ingestFileId, ingestMsgId, JSON.stringify(payload), now, now)
    .run();
  return Number(res.meta.last_row_id);
}

export async function listPendingJobs(db: D1Database): Promise<JobRow[]> {
  const res = await db
    .prepare(
      "SELECT * FROM jobs WHERE status IN ('queued','leased','running','paused','waiting_confirm') ORDER BY created_at ASC LIMIT 20"
    )
    .all<JobRow>();
  return res.results;
}

export async function getDeadLetterByMsgId(
  db: D1Database,
  msgId: number
): Promise<DeadLetterRow | null> {
  return db
    .prepare("SELECT * FROM dead_letter WHERE dl_msg_id = ? AND status = 'open'")
    .bind(msgId)
    .first<DeadLetterRow>();
}

export async function getTrackByBackendMsgId(
  db: D1Database,
  msgId: number
): Promise<TrackRow | null> {
  return db
    .prepare("SELECT * FROM tracks WHERE backend_msg_id = ? LIMIT 1")
    .bind(msgId)
    .first<TrackRow>();
}

export async function listSlugsForTrack(
  db: D1Database,
  spotifyUri: string
): Promise<string[]> {
  const res = await db
    .prepare("SELECT DISTINCT playlist_slug FROM playlist_tracks WHERE spotify_uri = ?")
    .bind(spotifyUri)
    .all<{ playlist_slug: string }>();
  return res.results.map((r) => r.playlist_slug);
}

export async function cleanupExpiredState(
  db: D1Database
): Promise<{
  reclaimedJobs: number;
  prunedJobs: number;
  prunedDeadLetters: number;
  prunedSessions: number;
}> {
  const now = nowSec();
  const staleSessionCutoff = now - 7 * 86400;
  const retentionCutoff = now - 30 * 86400;
  const [, , sessRes, approvedSessRes, jobRes, prunedJobsRes, prunedDlRes] = await db.batch([
    db.prepare("DELETE FROM auth_nonces WHERE expires_at < ?").bind(now),
    db.prepare("DELETE FROM ui_state WHERE expires_at < ?").bind(now),
    db
      .prepare(
        "DELETE FROM node_sessions WHERE status IN ('denied','revoked','pending') AND expires_at < ?"
      )
      .bind(staleSessionCutoff),
    db
      .prepare(
        "DELETE FROM node_sessions WHERE status = 'approved' AND expires_at < ? AND session_id NOT IN (SELECT session_id FROM node_sessions ORDER BY created_at DESC LIMIT 1)"
      )
      .bind(retentionCutoff),
    db
      .prepare(
        "UPDATE jobs SET status = 'queued', lease_expires = NULL, updated_at = ? WHERE status IN ('leased','running','paused') AND COALESCE(json_extract(payload_json, '$.executor'), 'node') != 'worker' AND lease_expires IS NOT NULL AND lease_expires < ?"
      )
      .bind(now, now),
    db
      .prepare(
        "DELETE FROM jobs WHERE status IN ('done','aborted','failed','cancelled') AND updated_at < ?"
      )
      .bind(retentionCutoff),
    db
      .prepare(
        "DELETE FROM dead_letter WHERE status IN ('resolved','ignored') AND created_at < ?"
      )
      .bind(retentionCutoff),
    db.prepare("DELETE FROM d1_usage_daily WHERE updated_at < ?").bind(retentionCutoff),
  ]);
  return {
    reclaimedJobs: Number(jobRes?.meta?.changes ?? 0),
    prunedJobs: Number(prunedJobsRes?.meta?.changes ?? 0),
    prunedDeadLetters: Number(prunedDlRes?.meta?.changes ?? 0),
    prunedSessions:
      Number(sessRes?.meta?.changes ?? 0) + Number(approvedSessRes?.meta?.changes ?? 0),
  };
}
