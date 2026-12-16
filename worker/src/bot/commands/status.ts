import { Context, InlineKeyboard } from "grammy";
import { Env } from "../../types";
import {
  getActiveNodeSession,
  getGroupConfig,
  getLatestNodeSession,
  getLibraryTotals,
  nowSec,
} from "../../db/queries";
import { formatQuotaLine, getQuotaStatus } from "../../db/quota";
import { ackToast, esc, formatBytes, formatRelativeAge, menuHeader, renderOrEdit } from "../ui";

export async function renderStatusMenu(ctx: Context, env: Env): Promise<void> {
  const [cfg, active, latest, totals, quota] = await Promise.all([
    getGroupConfig(env.DB),
    getActiveNodeSession(env.DB),
    getLatestNodeSession(env.DB),
    getLibraryTotals(env.DB),
    getQuotaStatus(env.DB),
  ]);

  const online = Boolean(
    active && active.last_heartbeat && nowSec() - active.last_heartbeat <= 45
  );
  const nodeLine =
    online && active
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
    `<b>Melora Node</b> · <code>${nodeLine}</code>`,
    `<b>Frontend</b> · <code>${feLine}</code>`,
    `<b>Backend</b> · <code>${beLine}</code>`,
    `<b>Queue</b> · <code>${totals.pendingJobs} pending · ${totals.openDeadLetters} dead-letter</code>`,
    `<b>D1 Quota</b> · <code>${esc(formatQuotaLine(quota))}</code>`,
  ].join("\n");

  const kb = new InlineKeyboard();
  if (!cfg.frontendChatId || !cfg.backendChatId) {
    kb.text("Configure Groups", "cfg:home").row();
  }
  kb.text("Refresh", "st:ref").text("Close", "ui:close");

  await renderOrEdit(ctx, html, kb);
}

export async function handleStatusCallback(ctx: Context, env: Env): Promise<void> {
  await renderStatusMenu(ctx, env);
  await ackToast(ctx, "Refreshed");
}
