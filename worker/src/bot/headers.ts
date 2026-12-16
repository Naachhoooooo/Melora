import type { Bot } from "grammy";
import type { Env } from "../types";
import { getGroupConfig, nowSec, setSetting } from "../db/queries";
import { esc, formatBytes } from "./ui";
import { logWarn } from "../utils/log";

export interface PlaylistHeaderData {
  slug: string;
  displayName: string;
  description?: string | null;
  status: "active" | "archived";
  trackCount: number;
  losslessCount: number;
  totalDurationMs: number;
  totalSizeBytes: number;
  lastSyncedAt: number | null;
  syncing?: boolean;
}

export interface FrontendReportSection {
  slug: string;
  display_name: string;
  thread_id?: number | null;
  added?: string[];
  removed?: string[];
  upgraded?: string[];
}

export function formatTotalDuration(totalMs: number): string {
  const totalMin = Math.max(0, Math.round(totalMs / 60_000));
  const h = Math.floor(totalMin / 60);
  const m = totalMin % 60;
  if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m`;
  return `${m}m`;
}

export function formatAverageSize(totalBytes: number, trackCount: number): string {
  if (trackCount <= 0 || totalBytes <= 0) return "0 MB";
  const avgMb = totalBytes / trackCount / (1024 * 1024);
  return `${avgMb.toFixed(2)} MB`;
}

export function formatLiveRelativeTime(unixSec: number | null | undefined): string {
  if (!unixSec || !Number.isFinite(unixSec) || unixSec <= 0) return "<code>Never</code>";
  const ts = Math.trunc(unixSec);
  return `<tg-time unix="${ts}" format="r">just now</tg-time>`;
}

export function telegramTopicUrl(chatId: number, threadId: number): string | null {
  const raw = String(chatId);
  if (!raw.startsWith("-100") || threadId <= 0) return null;
  const internalId = raw.slice(4);
  if (!/^\d+$/.test(internalId)) return null;
  return `https://t.me/c/${internalId}/${threadId}`;
}

export function formatAudioQualitySummary(
  trackCount: number,
  losslessCount: number
): string {
  if (trackCount <= 0) return "Pending";
  const losslessPct = Math.round((Math.min(losslessCount, trackCount) / trackCount) * 100);
  const aacPct = Math.max(0, 100 - losslessPct);
  if (losslessPct === 100) return "100% ALAC";
  if (losslessPct === 0) return "100% AAC";
  return `${losslessPct}% ALAC · ${aacPct}% AAC`;
}

export function renderPlaylistHeaderHtml(data: PlaylistHeaderData): string {
  const audioQuality = formatAudioQualitySummary(data.trackCount, data.losslessCount);

  const lines: string[] = [`<b>${esc(data.displayName)}</b>`];
  const desc = (data.description ?? "").trim();
  if (desc) {
    lines.push(`<i>${esc(desc)}</i>`);
  }
  lines.push(
    "",
    `<b>Total Tracks</b> · <code>${data.trackCount}</code>`,
    `<b>Total Runtime</b> · <code>${esc(formatTotalDuration(data.totalDurationMs))}</code>`,
    `<b>Total Size</b> · <code>${esc(formatBytes(data.totalSizeBytes))}</code>`,
    `<b>Average Size</b> · <code>${esc(formatAverageSize(data.totalSizeBytes, data.trackCount))}</code>`,
    `<b>Audio Quality</b> · <code>${esc(audioQuality)}</code>`,
    data.syncing
      ? `<b>Status</b> · <code>Syncing...</code>`
      : `<b>Last Synced</b> · ${formatLiveRelativeTime(data.lastSyncedAt)}`
  );
  return lines.join("\n");
}

export async function loadPlaylistHeaderData(
  db: D1Database,
  slug: string
): Promise<{
  data: PlaylistHeaderData;
  frontendThreadId: number | null;
  headerMsgId: number | null;
} | null> {
  const norm = slug.trim().toLowerCase();
  const [plRow, aggRow] = await db.batch([
    db
      .prepare(
        "SELECT slug, display_name, description, frontend_thread_id, header_msg_id, status, track_count, total_size_bytes, last_synced_at FROM playlists WHERE slug = ?"
      )
      .bind(norm),
    db
      .prepare(
        `SELECT
           COUNT(*) AS cnt,
           COALESCE(SUM(t.duration_ms), 0) AS dur_ms,
           COALESCE(SUM(t.file_size_bytes), 0) AS sz_bytes,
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

  const pl = plRow?.results?.[0] as
    | {
        slug: string;
        display_name: string;
        description: string | null;
        frontend_thread_id: number | null;
        header_msg_id: number | null;
        status: "active" | "archived";
        track_count: number;
        total_size_bytes: number;
        last_synced_at: number | null;
      }
    | undefined;
  if (!pl) return null;

  const agg = (aggRow?.results?.[0] as
    | { cnt: number; dur_ms: number; sz_bytes: number; lossless_cnt: number | null }
    | undefined) ?? {
    cnt: pl.track_count,
    dur_ms: 0,
    sz_bytes: pl.total_size_bytes,
    lossless_cnt: 0,
  };

  return {
    frontendThreadId: pl.frontend_thread_id,
    headerMsgId: pl.header_msg_id ?? null,
    data: {
      slug: pl.slug,
      displayName: pl.display_name,
      description: pl.description ?? null,
      status: pl.status,
      trackCount: agg.cnt || pl.track_count,
      losslessCount: Number(agg.lossless_cnt ?? 0),
      totalDurationMs: Number(agg.dur_ms ?? 0),
      totalSizeBytes: Number(agg.sz_bytes || pl.total_size_bytes || 0),
      lastSyncedAt: pl.last_synced_at,
    },
  };
}

export async function createAndPinHeaderCard(
  bot: Bot,
  frontendChatId: number,
  threadId: number,
  html: string
): Promise<number | null> {
  try {
    const sent = await bot.api.sendMessage(frontendChatId, html, {
      message_thread_id: threadId,
      parse_mode: "HTML",
      disable_notification: true,
      link_preview_options: { is_disabled: true },
    });
    await bot.api
      .pinChatMessage(frontendChatId, sent.message_id, { disable_notification: true })
      .catch((err: unknown) => {
        logWarn("header_pin_failed", { threadId, error: String(err).slice(0, 140) });
      });
    return sent.message_id;
  } catch (err) {
    logWarn("header_send_failed", { threadId, error: String(err).slice(0, 140) });
    return null;
  }
}

export async function upsertPlaylistHeaderCard(
  bot: Bot,
  env: Env,
  slug: string,
  opts?: { allowCreateOnExisting?: boolean }
): Promise<number | null> {
  const [cfg, loaded] = await Promise.all([
    getGroupConfig(env.DB),
    loadPlaylistHeaderData(env.DB, slug),
  ]);
  if (!cfg.frontendChatId || !loaded || !loaded.frontendThreadId) return null;

  const html = renderPlaylistHeaderHtml(loaded.data);

  if (loaded.headerMsgId) {
    try {
      await bot.api.editMessageText(cfg.frontendChatId, loaded.headerMsgId, html, {
        parse_mode: "HTML",
        link_preview_options: { is_disabled: true },
      });
      return loaded.headerMsgId;
    } catch (err: unknown) {
      const msg = String(err).toLowerCase();
      if (msg.includes("message is not modified")) {
        return loaded.headerMsgId;
      }
      if (!msg.includes("message to edit not found") && !msg.includes("message_id_invalid")) {
        logWarn("header_edit_failed", { slug, error: msg.slice(0, 140) });
        return loaded.headerMsgId;
      }
    }
  } else if (!opts?.allowCreateOnExisting) {
    return null;
  }

  const newMsgId = await createAndPinHeaderCard(
    bot,
    cfg.frontendChatId,
    loaded.frontendThreadId,
    html
  );
  if (newMsgId) {
    await env.DB.prepare("UPDATE playlists SET header_msg_id = ? WHERE slug = ?")
      .bind(newMsgId, loaded.data.slug)
      .run();
  }
  return newMsgId;
}

export async function upsertFrontendLobbyCard(
  bot: Bot,
  env: Env,
  opts?: { allowCreate?: boolean }
): Promise<number | null> {
  const cfg = await getGroupConfig(env.DB);
  if (!cfg.frontendChatId) return null;

  const [plRes, runtimeRes] = await env.DB.batch([
    env.DB.prepare(
      "SELECT slug, display_name, description, frontend_thread_id, track_count, total_size_bytes, last_synced_at FROM playlists WHERE status = 'active' AND frontend_thread_id IS NOT NULL ORDER BY display_name COLLATE NOCASE ASC"
    ),
    env.DB.prepare(
      `SELECT COALESCE(SUM(t.duration_ms), 0) AS total_dur_ms
       FROM playlist_tracks pt
       JOIN playlists p ON p.slug = pt.playlist_slug
       JOIN tracks t ON t.spotify_uri = pt.spotify_uri
       WHERE p.status = 'active' AND p.frontend_thread_id IS NOT NULL`
    ),
  ]);

  const activePlaylists = (plRes?.results ?? []) as {
    slug: string;
    display_name: string;
    description: string | null;
    frontend_thread_id: number;
    track_count: number;
    total_size_bytes: number;
    last_synced_at: number | null;
  }[];
  if (activePlaylists.length === 0) return null;

  const totalTracks = activePlaylists.reduce((s, p) => s + (p.track_count || 0), 0);
  const totalBytes = activePlaylists.reduce((s, p) => s + (p.total_size_bytes || 0), 0);
  const totalDurMs = Number(
    (runtimeRes?.results?.[0] as { total_dur_ms?: number } | undefined)?.total_dur_ms ?? 0
  );
  const latestSync = activePlaylists.reduce((mx, p) => Math.max(mx, p.last_synced_at ?? 0), 0);

  const groupTitle = cfg.frontendTitle?.trim() || "Melora";
  const lines: string[] = [`<b>${esc(groupTitle)} · Curated Audio Archive</b>`, ""];

  for (const p of activePlaylists) {
    const url = telegramTopicUrl(cfg.frontendChatId, p.frontend_thread_id);
    const label = url
      ? `<a href="${esc(url)}"><b>${esc(p.display_name)}</b></a>`
      : `<b>${esc(p.display_name)}</b>`;
    const desc = (p.description ?? "").trim();
    const tail = desc ? ` — <i>${esc(desc)}</i>` : "";
    lines.push(`• ${label} · <code>${p.track_count}</code>${tail}`);
  }

  lines.push(
    "",
    `<b>Archive</b> · <code>${totalTracks} tracks · ${esc(formatBytes(totalBytes))} · ${esc(formatTotalDuration(totalDurMs))}</code>`,
    `<b>Last Synced</b> · ${formatLiveRelativeTime(latestSync || nowSec())}`
  );
  const html = lines.join("\n");

  const existingId = cfg.frontendLobbyMsgId ?? null;
  if (existingId) {
    try {
      await bot.api.editMessageText(cfg.frontendChatId, existingId, html, {
        parse_mode: "HTML",
        link_preview_options: { is_disabled: true },
      });
      return existingId;
    } catch (err: unknown) {
      const msg = String(err).toLowerCase();
      if (msg.includes("message is not modified")) return existingId;
      if (!msg.includes("message to edit not found") && !msg.includes("message_id_invalid")) {
        logWarn("lobby_edit_failed", { error: msg.slice(0, 140) });
        return existingId;
      }
    }
  } else if (!opts?.allowCreate) {
    return null;
  }

  try {
    const sent = await bot.api.sendMessage(cfg.frontendChatId, html, {
      parse_mode: "HTML",
      disable_notification: true,
      link_preview_options: { is_disabled: true },
    });
    await bot.api
      .pinChatMessage(cfg.frontendChatId, sent.message_id, { disable_notification: true })
      .catch(() => {});
    await setSetting(env.DB, "frontend_lobby_msg_id", String(sent.message_id));
    return sent.message_id;
  } catch (err) {
    logWarn("lobby_send_failed", { error: String(err).slice(0, 140) });
    return null;
  }
}

export function renderFrontendReleaseHtml(
  frontendChatId: number,
  sections: FrontendReportSection[],
  threadBySlug: Map<string, number>,
  syncedAtSec = nowSec()
): string | null {
  const blocks: string[] = [];
  let totalAdded = 0;
  let totalRemoved = 0;
  let totalUpgraded = 0;

  for (const sec of sections) {
    const added = (sec.added ?? []).filter((s) => s.trim().length > 0);
    const removed = (sec.removed ?? []).filter((s) => s.trim().length > 0);
    const upgraded = (sec.upgraded ?? []).filter((s) => s.trim().length > 0);
    if (added.length === 0 && removed.length === 0 && upgraded.length === 0) continue;

    totalAdded += added.length;
    totalRemoved += removed.length;
    totalUpgraded += upgraded.length;

    const tid = sec.thread_id ?? threadBySlug.get(sec.slug.toLowerCase()) ?? null;
    const url = tid ? telegramTopicUrl(frontendChatId, tid) : null;
    const titleHtml = url
      ? `<a href="${esc(url)}"><b>${esc(sec.display_name)}</b></a>`
      : `<b>${esc(sec.display_name)}</b>`;

    const badges: string[] = [];
    if (added.length > 0) badges.push(`<code>+${added.length}</code>`);
    if (removed.length > 0) badges.push(`<code>-${removed.length}</code>`);
    if (upgraded.length > 0) badges.push(`<code>^${upgraded.length}</code>`);

    const diffLines: string[] = [];
    for (const item of added.slice(0, 40)) diffLines.push(`+ ${esc(item)}`);
    for (const item of upgraded.slice(0, 20)) diffLines.push(`^ ${esc(item)}`);
    for (const item of removed.slice(0, 40)) diffLines.push(`- ${esc(item)}`);

    const extra = added.length + removed.length + upgraded.length - diffLines.length;
    if (extra > 0) diffLines.push(`... and ${extra} more`);

    blocks.push(
      `${titleHtml} · ${badges.join(" · ")}\n<blockquote expandable>${diffLines.join("\n")}</blockquote>`
    );
  }

  if (blocks.length === 0) return null;

  const summaryBits: string[] = [];
  if (totalAdded > 0) summaryBits.push(`+${totalAdded} added`);
  if (totalRemoved > 0) summaryBits.push(`-${totalRemoved} removed`);
  if (totalUpgraded > 0) summaryBits.push(`${totalUpgraded} upgraded`);

  const dateLabel = new Date(syncedAtSec * 1000).toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  });

  return [
    `<b>Library Update · ${esc(dateLabel)}</b>`,
    `<code>${esc(summaryBits.join(" · "))}</code>`,
    "",
    ...blocks,
    "",
    `<b>Synced</b> · ${formatLiveRelativeTime(syncedAtSec)}`,
  ].join("\n");
}
