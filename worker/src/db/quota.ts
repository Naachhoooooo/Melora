import type { Env } from "../types";
import { createBot } from "../bot/bot";
import { getGroupConfig, nowSec } from "./queries";
import { esc, menuHeader } from "../bot/ui";
import { logWarn } from "../utils/log";

// Enforced Cloudflare Workers Free Tier D1 limits
export const D1_FREE_MAX_READS = 5_000_000;
export const D1_FREE_MAX_WRITES = 100_000;
export const D1_FREE_MAX_BYTES = 500 * 1024 * 1024;

export const QUOTA_AMBER_RATIO = 0.70;
export const QUOTA_CARD_SUPPRESS_RATIO = 0.80;
export const QUOTA_RED_RATIO = 0.90;

export interface QuotaStatus {
  dateUtc: string;
  rowsRead: number;
  rowsWritten: number;
  dbSizeBytes: number;
  readRatio: number;
  writeRatio: number;
  sizeRatio: number;
  maxRatio: number;
  level: "green" | "amber" | "red";
  alertLevel: number;
  suppressCardEdits: boolean;
  recommendedHeartbeatSec: number;
  resetsInSec: number;
}

export interface D1MetaDelta {
  rowsRead: number;
  rowsWritten: number;
  dbSizeBytes: number;
}

export function utcDateString(unixSec = nowSec()): string {
  return new Date(unixSec * 1000).toISOString().slice(0, 10);
}

export function secondsUntilUtcMidnight(unixSec = nowSec()): number {
  const secOfDay = ((unixSec % 86400) + 86400) % 86400;
  return Math.max(60, 86400 - secOfDay);
}

/** Detect Cloudflare's enforced D1 Free Tier quota / storage ceiling errors. */
export function isD1QuotaError(err: unknown): boolean {
  const msg = (err instanceof Error ? err.message : String(err ?? "")).toLowerCase();
  return (
    msg.includes("free tier daily row read limit") ||
    msg.includes("free tier daily row write limit") ||
    msg.includes("exceeded d1's free tier") ||
    msg.includes("exceeded maximum db size")
  );
}

export function extractD1Meta(
  results: D1Result<unknown> | D1Result<unknown>[] | null | undefined
): D1MetaDelta {
  const list = Array.isArray(results) ? results : results ? [results] : [];
  let rowsRead = 0;
  let rowsWritten = 0;
  let dbSizeBytes = 0;
  for (const res of list) {
    const meta = res?.meta as
      | { rows_read?: number; rows_written?: number; size_after?: number }
      | undefined;
    if (!meta) continue;
    if (typeof meta.rows_read === "number" && Number.isFinite(meta.rows_read)) {
      rowsRead += meta.rows_read;
    }
    if (typeof meta.rows_written === "number" && Number.isFinite(meta.rows_written)) {
      rowsWritten += meta.rows_written;
    }
    if (typeof meta.size_after === "number" && Number.isFinite(meta.size_after)) {
      if (meta.size_after > dbSizeBytes) dbSizeBytes = meta.size_after;
    }
  }
  return { rowsRead, rowsWritten, dbSizeBytes };
}

export function buildUsageRecordStatement(
  db: D1Database,
  delta: D1MetaDelta,
  unixSec = nowSec()
): D1PreparedStatement {
  const dateUtc = utcDateString(unixSec);
  return db
    .prepare(
      `INSERT INTO d1_usage_daily (date_utc, rows_read, rows_written, db_size_bytes, alert_level, updated_at)
       VALUES (?, ?, ?, ?, 0, ?)
       ON CONFLICT(date_utc) DO UPDATE SET
         rows_read = d1_usage_daily.rows_read + excluded.rows_read,
         rows_written = d1_usage_daily.rows_written + excluded.rows_written,
         db_size_bytes = CASE WHEN excluded.db_size_bytes > 0 THEN excluded.db_size_bytes ELSE d1_usage_daily.db_size_bytes END,
         updated_at = excluded.updated_at`
    )
    .bind(
      dateUtc,
      Math.max(0, Math.trunc(delta.rowsRead)),
      Math.max(0, Math.trunc(delta.rowsWritten)),
      Math.max(0, Math.trunc(delta.dbSizeBytes)),
      unixSec
    );
}

/**
 * Persist D1 usage deltas with zero observer-effect spam:
 * ignores tiny read-only bursts (< 25 writes and < 500 reads) unless `force` is true.
 */
export async function recordD1Usage(
  db: D1Database,
  delta: D1MetaDelta,
  opts?: { force?: boolean }
): Promise<boolean> {
  if (!opts?.force && delta.rowsWritten < 25 && delta.rowsRead < 500 && delta.dbSizeBytes <= 0) {
    return false;
  }
  try {
    await buildUsageRecordStatement(db, delta).run();
    return true;
  } catch (err) {
    logWarn("d1_usage_record_failed", { error: String(err).slice(0, 120) });
    return false;
  }
}

export function computeQuotaStatus(
  row: {
    date_utc?: string;
    rows_read?: number;
    rows_written?: number;
    db_size_bytes?: number;
    alert_level?: number;
  } | null,
  unixSec = nowSec()
): QuotaStatus {
  const dateUtc = row?.date_utc ?? utcDateString(unixSec);
  const rowsRead = Math.max(0, Number(row?.rows_read ?? 0));
  const rowsWritten = Math.max(0, Number(row?.rows_written ?? 0));
  const dbSizeBytes = Math.max(0, Number(row?.db_size_bytes ?? 0));
  const alertLevel = Math.max(0, Number(row?.alert_level ?? 0));

  const readRatio = rowsRead / D1_FREE_MAX_READS;
  const writeRatio = rowsWritten / D1_FREE_MAX_WRITES;
  const sizeRatio = dbSizeBytes / D1_FREE_MAX_BYTES;
  const maxRatio = Math.max(readRatio, writeRatio, sizeRatio);

  const level: QuotaStatus["level"] =
    maxRatio >= QUOTA_RED_RATIO
      ? "red"
      : maxRatio >= QUOTA_AMBER_RATIO
        ? "amber"
        : "green";

  return {
    dateUtc,
    rowsRead,
    rowsWritten,
    dbSizeBytes,
    readRatio,
    writeRatio,
    sizeRatio,
    maxRatio,
    level,
    alertLevel,
    suppressCardEdits: maxRatio >= QUOTA_CARD_SUPPRESS_RATIO,
    recommendedHeartbeatSec: level === "green" ? 20 : 30,
    resetsInSec: secondsUntilUtcMidnight(unixSec),
  };
}

export async function getQuotaStatus(db: D1Database, unixSec = nowSec()): Promise<QuotaStatus> {
  const dateUtc = utcDateString(unixSec);
  const row = await db
    .prepare(
      "SELECT date_utc, rows_read, rows_written, db_size_bytes, alert_level FROM d1_usage_daily WHERE date_utc = ?"
    )
    .bind(dateUtc)
    .first<{
      date_utc: string;
      rows_read: number;
      rows_written: number;
      db_size_bytes: number;
      alert_level: number;
    }>()
    .catch(() => null);
  return computeQuotaStatus(row, unixSec);
}

export function formatCompactCount(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(Math.max(0, Math.round(n)));
}

export function formatQuotaLine(q: QuotaStatus): string {
  const writesStr = `${formatCompactCount(q.rowsWritten)} / 100k writes`;
  const mb =
    q.dbSizeBytes > 0 ? `${(q.dbSizeBytes / (1024 * 1024)).toFixed(1)} / 500 MB` : "< 1 / 500 MB";
  const badge =
    q.level === "red"
      ? "○ Paused"
      : q.level === "amber"
        ? "◐ Pressure"
        : "● Healthy";
  return `${writesStr} · ${mb} · ${badge}`;
}

export function formatResetCountdown(resetsInSec: number): string {
  const mins = Math.max(1, Math.ceil(resetsInSec / 60));
  const h = Math.floor(mins / 60);
  const m = mins % 60;
  return h > 0 ? `${h}h ${m}m` : `${m}m`;
}

/**
 * Emit at most one deduplicated Telegram alert per UTC day when crossing Amber (70%) or Red (90%).
 */
export async function maybeSendQuotaAlert(env: Env, status: QuotaStatus): Promise<boolean> {
  const targetLevel = status.level === "red" ? 2 : status.level === "amber" ? 1 : 0;
  if (targetLevel === 0 || status.alertLevel >= targetLevel) return false;

  // Atomic gate guarantees only one Worker invocation alerts per tier per UTC day
  const claimed = await env.DB.prepare(
    "UPDATE d1_usage_daily SET alert_level = ?, updated_at = ? WHERE date_utc = ? AND alert_level < ?"
  )
    .bind(targetLevel, nowSec(), status.dateUtc, targetLevel)
    .run()
    .catch(() => null);

  if (!claimed || (claimed.meta.changes ?? 0) === 0) return false;

  const cfg = await getGroupConfig(env.DB);
  const pct = Math.min(100, Math.round(status.maxRatio * 100));
  const resetStr = formatResetCountdown(status.resetsInSec);
  const isRed = targetLevel === 2;
  const html = [
    ...menuHeader(
      ["Melora Quota", isRed ? "D1 Circuit Breaker Active" : "D1 Free-Tier Pressure"],
      isRed
        ? "<i>New sync leases and Cloud Soft Rebuilds are paused until 00:00 UTC to keep Telegram menus responsive.</i>"
        : "<i>Daily Cloudflare D1 Free Tier usage crossed 70%. Heartbeats slowed to 30s automatically.</i>"
    ),
    `<b>Usage</b> · <code>${esc(formatQuotaLine(status))}</code>`,
    `<b>Reads</b> · <code>${esc(formatCompactCount(status.rowsRead))} / 5.0M</code> · <b>Peak</b> · <code>${pct}%</code>`,
    `<b>Resets In</b> · <code>${esc(resetStr)} (00:00 UTC)</code>`,
  ].join("\n");

  const bot = createBot(env);
  const targets: { chatId: number; threadId?: number }[] = [];
  if (cfg.backendChatId && cfg.topicOpsLogs) {
    targets.push({ chatId: cfg.backendChatId, threadId: cfg.topicOpsLogs });
  }
  if (isRed || targets.length === 0) {
    targets.push({ chatId: Number(env.OWNER_ID) });
  }

  await Promise.all(
    targets.map((t) =>
      bot.api
        .sendMessage(t.chatId, html, {
          ...(t.threadId ? { message_thread_id: t.threadId } : {}),
          parse_mode: "HTML",
        })
        .catch((err: unknown) => {
          logWarn("quota_alert_send_failed", { error: String(err).slice(0, 140) });
        })
    )
  );
  return true;
}
