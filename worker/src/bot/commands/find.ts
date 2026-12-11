import { Bot, Context, InlineKeyboard } from "grammy";
import { Env } from "../../types";
import { randomHex } from "../../auth/ed25519";
import { getGroupConfig, getUiState, saveUiState, searchTracks } from "../../db/queries";
import {
  ackSilent,
  ackToast,
  appendPaginationRow,
  esc,
  formatDuration,
  menuHeader,
  renderOrEdit,
  truncateLabel,
} from "../ui";

const PAGE_SIZE = 5;

interface FindSession {
  query: string;
  uris: string[]; // currently visible page track URIs for compact callback_data
}

export async function startFindCommand(
  ctx: Context,
  bot: Bot,
  env: Env,
  rawQuery: string
): Promise<void> {
  // Allow /find in DM and Backend only so Frontend showcase topics stay spotless
  if (ctx.chat?.type !== "private") {
    const cfg = await getGroupConfig(env.DB);
    if (cfg.backendChatId === null || ctx.chat?.id !== cfg.backendChatId) {
      if (cfg.frontendChatId !== null && ctx.chat?.id === cfg.frontendChatId) {
        await ctx.deleteMessage().catch(() => { });
        await bot.api
          .sendMessage(
            Number(env.OWNER_ID),
            "<i>Use /find in DM or Backend to keep Frontend showcase topics clean.</i>",
            { parse_mode: "HTML" }
          )
          .catch(() => { });
      }
      return;
    }
  }

  const q = rawQuery.trim();
  if (!q) {
    await ctx.reply(
      menuHeader(["Melora Search"], "<i>Usage:</i> <code>/find hanumankind</code>", false).join("\n"),
      { parse_mode: "HTML" }
    );
    return;
  }
  const sid = randomHex(4);
  await renderFindPage(ctx, env, sid, q, 1);
}

async function renderFindPage(
  ctx: Context,
  env: Env,
  sid: string,
  query: string,
  page: number
): Promise<void> {
  const { rows, total, query: clamped } = await searchTracks(env.DB, query, page, PAGE_SIZE);
  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const safePage = Math.min(Math.max(1, page), totalPages);

  await saveUiState(
    env.DB,
    `fn_${sid}`,
    "find",
    { query: clamped, uris: rows.map((r) => r.spotify_uri) } satisfies FindSession,
    1800
  );

  // Zero duplicate list text — results live strictly inside vertical buttons
  const html = [
    `<b>Melora Search</b> · <code>${esc(clamped)}</code>`,
    total > 0
      ? `<code>${total} match${total === 1 ? "" : "es"}</code> · <i>Select a track to send audio.</i>`
      : "<i>No indexed tracks matched your query.</i>",
  ].join("\n");

  const kb = new InlineKeyboard();
  rows.forEach((t, idx) => {
    const label = truncateLabel(
      `${t.title} — ${t.artists} · ${formatDuration(t.duration_ms)}`,
      54
    );
    kb.text(label, `fn:s:${sid}:${idx}`).row();
  });
  appendPaginationRow(kb, safePage, totalPages, `fn:p:${sid}`);
  kb.text("Close", "ui:close");

  await renderOrEdit(ctx, html, kb);
}

export async function handleFindCallback(
  ctx: Context,
  env: Env,
  parts: string[]
): Promise<void> {
  const action = parts[1];
  const sid = parts[2];
  if (!sid || !/^[a-f0-9]{4,16}$/i.test(sid)) {
    await ackToast(ctx, "Invalid search state");
    return;
  }

  const state = await getUiState<FindSession>(env.DB, `fn_${sid}`);
  if (!state) {
    await ackToast(ctx, "Search expired");
    return;
  }

  if (action === "p") {
    const page = Number(parts[3] ?? "1");
    if (!Number.isInteger(page) || page < 1) {
      await ackSilent(ctx);
      return;
    }
    await ackSilent(ctx);
    await renderFindPage(ctx, env, sid, state.query, page);
    return;
  }

  if (action === "s") {
    const idx = Number(parts[3]);
    const uri = Number.isInteger(idx) && idx >= 0 ? state.uris[idx] : undefined;
    if (!uri) {
      await ackToast(ctx, "Track unavailable");
      return;
    }
    const track = await env.DB.prepare(
      "SELECT backend_file_id FROM tracks WHERE spotify_uri = ?"
    )
      .bind(uri)
      .first<{ backend_file_id: string }>();

    if (!track) {
      await ackToast(ctx, "Track not indexed");
      return;
    }

    await ctx.replyWithAudio(track.backend_file_id, { caption: "" });
    await ackToast(ctx, "Track sent");
  }
}
