import { Bot, Context, InlineKeyboard } from "grammy";
import { Env } from "../../types";
import { b64ToBytes } from "../../auth/ed25519";
import {
  deleteUiState,
  getActiveNodeSession,
  getLatestNodeSession,
  getLibraryTotals,
  getSyncSettings,
  KEY_TRUST_TTL_SEC,
  listNodeKeys,
  listPendingJobs,
  nowSec,
  parsePositiveInt,
  saveUiState,
  setSetting,
} from "../../db/queries";
import type { PromptState } from "../bot";
import {
  ackSilent,
  ackToast,
  appendPaginationRow,
  esc,
  formatRelativeAge,
  formatTimestamp,
  resolveTzOffsetMinutes,
  menuHeader,
  renderOrEdit,
  truncateLabel,
} from "../ui";

const KEYS_PAGE_SIZE = 5;

function formatRemaining(expiresAt: number): string {
  const left = Math.max(0, expiresAt - nowSec());
  const d = Math.floor(left / 86400);
  const h = Math.floor((left % 86400) / 3600);
  const m = Math.floor((left % 3600) / 60);
  if (d > 0) return `${d}d ${h}h`;
  return h > 0 ? `${h}h ${m}m` : `${m}m`;
}

function formatProcessTypeLabel(jobType: string): string {
  switch (jobType) {
    case "sync":
      return "Sync";
    case "hard_rebuild":
      return "Hard Rebuild";
    case "soft_rebuild":
      return "Soft Rebuild";
    case "override":
      return "Track Override";
    default:
      return jobType;
  }
}

function extractProcessTarget(payloadJson: string): string | null {
  try {
    const parsed = JSON.parse(payloadJson) as { display_name?: unknown; title?: unknown };
    if (typeof parsed.display_name === "string" && parsed.display_name.trim()) {
      return parsed.display_name.trim();
    }
    if (typeof parsed.title === "string" && parsed.title.trim()) {
      return parsed.title.trim();
    }
  } catch {
    // Ignore malformed payload JSON
  }
  return null;
}

export async function renderServerMenu(ctx: Context, env: Env): Promise<void> {
  const [active, latest, totals, settings, pendingJobs] = await Promise.all([
    getActiveNodeSession(env.DB),
    getLatestNodeSession(env.DB),
    getLibraryTotals(env.DB),
    getSyncSettings(env.DB),
    listPendingJobs(env.DB),
  ]);

  const now = nowSec();
  const online = Boolean(
    active && active.last_heartbeat && now - active.last_heartbeat <= 45
  );
  const awaitingHb = Boolean(
    active && !active.last_heartbeat && now - active.created_at <= 90
  );
  const runningJob = pendingJobs.find(
    (j) => j.status === "running" || j.status === "leased" || j.status === "paused"
  );

  const kb = new InlineKeyboard();
  const lines: string[] = [];

  if ((online || awaitingHb) && active) {
    const modeLabel = active.mode === "watch" ? "Watch Mode" : "Drain Mode";
    const stateLabel =
      active.pending_cmd === "SHUTDOWN"
        ? `◐ Disconnecting (${modeLabel})`
        : online
          ? `● Connected (${modeLabel})`
          : `◐ Approved · Awaiting Heartbeat (${modeLabel})`;
    lines.push(...menuHeader(["Melora Server"]));
    lines.push(`<b>State</b> · <code>${stateLabel}</code>`);
    lines.push(`<b>Host</b> · <code>${esc(active.hostname)} · ${esc(active.ip_address)}</code>`);
    lines.push(
      `<b>Session</b> · <code>Expires in ${formatRemaining(active.expires_at)} · Heartbeat ${formatRelativeAge(active.last_heartbeat)}</code>`
    );
    if (runningJob) {
      const isCloud = runningJob.payload_json.includes('"executor":"worker"');
      const target = extractProcessTarget(runningJob.payload_json);
      const parts = [
        formatProcessTypeLabel(runningJob.type),
        ...(target ? [target] : []),
        ...(isCloud ? ["Cloud"] : []),
        ...(runningJob.status === "paused" ? ["Paused"] : []),
      ];
      lines.push(`<b>Active Process</b> · <code>${esc(parts.join(" · "))}</code>`);
    } else {
      lines.push("<b>Active Process</b> · <code>Idle</code>");
    }
    lines.push(
      `<b>Queue</b> · <code>${totals.pendingJobs} pending · ${totals.openDeadLetters} dead-letter</code>`
    );

    kb.text(settings.queuePaused ? "Resume Queue" : "Pause Queue", "srv:pause");
    if (runningJob) {
      kb.text("Abort Process", `srv:abort:${runningJob.id}`)
        .row()
        .text("End Session", `srv:kill:${active.session_id}`)
        .text("Clear Leases", "srv:unstick")
        .row();
    } else {
      kb.text("Clear Leases", "srv:unstick")
        .row()
        .text("End Session", `srv:kill:${active.session_id}`)
        .row();
    }
  } else {
    lines.push(
      ...menuHeader(
        ["Melora Server"],
        "<i>Open Melora Node on your device to connect.</i>"
      )
    );
    lines.push("<b>State</b> · <code>○ Offline</code>");
    lines.push(
      `<b>Last Session</b> · <code>${latest ? `${formatRelativeAge(latest.last_heartbeat ?? latest.created_at)} · ${esc(latest.hostname)}` : "Never connected"}</code>`
    );
    lines.push(
      `<b>Pending Queue</b> · <code>${totals.pendingJobs} process${totals.pendingJobs === 1 ? "" : "es"} waiting</code>`
    );
    lines.push(`<b>Dead-Letter</b> · <code>${totals.openDeadLetters} open</code>`);

    if (pendingJobs.length > 0) {
      kb.text("Pending Queue", "srv:jobs").text("Clear Queue", "srv:clearq").row();
    }
  }

  kb.text("Public Keys", "srv:keys")
    .text("Refresh", "srv:home")
    .row()
    .text("Close", "ui:close");

  await renderOrEdit(ctx, lines.join("\n"), kb);
}

async function renderKeysMenu(ctx: Context, env: Env, page = 1): Promise<void> {
  const keys = await listNodeKeys(env.DB);
  const totalPages = Math.max(1, Math.ceil(keys.length / KEYS_PAGE_SIZE));
  const safePage = Math.min(Math.max(1, page), totalPages);
  const slice = keys.slice((safePage - 1) * KEYS_PAGE_SIZE, safePage * KEYS_PAGE_SIZE);

  const lines = menuHeader(
    ["Melora Server", "Public Keys"],
    `<code>${keys.length} active key${keys.length === 1 ? "" : "s"}</code> · <i>Authorized for Melora Node sessions</i>`
  );
  const kb = new InlineKeyboard();

  if (slice.length === 0) {
    lines.push(
      "<i>No keys registered. Run</i> <code>melora-node init</code> <i>to generate one.</i>"
    );
  } else {
    const now = nowSec();
    slice.forEach((k, idx) => {
      const trustText =
        k.trusted_until && k.trusted_until > now
          ? `Trusted (${formatRemaining(k.trusted_until)} left)`
          : "Approval required";
      lines.push(`● <b>${esc(k.label)}</b> · <i>${trustText}</i>`);
      lines.push(
        `<code>${esc(k.key_id)}</code> · <i>Added ${formatTimestamp(k.created_at, resolveTzOffsetMinutes(env.TZ_OFFSET_MINUTES))}</i>`
      );
      if (idx < slice.length - 1) lines.push("");
      kb.text(truncateLabel(`Revoke ${k.label}`, 48), `srv:rk:${k.key_id}:${safePage}`).row();
    });
  }

  appendPaginationRow(kb, safePage, totalPages, "srv:kp");
  kb.text("Register Key", "srv:addk").text("Back", "srv:home");
  await renderOrEdit(ctx, lines.join("\n"), kb);
}

export async function handleServerCallback(
  ctx: Context,
  env: Env,
  parts: string[]
): Promise<void> {
  const action = parts[1];

  if (action === "home") {
    await deleteUiState(env.DB, `prompt_${env.OWNER_ID}`);
    await ackSilent(ctx);
    await renderServerMenu(ctx, env);
    return;
  }

  if (action === "pause") {
    const s = await getSyncSettings(env.DB);
    const next = !s.queuePaused;
    await setSetting(env.DB, "queue_paused", next ? "1" : "0");
    const active = await getActiveNodeSession(env.DB);
    if (active) {
      await env.DB.prepare(
        "UPDATE node_sessions SET pending_cmd = ? WHERE session_id = ? AND (pending_cmd IS NULL OR pending_cmd NOT IN ('ABORT_JOB','SHUTDOWN'))"
      )
        .bind(next ? "PAUSE" : "RESUME", active.session_id)
        .run();
    }
    await ackToast(ctx, next ? "Queue paused" : "Queue resumed");
    await renderServerMenu(ctx, env);
    return;
  }

  if (action === "abort") {
    const jobId = parsePositiveInt(parts[2]);
    if (!jobId) {
      await ackToast(ctx, "Invalid process");
      return;
    }
    const active = await getActiveNodeSession(env.DB);
    await env.DB.batch([
      env.DB.prepare("UPDATE jobs SET status = 'aborted', updated_at = ? WHERE id = ?").bind(
        nowSec(),
        jobId
      ),
      ...(active
        ? [
            env.DB.prepare(
              "UPDATE node_sessions SET pending_cmd = 'ABORT_JOB' WHERE session_id = ?"
            ).bind(active.session_id),
          ]
        : []),
    ]);
    await ackToast(ctx, "Abort signal sent");
    await renderServerMenu(ctx, env);
    return;
  }

  if (action === "kill") {
    const sid = parts[2];
    if (!sid) {
      await ackToast(ctx, "Invalid session");
      return;
    }
    const now = nowSec();
    await env.DB.prepare(
      "UPDATE node_sessions SET pending_cmd = 'SHUTDOWN', expires_at = MIN(expires_at, ?) WHERE session_id = ? AND status = 'approved'"
    )
      .bind(now + 60, sid)
      .run();
    await ackToast(ctx, "Shutdown signal sent");
    await renderServerMenu(ctx, env);
    return;
  }

  if (action === "unstick") {
    const now = nowSec();
    await env.DB.prepare(
      "UPDATE jobs SET status = 'queued', lease_expires = NULL, updated_at = ? WHERE status IN ('leased','running','paused') AND (lease_expires IS NULL OR lease_expires < ?)"
    )
      .bind(now, now)
      .run();
    await ackToast(ctx, "Stuck leases cleared");
    await renderServerMenu(ctx, env);
    return;
  }

  if (action === "jobs") {
    const jobs = await listPendingJobs(env.DB);
    const lines = menuHeader(["Melora Server", "Pending Queue"]);
    jobs.slice(0, 10).forEach((j, idx) => {
      const target = extractProcessTarget(j.payload_json);
      const label = formatProcessTypeLabel(j.type);
      lines.push(
        `${idx + 1}. <b>${esc(label)}</b>${target ? ` · <code>${esc(target)}</code>` : ""} · <i>${esc(j.status)}</i>`
      );
    });
    if (jobs.length === 0) lines.push("<i>Queue is empty.</i>");
    const kb = new InlineKeyboard().text("Back", "srv:home");
    await ackSilent(ctx);
    await renderOrEdit(ctx, lines.join("\n"), kb);
    return;
  }

  if (action === "clearq") {
    await env.DB.prepare(
      "UPDATE jobs SET status = 'cancelled', updated_at = ? WHERE status IN ('queued','waiting_confirm')"
    )
      .bind(nowSec())
      .run();
    await ackToast(ctx, "Pending queue cleared");
    await renderServerMenu(ctx, env);
    return;
  }

  if (action === "keys") {
    await ackSilent(ctx);
    await renderKeysMenu(ctx, env, 1);
    return;
  }

  if (action === "kp") {
    const page = parsePositiveInt(parts[2]) ?? 1;
    await ackSilent(ctx);
    await renderKeysMenu(ctx, env, page);
    return;
  }

  if (action === "addk") {
    await saveUiState(
      env.DB,
      `prompt_${env.OWNER_ID}`,
      "prompt",
      {
        kind: "add_pubkey",
        chatId: ctx.chat?.id,
        msgId: ctx.callbackQuery?.message?.message_id,
      } satisfies PromptState,
      600
    );
    await ackSilent(ctx);
    const html = [
      ...menuHeader(
        ["Melora Server", "Register Key"],
        "<i>Paste the line printed by</i> <code>melora-node init</code> <i>(or</i> <code>/cancel</code><i>):</i>",
        false
      ),
      "<code>key_id base64_32byte_pubkey [label]</code>",
    ].join("\n");
    const kb = new InlineKeyboard().text("Cancel", "srv:keys");
    await renderOrEdit(ctx, html, kb);
    return;
  }

  if (action === "rk") {
    const kid = parts[2];
    const returnPage = parsePositiveInt(parts[3]) ?? 1;
    const keys = await listNodeKeys(env.DB);
    const target = kid ? keys.find((k) => k.key_id === kid) : undefined;
    if (!target) {
      await ackToast(ctx, "Key not found");
      await renderKeysMenu(ctx, env, returnPage);
      return;
    }
    await ackSilent(ctx);
    const html = menuHeader(
      ["Melora Server", "Revoke Key"],
      `<i>Revoking</i> <b>${esc(target.label)}</b> (<code>${esc(target.key_id)}</code>) <i>immediately ends any active session using it.</i>`,
      false
    ).join("\n");
    const kb = new InlineKeyboard()
      .text("Confirm Revoke", `srv:rkc:${target.key_id}`)
      .text("Cancel", `srv:kp:${returnPage}`);
    await renderOrEdit(ctx, html, kb);
    return;
  }

  if (action === "rkc") {
    const kid = parts[2];
    if (!kid) {
      await ackToast(ctx, "Invalid key ID");
      return;
    }
    const now = nowSec();
    await env.DB.batch([
      env.DB.prepare("UPDATE node_keys SET revoked_at = ? WHERE key_id = ?").bind(now, kid),
      env.DB.prepare(
        "UPDATE node_sessions SET status = 'revoked', pending_cmd = 'SHUTDOWN' WHERE key_id = ? AND status IN ('pending','approved')"
      ).bind(kid),
    ]);
    await ackToast(ctx, "Key revoked");
    await renderKeysMenu(ctx, env, 1);
    return;
  }

  // 1-tap session approval / denial from DM card
  if (action === "app" || action === "den") {
    const sid = parts[2];
    if (!sid) {
      await ackToast(ctx, "Invalid session");
      return;
    }
    const newStatus = action === "app" ? "approved" : "denied";
    const row = await env.DB.prepare(
      "UPDATE node_sessions SET status = ? WHERE session_id = ? AND status = 'pending' RETURNING key_id, hostname, ip_address, mode, expires_at"
    )
      .bind(newStatus, sid)
      .first<{
        key_id: string;
        hostname: string;
        ip_address: string;
        mode: string;
        expires_at: number;
      }>();

    if (!row) {
      await ackToast(ctx, "Request already resolved");
      return;
    }
    const now = nowSec();
    if (row.expires_at <= now && newStatus === "approved") {
      await env.DB.prepare("UPDATE node_sessions SET status = 'revoked' WHERE session_id = ?")
        .bind(sid)
        .run();
      await ackToast(ctx, "Login request expired");
      return;
    }

    if (newStatus === "approved") {
      await env.DB.prepare(
        "UPDATE node_keys SET trusted_until = ? WHERE key_id = ? AND revoked_at IS NULL"
      )
        .bind(now + KEY_TRUST_TTL_SEC, row.key_id)
        .run();
    } else {
      await env.DB.prepare("UPDATE node_keys SET trusted_until = NULL WHERE key_id = ?")
        .bind(row.key_id)
        .run();
    }

    await ackToast(ctx, newStatus === "approved" ? "Session approved (7d trust)" : "Session denied");

    const html = [
      ...menuHeader(
        ["Melora Server", `Session ${newStatus === "approved" ? "Approved" : "Denied"}`],
        undefined,
        false
      ),
      `<b>Host</b> · <code>${esc(row.hostname)}</code> · <code>${esc(row.ip_address)}</code>`,
      `<b>Mode</b> · <code>${row.mode === "watch" ? "Watch" : "Drain & Exit"}</code>`,
      newStatus === "approved"
        ? "<i>RAM-only credentials unlocked. Monitor anytime via /server.</i>"
        : "<i>Connection rejected.</i>",
    ].join("\n");
    await renderOrEdit(ctx, html, new InlineKeyboard());
  }
}

export async function consumeAddPubkeyPrompt(
  ctx: Context,
  bot: Bot,
  env: Env,
  rawText: string,
  prompt?: PromptState
): Promise<void> {
  await deleteUiState(env.DB, `prompt_${env.OWNER_ID}`);
  if (prompt?.chatId && prompt?.msgId) {
    await bot.api.editMessageReplyMarkup(prompt.chatId, prompt.msgId).catch(() => {});
  }
  const tokens = rawText.trim().split(/\s+/);
  const keyId = tokens[0] ?? "";
  const pubB64 = tokens[1] ?? "";
  const label = tokens.slice(2).join(" ") || "laptop";

  let validBytes = false;
  try {
    validBytes = b64ToBytes(pubB64).length === 32;
  } catch {
    validBytes = false;
  }

  if (!/^[a-zA-Z0-9_:-]{4,32}$/.test(keyId) || !validBytes) {
    await ctx.reply(
      "<b>Invalid Key Format</b>\n<i>Expected</i> <code>key_id base64_32byte_pubkey [label]</code>.",
      { parse_mode: "HTML" }
    );
    return;
  }

  await env.DB.prepare(
    "INSERT INTO node_keys (key_id, public_key_b64, label, created_at, revoked_at) VALUES (?, ?, ?, ?, NULL) ON CONFLICT(key_id) DO UPDATE SET public_key_b64 = excluded.public_key_b64, label = excluded.label, revoked_at = NULL"
  )
    .bind(keyId, pubB64, label.slice(0, 32), nowSec())
    .run();

  await renderKeysMenu(ctx, env);
}
