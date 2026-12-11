import { Bot, Context, InlineKeyboard } from "grammy";
import { Env, GroupConfig } from "../../types";
import { randomHex } from "../../auth/ed25519";
import {
  deleteSettings,
  getGroupConfig,
  nowSec,
  setSetting,
} from "../../db/queries";
import { logWarn } from "../../utils/log";
import { ackSilent, ackToast, esc, menuHeader, renderOrEdit } from "../ui";

const BACKEND_TOPICS = [
  { key: "topic_backend", name: "backend" },
  { key: "topic_ingest", name: "ingest" },
  { key: "topic_ops_logs", name: "ops-logs" },
  { key: "topic_dead_letter", name: "dead-letter" },
] as const;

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
    missing.push("Promote Melora to <b>Administrator</b> with Manage Topics and Delete Messages.");
  } else if (member.status === "administrator") {
    const rights: string[] = [];
    if (!member.can_manage_topics) rights.push("Manage Topics");
    if (!member.can_delete_messages) rights.push("Delete Messages");
    if (rights.length > 0) {
      missing.push(`Grant <b>${rights.join("</b> and <b>")}</b> admin rights.`);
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

  for (const spec of BACKEND_TOPICS) {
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
        if (msg.includes("TOPIC_NOT_MODIFIED")) continue;
        logWarn("backend_topic_recreate", { topic: spec.name, reason: msg.slice(0, 140) });
      }
    }
    const createdTopic = await bot.api.createForumTopic(chatId, spec.name);
    await setSetting(env.DB, spec.key, String(createdTopic.message_thread_id));
    if (spec.key === "topic_dead_letter") {
      // Clear stale message IDs from any previously deleted #dead-letter topic so cards repost cleanly
      await env.DB.prepare(
        "UPDATE dead_letter SET dl_msg_id = NULL, status = 'open' WHERE status IN ('open', 'queued')"
      ).run();
    }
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
    await bot.api.deleteMessage(chatId, ctx.message.message_id).catch(() => { });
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
      .catch(() => { });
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
        : "<i>Ready for 10-track playlist topic publishing.</i>",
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
      await deleteSettings(env.DB, ["frontend_chat_id", "frontend_title"]);
      if (mode === "clear") {
        await env.DB.batch([
          env.DB.prepare("UPDATE playlists SET frontend_thread_id = NULL"),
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
    const issues: string[] = [];
    if (cfg.frontendChatId) {
      const r = await checkGroupPermissions(bot, cfg.frontendChatId).catch(() => ({
        ok: false,
        title: "Frontend",
        missing: ["Bot removed or unreachable"],
      }));
      if (!r.ok) issues.push(`Frontend: ${r.missing.length} issue(s)`);
    }
    if (cfg.backendChatId) {
      const r = await checkGroupPermissions(bot, cfg.backendChatId).catch(() => ({
        ok: false,
        title: "Backend",
        missing: ["Bot removed or unreachable"],
      }));
      if (!r.ok) issues.push(`Backend: ${r.missing.length} issue(s)`);
    }
    await ackToast(ctx, issues.length === 0 ? "Permissions verified" : issues.join(" · "));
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
  }
}
