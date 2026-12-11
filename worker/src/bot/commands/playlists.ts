import { Bot, Context, InlineKeyboard } from "grammy";
import { Env } from "../../types";
import {
  createJob,
  deleteUiState,
  getGroupConfig,
  getPlaylistById,
  listPlaylists,
  parsePositiveInt,
  saveUiState,
} from "../../db/queries";
import type { PromptState } from "../bot";
import {
  ackAlert,
  ackSilent,
  ackToast,
  appendPaginationRow,
  esc,
  formatBytes,
  formatTimestamp,
  resolveTzOffsetMinutes,
  menuHeader,
  renderOrEdit,
  truncateLabel,
} from "../ui";

const PAGE_SIZE = 6;

export async function renderPlaylistsMenu(
  ctx: Context,
  env: Env,
  page = 1
): Promise<void> {
  const all = await listPlaylists(env.DB);
  const totalTracks = all.reduce((acc, p) => acc + p.track_count, 0);
  const totalBytes = all.reduce((acc, p) => acc + p.total_size_bytes, 0);

  if (all.length === 0) {
    const html = menuHeader(
      ["Melora Playlists"],
      "<i>No playlists synced yet. Drop an Exportify ZIP or CSV into</i> <code>#ingest</code>.",
      false
    ).join("\n");
    const kb = new InlineKeyboard().text("Close", "ui:close");
    await renderOrEdit(ctx, html, kb);
    return;
  }

  const totalPages = Math.max(1, Math.ceil(all.length / PAGE_SIZE));
  const safePage = Math.min(Math.max(1, page), totalPages);
  const slice = all.slice((safePage - 1) * PAGE_SIZE, safePage * PAGE_SIZE);

  const html = menuHeader(
    ["Melora Playlists"],
    `<code>${all.length} playlists</code> · <code>${totalTracks} tracks</code> · <code>${formatBytes(totalBytes)}</code>`,
    false
  ).join("\n");

  const kb = new InlineKeyboard();
  for (const p of slice) {
    const suffix =
      p.status === "archived"
        ? `Archived · ${formatBytes(p.total_size_bytes)}`
        : `${p.track_count} · ${formatBytes(p.total_size_bytes)}`;
    const label = truncateLabel(`${p.display_name} · ${suffix}`, 50);
    kb.text(label, `pl:v:${p.id}:${safePage}`).row();
  }
  appendPaginationRow(kb, safePage, totalPages, "pl:p");
  kb.text("Close", "ui:close");

  await renderOrEdit(ctx, html, kb);
}

export async function renderPlaylistDetail(
  ctx: Context,
  env: Env,
  playlistId: number,
  returnPage = 1
): Promise<void> {
  const p = await getPlaylistById(env.DB, playlistId);
  if (!p) {
    await ackToast(ctx, "Playlist not found");
    await renderPlaylistsMenu(ctx, env, returnPage);
    return;
  }

  const dlCount =
    (
      await env.DB.prepare(
        "SELECT COUNT(*) AS cnt FROM dead_letter WHERE playlist_slug = ? AND status = 'open'"
      )
        .bind(p.slug)
        .first<{ cnt: number }>()
    )?.cnt ?? 0;

  const avgMb =
    p.track_count > 0
      ? `${(p.total_size_bytes / p.track_count / (1024 * 1024)).toFixed(1)} MB`
      : "0 MB";

  const html = [
    ...menuHeader(
      ["Melora Playlists", p.display_name],
      `<code>${esc(p.slug)}</code> · <i>${p.status === "archived" ? "Archived" : "Active"}</i>`
    ),
    `<b>Frontend Topic</b> · <code>${p.frontend_thread_id ? `#${p.frontend_thread_id}` : "Unbound"}</code>`,
    `<b>Tracks</b> · <code>${p.track_count} synced · ${dlCount} dead-letter</code>`,
    `<b>Total Size</b> · <code>${formatBytes(p.total_size_bytes)}</code>`,
    `<b>Average Size</b> · <code>${avgMb}</code>`,
    `<b>Last Synced</b> · <code>${formatTimestamp(p.last_synced_at, resolveTzOffsetMinutes(env.TZ_OFFSET_MINUTES))}</code>`,
  ].join("\n");

  const kb = new InlineKeyboard()
    .text("Rename", `pl:ren:${p.id}:${returnPage}`)
    .text(
      p.status === "archived" ? "Reopen Topic" : "Archive Topic",
      `pl:arc:${p.id}:${returnPage}`
    )
    .row()
    .text("Soft Rebuild", `pl:sr:${p.id}:${returnPage}`)
    .text("Hard Rebuild", `pl:hr:${p.id}:${returnPage}`)
    .row()
    .text("Detach", `pl:det:${p.id}:${returnPage}`)
    .text("Back", `pl:p:${returnPage}`);

  await renderOrEdit(ctx, html, kb);
}

export async function handlePlaylistsCallback(
  ctx: Context,
  bot: Bot,
  env: Env,
  parts: string[]
): Promise<void> {
  const action = parts[1];

  if (action === "p") {
    await deleteUiState(env.DB, `prompt_${env.OWNER_ID}`);
    const page = parsePositiveInt(parts[2]) ?? 1;
    await ackSilent(ctx);
    await renderPlaylistsMenu(ctx, env, page);
    return;
  }

  const id = parsePositiveInt(parts[2]);
  const returnPage = parsePositiveInt(parts[3]) ?? 1;
  const p = id ? await getPlaylistById(env.DB, id) : null;
  if (!p) {
    await ackToast(ctx, "Playlist not found");
    await renderPlaylistsMenu(ctx, env, returnPage);
    return;
  }

  if (action === "v") {
    await deleteUiState(env.DB, `prompt_${env.OWNER_ID}`);
    await ackSilent(ctx);
    await renderPlaylistDetail(ctx, env, p.id, returnPage);
    return;
  }

  if (action === "ren") {
    await saveUiState(
      env.DB,
      `prompt_${env.OWNER_ID}`,
      "prompt",
      {
        kind: "rename_playlist",
        playlistId: p.id,
        returnPage,
        chatId: ctx.chat?.id,
        msgId: ctx.callbackQuery?.message?.message_id,
      } satisfies PromptState,
      600
    );
    await ackSilent(ctx);
    const html = menuHeader(
      ["Melora Playlists", p.display_name, "Rename"],
      "<i>Send the new Frontend topic title, or</i> <code>/cancel</code>. <i>CSV slug mapping stays intact.</i>",
      false
    ).join("\n");
    const kb = new InlineKeyboard().text("Cancel", `pl:v:${p.id}:${returnPage}`);
    await renderOrEdit(ctx, html, kb);
    return;
  }

  if (action === "sr" || action === "hr") {
    const isHard = action === "hr";
    await ackSilent(ctx);
    const html = [
      ...menuHeader(
        ["Melora Playlists", p.display_name, isHard ? "Hard Rebuild" : "Soft Rebuild"],
        isHard
          ? "<i>Invalidates cached Backend tracks for this playlist, re-downloads fresh M4A + artwork on your local node, and rotates the Frontend topic into clean 10-track bundles.</i>"
          : "<i>Rotates the Frontend topic and rebuilds all tracks in exact CSV order as clean 10-track bundles using cached Backend file_ids. Zero re-downloads.</i>"
      ),
      `<b>Scope</b> · <code>${p.track_count} tracks · ~${Math.max(1, Math.ceil(p.track_count / 20))} min</code>`,
    ].join("\n");
    const kb = new InlineKeyboard()
      .text(
        isHard ? "Queue Hard Rebuild" : "Queue Soft Rebuild",
        `pl:${action}c:${p.id}:${returnPage}`
      )
      .row()
      .text("Cancel", `pl:v:${p.id}:${returnPage}`);
    await renderOrEdit(ctx, html, kb);
    return;
  }

  if (action === "src" || action === "hrc") {
    const cfg = await getGroupConfig(env.DB);
    if (!cfg.frontendChatId || !cfg.backendChatId) {
      await ackAlert(ctx, "Link both Frontend and Backend in /config first.");
      return;
    }

    const jobType = action === "hrc" ? "hard_rebuild" : "soft_rebuild";
    const existingJob = await env.DB.prepare(
      "SELECT id FROM jobs WHERE type IN ('soft_rebuild','hard_rebuild') AND status IN ('queued','leased','running','paused') AND json_extract(payload_json, '$.playlist_slug') = ? LIMIT 1"
    )
      .bind(p.slug)
      .first<{ id: number }>();
    if (existingJob) {
      await ackToast(ctx, `Rebuild #${existingJob.id} already queued`);
      await renderPlaylistDetail(ctx, env, p.id, returnPage);
      return;
    }

    let ingestMsgId: number | null = null;
    if (cfg.topicIngest) {
      const card = [
        `<b>${action === "hrc" ? "Hard Rebuild" : "Soft Rebuild"} Queued · ${esc(p.display_name)}</b>`,
        `<code>${p.track_count} tracks</code> · <i>Waiting for local media node.</i>`,
      ].join("\n");
      const sent = await bot.api
        .sendMessage(cfg.backendChatId, card, {
          message_thread_id: cfg.topicIngest,
          parse_mode: "HTML",
        })
        .catch(() => null);
      ingestMsgId = sent?.message_id ?? null;
    }

    const jobId = await createJob(
      env.DB,
      jobType,
      "queued",
      {
        playlist_id: p.id,
        playlist_slug: p.slug,
        display_name: p.display_name,
      },
      null,
      ingestMsgId
    );
    if (ingestMsgId) {
      await bot.api
        .editMessageReplyMarkup(cfg.backendChatId, ingestMsgId, {
          reply_markup: new InlineKeyboard().text("Cancel Job", `job:cx:${jobId}`),
        })
        .catch(() => { });
    }

    await ackToast(ctx, `${action === "hrc" ? "Hard" : "Soft"} rebuild #${jobId} queued`);
    await renderPlaylistDetail(ctx, env, p.id, returnPage);
    return;
  }

  if (action === "arc") {
    const cfg = await getGroupConfig(env.DB);
    const nextStatus = p.status === "archived" ? "active" : "archived";
    if (cfg.frontendChatId && p.frontend_thread_id) {
      if (nextStatus === "archived") {
        await bot.api.closeForumTopic(cfg.frontendChatId, p.frontend_thread_id).catch(() => { });
      } else {
        await bot.api.reopenForumTopic(cfg.frontendChatId, p.frontend_thread_id).catch(() => { });
      }
    }
    await env.DB.prepare("UPDATE playlists SET status = ? WHERE id = ?")
      .bind(nextStatus, p.id)
      .run();
    await ackToast(ctx, nextStatus === "archived" ? "Topic archived" : "Topic reopened");
    await renderPlaylistDetail(ctx, env, p.id, returnPage);
    return;
  }

  if (action === "det") {
    await ackSilent(ctx);
    const html = menuHeader(
      ["Melora Playlists", p.display_name, "Detach"],
      "<i>Removes this playlist from Melora sync tracking. No Telegram messages or topics will be deleted, and Backend audio stays indexed.</i>",
      false
    ).join("\n");
    const kb = new InlineKeyboard()
      .text("Confirm Detach", `pl:detc:${p.id}:${returnPage}`)
      .row()
      .text("Cancel", `pl:v:${p.id}:${returnPage}`);
    await renderOrEdit(ctx, html, kb);
    return;
  }

  if (action === "detc") {
    await env.DB.batch([
      env.DB.prepare("DELETE FROM playlists WHERE id = ?").bind(p.id),
      env.DB.prepare(
        "UPDATE dead_letter SET status = 'ignored' WHERE playlist_slug = ? AND status = 'open'"
      ).bind(p.slug),
    ]);
    await ackToast(ctx, "Playlist detached");
    await renderPlaylistsMenu(ctx, env, returnPage);
  }
}

export async function consumeRenamePlaylistPrompt(
  ctx: Context,
  bot: Bot,
  env: Env,
  playlistId: number,
  returnPage: number,
  rawName: string,
  prompt?: PromptState
): Promise<void> {
  await deleteUiState(env.DB, `prompt_${env.OWNER_ID}`);
  if (prompt?.chatId && prompt?.msgId) {
    await bot.api.editMessageReplyMarkup(prompt.chatId, prompt.msgId).catch(() => { });
  }
  const name = rawName.trim().slice(0, 128);
  const p = await getPlaylistById(env.DB, playlistId);
  if (!name || !p) {
    await ctx.reply("<i>Rename cancelled.</i>", { parse_mode: "HTML" });
    return;
  }
  const cfg = await getGroupConfig(env.DB);
  if (cfg.frontendChatId && p.frontend_thread_id) {
    await bot.api
      .editForumTopic(cfg.frontendChatId, p.frontend_thread_id, { name })
      .catch(() => { });
  }
  await env.DB.prepare("UPDATE playlists SET display_name = ? WHERE id = ?")
    .bind(name, p.id)
    .run();
  await renderPlaylistDetail(ctx, env, p.id, returnPage);
}
