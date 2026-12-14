#!/usr/bin/env node
/**
 * Local Telegram Bot long-polling bridge for `wrangler dev`.
 * Polls `getUpdates` from Telegram and forwards raw updates to
 * http://127.0.0.1:8787/telegram/webhook with X-Telegram-Bot-Api-Secret-Token.
 *
 * Dev-only helper — never deployed to Cloudflare Workers.
 */

import fs from "node:fs";
import path from "node:path";

function loadDevVars(filePath) {
  const vars = {};
  if (!fs.existsSync(filePath)) return vars;
  for (const rawLine of fs.readFileSync(filePath, "utf8").split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    const eq = line.indexOf("=");
    if (eq <= 0) continue;
    const key = line.slice(0, eq).trim();
    let val = line.slice(eq + 1).trim();
    if ((val.startsWith('"') && val.endsWith('"')) || (val.startsWith("'") && val.endsWith("'"))) {
      val = val.slice(1, -1);
    }
    vars[key] = val;
  }
  return vars;
}

const devVars = loadDevVars(path.resolve(process.cwd(), ".dev.vars"));
const BOT_TOKEN = process.env.BOT_TOKEN || devVars.BOT_TOKEN;
const TG_WEBHOOK_SECRET = process.env.TG_WEBHOOK_SECRET || devVars.TG_WEBHOOK_SECRET;
const WORKER_URL = (process.env.WORKER_LOCAL_URL || "http://127.0.0.1:8787").replace(/\/+$/, "");

if (!BOT_TOKEN || !TG_WEBHOOK_SECRET) {
  console.error(
    "[dev:poll] Missing BOT_TOKEN or TG_WEBHOOK_SECRET. Create worker/.dev.vars from .dev.vars.example first."
  );
  process.exit(1);
}

const tgBase = `https://api.telegram.org/bot${BOT_TOKEN}`;

async function tgCall(method, body = {}) {
  const res = await fetch(`${tgBase}/${method}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(35_000),
  });
  const data = await res.json();
  if (!data.ok) {
    throw new Error(`Telegram ${method} failed (${data.error_code}): ${data.description}`);
  }
  return data.result;
}

let running = true;
process.on("SIGINT", () => {
  console.log("\n[dev:poll] Stopping local Telegram polling bridge...");
  running = false;
});

async function main() {
  const me = await tgCall("getMe");
  await tgCall("deleteWebhook", { drop_pending_updates: false });
  await tgCall("setMyCommands", {
    commands: [
      { command: "config", description: "Link and verify Frontend & Backend groups" },
      { command: "settings", description: "Sync policies, safety fuse, and guards" },
      { command: "filters", description: "Manage Exportify ignore filters" },
      { command: "playlists", description: "Manage topics, sizes, and rebuilds" },
      { command: "server", description: "Local node controls and public keys" },
      { command: "status", description: "System and library overview" },
      { command: "find", description: "Search indexed Backend tracks" },
      { command: "random", description: "Pull a reaction-weighted track" },
    ],
    scope: { type: "all_private_chats" },
  });
  await tgCall("setMyDefaultAdministratorRights", {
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

  console.log(`[dev:poll] Bot @${me.username} (id=${me.id}) ready.`);
  console.log(`[dev:poll] Forwarding Telegram updates -> ${WORKER_URL}/telegram/webhook`);
  console.log(`[dev:poll] Tip: cache BOT_INFO in wrangler.jsonc: ${JSON.stringify(me)}`);

  let offset = 0;
  while (running) {
    try {
      const updates = await tgCall("getUpdates", {
        offset,
        timeout: 25,
        allowed_updates: ["message", "callback_query", "message_reaction", "message_reaction_count"],
      });
      for (const upd of updates) {
        const res = await fetch(`${WORKER_URL}/telegram/webhook`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Telegram-Bot-Api-Secret-Token": TG_WEBHOOK_SECRET,
          },
          body: JSON.stringify(upd),
          signal: AbortSignal.timeout(15_000),
        });
        console.log(`[dev:poll] update=${upd.update_id} -> HTTP ${res.status}`);
        offset = upd.update_id + 1;
      }
    } catch (err) {
      if (!running) break;
      console.warn(`[dev:poll] ${err instanceof Error ? err.message : String(err)}`);
      await new Promise((r) => setTimeout(r, 2000));
    }
  }
}

main().catch((err) => {
  console.error("[dev:poll] Fatal error:", err);
  process.exit(1);
});
