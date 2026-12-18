import { Bot, Context, InlineKeyboard } from "grammy";
import { Env, GroupConfig } from "../../types";
import { randomHex } from "../../auth/ed25519";
import {
  createJob,
  deleteSettings,
  getGroupConfig,
  nowSec,
  setSetting,
} from "../../db/queries";
import { logWarn } from "../../utils/log";
import { upsertFrontendLobbyCard } from "../headers";
import { BACKEND_TOPIC_SPECS } from "../topics";
import { ackAlert, ackSilent, ackToast, esc, menuHeader, renderOrEdit } from "../ui";

function parseChatId(raw: string | undefined): number | null {
  if (!raw || !/^-?\d+$/.test(raw)) return null;
  const n = Number(raw);
  return Number.isSafeInteger(n) && n !== 0 ? n : null;
}

async function createBindLink(
  env: Env,
  botUsername: string,
  role: "fe" | "be"
): Promise<string> {
  const nonce = randomHex(8);
  const now = nowSec();
  await env.DB.batch([
    env.DB.prepare("DELETE FROM auth_nonces WHERE expires_at < ?").bind(now),
    env.DB.prepare(
      "INSERT INTO auth_nonces (nonce, purpose, expires_at) VALUES (?, 'group_bind', ?)"
    ).bind(`${role}_${nonce}`, now + 900),
  ]);
  const adminRights = "manage_chat+delete_messages+pin_messages+manage_topics";
  return `https://t.me/${botUsername}?startgroup=bind_${role}_${nonce}&admin=${adminRights}`;
}

export async function renderConfigMenu(ctx: Context, env: Env): Promise<void> {
  const cfg = await getGroupConfig(env.DB);
  const botUsername = ctx.me.username ?? "";
  const bothLinked = Boolean(cfg.frontendChatId && cfg.backendChatId);
  const anyLinked = Boolean(cfg.frontendChatId || cfg.backendChatId);

  const subtitle = bothLinked
    ? "<i>Both groups active and verified.</i>"
    : "<i>Link a Frontend forum for playlists and a Backend forum for indexing.</i>";
  const lines: string[] = menuHeader(["Melora Configurations"], subtitle);

  if (cfg.frontendChatId) {
    lines.push(`<b>Frontend</b> · ● <b>${esc(cfg.frontendTitle ?? "Frontend")}</b>`);
    lines.push(`<code>${cfg.frontendChatId}</code> · <i>Topics active</i>`);
  } else {
    lines.push("<b>Frontend</b> · ○ <i>Not linked</i>");
  }

  lines.push("");

  if (cfg.backendChatId) {
    const activeTopics = [
      cfg.topicBackend,
      cfg.topicIngest,
      cfg.topicOpsLogs,
      cfg.topicDeadLetter,
    ].filter(Boolean).length;
    lines.push(`<b>Backend</b> · ● <b>${esc(cfg.backendTitle ?? "Backend")}</b>`);
    lines.push(`<code>${cfg.backendChatId}</code> · <i>${activeTopics}/4 internal topics</i>`);
  } else {
    lines.push("<b>Backend</b> · ○ <i>Not linked</i>");
  }

  const kb = new InlineKeyboard();
  if (cfg.frontendChatId) {
    kb.text("Unlink Frontend", "cfg:ul:fe");
  } else {
    const url = await createBindLink(env, botUsername, "fe");
    kb.url("Link Frontend", url);
  }

  if (cfg.backendChatId) {
    kb.text("Unlink Backend", "cfg:ul:be");
  } else {
    const url = await createBindLink(env, botUsername, "be");
    kb.url("Link Backend", url);
  }
  kb.row();

  if (anyLinked) {
    kb.text("Verify Permissions", "cfg:verify");
  }
  if (cfg.backendChatId) {
    kb.text("Repair Topics", "cfg:repair");
  }
  if (anyLinked || cfg.backendChatId) {
    kb.row();
  }
  if (cfg.backendChatId && cfg.topicBackend) {
    kb.text("Rotate #backend", "cfg:rbe:cfg");
  }
  if (cfg.frontendChatId) {
    kb.text(cfg.frontendLobbyMsgId ? "Refresh Lobby" : "Pin Lobby Card", "cfg:lobby");
  }
  if ((cfg.backendChatId && cfg.topicBackend) || cfg.frontendChatId) {
    kb.row();
  }
  kb.text("Close", "ui:close");

  await renderOrEdit(ctx, lines.join("\n"), kb);
}

async function checkGroupPermissions(
  bot: Bot,
  chatId: number
): Promise<{ ok: boolean; title: string; missing: string[] }> {
  const missing: string[] = [];
  const chat = await bot.api.getChat(chatId);
  const title = "title" in chat && chat.title ? chat.title : String(chatId);
  const isForum = "is_forum" in chat && Boolean(chat.is_forum);
  if (!isForum) missing.push("Turn on <b>Topics</b> in Group Settings.");

  const member = await bot.api.getChatMember(chatId, bot.botInfo.id);
  const isAdmin = member.status === "administrator" || member.status === "creator";
  if (!isAdmin) {
    missing.push(
      "Promote Melora to <b>Administrator</b> with Manage Topics, Delete Messages, and Pin Messages."
    );
  } else if (member.status === "administrator") {
    const rights: string[] = [];
    if (!member.can_manage_topics) rights.push("Manage Topics");
    if (!member.can_delete_messages) rights.push("Delete Messages");
    if (!member.can_pin_messages) rights.push("Pin Messages");
    if (rights.length > 0) {
      missing.push(`Grant <b>${rights.join("</b>, <b>")}</b> admin rights.`);
    }
  }
  return { ok: missing.length === 0, title, missing };
}

export async function provisionBackendTopics(
  bot: Bot,
  env: Env,
  chatId: number
): Promise<{ created: number; reopened: number }> {
  const cfg = await getGroupConfig(env.DB);
  const map: Record<string, number | null> = {
    topic_backend: cfg.topicBackend,
    topic_ingest: cfg.topicIngest,
    topic_ops_logs: cfg.topicOpsLogs,
    topic_dead_letter: cfg.topicDeadLetter,
  };

  let created = 0;
  let reopened = 0;

  for (const spec of BACKEND_TOPIC_SPECS) {
    const existing = map[spec.key];
    if (existing) {
      try {
        await bot.api
          .reopenForumTopic(chatId, existing)
          .then(() => {
            reopened++;
          })
          .catch((err: unknown) => {
            const msg = String(err);
            if (msg.includes("TOPIC_NOT_MODIFIED")) return;
            throw err;
          });
        continue;
      } catch (err: unknown) {
        const msg = String(err);
        const low = msg.toLowerCase();
        if (low.includes("topic_not_modified")) continue;
        // Only recreate a topic when Telegram explicitly reports the thread is deleted/invalid.
        const isMissing =
          low.includes("topic_id_invalid") ||
          low.includes("message thread not found") ||
          low.includes("topic_deleted");
        if (!isMissing) {
          logWarn("backend_topic_probe_transient_error", {
            topic: spec.name,
            reason: msg.slice(0, 140),
          });
          continue;
        }
        logWarn("backend_topic_recreate", { topic: spec.name, reason: msg.slice(0, 140) });
      }
    }
    const createdTopic = await bot.api.createForumTopic(chatId, spec.name, {
      icon_color: spec.iconColor,
    });
    await setSetting(env.DB, spec.key, String(createdTopic.message_thread_id));
    created++;
  }

  return { created, reopened };
}

export async function handleStartGroupBind(
  ctx: Context,
  bot: Bot,
  env: Env,
  payload: string
): Promise<boolean> {
  const match = /^bind_(fe|be)_([a-f0-9]+)$/i.exec(payload.trim());
  if (!match) return false;

  const role = match[1] as "fe" | "be";
  const nonce = match[2]!;
  const chatId = ctx.chat?.id;
  if (!chatId || ctx.from?.id !== Number(env.OWNER_ID)) return true;

  if (ctx.message?.message_id) {
    await bot.api.deleteMessage(chatId, ctx.message.message_id).catch(() => {});
  }

  const nonceKey = `${role}_${nonce}`;
  const row = await env.DB.prepare(
    "DELETE FROM auth_nonces WHERE nonce = ? AND purpose = 'group_bind' RETURNING expires_at"
  )
    .bind(nonceKey)
    .first<{ expires_at: number }>();

  if (!row || row.expires_at < nowSec()) {
    await bot.api
      .sendMessage(
        Number(env.OWNER_ID),
        menuHeader(
          ["Melora Configurations", "Link Expired"],
          "<i>Open /config and tap Link again to generate a fresh invite.</i>",
          false
        ).join("\n"),
        { parse_mode: "HTML" }
      )
      .catch(() => {});
    return true;
  }

  await finalizeGroupBind(bot, env, role, chatId);
  return true;
}

export async function finalizeGroupBind(
  bot: Bot,
  env: Env,
  role: "fe" | "be",
  chatId: number,
  editCtx?: Context
): Promise<void> {
  const check = await checkGroupPermissions(bot, chatId);
  const ownerId = Number(env.OWNER_ID);

  if (!check.ok) {
    const steps = check.missing.map((m, i) => `<code>${i + 1}.</code> ${m}`).join("\n");
    const html = [
      ...menuHeader(
        ["Melora Configurations", `Setup Incomplete · ${check.title}`],
        "<i>Melora needs these settings enabled before activation.</i>"
      ),
      steps,
      "",
      "<i>Tap Re-verify once updated.</i>",
    ].join("\n");
    const kb = new InlineKeyboard()
      .text("Re-verify", `cfg:rv:${role}:${chatId}`)
      .text("Cancel", "cfg:home");

    if (editCtx) {
      await renderOrEdit(editCtx, html, kb);
    } else {
      await bot.api.sendMessage(ownerId, html, { parse_mode: "HTML", reply_markup: kb });
    }
    return;
  }

  if (role === "fe") {
    await setSetting(env.DB, "frontend_chat_id", String(chatId));
    await setSetting(env.DB, "frontend_title", check.title);
  } else {
    await setSetting(env.DB, "backend_chat_id", String(chatId));
    await setSetting(env.DB, "backend_title", check.title);
    await provisionBackendTopics(bot, env, chatId);
  }

  const label = role === "fe" ? "Frontend" : "Backend";
  if (editCtx) {
    await ackToast(editCtx, `${label} linked`);
    await renderConfigMenu(editCtx, env);
  } else {
    const html = [
      ...menuHeader(["Melora Configurations", `${label} Linked`], undefined, false),
      `● <code>${esc(check.title)}</code> · <code>${chatId}</code>`,
      role === "be"
        ? "<i>Internal topics provisioned:</i> <code>#backend</code>, <code>#ingest</code>, <code>#ops-logs</code>, <code>#dead-letter</code>"
        : "<i>Ready for playlist topic publishing.</i>",
    ].join("\n");
    const kb = new InlineKeyboard().text("Open Configurations", "cfg:home");
    await bot.api.sendMessage(ownerId, html, { parse_mode: "HTML", reply_markup: kb });
  }
}

export async function handleConfigCallback(
  ctx: Context,
  bot: Bot,
  env: Env,
  parts: string[]
): Promise<void> {
  const action = parts[1];

  if (action === "home") {
    await ackSilent(ctx);
    await renderConfigMenu(ctx, env);
    return;
  }

  if (action === "rv") {
    const role = parts[2];
    const chatId = parseChatId(parts[3]);
    if ((role !== "fe" && role !== "be") || !chatId) {
      await ackToast(ctx, "Invalid callback parameters");
      return;
    }
    await finalizeGroupBind(bot, env, role, chatId, ctx);
    return;
  }

  if (action === "ul") {
    const role = parts[2];
    if (role !== "fe" && role !== "be") {
      await ackToast(ctx, "Invalid role");
      return;
    }
    const cfg: GroupConfig = await getGroupConfig(env.DB);
    const title = role === "fe" ? cfg.frontendTitle : cfg.backendTitle;
    const label = role === "fe" ? "Frontend" : "Backend";
    if ((role === "fe" && !cfg.frontendChatId) || (role === "be" && !cfg.backendChatId)) {
      await ackToast(ctx, `${label} is not linked`);
      await renderConfigMenu(ctx, env);
      return;
    }
    await ackSilent(ctx);
    const note =
      role === "fe"
        ? "<i>Keep topic mappings in D1 to reconnect later, or clear them completely.</i>"
        : "<i>Existing audio file_ids remain playable, but a new Backend group starts a fresh archive index.</i>";
    const html = [
      ...menuHeader(
        ["Melora Configurations", `Unlink ${label}`],
        `<i>Unlinking</i> <b>${esc(title ?? label)}</b> <i>stops Melora from syncing to it. No Telegram messages or topics will be deleted.</i>`
      ),
      note,
    ].join("\n");
    const kb = new InlineKeyboard()
      .text("Unlink Only", `cfg:ulc:${role}:keep`)
      .row()
      .text("Unlink & Clear Mappings", `cfg:ulc:${role}:clear`)
      .row()
      .text("Cancel", "cfg:home");
    await renderOrEdit(ctx, html, kb);
    return;
  }

  if (action === "ulc") {
    const role = parts[2];
    const mode = parts[3];
    if ((role !== "fe" && role !== "be") || (mode !== "keep" && mode !== "clear")) {
      await ackToast(ctx, "Invalid unlink option");
      return;
    }
    if (role === "fe") {
      await deleteSettings(env.DB, ["frontend_chat_id", "frontend_title", "frontend_lobby_msg_id"]);
      if (mode === "clear") {
        await env.DB.batch([
          env.DB.prepare("UPDATE playlists SET frontend_thread_id = NULL, header_msg_id = NULL"),
          env.DB.prepare("DELETE FROM playlist_tracks"),
        ]);
      }
      await ackToast(ctx, "Frontend unlinked");
    } else {
      await deleteSettings(env.DB, [
        "backend_chat_id",
        "backend_title",
        "topic_backend",
        "topic_ingest",
        "topic_ops_logs",
        "topic_dead_letter",
        "topic_icon_map",
      ]);
      if (mode === "clear") {
        await env.DB.batch([
          env.DB.prepare("DELETE FROM playlist_tracks"),
          env.DB.prepare("DELETE FROM tracks"),
        ]);
      }
      await ackToast(ctx, "Backend unlinked");
    }
    await renderConfigMenu(ctx, env);
    return;
  }

  if (action === "verify") {
    const cfg = await getGroupConfig(env.DB);
    const diagBlocks: string[] = [];
    if (cfg.frontendChatId) {
      const r = await checkGroupPermissions(bot, cfg.frontendChatId).catch(() => ({
        ok: false,
        title: cfg.frontendTitle ?? "Frontend",
        missing: ["Bot was removed or group is unreachable."],
      }));
      if (!r.ok) {
        diagBlocks.push(
          `<b>Frontend · ${esc(r.title)}</b>\n` +
            r.missing.map((m, i) => `<code>${i + 1}.</code> ${m}`).join("\n")
        );
      }
    }
    if (cfg.backendChatId) {
      const r = await checkGroupPermissions(bot, cfg.backendChatId).catch(() => ({
        ok: false,
        title: cfg.backendTitle ?? "Backend",
        missing: ["Bot was removed or group is unreachable."],
      }));
      const missing = [...r.missing];
      const activeTopics = [
        cfg.topicBackend,
        cfg.topicIngest,
        cfg.topicOpsLogs,
        cfg.topicDeadLetter,
      ].filter(Boolean).length;
      if (activeTopics < 4) {
        missing.push(
          `Only <b>${activeTopics}/4</b> internal topics registered — tap <b>Repair Topics</b>.`
        );
      }
      if (!r.ok || activeTopics < 4) {
        diagBlocks.push(
          `<b>Backend · ${esc(r.title)}</b>\n` +
            missing.map((m, i) => `<code>${i + 1}.</code> ${m}`).join("\n")
        );
      }
    }
    if (diagBlocks.length === 0) {
      await ackToast(ctx, "Permissions verified");
      await renderConfigMenu(ctx, env);
      return;
    }
    await ackToast(ctx, "Permission issues found");
    const html = [
      ...menuHeader(
        ["Melora Configurations", "Diagnostics"],
        "<i>Resolve the items below, then tap Re-verify.</i>"
      ),
      diagBlocks.join("\n\n"),
    ].join("\n");
    const kb = new InlineKeyboard()
      .text("Re-verify", "cfg:verify")
      .text("Repair Topics", "cfg:repair")
      .row()
      .text("Back", "cfg:home");
    await renderOrEdit(ctx, html, kb);
    return;
  }

  if (action === "lobby") {
    const cfg = await getGroupConfig(env.DB);
    if (!cfg.frontendChatId) {
      await ackToast(ctx, "Link Frontend first");
      return;
    }
    const lobbyId = await upsertFrontendLobbyCard(bot, env, { allowCreate: true });
    await ackToast(
      ctx,
      lobbyId ? "Frontend lobby updated" : "No active playlists yet (or missing Pin right)"
    );
    await renderConfigMenu(ctx, env);
    return;
  }

  if (action === "repair") {
    const cfg = await getGroupConfig(env.DB);
    if (!cfg.backendChatId) {
      await ackToast(ctx, "Link Backend first");
      return;
    }
    const res = await provisionBackendTopics(bot, env, cfg.backendChatId);
    const total = res.created + res.reopened;
    await ackToast(
      ctx,
      total === 0 ? "All 4 topics healthy" : `Repaired ${total} topic(s)`
    );
    await renderConfigMenu(ctx, env);
    return;
  }

  if (action === "rbe") {
    const cfg = await getGroupConfig(env.DB);
    if (!cfg.backendChatId || !cfg.topicBackend) {
      await ackAlert(ctx, "Link Backend and repair topics in /config first.");
      return;
    }
    const activeJob = await env.DB.prepare(
      "SELECT id FROM jobs WHERE type = 'rotate_backend' AND status IN ('queued','leased','running','paused') LIMIT 1"
    ).first<{ id: number }>();
    if (activeJob) {
      await ackToast(ctx, "#backend rotation already queued or running");
      return;
    }
    const countRow = await env.DB.prepare(
      "SELECT COUNT(*) AS cnt FROM tracks WHERE backend_file_id != ''"
    ).first<{ cnt: number }>();
    const activeTracks = Number(countRow?.cnt ?? 0);
    const estMinutes = Math.max(1, Math.ceil(activeTracks / 18));
    const source = parts[2] === "card" ? "card" : "cfg";
    await ackSilent(ctx);
    const html = [
      ...menuHeader(
        ["Melora Configurations", "Rotate #backend"],
        "<i>Telegram blocks deleting individual messages &gt;=48h old. Rotating #backend creates a fresh #backend topic, migrates active catalog tracks using cached file_ids (no re-downloading), swaps D1 pointers, and deletes the old #backend topic to purge all stale 48h+ files.</i>"
      ),
      `<b>Active Catalog</b> · <code>${activeTracks} track${activeTracks === 1 ? "" : "s"} · Est. ~${estMinutes} min</code>`,
      "<b>Executor</b> · <code>Melora Node (queued for next run)</code>",
    ].join("\n");
    const kb = new InlineKeyboard()
      .text("Queue #backend Rotation", `cfg:rbec:${source}`)
      .row()
      .text(source === "card" ? "Dismiss" : "Cancel", source === "card" ? "ui:close" : "cfg:home");
    await renderOrEdit(ctx, html, kb);
    return;
  }

  if (action === "rbec") {
    const cfg = await getGroupConfig(env.DB);
    if (!cfg.backendChatId || !cfg.topicBackend) {
      await ackAlert(ctx, "Link Backend and repair topics in /config first.");
      return;
    }
    const activeJob = await env.DB.prepare(
      "SELECT id FROM jobs WHERE type = 'rotate_backend' AND status IN ('queued','leased','running','paused') LIMIT 1"
    ).first<{ id: number }>();
    if (activeJob) {
      await ackToast(ctx, "#backend rotation already queued or running");
      return;
    }
    const countRow = await env.DB.prepare(
      "SELECT COUNT(*) AS cnt FROM tracks WHERE backend_file_id != ''"
    ).first<{ cnt: number }>();
    const activeTracks = Number(countRow?.cnt ?? 0);
    const source = parts[2] === "card" ? "card" : "cfg";

    let ingestMsgId: number | null = null;
    if (cfg.topicIngest) {
      const card = [
        "<b>#backend Rotation · Queued</b>",
        `<code>${activeTracks} active track${activeTracks === 1 ? "" : "s"}</code> · <i>Waiting for Melora Node.</i>`,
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
      "rotate_backend",
      "queued",
      {
        old_topic_backend: cfg.topicBackend,
        total_tracks: activeTracks,
        executor: "node",
      },
      null,
      ingestMsgId
    );

    if (ingestMsgId) {
      await bot.api
        .editMessageReplyMarkup(cfg.backendChatId, ingestMsgId, {
          reply_markup: new InlineKeyboard().text("Cancel Process", `job:cx:${jobId}`),
        })
        .catch(() => {});
    }

    await ackToast(ctx, "#backend Rotation queued");
    if (source === "cfg") {
      await renderConfigMenu(ctx, env);
    } else {
      await renderOrEdit(
        ctx,
        [
          ...menuHeader(
            ["#backend Rotation · Queued"],
            "<i>Queued for Melora Node. Live migration progress will appear in #ingest.</i>"
          ),
          `<b>Active Catalog</b> · <code>${activeTracks} track${activeTracks === 1 ? "" : "s"}</code>`,
        ].join("\n"),
        new InlineKeyboard().text("Close", "ui:close")
      );
    }
  }
}
