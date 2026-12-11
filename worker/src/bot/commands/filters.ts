import { Bot, Context, InlineKeyboard } from "grammy";
import { Env } from "../../types";
import {
  deleteUiState,
  getIgnoreFilters,
  getSyncSettings,
  getUiState,
  saveUiState,
  setSetting,
} from "../../db/queries";
import type { PromptState } from "../bot";
import { ackSilent, ackToast, appendPaginationRow, esc, menuHeader, renderOrEdit, truncateLabel } from "../ui";

const PAGE_SIZE = 6;
const MAX_MENU_CHARS = 3800;

function formatPatternLines(patterns: string[], emptyLabel: string, budgetChars: number): string[] {
  if (patterns.length === 0) return [emptyLabel];
  const out: string[] = [];
  let used = 0;
  for (let i = 0; i < patterns.length; i++) {
    const line = `<code>${esc(patterns[i])}</code>`;
    const overflowReserve = 48;
    if (out.length > 0 && used + line.length + 1 + overflowReserve > budgetChars) {
      out.push(`<i>… and ${patterns.length - i} more</i>`);
      break;
    }
    out.push(line);
    used += line.length + 1;
  }
  return out;
}

export async function renderFiltersMenu(ctx: Context, env: Env): Promise<void> {
  const [settings, rows] = await Promise.all([
    getSyncSettings(env.DB),
    getIgnoreFilters(env.DB),
  ]);
  const builtinPatterns = rows.filter((r) => r.is_builtin === 1).map((r) => r.pattern);
  const customPatterns = rows.filter((r) => r.is_builtin === 0).map((r) => r.pattern);

  const prefixLines = [
    ...menuHeader(["Melora Ignore Filters"], "<i>Hidden by default in Archive import menus.</i>"),
    `<b>Built-in Filters</b> · <code>${settings.builtinFiltersOn ? "Active" : "Paused"}</code>`,
    ...formatPatternLines(builtinPatterns, "<i>None</i>", 1800),
    "",
    `<b>Custom Patterns</b> · <code>${customPatterns.length} active</code>`,
  ];
  const usedChars = prefixLines.join("\n").length;
  const customLines = formatPatternLines(
    customPatterns,
    "<i>None configured</i>",
    Math.max(200, MAX_MENU_CHARS - usedChars)
  );
  const html = [...prefixLines, ...customLines].join("\n");

  const kb = new InlineKeyboard().text("Add Pattern", "flt:add");
  if (customPatterns.length > 0) {
    kb.text("Remove Pattern", "flt:rm:1");
  }
  kb.row()
    .text(`Built-in: ${settings.builtinFiltersOn ? "On" : "Off"}`, "flt:bi")
    .text("Reset Defaults", "flt:reset")
    .row()
    .text("Close", "ui:close");

  await renderOrEdit(ctx, html, kb);
}

async function renderRemovePatternMenu(
  ctx: Context,
  env: Env,
  page: number
): Promise<void> {
  const rows = (await getIgnoreFilters(env.DB)).filter((r) => r.is_builtin === 0);
  if (rows.length === 0) {
    await renderFiltersMenu(ctx, env);
    return;
  }

  const totalPages = Math.max(1, Math.ceil(rows.length / PAGE_SIZE));
  const safePage = Math.min(Math.max(1, page), totalPages);
  const slice = rows.slice((safePage - 1) * PAGE_SIZE, safePage * PAGE_SIZE);

  await saveUiState(
    env.DB,
    "flt_rm_list",
    "prompt",
    rows.map((r) => r.pattern),
    1800
  );

  const html = menuHeader(
    ["Melora Ignore Filters", "Remove Pattern"],
    "<i>Select a custom pattern to remove.</i>",
    false
  ).join("\n");

  const kb = new InlineKeyboard();
  slice.forEach((row, i) => {
    const absIdx = (safePage - 1) * PAGE_SIZE + i;
    kb.text(truncateLabel(row.pattern, 48), `flt:del:${absIdx}:${safePage}`).row();
  });
  appendPaginationRow(kb, safePage, totalPages, "flt:rm");
  kb.text("Back", "flt:home");

  await renderOrEdit(ctx, html, kb);
}

export async function handleFiltersCallback(
  ctx: Context,
  env: Env,
  parts: string[]
): Promise<void> {
  const action = parts[1];

  if (action === "home") {
    await deleteUiState(env.DB, `prompt_${env.OWNER_ID}`);
    await ackSilent(ctx);
    await renderFiltersMenu(ctx, env);
    return;
  }

  if (action === "add") {
    await saveUiState(
      env.DB,
      `prompt_${env.OWNER_ID}`,
      "prompt",
      {
        kind: "add_filter",
        chatId: ctx.chat?.id,
        msgId: ctx.callbackQuery?.message?.message_id,
      } satisfies PromptState,
      600
    );
    await ackSilent(ctx);
    const html = menuHeader(
      ["Melora Ignore Filters", "Add Pattern"],
      "<i>Send a filename or wildcard pattern (for example,</i> <code>gym_*.csv</code> <i>or</i> <code>drafts.csv</code><i>), or</i> <code>/cancel</code>.",
      false
    ).join("\n");
    const kb = new InlineKeyboard().text("Cancel", "flt:home");
    await renderOrEdit(ctx, html, kb);
    return;
  }

  if (action === "rm") {
    const page = Number(parts[2] ?? "1");
    await ackSilent(ctx);
    await renderRemovePatternMenu(ctx, env, Number.isInteger(page) && page > 0 ? page : 1);
    return;
  }

  if (action === "del") {
    const idx = Number(parts[2]);
    const page = Number(parts[3] ?? "1");
    const cachedList = await getUiState<string[]>(env.DB, "flt_rm_list");
    const targetPattern =
      Number.isInteger(idx) && idx >= 0 && cachedList
        ? cachedList[idx]
        : (await getIgnoreFilters(env.DB)).filter((r) => r.is_builtin === 0)[idx]?.pattern;

    if (targetPattern) {
      await env.DB.prepare("DELETE FROM ignore_filters WHERE pattern = ? AND is_builtin = 0")
        .bind(targetPattern)
        .run();
      await ackToast(ctx, "Pattern removed");
    } else {
      await ackSilent(ctx);
    }
    await renderRemovePatternMenu(ctx, env, Number.isInteger(page) && page > 0 ? page : 1);
    return;
  }

  if (action === "bi") {
    const s = await getSyncSettings(env.DB);
    const next = !s.builtinFiltersOn;
    await setSetting(env.DB, "builtin_filters_on", next ? "1" : "0");
    await ackToast(ctx, `Built-in filters: ${next ? "On" : "Off"}`);
    await renderFiltersMenu(ctx, env);
    return;
  }

  if (action === "reset") {
    await env.DB.batch([
      env.DB.prepare("DELETE FROM ignore_filters WHERE is_builtin = 0"),
      env.DB.prepare("UPDATE ignore_filters SET enabled = 1 WHERE is_builtin = 1"),
      env.DB.prepare("UPDATE settings SET value = '1' WHERE key = 'builtin_filters_on'"),
    ]);
    await ackToast(ctx, "Filters reset");
    await renderFiltersMenu(ctx, env);
  }
}

export async function consumeAddFilterPrompt(
  ctx: Context,
  bot: Bot,
  env: Env,
  rawText: string,
  prompt?: PromptState
): Promise<void> {
  // Keep common Exportify filename characters while stripping control chars, path slashes, and HTML delimiters
  const cleaned = rawText
    .trim()
    .toLowerCase()
    .replace(/[<>"/\\|\r\n\t]/g, "")
    .slice(0, 96);
  await deleteUiState(env.DB, `prompt_${env.OWNER_ID}`);
  if (prompt?.chatId && prompt?.msgId) {
    await bot.api.editMessageReplyMarkup(prompt.chatId, prompt.msgId).catch(() => { });
  }
  if (!cleaned) {
    await ctx.reply("<i>Invalid pattern. Open /filters to try again.</i>", {
      parse_mode: "HTML",
    });
    return;
  }
  const pattern =
    cleaned.endsWith(".csv") || cleaned.includes("*") ? cleaned : `${cleaned}.csv`;
  await env.DB.prepare(
    "INSERT OR IGNORE INTO ignore_filters (pattern, is_builtin, enabled) VALUES (?, 0, 1)"
  )
    .bind(pattern)
    .run();
  await renderFiltersMenu(ctx, env);
}
