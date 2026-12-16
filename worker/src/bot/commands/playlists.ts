import { Bot, Context, InlineKeyboard } from "grammy";
import type { MessageEntity } from "grammy/types";
import { Env, PlaylistRow } from "../../types";
import { randomHex } from "../../auth/ed25519";
import {
  createJob,
  deleteUiState,
  getGroupConfig,
  getPlaylistById,
  getPlaylistDetailMetrics,
  getPlaylistsOverviewMetrics,
  getUiState,
  listPlaylists,
  nowSec,
  parsePositiveInt,
  saveUiState,
} from "../../db/queries";
import { formatResetCountdown, getQuotaStatus } from "../../db/quota";
import type { PromptState } from "../bot";
import {
  formatAudioQualitySummary,
  formatAverageSize,
  formatLiveRelativeTime,
  formatTotalDuration,
  upsertFrontendLobbyCard,
  upsertPlaylistHeaderCard,
} from "../headers";
import {
  ackAlert,
  ackSilent,
  ackToast,
  appendPaginationRow,
  esc,
  formatBytes,
  menuHeader,
  renderOrEdit,
  truncateLabel,
} from "../ui";

const PAGE_SIZE = 6;
const ICON_GRID_COLS = 4;
const ICON_GRID_ROWS = 4;
const ICON_PAGE_SIZE = ICON_GRID_COLS * ICON_GRID_ROWS;

interface TopicIconOption {
  emoji: string;
  id: string;
}

async function fetchTopicIconOptions(bot: Bot, env: Env): Promise<TopicIconOption[]> {
  const cacheKey = `ico_catalog_${env.OWNER_ID}`;
  const cached = await getUiState<TopicIconOption[]>(env.DB, cacheKey);
  if (Array.isArray(cached) && cached.length > 0) {
    return cached;
  }
  try {
    const stickers = await bot.api.getForumTopicIconStickers();
    const seen = new Set<string>();
    const options: TopicIconOption[] = [];
    for (const s of stickers) {
      const id = typeof s.custom_emoji_id === "string" ? s.custom_emoji_id.trim() : "";
      const emoji = typeof s.emoji === "string" ? s.emoji.trim() : "";
      if (!id || !emoji || seen.has(id)) continue;
      seen.add(id);
      options.push({ emoji, id });
    }
    if (options.length > 0) {
      await saveUiState(env.DB, cacheKey, "icon_catalog", options, 900);
    }
    return options;
  } catch {
    return [];
  }
}

async function renderTopicIconPicker(
  ctx: Context,
  bot: Bot,
  env: Env,
  p: PlaylistRow,
  returnPage: number,
  iconPage = 1
): Promise<void> {
  await saveUiState(
    env.DB,
    `prompt_${env.OWNER_ID}`,
    "prompt",
    {
      kind: "set_topic_icon",
      playlistId: p.id,
      returnPage,
      chatId: ctx.chat?.id,
      msgId: ctx.callbackQuery?.message?.message_id,
    } satisfies PromptState,
    600
  );

  const options = await fetchTopicIconOptions(bot, env);
  const totalPages = Math.max(1, Math.ceil(options.length / ICON_PAGE_SIZE));
  const safePage = Math.min(Math.max(1, iconPage), totalPages);
  const startIdx = (safePage - 1) * ICON_PAGE_SIZE;
  const slice = options.slice(startIdx, startIdx + ICON_PAGE_SIZE);

  const subtitle =
    options.length > 0
      ? "<i>Pick an official topic emoji below (automatically reused on Soft and Hard Rebuilds), or send an emoji directly.</i>"
      : "<i>Could not load official topic emojis right now. Send a standard topic emoji directly, or edit the topic icon in the Frontend group (auto-captured).</i>";

  const lines = [
    ...menuHeader(["Melora Playlists", p.display_name, "Topic Icon"], subtitle),
    `<b>Current Icon</b> · <code>${p.icon_custom_emoji_id ? "Custom saved" : "Default color"}</code>`,
  ];

  const kb = new InlineKeyboard();
  for (let i = 0; i < slice.length; i++) {
    const opt = slice[i]!;
    const globalIdx = startIdx + i;
    const isSelected = Boolean(p.icon_custom_emoji_id && p.icon_custom_emoji_id === opt.id);
    const label = isSelected ? `• ${opt.emoji}` : opt.emoji;
    kb.text(label, `pl:ics:${p.id}:${globalIdx}:${returnPage}`);
    if ((i + 1) % ICON_GRID_COLS === 0 || i === slice.length - 1) {
      kb.row();
    }
  }

  if (totalPages > 1) {
    if (safePage > 1) {
      kb.text("Prev", `pl:icp:${p.id}:${safePage - 1}:${returnPage}`);
    }
    kb.text(`${safePage} / ${totalPages}`, "noop");
    if (safePage < totalPages) {
      kb.text("Next", `pl:icp:${p.id}:${safePage + 1}:${returnPage}`);
    }
    kb.row();
  }

  if (p.icon_custom_emoji_id) {
    kb.text("Clear Icon", `pl:icoc:${p.id}:${returnPage}`);
  }
  kb.text("Back", `pl:v:${p.id}:${returnPage}`);

  await renderOrEdit(ctx, lines.join("\n"), kb);
}

export async function renderPlaylistsMenu(
  ctx: Context,
  env: Env,
  page = 1
): Promise<void> {
  const [all, metrics] = await Promise.all([
    listPlaylists(env.DB),
    getPlaylistsOverviewMetrics(env.DB),
  ]);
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

  const effectiveTracks = totalTracks > 0 ? totalTracks : metrics.trackedCount;
  const qualityDenom = metrics.trackedCount > 0 ? metrics.trackedCount : totalTracks;
  const runtimeLabel = formatTotalDuration(metrics.totalDurationMs);
  const avgLabel = formatAverageSize(totalBytes, effectiveTracks);
  const qualityLabel = formatAudioQualitySummary(qualityDenom, metrics.losslessCount);
  const overviewSubtitle = [
    `<code>${all.length} playlist${all.length === 1 ? "" : "s"}</code> · <code>${totalTracks} tracks</code> · <code>${esc(runtimeLabel)}</code>`,
    `<code>${formatBytes(totalBytes)} total</code> · <code>${esc(avgLabel)} avg</code> · <code>${esc(qualityLabel)}</code>`,
  ].join("\n");

  const html = menuHeader(["Melora Playlists"], overviewSubtitle, false).join("\n");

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

  const metrics = await getPlaylistDetailMetrics(env.DB, p.slug);
  const avgLabel = formatAverageSize(p.total_size_bytes, p.track_count);
  const runtimeLabel = formatTotalDuration(metrics.totalDurationMs);
  const qualityDenom = metrics.trackedCount > 0 ? metrics.trackedCount : p.track_count;
  const audioQuality = formatAudioQualitySummary(qualityDenom, metrics.losslessCount);

  const descText = (p.description ?? "").trim();
  const iconLabel = p.icon_custom_emoji_id ? "Custom saved" : "Default color";
  const html = [
    ...menuHeader(
      ["Melora Playlists", p.display_name],
      `<code>${esc(p.slug)}</code> · <i>${p.status === "archived" ? "Archived" : "Active"}</i>`
    ),
    `<b>Description</b> · ${descText ? `<i>${esc(descText)}</i>` : "<code>None</code>"}`,
    `<b>Frontend Topic</b> · <code>${p.frontend_thread_id ? `#${p.frontend_thread_id}` : "Unbound"}</code> · <b>Icon</b> · <code>${iconLabel}</code>`,
    `<b>Tracks</b> · <code>${p.track_count} synced · ${metrics.dlCount} dead-letter</code>`,
    `<b>Runtime</b> · <code>${esc(runtimeLabel)}</code> · <b>Audio</b> · <code>${esc(audioQuality)}</code>`,
    `<b>Storage</b> · <code>${formatBytes(p.total_size_bytes)} total · ${esc(avgLabel)} avg</code>`,
    `<b>Last Synced</b> · ${formatLiveRelativeTime(p.last_synced_at)}`,
  ].join("\n");

  const kb = new InlineKeyboard()
    .text("Rename", `pl:ren:${p.id}:${returnPage}`)
    .text("Edit Description", `pl:desc:${p.id}:${returnPage}`)
    .row()
    .text("Set Icon", `pl:ico:${p.id}:${returnPage}`)
    .text(p.header_msg_id ? "Refresh Header" : "Pin Header", `pl:hdr:${p.id}:${returnPage}`)
    .row()
    .text(
      p.status === "archived" ? "Reopen Topic" : "Archive Topic",
      `pl:arc:${p.id}:${returnPage}`
    )
    .text("Detach", `pl:det:${p.id}:${returnPage}`)
    .row()
    .text("Soft Rebuild", `pl:sr:${p.id}:${returnPage}`)
    .text("Hard Rebuild", `pl:hr:${p.id}:${returnPage}`)
    .row()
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
  const returnPage =
    parsePositiveInt(action === "icp" || action === "ics" ? parts[4] : parts[3]) ?? 1;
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
    const estMinutes = Math.max(1, Math.ceil(p.track_count / 20));
    const detailRows: string[] = [];
    if (isHard) {
      detailRows.push(
        "<b>Mode</b> · <code>Full Re-Download &amp; Topic Rotation</code>",
        `<b>Icon</b> · <code>${p.icon_custom_emoji_id ? "Preserves saved custom emoji" : "Uses playlist mood color"}</code>`
      );
    } else {
      const ageRow = await env.DB.prepare(
        "SELECT COUNT(*) AS cnt, MIN(posted_at) AS oldest FROM playlist_tracks WHERE playlist_slug = ?"
      )
        .bind(p.slug)
        .first<{ cnt: number; oldest: number | null }>();
      const now = nowSec();
      const canInPlace =
        Boolean(p.frontend_thread_id) &&
        (ageRow?.cnt ?? 0) > 0 &&
        ageRow?.oldest != null &&
        now - ageRow.oldest < 47 * 3600;
      if (canInPlace) {
        detailRows.push(
          "<b>Mode</b> · <code>In-Place Refresh</code>",
          "<b>Topic</b> · <code>Keeps current topic and icon (&lt;47h window)</code>"
        );
      } else {
        detailRows.push(
          "<b>Mode</b> · <code>Fresh Topic Rotation</code>",
          "<b>Topic</b> · <code>Creates new topic, copies tracks, removes old topic</code>",
          `<b>Icon</b> · <code>${p.icon_custom_emoji_id ? "Preserves saved custom emoji" : "Uses playlist mood color"}</code>`
        );
      }
    }
    const html = [
      ...menuHeader(
        ["Melora Playlists", p.display_name, isHard ? "Hard Rebuild" : "Soft Rebuild"],
        isHard
          ? "<i>Re-downloads fresh audio and artwork on Melora Node, updates your Backend archive, and rotates the Frontend topic in exact order.</i>"
          : "<i>Rebuilds this playlist in exact Spotify order using audio already stored in your Backend archive. Runs in the cloud without your computer.</i>"
      ),
      ...detailRows,
      `<b>Tracks</b> · <code>${p.track_count} tracks · Est. ~${estMinutes} min</code>`,
    ].join("\n");
    const kb = new InlineKeyboard()
      .text(
        isHard ? "Queue Hard Rebuild" : "Start Soft Rebuild",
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
      await ackToast(ctx, "Rebuild already active for this playlist");
      await renderPlaylistDetail(ctx, env, p.id, returnPage);
      return;
    }

    const canRunCloud = jobType === "soft_rebuild" && Boolean(env.SOFT_REBUILD_WORKFLOW);
    if (canRunCloud) {
      const quota = await getQuotaStatus(env.DB);
      if (quota.level === "red") {
        await ackAlert(
          ctx,
          `D1 Free-Tier quota is >=90%. Cloud Soft Rebuild paused until 00:00 UTC (${formatResetCountdown(quota.resetsInSec)}).`
        );
        return;
      }
      // Enforce dual-plane Frontend lock: prevent simultaneous Cloud Workflow + local node publishing
      const activeJob = await env.DB.prepare(
        "SELECT id FROM jobs WHERE status IN ('leased','running','paused') AND (lease_expires IS NULL OR lease_expires > ?) LIMIT 1"
      )
        .bind(nowSec())
        .first<{ id: number }>();
      if (activeJob) {
        await ackAlert(
          ctx,
          "Another process is currently active. Wait for it to finish before starting a Soft Rebuild."
        );
        return;
      }
    }

    let ingestMsgId: number | null = null;
    if (cfg.topicIngest) {
      const card = canRunCloud
        ? [
            "<b>Cloud Soft Rebuild · Starting</b>",
            `<b>Playlist</b> · <code>${esc(p.display_name)}</code>`,
            `<code>${p.track_count} tracks</code> · <i>Preparing in the cloud...</i>`,
          ].join("\n")
        : [
            `<b>${action === "hrc" ? "Hard Rebuild" : "Soft Rebuild"} · Queued</b>`,
            `<b>Playlist</b> · <code>${esc(p.display_name)}</code>`,
            `<code>${p.track_count} tracks</code> · <i>Waiting for Melora Node.</i>`,
          ].join("\n");
      const sent = await bot.api
        .sendMessage(cfg.backendChatId, card, {
          message_thread_id: cfg.topicIngest,
          parse_mode: "HTML",
        })
        .catch(() => null);
      ingestMsgId = sent?.message_id ?? null;
    }

    const payload: Record<string, unknown> = {
      playlist_id: p.id,
      playlist_slug: p.slug,
      display_name: p.display_name,
      executor: canRunCloud ? "worker" : "node",
    };

    const jobId = await createJob(
      env.DB,
      jobType,
      canRunCloud ? "running" : "queued",
      payload,
      null,
      ingestMsgId
    );

    let cloudStarted = false;
    if (canRunCloud && env.SOFT_REBUILD_WORKFLOW) {
      try {
        await env.DB.prepare("UPDATE jobs SET lease_expires = ? WHERE id = ?")
          .bind(nowSec() + 300, jobId)
          .run();
        await env.SOFT_REBUILD_WORKFLOW.create({
          id: `soft-${jobId}-${randomHex(4)}`,
          params: {
            jobId,
            playlistSlug: p.slug,
            displayName: p.display_name,
            ingestMsgId,
          },
        });
        cloudStarted = true;
      } catch {
        // Fallback cleanly to local node queue if Workflows runtime is unavailable locally
        payload.executor = "node";
        await env.DB.prepare(
          "UPDATE jobs SET status = 'queued', lease_expires = NULL, payload_json = ? WHERE id = ?"
        )
          .bind(JSON.stringify(payload), jobId)
          .run();
      }
    }

    if (ingestMsgId) {
      await bot.api
        .editMessageReplyMarkup(cfg.backendChatId, ingestMsgId, {
          reply_markup: new InlineKeyboard().text(
            cloudStarted ? "Abort Run" : "Cancel Process",
            cloudStarted ? `job:abort:${jobId}` : `job:cx:${jobId}`
          ),
        })
        .catch(() => {});
    }

    await ackToast(
      ctx,
      cloudStarted
        ? "Cloud Soft Rebuild started"
        : `${action === "hrc" ? "Hard" : "Soft"} Rebuild queued`
    );
    await renderPlaylistDetail(ctx, env, p.id, returnPage);
    return;
  }

  if (action === "desc") {
    await saveUiState(
      env.DB,
      `prompt_${env.OWNER_ID}`,
      "prompt",
      {
        kind: "edit_description",
        playlistId: p.id,
        returnPage,
        chatId: ctx.chat?.id,
        msgId: ctx.callbackQuery?.message?.message_id,
      } satisfies PromptState,
      600
    );
    await ackSilent(ctx);
    const html = menuHeader(
      ["Melora Playlists", p.display_name, "Description"],
      "<i>Send the short subtitle for this playlist's pinned Frontend card (up to 180 chars), or tap Clear to leave it empty.</i>",
      false
    ).join("\n");
    const kb = new InlineKeyboard();
    if ((p.description ?? "").trim()) {
      kb.text("Clear Description", `pl:descc:${p.id}:${returnPage}`).row();
    }
    kb.text("Cancel", `pl:v:${p.id}:${returnPage}`);
    await renderOrEdit(ctx, html, kb);
    return;
  }

  if (action === "descc") {
    await deleteUiState(env.DB, `prompt_${env.OWNER_ID}`);
    await env.DB.prepare("UPDATE playlists SET description = NULL WHERE id = ?").bind(p.id).run();
    if (p.header_msg_id) {
      await upsertPlaylistHeaderCard(bot, env, p.slug).catch(() => {});
    }
    await upsertFrontendLobbyCard(bot, env, { allowCreate: false }).catch(() => {});
    await ackToast(ctx, "Description cleared");
    await renderPlaylistDetail(ctx, env, p.id, returnPage);
    return;
  }

  if (action === "ico" || action === "icp") {
    const iconPage = action === "icp" ? (parsePositiveInt(parts[3]) ?? 1) : 1;
    await ackSilent(ctx);
    await renderTopicIconPicker(ctx, bot, env, p, returnPage, iconPage);
    return;
  }

  if (action === "ics") {
    const rawIdx = parts[3];
    const idx = rawIdx !== undefined && /^\d+$/.test(rawIdx) ? Number(rawIdx) : -1;
    const options = await fetchTopicIconOptions(bot, env);
    const selected = idx >= 0 && idx < options.length ? options[idx] : null;
    if (!selected) {
      await ackToast(ctx, "Icon list refreshed");
      await renderTopicIconPicker(ctx, bot, env, p, returnPage, 1);
      return;
    }

    await deleteUiState(env.DB, `prompt_${env.OWNER_ID}`);
    await env.DB.prepare("UPDATE playlists SET icon_custom_emoji_id = ? WHERE id = ?")
      .bind(selected.id, p.id)
      .run();

    const cfg = await getGroupConfig(env.DB);
    if (cfg.frontendChatId && p.frontend_thread_id) {
      await bot.api
        .editForumTopic(cfg.frontendChatId, p.frontend_thread_id, {
          icon_custom_emoji_id: selected.id,
        })
        .catch(() => {});
    }

    await ackToast(ctx, "Topic icon saved");
    await renderPlaylistDetail(ctx, env, p.id, returnPage);
    return;
  }

  if (action === "icoc") {
    await deleteUiState(env.DB, `prompt_${env.OWNER_ID}`);
    await env.DB.prepare("UPDATE playlists SET icon_custom_emoji_id = NULL WHERE id = ?")
      .bind(p.id)
      .run();
    const cfg = await getGroupConfig(env.DB);
    if (cfg.frontendChatId && p.frontend_thread_id) {
      await bot.api
        .editForumTopic(cfg.frontendChatId, p.frontend_thread_id, { icon_custom_emoji_id: "" })
        .catch(() => {});
    }
    await ackToast(ctx, "Topic icon reset to default color");
    await renderPlaylistDetail(ctx, env, p.id, returnPage);
    return;
  }

  if (action === "hdr") {
    const headerId = await upsertPlaylistHeaderCard(bot, env, p.slug, {
      allowCreateOnExisting: true,
    });
    await ackToast(
      ctx,
      headerId ? "Pinned header updated" : "Could not update header (check Pin Messages right)"
    );
    await renderPlaylistDetail(ctx, env, p.id, returnPage);
    return;
  }

  if (action === "arc") {
    const cfg = await getGroupConfig(env.DB);
    const nextStatus = p.status === "archived" ? "active" : "archived";
    if (cfg.frontendChatId && p.frontend_thread_id) {
      if (nextStatus === "archived") {
        await bot.api.closeForumTopic(cfg.frontendChatId, p.frontend_thread_id).catch(() => {});
      } else {
        await bot.api.reopenForumTopic(cfg.frontendChatId, p.frontend_thread_id).catch(() => {});
      }
    }
    await env.DB.prepare("UPDATE playlists SET status = ? WHERE id = ?")
      .bind(nextStatus, p.id)
      .run();
    if (p.header_msg_id) {
      await upsertPlaylistHeaderCard(bot, env, p.slug).catch(() => {});
    }
    await upsertFrontendLobbyCard(bot, env, { allowCreate: false }).catch(() => {});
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
    await upsertFrontendLobbyCard(bot, env, { allowCreate: false }).catch(() => {});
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
    await bot.api.editMessageReplyMarkup(prompt.chatId, prompt.msgId).catch(() => {});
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
      .catch(() => {});
  }
  await env.DB.prepare("UPDATE playlists SET display_name = ? WHERE id = ?")
    .bind(name, p.id)
    .run();
  if (p.header_msg_id) {
    await upsertPlaylistHeaderCard(bot, env, p.slug).catch(() => {});
  }
  await upsertFrontendLobbyCard(bot, env, { allowCreate: false }).catch(() => {});
  await renderPlaylistDetail(ctx, env, p.id, returnPage);
}

export async function consumeEditDescriptionPrompt(
  ctx: Context,
  bot: Bot,
  env: Env,
  playlistId: number,
  returnPage: number,
  rawDesc: string,
  prompt?: PromptState
): Promise<void> {
  await deleteUiState(env.DB, `prompt_${env.OWNER_ID}`);
  if (prompt?.chatId && prompt?.msgId) {
    await bot.api.editMessageReplyMarkup(prompt.chatId, prompt.msgId).catch(() => {});
  }
  const p = await getPlaylistById(env.DB, playlistId);
  if (!p) {
    await ctx.reply("<i>Description update cancelled.</i>", { parse_mode: "HTML" });
    return;
  }
  const desc = rawDesc.trim().replace(/[\r\n]+/g, " ").slice(0, 180);
  await env.DB.prepare("UPDATE playlists SET description = ? WHERE id = ?")
    .bind(desc || null, p.id)
    .run();
  if (p.header_msg_id) {
    await upsertPlaylistHeaderCard(bot, env, p.slug).catch(() => {});
  }
  await upsertFrontendLobbyCard(bot, env, { allowCreate: false }).catch(() => {});
  await renderPlaylistDetail(ctx, env, p.id, returnPage);
}

function normalizeEmojiKey(raw: string): string {
  return raw.trim().replace(/\uFE0F/g, "");
}

export async function consumeSetTopicIconPrompt(
  ctx: Context,
  bot: Bot,
  env: Env,
  playlistId: number,
  returnPage: number,
  rawText: string,
  entities: MessageEntity[] | undefined,
  prompt?: PromptState
): Promise<void> {
  const p = await getPlaylistById(env.DB, playlistId);
  if (!p) {
    await deleteUiState(env.DB, `prompt_${env.OWNER_ID}`);
    await ctx.reply("<i>Playlist not found.</i>", { parse_mode: "HTML" });
    return;
  }

  // 1. Prefer Telegram Premium custom_emoji entity directly when present
  let resolvedId: string | null = null;
  if (entities && entities.length > 0) {
    const customEntity = entities.find(
      (e): e is MessageEntity.CustomEmojiMessageEntity =>
        e.type === "custom_emoji" && typeof e.custom_emoji_id === "string" && e.custom_emoji_id.length > 0
    );
    if (customEntity) {
      resolvedId = customEntity.custom_emoji_id;
    }
  }

  // 2. Otherwise match standard emoji against Telegram's official getForumTopicIconStickers()
  if (!resolvedId) {
    const token = normalizeEmojiKey(rawText.trim().split(/\s+/)[0] ?? "");
    if (token) {
      try {
        const stickers = await bot.api.getForumTopicIconStickers();
        const match = stickers.find(
          (s) =>
            typeof s.custom_emoji_id === "string" &&
            s.custom_emoji_id.length > 0 &&
            typeof s.emoji === "string" &&
            normalizeEmojiKey(s.emoji) === token
        );
        if (match?.custom_emoji_id) {
          resolvedId = match.custom_emoji_id;
        }
      } catch {
        resolvedId = null;
      }
    }
  }

  if (!resolvedId) {
    await ctx.reply(
      "<i>That emoji isn't in Telegram's official forum topic icon list. Send another standard or Premium emoji, edit the topic icon directly in the Frontend group (auto-captured), or send</i> <code>/cancel</code>.",
      { parse_mode: "HTML" }
    );
    return;
  }

  await deleteUiState(env.DB, `prompt_${env.OWNER_ID}`);
  if (prompt?.chatId && prompt?.msgId) {
    await bot.api.editMessageReplyMarkup(prompt.chatId, prompt.msgId).catch(() => {});
  }

  await env.DB.prepare("UPDATE playlists SET icon_custom_emoji_id = ? WHERE id = ?")
    .bind(resolvedId, p.id)
    .run();

  const cfg = await getGroupConfig(env.DB);
  if (cfg.frontendChatId && p.frontend_thread_id) {
    await bot.api
      .editForumTopic(cfg.frontendChatId, p.frontend_thread_id, {
        icon_custom_emoji_id: resolvedId,
      })
      .catch(() => {});
  }

  await renderPlaylistDetail(ctx, env, p.id, returnPage);
}
