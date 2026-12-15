import { Context, InlineKeyboard } from "grammy";
import { logWarn } from "../utils/log";

export const DIVIDER = "──────────────────────";

export function esc(text: string | number | null | undefined): string {
  return String(text ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

/** Format a consistent 2-tier Telegram HTML menu header with optional subtitle and spacer line. */
export function menuHeader(
  crumbs: string[],
  subtitleHtml?: string,
  trailingBlank = true
): string[] {
  const title = `<b>${crumbs.map(esc).join(" › ")}</b>`;
  const lines = subtitleHtml ? [title, subtitleHtml] : [title];
  if (trailingBlank) lines.push("");
  return lines;
}

export function formatBytes(bytes: number): string {
  if (!bytes || bytes <= 0) return "0 MB";
  const gb = 1024 * 1024 * 1024;
  const mb = 1024 * 1024;
  if (bytes >= gb) return `${(bytes / gb).toFixed(2)} GB`;
  return `${Math.max(1, Math.round(bytes / mb))} MB`;
}

export function formatFileSize(bytes: number): string {
  if (!bytes || bytes <= 0) return "0.00 MB";
  const mb = 1024 * 1024;
  if (bytes >= mb) return `${(bytes / mb).toFixed(2)} MB`;
  return `${Math.max(1, Math.round(bytes / 1024))} KB`;
}

export function formatDuration(ms: number): string {
  const totalSec = Math.max(0, Math.round(ms / 1000));
  const m = Math.floor(totalSec / 60);
  const s = totalSec % 60;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

export function formatRelativeAge(unixSec: number | null | undefined): string {
  if (!unixSec) return "never";
  const diff = Math.max(0, Math.floor(Date.now() / 1000) - unixSec);
  if (diff < 60) return `${diff}s ago`;
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  if (diff < 86400) {
    const h = Math.floor(diff / 3600);
    const m = Math.floor((diff % 3600) / 60);
    return `${h}h ${m}m ago`;
  }
  return `${Math.floor(diff / 86400)}d ago`;
}

export function resolveTzOffsetMinutes(raw?: string): number {
  if (raw === undefined || raw === "") return 330; // Default IST (UTC+5:30)
  const parsed = Number(raw);
  if (!Number.isFinite(parsed) || parsed < -720 || parsed > 840) return 0;
  return Math.trunc(parsed);
}

export function formatTimestamp(
  unixSec: number | null | undefined,
  tzOffsetMinutes = 330
): string {
  if (!unixSec) return "Never";
  const safeOffset = Number.isFinite(tzOffsetMinutes) ? Math.trunc(tzOffsetMinutes) : 0;
  const dt = new Date((unixSec + safeOffset * 60) * 1000);
  const y = dt.getUTCFullYear();
  const mo = String(dt.getUTCMonth() + 1).padStart(2, "0");
  const d = String(dt.getUTCDate()).padStart(2, "0");
  const h = String(dt.getUTCHours()).padStart(2, "0");
  const mi = String(dt.getUTCMinutes()).padStart(2, "0");
  let label = "UTC";
  if (safeOffset === 330) {
    label = "IST";
  } else if (safeOffset !== 0) {
    const sign = safeOffset > 0 ? "+" : "-";
    const absMin = Math.abs(safeOffset);
    const oh = String(Math.floor(absMin / 60)).padStart(2, "0");
    const om = String(absMin % 60).padStart(2, "0");
    label = `UTC${sign}${oh}:${om}`;
  }
  return `${y}-${mo}-${d} ${h}:${mi} ${label}`;
}

export function renderProgressBar(done: number, total: number, width = 16): string {
  const ratio = total > 0 ? Math.min(1, Math.max(0, done / total)) : 0;
  const filled = Math.round(ratio * width);
  const pct = Math.round(ratio * 100);
  return `${"▓".repeat(filled)}${"░".repeat(width - filled)} ${pct}%`;
}

export interface StageStep {
  key: string;
  label: string;
}

export function renderStageChecklist(
  steps: readonly StageStep[],
  activeKey: string | null,
  options: { allDone?: boolean } = {}
): string[] {
  const activeIdx = activeKey ? steps.findIndex((s) => s.key === activeKey) : -1;
  return steps.map((step, idx) => {
    const marker = options.allDone
      ? "[x]"
      : activeIdx >= 0 && idx < activeIdx
        ? "[x]"
        : activeIdx === idx
          ? "[>]"
          : "[ ]";
    return activeIdx === idx && !options.allDone
      ? `<code>${esc(marker)}</code> <b>${esc(step.label)}</b>`
      : `<code>${esc(marker)}</code> ${esc(step.label)}`;
  });
}

export function truncateLabel(text: string, maxLen = 48): string {
  if (text.length <= maxLen) return text;
  return `${text.slice(0, maxLen - 1)}…`;
}

/**
 * Strict Global Pagination Row:
 * - Page 1 of N (N > 1): [ 1 / N ] [ Next ]
 * - Middle page:         [ Prev ] [ P / N ] [ Next ]
 * - Last page:           [ Prev ] [ N / N ]
 * - Single page:         omitted completely
 * Center badge triggers silent `noop` callback.
 */
export function appendPaginationRow(
  kb: InlineKeyboard,
  page: number,
  totalPages: number,
  prefix: string
): void {
  if (totalPages <= 1) return;
  const p = Math.min(Math.max(1, page), totalPages);
  if (p > 1) kb.text("Prev", `${prefix}:${p - 1}`);
  kb.text(`${p} / ${totalPages}`, "noop");
  if (p < totalPages) kb.text("Next", `${prefix}:${p + 1}`);
  kb.row();
}

export async function ackSilent(ctx: Context): Promise<void> {
  if (ctx.callbackQuery) {
    await ctx.answerCallbackQuery().catch(() => {});
  }
}

export async function ackToast(ctx: Context, text: string): Promise<void> {
  if (ctx.callbackQuery) {
    await ctx.answerCallbackQuery({ text, show_alert: false }).catch(() => {});
  }
}

export async function ackAlert(ctx: Context, text: string): Promise<void> {
  if (ctx.callbackQuery) {
    await ctx.answerCallbackQuery({ text, show_alert: true }).catch(() => {});
  }
}

export async function renderOrEdit(
  ctx: Context,
  html: string,
  kb: InlineKeyboard
): Promise<void> {
  const opts = {
    parse_mode: "HTML" as const,
    reply_markup: kb,
    link_preview_options: { is_disabled: true },
  };
  if (ctx.callbackQuery?.message) {
    try {
      await ctx.editMessageText(html, opts);
      return;
    } catch (err: unknown) {
      const msg = String(err);
      if (msg.includes("message is not modified")) return;
      logWarn("telegram_edit_fallback", { reason: msg.slice(0, 160) });
    }
  }
  await ctx.reply(html, opts);
}

export interface SyncCardTarget {
  chatId: number;
  msgId: number;
}

export function resolveSyncCardTargets(
  payloadJson: string | null | undefined,
  fallbackChatId: number | null,
  primaryMsgId: number | null | undefined
): SyncCardTarget[] {
  const targets: SyncCardTarget[] = [];
  let primaryChat = fallbackChatId;
  let mirrorChat: number | null = null;
  let mirrorMsg: number | null = null;

  if (payloadJson) {
    try {
      const parsed = JSON.parse(payloadJson) as {
        card_chat_id?: unknown;
        mirror_chat_id?: unknown;
        mirror_msg_id?: unknown;
      };
      if (typeof parsed.card_chat_id === "number" && Number.isSafeInteger(parsed.card_chat_id)) {
        primaryChat = parsed.card_chat_id;
      }
      if (typeof parsed.mirror_chat_id === "number" && Number.isSafeInteger(parsed.mirror_chat_id)) {
        mirrorChat = parsed.mirror_chat_id;
      }
      if (typeof parsed.mirror_msg_id === "number" && Number.isSafeInteger(parsed.mirror_msg_id)) {
        mirrorMsg = parsed.mirror_msg_id;
      }
    } catch {
      // Ignore malformed payload JSON and fall back cleanly
    }
  }

  if (primaryChat && primaryMsgId) {
    targets.push({ chatId: primaryChat, msgId: primaryMsgId });
  }
  if (
    mirrorChat &&
    mirrorMsg &&
    !targets.some((t) => t.chatId === mirrorChat && t.msgId === mirrorMsg)
  ) {
    targets.push({ chatId: mirrorChat, msgId: mirrorMsg });
  }
  return targets;
}
