import { Bot } from "grammy";
import type { BotFullInfo } from "grammy/types";
import { Env } from "../types";
import {
  consumeUiState,
  getGroupConfig,
  getUiState,
  setPlaylistTopicIconByThreadId,
} from "../db/queries";
import { logError, logInfo } from "../utils/log";
import { resolveOfficialTopicEmojiId } from "./topics";
import { ackSilent } from "./ui";
import {
  handleConfigCallback,
  handleStartGroupBind,
  renderConfigMenu,
} from "./commands/config";
import { handleSettingsCallback, renderSettingsMenu } from "./commands/settings";
import {
  consumeAddFilterPrompt,
  handleFiltersCallback,
  renderFiltersMenu,
} from "./commands/filters";
import {
  consumeEditDescriptionPrompt,
  consumeRenamePlaylistPrompt,
  consumeSetTopicIconPrompt,
  handlePlaylistsCallback,
  renderPlaylistsMenu,
} from "./commands/playlists";
import {
  consumeAddPubkeyPrompt,
  handleServerCallback,
  renderServerMenu,
} from "./commands/server";
import { handleStatusCallback, renderStatusMenu } from "./commands/status";
import { handleFindCallback, startFindCommand } from "./commands/find";
import {
  handleRandomCallback,
  handleTrackReactionUpdate,
  startRandomCommand,
} from "./commands/random";
import {
  handleBackendFileReply,
  handleDeadLetterReply,
  handleDocumentUpload,
  handleJobAndConfirmCallback,
  handlePickerCallback,
} from "./ingest";

export interface PromptState {
  kind: "add_filter" | "rename_playlist" | "edit_description" | "set_topic_icon" | "add_pubkey";
  playlistId?: number;
  returnPage?: number;
  chatId?: number;
  msgId?: number;
}

export function createBot(env: Env): Bot {
  let botInfo: BotFullInfo | undefined;
  try {
    const parsed = JSON.parse(env.BOT_INFO) as BotFullInfo;
    if (parsed && parsed.id && parsed.username) botInfo = parsed;
  } catch {
    botInfo = undefined;
  }

  const bot = new Bot(env.BOT_TOKEN, botInfo ? { botInfo } : undefined);
  const ownerId = Number(env.OWNER_ID);

  // Keep Frontend showcase spotless: silently remove own pin bubbles + member join/leave service messages
  bot.use(async (ctx, next) => {
    const msg = ctx.message;
    if (msg && ctx.chat && ctx.chat.type !== "private") {
      const isOwnPin = Boolean(msg.pinned_message && ctx.from?.id === ctx.me.id);
      const isMemberService = Boolean(
        (msg.new_chat_members && msg.new_chat_members.length > 0) || msg.left_chat_member
      );
      if (isOwnPin || isMemberService) {
        const cfg = await getGroupConfig(env.DB);
        if (cfg.frontendChatId !== null && ctx.chat.id === cfg.frontendChatId) {
          await ctx.deleteMessage().catch(() => {});
          return;
        }
      }
    }
    await next();
  });

  // Record native Telegram reactions on Frontend/Backend tracks from both owner and Frontend guests (0 writes on non-tracks)
  bot.use(async (ctx, next) => {
    if (ctx.update.message_reaction) {
      await handleTrackReactionUpdate(ctx, env);
      return;
    }
    if (ctx.update.message_reaction_count) {
      return;
    }
    await next();
  });

  // Auto-capture custom Telegram topic icons whenever a Frontend playlist topic is created or edited
  // (runs before owner-only gate so edits by any group admin, anonymous admin, or linked channel are captured)
  bot.use(async (ctx, next) => {
    const msg = ctx.message;
    const edited = msg?.forum_topic_edited;
    const created = msg?.forum_topic_created;
    const threadId = msg?.message_thread_id;
    const rawIcon =
      edited && typeof edited.icon_custom_emoji_id === "string"
        ? edited.icon_custom_emoji_id
        : created &&
            typeof created.icon_custom_emoji_id === "string" &&
            created.icon_custom_emoji_id.trim()
          ? created.icon_custom_emoji_id
          : undefined;
    if (msg && threadId && ctx.chat && ctx.chat.type !== "private" && typeof rawIcon === "string") {
      const cfg = await getGroupConfig(env.DB);
      if (cfg.frontendChatId !== null && ctx.chat.id === cfg.frontendChatId) {
        const isSelfBot = ctx.from?.id !== undefined && ctx.from.id === ctx.me.id;
        if (!isSelfBot) {
          const trimmed = rawIcon.trim();
          let nextIcon: string | null = trimmed || null;
          if (nextIcon) {
            const resolved = await resolveOfficialTopicEmojiId(bot, env, nextIcon);
            nextIcon = resolved.id;
          }
          const updated = await setPlaylistTopicIconByThreadId(env.DB, threadId, nextIcon);
          if (updated) {
            logInfo("topic_icon_captured", { threadId, customIcon: Boolean(nextIcon) });
          }
        }
        return;
      }
    }
    await next();
  });

  // Strict owner-only gate across all updates
  bot.use(async (ctx, next) => {
    if (!Number.isSafeInteger(ownerId) || ownerId <= 0) return;
    const uid = ctx.from?.id;
    if (uid !== ownerId) return;
    await next();
  });

  bot.command("start", async (ctx) => {
    const payload = ctx.match?.trim() ?? "";
    if (ctx.chat.type !== "private") {
      if (payload) {
        await handleStartGroupBind(ctx, bot, env, payload);
      }
      return;
    }
    await renderStatusMenu(ctx, env);
  });

  bot.command("cancel", async (ctx) => {
    if (ctx.chat.type !== "private") return;
    const prompt = await consumeUiState<PromptState>(env.DB, `prompt_${env.OWNER_ID}`);
    if (prompt?.chatId && prompt?.msgId) {
      await bot.api.editMessageReplyMarkup(prompt.chatId, prompt.msgId).catch(() => {});
    }
    await ctx.reply(
      prompt ? "<i>Active prompt cancelled.</i>" : "<i>No active prompt to cancel.</i>",
      { parse_mode: "HTML" }
    );
  });

  bot.command("config", async (ctx) => {
    if (ctx.chat.type !== "private") return;
    await renderConfigMenu(ctx, env);
  });

  bot.command("settings", async (ctx) => {
    if (ctx.chat.type !== "private") return;
    await renderSettingsMenu(ctx, env);
  });

  bot.command("filters", async (ctx) => {
    if (ctx.chat.type !== "private") return;
    await renderFiltersMenu(ctx, env);
  });

  bot.command("playlists", async (ctx) => {
    if (ctx.chat.type !== "private") return;
    await renderPlaylistsMenu(ctx, env, 1);
  });

  bot.command("server", async (ctx) => {
    if (ctx.chat.type !== "private") return;
    await renderServerMenu(ctx, env);
  });

  bot.command("status", async (ctx) => {
    if (ctx.chat.type !== "private") return;
    await renderStatusMenu(ctx, env);
  });

  bot.command("find", async (ctx) => {
    await startFindCommand(ctx, bot, env, ctx.match ?? "");
  });

  bot.command("random", async (ctx) => {
    await startRandomCommand(ctx, bot, env, ctx.match ?? "");
  });

  // Audio reply in #backend for track replacement
  bot.on("message:audio", async (ctx) => {
    await handleBackendFileReply(ctx, bot, env);
  });

  // Document intake & auto-relocation to #ingest (or #backend file reply replacement)
  bot.on("message:document", async (ctx) => {
    if (await handleBackendFileReply(ctx, bot, env)) return;
    await handleDocumentUpload(ctx, bot, env);
  });

  // Text prompts (DM) & #dead-letter / #backend URL replies
  bot.on("message:text", async (ctx) => {
    if (ctx.message.text.startsWith("/")) return;

    if (ctx.chat.type !== "private") {
      await handleDeadLetterReply(ctx, env);
      return;
    }

    const prompt = await getUiState<PromptState>(env.DB, `prompt_${env.OWNER_ID}`);
    if (!prompt) return;

    if (prompt.kind === "add_filter") {
      await consumeAddFilterPrompt(ctx, bot, env, ctx.message.text, prompt);
    } else if (prompt.kind === "rename_playlist" && prompt.playlistId) {
      await consumeRenamePlaylistPrompt(
        ctx,
        bot,
        env,
        prompt.playlistId,
        prompt.returnPage ?? 1,
        ctx.message.text,
        prompt
      );
    } else if (prompt.kind === "edit_description" && prompt.playlistId) {
      await consumeEditDescriptionPrompt(
        ctx,
        bot,
        env,
        prompt.playlistId,
        prompt.returnPage ?? 1,
        ctx.message.text,
        prompt
      );
    } else if (prompt.kind === "set_topic_icon" && prompt.playlistId) {
      await consumeSetTopicIconPrompt(
        ctx,
        bot,
        env,
        prompt.playlistId,
        prompt.returnPage ?? 1,
        ctx.message.text,
        ctx.message.entities,
        prompt
      );
    } else if (prompt.kind === "add_pubkey") {
      await consumeAddPubkeyPrompt(ctx, bot, env, ctx.message.text, prompt);
    }
  });

  // Callback query router
  bot.on("callback_query:data", async (ctx) => {
    const data = ctx.callbackQuery.data;
    if (data === "noop") {
      await ackSilent(ctx);
      return;
    }
    if (data === "ui:close") {
      await ackSilent(ctx);
      await ctx.deleteMessage().catch(() => {});
      return;
    }

    const parts = data.split(":");
    const ns = parts[0];

    if (ns === "cfg") return handleConfigCallback(ctx, bot, env, parts);
    if (ns === "set") return handleSettingsCallback(ctx, env, parts);
    if (ns === "flt") return handleFiltersCallback(ctx, env, parts);
    if (ns === "pl") return handlePlaylistsCallback(ctx, bot, env, parts);
    if (ns === "srv") return handleServerCallback(ctx, env, parts);
    if (ns === "st") return handleStatusCallback(ctx, env);
    if (ns === "fn") return handleFindCallback(ctx, env, parts);
    if (ns === "rnd") return handleRandomCallback(ctx, env, parts);
    if (ns === "pk") return handlePickerCallback(ctx, env, parts);
    if (ns === "job" || ns === "cfm" || ns === "dl") {
      return handleJobAndConfirmCallback(ctx, bot, env, parts);
    }

    await ackSilent(ctx);
  });

  bot.catch((err) => {
    logError("grammy_bot_error", err.error);
  });

  return bot;
}

export async function registerBotMetadata(env: Env, webhookUrl: string): Promise<void> {
  const bot = createBot(env);
  await bot.api.setWebhook(webhookUrl, {
    secret_token: env.TG_WEBHOOK_SECRET,
    drop_pending_updates: false,
    allowed_updates: [
      "message",
      "callback_query",
      "message_reaction",
      "message_reaction_count",
    ],
  });
  await bot.api.setMyCommands(
    [
      { command: "config", description: "Link and verify Frontend & Backend groups" },
      { command: "settings", description: "Sync policies, safety fuse, and metadata" },
      { command: "filters", description: "Manage Exportify ignore filters" },
      { command: "playlists", description: "Manage topics, headers, and rebuilds" },
      { command: "server", description: "Local node controls and public keys" },
      { command: "status", description: "System, library, and D1 quota overview" },
      { command: "find", description: "Search indexed Backend tracks" },
      { command: "random", description: "Pull a reaction-weighted track" },
    ],
    { scope: { type: "all_private_chats" } }
  );
  await bot.api.setMyDefaultAdministratorRights({
    rights: {
      is_anonymous: false,
      can_manage_chat: true,
      can_delete_messages: true,
      can_manage_video_chats: false,
      can_restrict_members: false,
      can_promote_members: false,
      can_change_info: false,
      can_invite_users: false,
      can_post_stories: false,
      can_edit_stories: false,
      can_delete_stories: false,
      can_pin_messages: true,
      can_manage_topics: true,
      can_send_welcome_messages: false,
    },
    for_channels: false,
  });
}
