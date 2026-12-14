import { Bot, Context, InlineKeyboard } from "grammy";
import { Env, PickerEntry, PickerState } from "../types";
import { randomHex } from "../auth/ed25519";
import {
  consumeUiState,
  createJob,
  deleteUiState,
  getActiveIgnorePatterns,
  getDeadLetterByMsgId,
  getGroupConfig,
  getSyncSettings,
  getTrackByBackendMsgId,
  getUiState,
  listPlaylists,
  listSlugsForTrack,
  nowSec,
  parsePositiveInt,
  saveUiState,
} from "../db/queries";
import { logWarn } from "../utils/log";
import { upsertPlaylistHeaderCard } from "./headers";
import { listZipCsvEntries, matchesWildcard, slugToDisplayName } from "../utils/zip";
import {
  ackAlert,
  ackSilent,
  ackToast,
  appendPaginationRow,
  esc,
  formatFileSize,
  menuHeader,
  renderOrEdit,
  resolveSyncCardTargets,
  truncateLabel,
} from "./ui";

const PICKER_PAGE_SIZE = 6;
const MAX_TG_FILE_BYTES = 19 * 1024 * 1024;
const MAX_BOT_DOWNLOAD_BYTES = 20 * 1024 * 1024;
const DIRECT_AUDIO_URL_RE = /(https?:\/\/[^\s<>"']+)/i;
const AUDIO_EXT_RE = /\.(?:flac|m4a|mp3|wav|alac|aac|ogg|opus|aiff|aif)$/i;
const YT_URL_RE =
  /(https?:\/\/(?:www\.|music\.|m\.)?(?:youtube\.com\/(?:watch\?[^\s<>()\[\]]+|(?:shorts|live|embed)\/[A-Za-z0-9_-]+(?:\?[^\s<>()\[\]]+)?)|youtu\.be\/[A-Za-z0-9_-]+(?:\?[^\s<>()\[\]]+)?))/i;

/**
 * Validate external direct audio URLs against local/private network targets
 * before enqueueing for the local node downloader.
 */
export function isSafeDirectAudioUrl(rawUrl: string): boolean {
  let parsed: URL;
  try {
    parsed = new URL(rawUrl);
  } catch {
    return false;
  }
  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return false;
  if (parsed.username || parsed.password) return false;

  const host = parsed.hostname.toLowerCase().replace(/\.$/, "");
  if (!host) return false;
  if (
    host === "localhost" ||
    host.endsWith(".localhost") ||
    host.endsWith(".local") ||
    host.endsWith(".internal") ||
    host === "metadata.google.internal"
  ) {
    return false;
  }

  // Reject IPv6 literals targeting loopback, link-local, unique-local, or IPv4-mapped ranges
  if (host.startsWith("[") || host.includes(":")) {
    const v6 = host.replace(/^\[|\]$/g, "");
    if (
      v6 === "::" ||
      v6 === "::1" ||
      v6.startsWith("fe80:") ||
      v6.startsWith("fc") ||
      v6.startsWith("fd") ||
      v6.startsWith("::ffff:")
    ) {
      return false;
    }
    return true;
  }

  // Reject single-integer or hex/octal IPv4 encodings (e.g., 2130706433, 0x7f000001)
  if (/^(?:0x[0-9a-f]+|\d+)$/i.test(host)) return false;

  // Check dotted IPv4 ranges
  const ipv4Match = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
  if (ipv4Match) {
    const octets = ipv4Match.slice(1).map(Number);
    if (octets.some((o) => !Number.isInteger(o) || o < 0 || o > 255)) return false;
    const [a, b] = octets as [number, number, number, number];
    if (
      a === 0 ||
      a === 10 ||
      a === 127 ||
      (a === 169 && b === 254) ||
      (a === 172 && b >= 16 && b <= 31) ||
      (a === 192 && b === 168) ||
      (a === 100 && b >= 64 && b <= 127)
    ) {
      return false;
    }
    return true;
  }

  // Must look like a public FQDN with at least one dot
  return host.includes(".");
}

async function fetchTelegramFileBytes(env: Env, fileId: string): Promise<ArrayBuffer | null> {
  try {
    const metaRes = await fetch(
      `https://api.telegram.org/bot${env.BOT_TOKEN}/getFile?file_id=${encodeURIComponent(fileId)}`,
      { signal: AbortSignal.timeout(8_000) }
    );
    if (!metaRes.ok) {
      logWarn("telegram_getfile_http_error", { status: metaRes.status });
      return null;
    }
    const meta = (await metaRes.json()) as {
      ok: boolean;
      result?: { file_path?: string; file_size?: number };
    };
    if (!meta.ok || !meta.result?.file_path) return null;
    if ((meta.result.file_size ?? 0) > MAX_TG_FILE_BYTES) return null;

    const dlRes = await fetch(
      `https://api.telegram.org/file/bot${env.BOT_TOKEN}/${meta.result.file_path}`,
      { signal: AbortSignal.timeout(12_000) }
    );
    if (!dlRes.ok) {
      logWarn("telegram_file_download_http_error", { status: dlRes.status });
      return null;
    }
    const cl = Number(dlRes.headers.get("content-length") ?? "0");
    if (Number.isFinite(cl) && cl > MAX_TG_FILE_BYTES) return null;
    const buf = await dlRes.arrayBuffer();
    if (buf.byteLength > MAX_TG_FILE_BYTES) return null;
    return buf;
  } catch (err: unknown) {
    logWarn("telegram_file_fetch_failed", {
      error: err instanceof Error ? err.message : String(err),
    });
    return null;
  }
}

function buildPickerView(
  stateId: string,
  state: PickerState
): { html: string; kb: InlineKeyboard } {
  const visible = state.entries.filter((e) =>
    state.view === "hidden" ? e.filtered : !e.filtered
  );
  const hiddenCount = state.entries.filter((e) => e.filtered).length;
  const selectedCount = state.entries.filter((e) => e.selected).length;
  const totalPages = Math.max(1, Math.ceil(visible.length / PICKER_PAGE_SIZE));
  const safePage = Math.min(Math.max(1, state.page), totalPages);
  const slice = visible.slice(
    (safePage - 1) * PICKER_PAGE_SIZE,
    safePage * PICKER_PAGE_SIZE
  );

  const crumbs =
    state.view === "hidden" ? ["Melora Archive", "Hidden Filters"] : ["Melora Archive"];
  const lines: string[] = [
    ...menuHeader(crumbs),
    `<b>File</b> · <code>${esc(state.fileName)}</code>`,
    `<b>Playlists</b> · <code>${state.entries.length} total · ${hiddenCount} hidden · ${selectedCount} selected</code>`,
    "",
  ];
  if (state.movedFrom) {
    lines.push(`<i>Moved from ${esc(state.movedFrom)}. Linked playlists are pre-selected.</i>`);
  } else {
    lines.push("<i>Linked playlists are pre-selected. Toggle any entry below.</i>");
  }

  const kb = new InlineKeyboard();
  for (const entry of slice) {
    const absIdx = state.entries.indexOf(entry);
    const mark = entry.selected ? "[x]" : "[ ]";
    const tag = entry.archived ? "Archived" : entry.linked ? "Linked" : "New";
    const label = truncateLabel(`${mark} ${entry.title} · ${tag}`, 50);
    kb.text(label, `pk:t:${stateId}:${absIdx}`).row();
  }

  appendPaginationRow(kb, safePage, totalPages, `pk:p:${stateId}`);

  if (state.view === "main") {
    const mainEntries = state.entries.filter((e) => !e.filtered);
    const allMainSelected = mainEntries.length > 0 && mainEntries.every((e) => e.selected);
    kb.text(allMainSelected ? "Clear All" : "Select All", `pk:all:${stateId}`)
      .text("Reset to Linked", `pk:rst:${stateId}`)
      .row();
    if (hiddenCount > 0) {
      kb.text(`Hidden Filters (${hiddenCount})`, `pk:vh:${stateId}`).row();
    }
  } else {
    kb.text("Back to Archive", `pk:vm:${stateId}`).row();
  }

  kb.text(`Start (${selectedCount})`, `pk:go:${stateId}`)
    .text("Cancel", `pk:cx:${stateId}`);

  return { html: lines.join("\n"), kb };
}

export async function handleDocumentUpload(
  ctx: Context,
  bot: Bot,
  env: Env
): Promise<boolean> {
  const msg = ctx.message;
  const doc = msg?.document;
  if (!msg || !doc || ctx.from?.id !== Number(env.OWNER_ID)) return false;

  const fileName = doc.file_name ?? "";
  const lower = fileName.toLowerCase();
  const isZip = lower.endsWith(".zip");
  const isCsv = lower.endsWith(".csv");
  if (!isZip && !isCsv) return false;

  const cfg = await getGroupConfig(env.DB);
  if (!cfg.backendChatId || !cfg.topicIngest) {
    if (ctx.chat?.type === "private") {
      await ctx.reply(
        "<b>Backend Not Linked</b>\n<i>Link Frontend and Backend via /config before importing Exportify archives.</i>",
        { parse_mode: "HTML" }
      );
    }
    return true;
  }

  const chatId = ctx.chat!.id;
  const threadId = msg.message_thread_id ?? null;
  const isAlreadyInIngest =
    chatId === cfg.backendChatId && threadId === cfg.topicIngest;
  const isFrontend = cfg.frontendChatId !== null && chatId === cfg.frontendChatId;
  const isBackendOther = chatId === cfg.backendChatId && !isAlreadyInIngest;
  const isDm = ctx.chat?.type === "private";

  if (!isAlreadyInIngest && !isFrontend && !isBackendOther && !isDm) return false;

  // Enforce 20 MB Telegram Bot API getFile ceiling on both .zip and .csv
  if ((doc.file_size ?? 0) > MAX_TG_FILE_BYTES) {
    await ctx.reply(
      "<b>File Too Large</b>\n<i>Telegram Bot API caps downloads at 20 MB (19 MB guard enforced).</i>",
      { parse_mode: "HTML" }
    );
    return true;
  }

  let zipCsvs: string[] = [];
  let zipByteLength = 0;
  if (isZip) {
    const buf = await fetchTelegramFileBytes(env, doc.file_id);
    if (!buf) {
      await ctx.reply(
        "<b>Download Failed</b>\n<i>Could not inspect this archive via Telegram Bot API. Please retry.</i>",
        { parse_mode: "HTML" }
      );
      return true;
    }
    zipByteLength = buf.byteLength;
    zipCsvs = listZipCsvEntries(buf);
    if (zipCsvs.length === 0) {
      if (isAlreadyInIngest || isDm) {
        await ctx.reply("<i>No Exportify CSV files found inside this ZIP.</i>", {
          parse_mode: "HTML",
        });
      }
      return true;
    }
  }

  const fileSizeBytes = doc.file_size ?? zipByteLength;
  const targetChatId = isDm ? chatId : cfg.backendChatId;
  const targetThreadId = isDm ? undefined : cfg.topicIngest;
  let movedFrom: string | null = null;

  if (!isAlreadyInIngest) {
    const sourceLabel = isFrontend ? "Frontend" : isBackendOther ? "Backend" : "Bot DM";
    await bot.api.sendDocument(cfg.backendChatId, doc.file_id, {
      message_thread_id: cfg.topicIngest,
      caption: isDm
        ? "<i>Archived from Bot DM</i>"
        : `<i>Relocated from ${esc(sourceLabel)}</i>`,
      parse_mode: "HTML",
      disable_notification: true,
    });
    if (isFrontend || isBackendOther) {
      movedFrom = sourceLabel;
      await bot.api.deleteMessage(chatId, msg.message_id).catch(() => {});
      const movedHtml = [
        ...menuHeader(["Melora Archive", "Moved to #ingest"]),
        `<b>File</b> · <code>${esc(fileName)}</code>`,
        `<b>Size</b> · <code>${formatFileSize(fileSizeBytes)}</code>`,
      ].join("\n");
      await bot.api
        .sendMessage(Number(env.OWNER_ID), movedHtml, { parse_mode: "HTML" })
        .catch(() => {});
    }
  }

  const playlists = await listPlaylists(env.DB);
  const bySlug = new Map(playlists.map((p) => [p.slug.toLowerCase(), p]));

  if (isCsv) {
    const slug = fileName.toLowerCase();
    const existing = bySlug.get(slug);
    const stateId = randomHex(4);
    const state: PickerState = {
      fileId: doc.file_id,
      fileName,
      movedFrom,
      entries: [
        {
          slug,
          title: existing?.display_name ?? slugToDisplayName(fileName),
          filtered: false,
          linked: Boolean(existing),
          archived: existing?.status === "archived",
          selected: true,
        },
      ],
      view: "main",
      page: 1,
      chatId: targetChatId,
      threadId: targetThreadId,
    };
    await saveUiState(env.DB, `pk_${stateId}`, "picker", state, 7200);

    const lines = [
      ...menuHeader(["Melora Archive", "Playlist Export"]),
      `<b>File</b> · <code>${esc(fileName)}</code>`,
      `<b>Size</b> · <code>${formatFileSize(fileSizeBytes)}</code>`,
      `<b>Status</b> · <i>${existing ? `Matched to ${esc(existing.display_name)}${existing.status === "archived" ? " (Archived)" : ""}` : "New playlist"}</i>`,
    ];
    if (movedFrom) {
      lines.push("", `<i>Moved from ${esc(movedFrom)}.</i>`);
    }
    const kb = new InlineKeyboard()
      .text("Start (1)", `pk:go:${stateId}`)
      .text("Cancel", `pk:cx:${stateId}`);

    await bot.api.sendMessage(targetChatId, lines.join("\n"), {
      ...(targetThreadId ? { message_thread_id: targetThreadId } : {}),
      parse_mode: "HTML",
      reply_markup: kb,
    });
    return true;
  }

  const [patterns, syncSettings] = await Promise.all([
    getActiveIgnorePatterns(env.DB),
    getSyncSettings(env.DB),
  ]);
  const hasAnyActiveLinked = playlists.some((p) => p.status === "active");
  const entries: PickerEntry[] = zipCsvs.map((raw) => {
    const slug = raw.toLowerCase();
    const existing = bySlug.get(slug);
    const filtered = patterns.some((pat) => matchesWildcard(slug, pat));
    const activeLinked = Boolean(existing && existing.status === "active");
    const defaultSelected =
      syncSettings.pickerDefault === "all" ? !filtered : activeLinked && !filtered;
    return {
      slug: raw,
      title: existing?.display_name ?? slugToDisplayName(raw),
      filtered,
      linked: Boolean(existing),
      archived: existing?.status === "archived",
      selected: defaultSelected,
    };
  });

  if (!hasAnyActiveLinked && !entries.some((e) => e.selected)) {
    for (const e of entries) {
      if (!e.filtered) e.selected = true;
    }
  }

  const stateId = randomHex(4);
  const state: PickerState = {
    fileId: doc.file_id,
    fileName,
    movedFrom,
    entries,
    view: "main",
    page: 1,
    chatId: targetChatId,
    threadId: targetThreadId,
  };
  await saveUiState(env.DB, `pk_${stateId}`, "picker", state, 7200);

  const { html, kb } = buildPickerView(stateId, state);
  await bot.api.sendMessage(targetChatId, html, {
    ...(targetThreadId ? { message_thread_id: targetThreadId } : {}),
    parse_mode: "HTML",
    reply_markup: kb,
  });
  return true;
}

export async function handlePickerCallback(
  ctx: Context,
  env: Env,
  parts: string[]
): Promise<void> {
  const action = parts[1];
  const stateId = parts[2];
  if (!stateId || !/^[a-f0-9]{4,16}$/i.test(stateId)) {
    await ackToast(ctx, "Invalid selection");
    return;
  }

  if (action === "cx") {
    await deleteUiState(env.DB, `pk_${stateId}`);
    await ackToast(ctx, "Import cancelled");
    await ctx.deleteMessage().catch(() => {});
    return;
  }

  if (action === "go") {
    const state = await consumeUiState<PickerState>(env.DB, `pk_${stateId}`);
    if (!state) {
      await ackToast(ctx, "Selection expired or already queued");
      return;
    }
    const chosen = state.entries.filter((e) => e.selected).map((e) => e.slug);
    if (chosen.length === 0) {
      await saveUiState(env.DB, `pk_${stateId}`, "picker", state, 7200);
      await ackAlert(ctx, "Select at least one playlist.");
      return;
    }
    const cfg = await getGroupConfig(env.DB);
    if (!cfg.frontendChatId || !cfg.backendChatId) {
      await saveUiState(env.DB, `pk_${stateId}`, "picker", state, 7200);
      await ackAlert(ctx, "Link both Frontend and Backend in /config first.");
      return;
    }

    const msgId = ctx.callbackQuery?.message?.message_id ?? null;
    const cardChatId = ctx.chat?.id ?? state.chatId;
    const payload: Record<string, unknown> = {
      file_name: state.fileName,
      is_zip: state.fileName.toLowerCase().endsWith(".zip"),
      selected_files: chosen,
      archive_slugs: state.entries.map((e) => e.slug.toLowerCase()),
      card_chat_id: cardChatId,
    };
    const jobId = await createJob(env.DB, "sync", "queued", payload, state.fileId, msgId);
    await ackToast(ctx, `Sync #${jobId} queued`);

    const html = [
      `<b>Sync Queued · Job #${jobId}</b>`,
      `<code>${chosen.length} playlist${chosen.length === 1 ? "" : "s"} selected</code> · <i>Waiting for manual local node.</i>`,
      "<i>Run</i> <code>melora-node</code> <i>on your laptop to begin processing.</i>",
    ].join("\n");
    const kb = new InlineKeyboard().text("Cancel Job", `job:cx:${jobId}`);
    await renderOrEdit(ctx, html, kb);

    if (cfg.backendChatId && cfg.topicIngest && cardChatId !== cfg.backendChatId) {
      try {
        const mirrored = await ctx.api.sendMessage(cfg.backendChatId, html, {
          message_thread_id: cfg.topicIngest,
          parse_mode: "HTML",
          reply_markup: kb,
          disable_notification: true,
        });
        payload.mirror_chat_id = cfg.backendChatId;
        payload.mirror_msg_id = mirrored.message_id;
        await env.DB.prepare("UPDATE jobs SET payload_json = ? WHERE id = ?")
          .bind(JSON.stringify(payload), jobId)
          .run();
      } catch (err) {
        logWarn("ingest_mirror_send_failed", {
          jobId,
          error: String(err).slice(0, 140),
        });
      }
    }
    return;
  }

  const state = await getUiState<PickerState>(env.DB, `pk_${stateId}`);
  if (!state) {
    await ackToast(ctx, "Selection expired");
    return;
  }

  if (action === "t") {
    const idx = Number(parts[3]);
    if (Number.isInteger(idx) && idx >= 0 && state.entries[idx]) {
      state.entries[idx]!.selected = !state.entries[idx]!.selected;
    }
    await saveUiState(env.DB, `pk_${stateId}`, "picker", state, 7200);
    await ackSilent(ctx);
    const { html, kb } = buildPickerView(stateId, state);
    await renderOrEdit(ctx, html, kb);
    return;
  }

  if (action === "p") {
    const page = parsePositiveInt(parts[3]) ?? 1;
    state.page = page;
    await saveUiState(env.DB, `pk_${stateId}`, "picker", state, 7200);
    await ackSilent(ctx);
    const { html, kb } = buildPickerView(stateId, state);
    await renderOrEdit(ctx, html, kb);
    return;
  }

  if (action === "all") {
    const main = state.entries.filter((e) => !e.filtered);
    const target = !main.every((e) => e.selected);
    for (const e of main) e.selected = target;
    await saveUiState(env.DB, `pk_${stateId}`, "picker", state, 7200);
    await ackSilent(ctx);
    const { html, kb } = buildPickerView(stateId, state);
    await renderOrEdit(ctx, html, kb);
    return;
  }

  if (action === "rst") {
    for (const e of state.entries) {
      e.selected = e.linked && !e.archived && !e.filtered;
    }
    await saveUiState(env.DB, `pk_${stateId}`, "picker", state, 7200);
    await ackToast(ctx, "Reset to linked");
    const { html, kb } = buildPickerView(stateId, state);
    await renderOrEdit(ctx, html, kb);
    return;
  }

  if (action === "vh" || action === "vm") {
    state.view = action === "vh" ? "hidden" : "main";
    state.page = 1;
    await saveUiState(env.DB, `pk_${stateId}`, "picker", state, 7200);
    await ackSilent(ctx);
    const { html, kb } = buildPickerView(stateId, state);
    await renderOrEdit(ctx, html, kb);
  }
}

export async function handleJobAndConfirmCallback(
  ctx: Context,
  bot: Bot,
  env: Env,
  parts: string[]
): Promise<void> {
  const ns = parts[0];
  const action = parts[1];

  if (ns === "job") {
    const jobId = parsePositiveInt(parts[2]);
    if (!jobId) {
      await ackToast(ctx, "Invalid job ID");
      return;
    }
    if (action === "cx") {
      const res = await env.DB.prepare(
        "UPDATE jobs SET status = 'cancelled', updated_at = ? WHERE id = ? AND status IN ('queued','waiting_confirm')"
      )
        .bind(nowSec(), jobId)
        .run();
      if ((res.meta.changes ?? 0) === 0) {
        await ackToast(ctx, "Job already active or finished");
        return;
      }
      await ackToast(ctx, `Job #${jobId} cancelled`);
      const [cfg, jobRow] = await Promise.all([
        getGroupConfig(env.DB),
        env.DB.prepare("SELECT ingest_msg_id, payload_json FROM jobs WHERE id = ?")
          .bind(jobId)
          .first<{ ingest_msg_id: number | null; payload_json: string | null }>(),
      ]);
      const cancelledHtml = `<b>Job #${jobId} · Cancelled</b>\n<i>Removed from queue.</i>`;
      const targets = resolveSyncCardTargets(
        jobRow?.payload_json,
        cfg.backendChatId,
        jobRow?.ingest_msg_id
      );
      if (targets.length > 0) {
        await Promise.all(
          targets.map((t) =>
            bot.api
              .editMessageText(t.chatId, t.msgId, cancelledHtml, { parse_mode: "HTML" })
              .catch(() => {})
          )
        );
      } else {
        await renderOrEdit(ctx, cancelledHtml, new InlineKeyboard());
      }
      return;
    }
    if (action === "pause" || action === "resume") {
      const isPause = action === "pause";
      const cmd = isPause ? "PAUSE" : "RESUME";
      const nextJobStatus = isPause ? "paused" : "running";
      const now = nowSec();
      await env.DB.batch([
        env.DB.prepare(
          "UPDATE node_sessions SET pending_cmd = ? WHERE status = 'approved' AND expires_at > ? AND (pending_cmd IS NULL OR pending_cmd NOT IN ('ABORT_JOB','SHUTDOWN'))"
        ).bind(cmd, now),
        env.DB.prepare(
          "UPDATE jobs SET status = ?, updated_at = ? WHERE id = ? AND status IN ('running','paused','leased')"
        ).bind(nextJobStatus, now, jobId),
      ]);
      const kb = new InlineKeyboard()
        .text(isPause ? "Resume" : "Pause", `job:${isPause ? "resume" : "pause"}:${jobId}`)
        .text("Abort Run", `job:abort:${jobId}`);
      const [cfg, jobRow] = await Promise.all([
        getGroupConfig(env.DB),
        env.DB.prepare("SELECT ingest_msg_id, payload_json FROM jobs WHERE id = ?")
          .bind(jobId)
          .first<{ ingest_msg_id: number | null; payload_json: string | null }>(),
      ]);
      const targets = resolveSyncCardTargets(
        jobRow?.payload_json,
        cfg.backendChatId,
        jobRow?.ingest_msg_id
      );
      if (ctx.chat?.id && ctx.callbackQuery?.message?.message_id) {
        const cid = ctx.chat.id;
        const mid = ctx.callbackQuery.message.message_id;
        if (!targets.some((t) => t.chatId === cid && t.msgId === mid)) {
          targets.push({ chatId: cid, msgId: mid });
        }
      }
      await Promise.all(
        targets.map((t) =>
          bot.api.editMessageReplyMarkup(t.chatId, t.msgId, { reply_markup: kb }).catch(() => {})
        )
      );
      await ackToast(ctx, isPause ? "Pause signal sent" : "Resume signal sent");
      return;
    }
    if (action === "abort") {
      const now = nowSec();
      await env.DB.batch([
        env.DB.prepare(
          "UPDATE node_sessions SET pending_cmd = 'ABORT_JOB' WHERE status = 'approved' AND expires_at > ? AND (pending_cmd IS NULL OR pending_cmd != 'SHUTDOWN')"
        ).bind(now),
        env.DB.prepare(
          "UPDATE jobs SET status = 'aborted', updated_at = ? WHERE id = ? AND status IN ('queued','leased','running','paused','waiting_confirm')"
        ).bind(now, jobId),
      ]);
      const [cfg, jobRow] = await Promise.all([
        getGroupConfig(env.DB),
        env.DB.prepare("SELECT ingest_msg_id, payload_json FROM jobs WHERE id = ?")
          .bind(jobId)
          .first<{ ingest_msg_id: number | null; payload_json: string | null }>(),
      ]);
      const targets = resolveSyncCardTargets(
        jobRow?.payload_json,
        cfg.backendChatId,
        jobRow?.ingest_msg_id
      );
      if (ctx.chat?.id && ctx.callbackQuery?.message?.message_id) {
        const cid = ctx.chat.id;
        const mid = ctx.callbackQuery.message.message_id;
        if (!targets.some((t) => t.chatId === cid && t.msgId === mid)) {
          targets.push({ chatId: cid, msgId: mid });
        }
      }
      await Promise.all(
        targets.map((t) =>
          bot.api.editMessageReplyMarkup(t.chatId, t.msgId).catch(() => {})
        )
      );
      await ackToast(ctx, `Abort sent for #${jobId}`);
      return;
    }
  }

  // Safety Fuse / Rename Check / Reorder Guard / Topic Rotation approvals
  if (ns === "cfm") {
    const confirmId = parts[2];
    const decision = parts[1];
    if (
      !confirmId ||
      !/^[a-f0-9]{4,16}$/i.test(confirmId) ||
      !decision ||
      !["ok", "skip", "alt"].includes(decision)
    ) {
      await ackToast(ctx, "Invalid confirmation");
      return;
    }
    const existing = await getUiState<{
      kind: string;
      playlist: string;
      decision?: string;
    }>(env.DB, `cfm_${confirmId}`);

    if (!existing) {
      await ackToast(ctx, "Prompt expired");
      return;
    }
    if (existing.decision) {
      await ackToast(ctx, "Decision already recorded");
      return;
    }
    existing.decision = decision;
    await saveUiState(env.DB, `cfm_${confirmId}`, "confirm", existing, 86400);

    const labelMap: Record<string, string> = {
      ok: "Approved",
      skip: "Skipped",
      alt: "Alternate selected",
    };
    await ackToast(ctx, labelMap[decision] ?? "Saved");
    await renderOrEdit(
      ctx,
      `<b>${esc(existing.kind)} · ${esc(existing.playlist)}</b>\n<i>Decision recorded: ${esc(labelMap[decision] ?? decision)}.</i>`,
      new InlineKeyboard()
    );
    return;
  }

  // Dead-letter card actions
  if (ns === "dl") {
    const dlId = parsePositiveInt(parts[2]);
    if (!dlId) {
      await ackToast(ctx, "Invalid entry ID");
      return;
    }
    if (action === "ign") {
      await env.DB.prepare("UPDATE dead_letter SET status = 'ignored' WHERE id = ?")
        .bind(dlId)
        .run();
      await ackToast(ctx, "Track ignored");
      await renderOrEdit(
        ctx,
        "<b>Dead-Letter Resolved</b>\n<i>Track marked as ignored.</i>",
        new InlineKeyboard()
      );
      return;
    }
    if (action === "ret") {
      const row = await env.DB.prepare(
        "UPDATE dead_letter SET status = 'queued' WHERE id = ? AND status = 'open' RETURNING playlist_slug, spotify_uri, title, artists, isrc, duration_ms"
      )
        .bind(dlId)
        .first<{
          playlist_slug: string;
          spotify_uri: string;
          title: string;
          artists: string;
          isrc: string | null;
          duration_ms: number;
        }>();
      if (!row) {
        await ackToast(ctx, "Entry already queued or resolved");
        return;
      }
      const jobId = await createJob(env.DB, "override", "queued", {
        dead_letter_id: dlId,
        playlist_slug: row.playlist_slug,
        spotify_uri: row.spotify_uri,
        title: row.title,
        artists: row.artists,
        isrc: row.isrc,
        duration_ms: row.duration_ms,
        override_url: null,
      });
      await ackToast(ctx, `Retry queued (#${jobId})`);
      await renderOrEdit(
        ctx,
        `<b>Dead-Letter Retry Queued · Job #${jobId}</b>\n<code>${esc(row.title)}</code> — <i>${esc(row.artists)}</i>`,
        new InlineKeyboard()
      );
    }
  }
}

export async function handleDeadLetterReply(
  ctx: Context,
  env: Env
): Promise<boolean> {
  const msg = ctx.message;
  const reply = msg?.reply_to_message;
  if (!msg || !reply || !msg.text || ctx.from?.id !== Number(env.OWNER_ID)) return false;

  const cfg = await getGroupConfig(env.DB);
  if (!cfg.backendChatId || ctx.chat?.id !== cfg.backendChatId) return false;

  const ytMatch = YT_URL_RE.exec(msg.text);
  const directMatch = ytMatch ? null : DIRECT_AUDIO_URL_RE.exec(msg.text);
  const rawUrl = (ytMatch?.[1] ?? directMatch?.[1] ?? "").replace(/[.,;!?)'"]+$/, "");
  if (!rawUrl) return false;

  const overrideSourceKind = ytMatch ? "youtube" : "direct_url";
  if (overrideSourceKind === "direct_url" && !isSafeDirectAudioUrl(rawUrl)) {
    await ctx.reply(
      "<b>Blocked URL</b>\n<i>Only public HTTP(S) download URLs are accepted for track overrides.</i>",
      { parse_mode: "HTML", reply_parameters: { message_id: msg.message_id } }
    );
    return true;
  }

  const overrideUrl = rawUrl;
  const dl = await getDeadLetterByMsgId(env.DB, reply.message_id);
  if (dl) {
    const updated = await env.DB.prepare(
      "UPDATE dead_letter SET status = 'queued', override_url = ? WHERE id = ? AND status = 'open' RETURNING id"
    )
      .bind(overrideUrl, dl.id)
      .first<{ id: number }>();

    if (!updated) return false;

    const jobId = await createJob(env.DB, "override", "queued", {
      dead_letter_id: dl.id,
      playlist_slug: dl.playlist_slug,
      spotify_uri: dl.spotify_uri,
      title: dl.title,
      artists: dl.artists,
      isrc: dl.isrc,
      duration_ms: dl.duration_ms,
      override_url: overrideUrl,
      override_kind: overrideSourceKind,
    });

    await ctx.reply(
      `<b>Override Queued · Job #${jobId}</b>\n<code>${esc(dl.title)}</code> <i>will download from your supplied URL on the next local node run.</i>`,
      {
        parse_mode: "HTML",
        reply_parameters: { message_id: msg.message_id },
      }
    );
    return true;
  }

  const tr = await getTrackByBackendMsgId(env.DB, reply.message_id);
  if (!tr) return false;

  const affectedSlugs = await listSlugsForTrack(env.DB, tr.spotify_uri);
  const jobId = await createJob(env.DB, "override", "queued", {
    dead_letter_id: null,
    playlist_slug: affectedSlugs[0] ?? "",
    affected_slugs: affectedSlugs,
    old_backend_msg_id: tr.backend_msg_id,
    old_updated_at: tr.updated_at,
    spotify_uri: tr.spotify_uri,
    title: tr.title,
    artists: tr.artists,
    album: tr.album,
    isrc: tr.isrc,
    duration_ms: tr.duration_ms,
    override_url: overrideUrl,
    override_kind: overrideSourceKind,
  });

  const srcLabel = overrideSourceKind === "direct_url" ? "direct download link" : "URL";
  await ctx.reply(
    `<b>Track Replace Queued · Job #${jobId}</b>\n<code>${esc(tr.title)}</code> <i>will replace #backend audio, local folder &amp; ${affectedSlugs.length} playlist(s) from your ${srcLabel}.</i>`,
    {
      parse_mode: "HTML",
      reply_parameters: { message_id: msg.message_id },
    }
  );
  return true;
}

export async function handleBackendFileReply(
  ctx: Context,
  bot: Bot,
  env: Env
): Promise<boolean> {
  const msg = ctx.message;
  const reply = msg?.reply_to_message;
  if (!msg || !reply || ctx.from?.id !== Number(env.OWNER_ID)) return false;

  const cfg = await getGroupConfig(env.DB);
  if (!cfg.backendChatId || ctx.chat?.id !== cfg.backendChatId) return false;

  const audio = msg.audio;
  const doc = msg.document;
  if (!audio && !doc) return false;

  const fileId = audio?.file_id ?? doc?.file_id ?? "";
  const fileSize = audio?.file_size ?? doc?.file_size ?? 0;
  const fileName = audio?.file_name ?? doc?.file_name ?? "replacement.m4a";
  if (!fileId) return false;

  if (doc && !audio) {
    const mime = (doc.mime_type ?? "").toLowerCase();
    if (!mime.startsWith("audio/") && !AUDIO_EXT_RE.test(fileName)) {
      return false;
    }
  }

  const dl = await getDeadLetterByMsgId(env.DB, reply.message_id);
  if (dl) {
    if (fileSize > MAX_BOT_DOWNLOAD_BYTES) {
      await ctx.reply(
        `<b>File Exceeds 20 MB Bot Download Limit</b>\n<i>Drop this file into your local playlist folder or reply with a direct download link for</i> <code>${esc(dl.title)}</code>.`,
        { parse_mode: "HTML", reply_parameters: { message_id: msg.message_id } }
      );
      return true;
    }
    const updated = await env.DB.prepare(
      "UPDATE dead_letter SET status = 'queued', override_url = 'tg_file' WHERE id = ? AND status = 'open' RETURNING id"
    )
      .bind(dl.id)
      .first<{ id: number }>();
    if (!updated) return false;

    const jobId = await createJob(env.DB, "override", "queued", {
      dead_letter_id: dl.id,
      playlist_slug: dl.playlist_slug,
      spotify_uri: dl.spotify_uri,
      title: dl.title,
      artists: dl.artists,
      isrc: dl.isrc,
      duration_ms: dl.duration_ms,
      override_file_id: fileId,
      override_file_name: fileName,
      override_kind: "tg_file",
    });
    await ctx.reply(
      `<b>File Override Queued · Job #${jobId}</b>\n<code>${esc(dl.title)}</code> <i>will package &amp; sync from your uploaded file on the next local node run.</i>`,
      { parse_mode: "HTML", reply_parameters: { message_id: msg.message_id } }
    );
    return true;
  }

  const tr = await getTrackByBackendMsgId(env.DB, reply.message_id);
  if (!tr) return false;

  const affectedSlugs = await listSlugsForTrack(env.DB, tr.spotify_uri);

  if (fileSize > MAX_BOT_DOWNLOAD_BYTES) {
    if (!audio) {
      await ctx.reply(
        `<b>File Exceeds 20 MB Bot Download Limit</b>\n<i>Send it as Telegram Audio (not Document) for an instant cloud swap, or reply with a direct download link / drop it into your local folder.</i>`,
        { parse_mode: "HTML", reply_parameters: { message_id: msg.message_id } }
      );
      return true;
    }
    const now = nowSec();
    await env.DB.prepare(
      "UPDATE tracks SET backend_file_id = ?, backend_msg_id = ?, file_size_bytes = ?, match_source = 'override', updated_at = ? WHERE spotify_uri = ?"
    )
      .bind(fileId, msg.message_id, fileSize, now, tr.spotify_uri)
      .run();

    let swapped = 0;
    if (cfg.frontendChatId) {
      const refs = (
        await env.DB.prepare(
          `SELECT pt.playlist_slug, pt.position, pt.frontend_msg_id
           FROM playlist_tracks pt
           JOIN playlists p ON p.slug = pt.playlist_slug
           WHERE p.status = 'active' AND p.frontend_thread_id IS NOT NULL AND pt.spotify_uri = ?`
        )
          .bind(tr.spotify_uri)
          .all<{ playlist_slug: string; position: number; frontend_msg_id: number }>()
      ).results;

      const touchStmts: D1PreparedStatement[] = [];
      const slugsToRefresh = new Set<string>();
      for (const ref of refs) {
        try {
          await bot.api.editMessageMedia(cfg.frontendChatId, ref.frontend_msg_id, {
            type: "audio",
            media: fileId,
            caption: "",
          });
          swapped++;
          slugsToRefresh.add(ref.playlist_slug);
          touchStmts.push(
            env.DB.prepare(
              "UPDATE playlist_tracks SET posted_at = ? WHERE playlist_slug = ? AND position = ?"
            ).bind(now, ref.playlist_slug, ref.position)
          );
        } catch {
          // Skip individual edit error cleanly
        }
      }
      if (touchStmts.length > 0) {
        await env.DB.batch(touchStmts);
      }
      for (const s of slugsToRefresh) {
        await upsertPlaylistHeaderCard(bot, env, s, { allowCreateOnExisting: false }).catch(
          () => {}
        );
      }
    }

    await ctx.reply(
      [
        `<b>Cloud Track Hot-Swapped</b>`,
        `<code>${esc(tr.title)}</code> · <code>${esc(formatFileSize(fileSize))}</code>`,
        `<i>Updated D1 cache &amp; swapped in place across ${swapped} active playlist(s). Drop a copy into your local folder if you want it on disk (&gt; 20 MB Telegram bot download cap).</i>`,
      ].join("\n"),
      { parse_mode: "HTML", reply_parameters: { message_id: msg.message_id } }
    );
    return true;
  }

  const jobId = await createJob(env.DB, "override", "queued", {
    dead_letter_id: null,
    playlist_slug: affectedSlugs[0] ?? "",
    affected_slugs: affectedSlugs,
    old_backend_msg_id: tr.backend_msg_id,
    old_updated_at: tr.updated_at,
    spotify_uri: tr.spotify_uri,
    title: tr.title,
    artists: tr.artists,
    album: tr.album,
    isrc: tr.isrc,
    duration_ms: tr.duration_ms,
    override_file_id: fileId,
    override_file_name: fileName,
    override_kind: "tg_file",
  });

  await ctx.reply(
    `<b>File Replace Queued · Job #${jobId}</b>\n<code>${esc(tr.title)}</code> <i>will package from your uploaded file and update #backend, local folder &amp; ${affectedSlugs.length} playlist(s).</i>`,
    { parse_mode: "HTML", reply_parameters: { message_id: msg.message_id } }
  );
  return true;
}
