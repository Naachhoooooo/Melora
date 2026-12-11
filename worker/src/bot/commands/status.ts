import { Context, InlineKeyboard } from "grammy";
import { Env } from "../../types";
import {
  getActiveNodeSession,
  getGroupConfig,
  getLatestNodeSession,
  getLibraryTotals,
  nowSec,
} from "../../db/queries";
import { ackToast, esc, formatBytes, formatRelativeAge, menuHeader, renderOrEdit } from "../ui";

export async function renderStatusMenu(ctx: Context, env: Env): Promise<void> {
  const [cfg, active, latest, totals] = await Promise.all([
    getGroupConfig(env.DB),
    getActiveNodeSession(env.DB),
    getLatestNodeSession(env.DB),
    getLibraryTotals(env.DB),
  ]);

  const online = Boolean(
    active && active.last_heartbeat && nowSec() - active.last_heartbeat <= 45
  );
  const nodeLine = online && active
    ? `● Online · ${formatRelativeAge(active.last_heartbeat)}`
    : `○ Offline · ${latest ? formatRelativeAge(latest.last_heartbeat ?? latest.created_at) : "never"}`;

  const feLine = cfg.frontendChatId
    ? `${esc(cfg.frontendTitle ?? "Frontend")} · ${totals.activeTopicCount} active topics`
    : "Not linked";
  const beLine = cfg.backendChatId
    ? `${esc(cfg.backendTitle ?? "Backend")} · ${totals.trackCount} tracks · ${formatBytes(totals.totalSizeBytes)}`
    : "Not linked";

  const html = [
    ...menuHeader(["Melora Dashboard"]),
    "<b>Cloudflare Worker</b> · <code>● Online</code>",
    `<b>Local Node</b> · <code>${nodeLine}</code>`,
    `<b>Frontend</b> · <code>${feLine}</code>`,
    `<b>Backend</b> · <code>${beLine}</code>`,
    `<b>Queue</b> · <code>${totals.pendingJobs} pending · ${totals.openDeadLetters} dead-letter</code>`,
  ].join("\n");

  const kb = new InlineKeyboard()
    .text("Refresh", "st:ref")
    .text("Close", "ui:close");

  await renderOrEdit(ctx, html, kb);
}

export async function handleStatusCallback(ctx: Context, env: Env): Promise<void> {
  await renderStatusMenu(ctx, env);
  await ackToast(ctx, "Refreshed");
}
