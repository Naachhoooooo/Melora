import {
  WorkflowEntrypoint,
  type WorkflowEvent,
  type WorkflowStep,
} from "cloudflare:workers";
import { InlineKeyboard } from "grammy";
import type { Env } from "../types";
import { getControlSettings, nowSec } from "../db/queries";
import { extractD1Meta, recordD1Usage } from "../db/quota";
import { ensureSchemaReady } from "../db/schema_guard";
import { createBot } from "../bot/bot";
import {
  createAndPinHeaderCard,
  renderPlaylistHeaderHtml,
  upsertFrontendLobbyCard,
} from "../bot/headers";
import { isPermanentTopicIconError, resolvePlaylistTopicStyle } from "../bot/topics";
import {
  esc,
  renderProgressBar,
  renderStageChecklist,
  resolveSyncCardTargets,
  type StageStep,
} from "../bot/ui";
import { logInfo, logWarn } from "../utils/log";

export interface SoftRebuildParams {
  jobId: number;
  playlistSlug: string;
  displayName: string;
  ingestMsgId: number | null;
  mode?: "inplace" | "rotate";
}

interface ManifestTrack {
  position: number;
  spotify_uri: string;
  frontend_msg_id: number;
  posted_at: number;
  backend_file_id: string;
  file_size_bytes: number;
  duration_ms: number;
  match_source: string;
}

interface PublishedTrackRow {
  position: number;
  spotify_uri: string;
  frontend_msg_id: number;
  bundle_index: number;
  posted_at: number;
}

interface WorkflowStepLike {
  do<T>(name: string, callback: () => Promise<T>): Promise<T>;
  do<T>(name: string, config: Record<string, unknown>, callback: () => Promise<T>): Promise<T>;
  sleep(name: string, duration: string | number): Promise<void>;
}

const LEASE_REFRESH_SEC = 300;
const BATCH_SIZE = 20; // Two 10-track sendMediaGroup calls per 64s Telegram rate window
const DELETE_WINDOW_SEC = 47 * 3600; // 1h safety buffer below Telegram's hard 48h bot delete cutoff

const ROTATION_STEPS: readonly StageStep[] = [
  { key: "creating_topic", label: "New Topic Creation" },
  { key: "rotating_topic", label: "Topic Rotation" },
  { key: "deleting_old_topic", label: "Old Topic Deletion" },
];

const INPLACE_STEPS: readonly StageStep[] = [
  { key: "clearing_messages", label: "Clearing Existing Messages" },
  { key: "republishing", label: "Republishing Tracks" },
  { key: "updating_header", label: "Updating Pinned Header" },
];

function fmtElapsed(sec: number): string {
  const s = Math.max(1, Math.round(sec));
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return m > 0 ? `${m}m ${String(rem).padStart(2, "0")}s` : `${rem}s`;
}

async function editRebuildCards(
  bot: ReturnType<typeof createBot>,
  payloadJson: string | null,
  backendChatId: number | null,
  ingestMsgId: number | null,
  html: string,
  replyMarkup?: InlineKeyboard
): Promise<void> {
  const targets = resolveSyncCardTargets(payloadJson, backendChatId, ingestMsgId);
  if (targets.length === 0) return;
  await Promise.all(
    targets.map((t) =>
      bot.api
        .editMessageText(t.chatId, t.msgId, html, {
          parse_mode: "HTML",
          ...(replyMarkup ? { reply_markup: replyMarkup } : {}),
        })
        .catch(() => {})
    )
  );
}

function renderSoftRebuildCardHtml(opts: {
  displayName: string;
  inPlace: boolean;
  activeStageKey: string;
  stageLabel: string;
  done: number;
  total: number;
  etaLabel: string;
}): string {
  const steps = opts.inPlace ? INPLACE_STEPS : ROTATION_STEPS;
  return [
    "<b>Cloud Soft Rebuild</b>",
    `<b>Playlist</b> · <code>${esc(opts.displayName)}</code>`,
    ...renderStageChecklist(steps, opts.activeStageKey),
    "",
    `<b>Stage</b> · <code>${esc(opts.stageLabel)}</code>`,
    `<code>${renderProgressBar(opts.done, opts.total)}</code> · <code>${opts.done} / ${opts.total}</code>`,
    `<b>ETA</b> · <code>${esc(opts.etaLabel)}</code>`,
  ].join("\n");
}

async function deleteMessagesBatched(
  bot: ReturnType<typeof createBot>,
  chatId: number,
  msgIds: number[]
): Promise<{ ok: true } | { ok: false; cutoffHit: boolean }> {
  const unique = [...new Set(msgIds.filter((id) => Number.isSafeInteger(id) && id > 0))];
  for (let i = 0; i < unique.length; i += 100) {
    const chunk = unique.slice(i, i + 100);
    try {
      await bot.api.deleteMessages(chatId, chunk);
    } catch (err: unknown) {
      const low = String(err).toLowerCase();
      if (low.includes("message to delete not found")) continue;
      if (low.includes("can't be deleted") || low.includes("message_id_invalid")) {
        return { ok: false, cutoffHit: true };
      }
      throw err;
    }
  }
  return { ok: true };
}

async function createPlaylistTopic(
  bot: ReturnType<typeof createBot>,
  feChatId: number,
  displayName: string,
  iconCustomEmojiId: string | null
): Promise<{ threadId: number; iconApplied: boolean; iconFallbackNote: string | null }> {
  const topicName = displayName.slice(0, 128);
  const style = resolvePlaylistTopicStyle(displayName, false);
  const customId = iconCustomEmojiId?.trim() || null;
  if (customId) {
    try {
      const created = await bot.api.createForumTopic(feChatId, topicName, {
        icon_color: style.iconColor,
        icon_custom_emoji_id: customId,
      });
      return {
        threadId: created.message_thread_id,
        iconApplied: true,
        iconFallbackNote: null,
      };
    } catch (err: unknown) {
      if (!isPermanentTopicIconError(err)) {
        throw err;
      }
      logWarn("cloud_soft_rebuild_custom_icon_fallback", {
        error: String(err).slice(0, 140),
      });
      const created = await bot.api.createForumTopic(feChatId, topicName, {
        icon_color: style.iconColor,
      });
      try {
        await bot.api.editForumTopic(feChatId, created.message_thread_id, {
          icon_custom_emoji_id: customId,
        });
        return {
          threadId: created.message_thread_id,
          iconApplied: true,
          iconFallbackNote: null,
        };
      } catch {
        return {
          threadId: created.message_thread_id,
          iconApplied: false,
          iconFallbackNote:
            "Previous custom emoji was rejected by Telegram Bot API; created with mood color (pick an official icon via /playlists -> Set Icon).",
        };
      }
    }
  }
  const created = await bot.api.createForumTopic(feChatId, topicName, {
    icon_color: style.iconColor,
  });
  return {
    threadId: created.message_thread_id,
    iconApplied: false,
    iconFallbackNote: null,
  };
}

async function sendMediaBundle(
  bot: ReturnType<typeof createBot>,
  chatId: number,
  threadId: number,
  fileIds: string[]
): Promise<number[]> {
  if (fileIds.length === 0) return [];
  if (fileIds.length === 1) {
    const msg = await bot.api.sendAudio(chatId, fileIds[0]!, {
      message_thread_id: threadId,
      caption: "",
      disable_notification: true,
    });
    return [msg.message_id];
  }
  const media = fileIds.slice(0, 10).map((fid) => ({
    type: "audio" as const,
    media: fid,
    caption: "",
  }));
  const msgs = await bot.api.sendMediaGroup(chatId, media, {
    message_thread_id: threadId,
    disable_notification: true,
  });
  return msgs.map((m) => m.message_id);
}

async function isJobAborted(db: D1Database, jobId: number): Promise<boolean> {
  const row = await db
    .prepare("SELECT status FROM jobs WHERE id = ?")
    .bind(jobId)
    .first<{ status: string }>();
  return !row || row.status === "aborted" || row.status === "cancelled";
}

export async function runSoftRebuildWorkflow(
  env: Env,
  params: SoftRebuildParams,
  step: WorkflowStepLike
): Promise<{ status: string; synced: number; threadId: number | null }> {
  const startedAt = nowSec();
  const slug = params.playlistSlug.trim().toLowerCase();

  // Step 1: Load authoritative playlist manifest + cached backend_file_ids from D1
  const manifest = await step.do("load-manifest", async () => {
    await ensureSchemaReady(env.DB);
    const [{ groups, settings }, plRow, tracksRes, jobRow] = await Promise.all([
      getControlSettings(env.DB),
      env.DB.prepare(
        "SELECT id, slug, display_name, description, frontend_thread_id, header_msg_id, icon_custom_emoji_id, last_csv_sha256 FROM playlists WHERE slug = ?"
      )
        .bind(slug)
        .first<{
          id: number;
          slug: string;
          display_name: string;
          description: string | null;
          frontend_thread_id: number | null;
          header_msg_id: number | null;
          icon_custom_emoji_id: string | null;
          last_csv_sha256: string | null;
        }>(),
      env.DB.prepare(
        `SELECT pt.position, pt.spotify_uri, pt.frontend_msg_id, pt.posted_at, t.backend_file_id, t.file_size_bytes, t.duration_ms, t.match_source
         FROM playlist_tracks pt
         JOIN tracks t ON t.spotify_uri = pt.spotify_uri
         WHERE pt.playlist_slug = ?
         ORDER BY pt.position ASC`
      )
        .bind(slug)
        .all<ManifestTrack>(),
      env.DB.prepare("SELECT ingest_msg_id, payload_json FROM jobs WHERE id = ?")
        .bind(params.jobId)
        .first<{ ingest_msg_id: number | null; payload_json: string | null }>(),
    ]);

    await env.DB.prepare(
      "UPDATE jobs SET status = 'running', lease_expires = ?, updated_at = ? WHERE id = ? AND status NOT IN ('aborted','cancelled')"
    )
      .bind(nowSec() + LEASE_REFRESH_SEC, nowSec(), params.jobId)
      .run();

    return {
      frontendChatId: groups.frontendChatId,
      backendChatId: groups.backendChatId,
      topicOpsLogs: groups.topicOpsLogs,
      changelogOutput: settings.changelogOutput,
      oldThreadId: plRow?.frontend_thread_id ?? null,
      oldHeaderMsgId: plRow?.header_msg_id ?? null,
      iconCustomEmojiId: plRow?.icon_custom_emoji_id ?? null,
      displayName: plRow?.display_name ?? params.displayName,
      description: plRow?.description ?? null,
      csvSha256: plRow?.last_csv_sha256 ?? null,
      tracks: tracksRes.results ?? [],
      ingestMsgId: jobRow?.ingest_msg_id ?? params.ingestMsgId,
      payloadJson: jobRow?.payload_json ?? null,
    };
  });

  if (!manifest.frontendChatId || manifest.tracks.length === 0) {
    await step.do("finalize-empty", async () => {
      await env.DB.prepare(
        "UPDATE jobs SET status = 'failed', lease_expires = NULL, updated_at = ? WHERE id = ?"
      )
        .bind(nowSec(), params.jobId)
        .run();
    });
    return { status: "failed", synced: 0, threadId: null };
  }

  const feChatId = manifest.frontendChatId;
  const totalTracks = manifest.tracks.length;
  const totalBatches = Math.ceil(totalTracks / BATCH_SIZE);
  const abortKb = new InlineKeyboard().text("Abort Run", `job:abort:${params.jobId}`);

  // Step 2: Respect Telegram's 47h delete window — rebuild in place when eligible, otherwise rotate
  // into a fresh topic with final displayName, mood color, and preserved icon_custom_emoji_id.
  const topicSetup = await step.do(
    "create-syncing-topic",
    { retries: { limit: 3, delay: "5 seconds", backoff: "exponential" } },
    async () => {
      const bot = createBot(env);
      const totalBytes = manifest.tracks.reduce((sum, t) => sum + (t.file_size_bytes || 0), 0);
      const totalDurationMs = manifest.tracks.reduce((sum, t) => sum + (t.duration_ms || 0), 0);
      const losslessCount = manifest.tracks.filter(
        (t) =>
          ["local", "lossless", "mirror", "account", "override"].includes(t.match_source) &&
          t.duration_ms > 0 &&
          (t.file_size_bytes * 8.0) / t.duration_ms >= 450.0
      ).length;
      const syncingHeaderHtml = renderPlaylistHeaderHtml({
        slug,
        displayName: manifest.displayName,
        description: manifest.description,
        status: "active",
        trackCount: totalTracks,
        losslessCount,
        totalDurationMs,
        totalSizeBytes: totalBytes,
        lastSyncedAt: null,
        syncing: true,
      });

      let payloadMode: "inplace" | "rotate" | undefined;
      if (manifest.payloadJson) {
        try {
          const parsed = JSON.parse(manifest.payloadJson) as { rotation_mode?: unknown };
          if (parsed.rotation_mode === "rotate") payloadMode = "rotate";
          else if (parsed.rotation_mode === "inplace") payloadMode = "inplace";
        } catch {
          // ignore malformed payload JSON
        }
      }
      const requestedMode = params.mode ?? payloadMode ?? "inplace";

      const now = nowSec();
      const existingMsgIds = manifest.tracks
        .map((t) => t.frontend_msg_id)
        .filter((id) => Number.isSafeInteger(id) && id > 0);
      const allWithinDeleteWindow =
        requestedMode !== "rotate" &&
        manifest.oldThreadId !== null &&
        existingMsgIds.length > 0 &&
        manifest.tracks.every((t) => t.posted_at > 0 && now - t.posted_at < DELETE_WINDOW_SEC);

      const estMinutes = Math.max(1, Math.ceil((Math.max(1, totalBatches - 1) * 64) / 60));

      if (allWithinDeleteWindow && manifest.oldThreadId !== null) {
        await editRebuildCards(
          bot,
          manifest.payloadJson,
          manifest.backendChatId,
          manifest.ingestMsgId,
          renderSoftRebuildCardHtml({
            displayName: manifest.displayName,
            inPlace: true,
            activeStageKey: "clearing_messages",
            stageLabel: "Clearing Existing Messages",
            done: 0,
            total: totalTracks,
            etaLabel: `~${estMinutes}m`,
          }),
          abortKb
        );

        const delRes = await deleteMessagesBatched(bot, feChatId, existingMsgIds);
        if (delRes.ok) {
          let headerMsgId = manifest.oldHeaderMsgId;
          if (headerMsgId) {
            try {
              await bot.api.editMessageText(feChatId, headerMsgId, syncingHeaderHtml, {
                parse_mode: "HTML",
                link_preview_options: { is_disabled: true },
              });
            } catch (err: unknown) {
              const low = String(err).toLowerCase();
              if (low.includes("message to edit not found") || low.includes("message_id_invalid")) {
                headerMsgId = await createAndPinHeaderCard(
                  bot,
                  feChatId,
                  manifest.oldThreadId,
                  syncingHeaderHtml
                );
              }
            }
          } else {
            headerMsgId = await createAndPinHeaderCard(
              bot,
              feChatId,
              manifest.oldThreadId,
              syncingHeaderHtml
            );
          }
          return {
            threadId: manifest.oldThreadId,
            headerMsgId,
            inPlace: true,
            iconApplied: Boolean(manifest.iconCustomEmojiId),
            iconFallbackNote: null as string | null,
          };
        }
        logWarn("cloud_soft_rebuild_inplace_cutoff_fallback", {
          jobId: params.jobId,
          slug,
        });
      }

      await editRebuildCards(
        bot,
        manifest.payloadJson,
        manifest.backendChatId,
        manifest.ingestMsgId,
        renderSoftRebuildCardHtml({
          displayName: manifest.displayName,
          inPlace: false,
          activeStageKey: "creating_topic",
          stageLabel: "New Topic Creation",
          done: 0,
          total: totalTracks,
          etaLabel: `~${estMinutes}m`,
        }),
        abortKb
      );

      const created = await createPlaylistTopic(
        bot,
        feChatId,
        manifest.displayName,
        manifest.iconCustomEmojiId
      );
      const headerMsgId = await createAndPinHeaderCard(
        bot,
        feChatId,
        created.threadId,
        syncingHeaderHtml
      );
      return {
        threadId: created.threadId,
        headerMsgId,
        inPlace: false,
        iconApplied: created.iconApplied,
        iconFallbackNote: created.iconFallbackNote,
      };
    }
  );
  const newThreadId = topicSetup.threadId;
  const headerMsgId = topicSetup.headerMsgId;
  const inPlace = topicSetup.inPlace;
  const iconApplied = topicSetup.iconApplied;
  const iconFallbackNote = topicSetup.iconFallbackNote;

  // Step 3: Publish in 20-track bursts with durable 64s sleeps
  const publishedRows: PublishedTrackRow[] = [];

  try {
    for (let batchIdx = 0; batchIdx < totalBatches; batchIdx++) {
      const start = batchIdx * BATCH_SIZE;
      const batchTracks = manifest.tracks.slice(start, start + BATCH_SIZE);

      const batchResult = await step.do(
        `publish-batch-${batchIdx}`,
        { retries: { limit: 4, delay: "15 seconds", backoff: "exponential" } },
        async () => {
          if (await isJobAborted(env.DB, params.jobId)) {
            return { aborted: true as const, rows: [] as PublishedTrackRow[] };
          }

          const bot = createBot(env);
          const rows: PublishedTrackRow[] = [];
          for (let offset = 0; offset < batchTracks.length; offset += 10) {
            const sub = batchTracks.slice(offset, offset + 10);
            const msgIds = await sendMediaBundle(
              bot,
              feChatId,
              newThreadId,
              sub.map((t) => t.backend_file_id)
            );
            const postedAt = nowSec();
            for (let k = 0; k < sub.length; k++) {
              const pos = start + offset + k;
              rows.push({
                position: pos,
                spotify_uri: sub[k]!.spotify_uri,
                frontend_msg_id: msgIds[k]!,
                bundle_index: Math.floor(pos / 10),
                posted_at: postedAt,
              });
            }
          }

          const doneCount = start + batchTracks.length;
          const now = nowSec();
          await env.DB.prepare(
            "UPDATE jobs SET lease_expires = ?, updated_at = ? WHERE id = ? AND status = 'running'"
          )
            .bind(now + LEASE_REFRESH_SEC, now, params.jobId)
            .run();

          const remBatches = totalBatches - (batchIdx + 1);
          const etaLabel =
            remBatches > 0 ? `~${Math.max(1, Math.ceil((remBatches * 64) / 60))}m` : "Finalizing...";
          await editRebuildCards(
            bot,
            manifest.payloadJson,
            manifest.backendChatId,
            manifest.ingestMsgId,
            renderSoftRebuildCardHtml({
              displayName: manifest.displayName,
              inPlace,
              activeStageKey: inPlace ? "republishing" : "rotating_topic",
              stageLabel: inPlace ? "Republishing Tracks" : "Topic Rotation",
              done: doneCount,
              total: totalTracks,
              etaLabel,
            }),
            abortKb
          );

          return { aborted: false as const, rows };
        }
      );

      if (batchResult.aborted) {
        await step.do("cleanup-aborted", async () => {
          const bot = createBot(env);
          if (!inPlace) {
            await bot.api.deleteForumTopic(feChatId, newThreadId).catch(() => {});
          }
          await env.DB.prepare(
            "UPDATE jobs SET status = 'aborted', lease_expires = NULL, updated_at = ? WHERE id = ?"
          )
            .bind(nowSec(), params.jobId)
            .run();
          const abortHtml = inPlace
            ? "<b>Cloud Soft Rebuild · Aborted</b>\n<i>Existing topic kept intact; run Soft Rebuild again to finish republishing.</i>"
            : "<b>Cloud Soft Rebuild · Aborted</b>\n<i>Temporary replacement topic cleaned up.</i>";
          await editRebuildCards(
            bot,
            manifest.payloadJson,
            manifest.backendChatId,
            manifest.ingestMsgId,
            abortHtml
          );
        });
        return {
          status: "aborted",
          synced: publishedRows.length,
          threadId: inPlace ? newThreadId : null,
        };
      }

      publishedRows.push(...batchResult.rows);

      if (batchIdx < totalBatches - 1) {
        await step.sleep(`rate-limit-${batchIdx}`, "64 seconds");
      }
    }
  } catch (err) {
    await step.do("cleanup-failed", async () => {
      const bot = createBot(env);
      if (!inPlace) {
        await bot.api.deleteForumTopic(feChatId, newThreadId).catch(() => {});
      }
      await env.DB.prepare(
        "UPDATE jobs SET status = 'failed', lease_expires = NULL, updated_at = ? WHERE id = ?"
      )
        .bind(nowSec(), params.jobId)
        .run();
      const failHtml = `<b>Cloud Soft Rebuild · Failed</b>\n<code>${esc(String(err).slice(0, 180))}</code>`;
      await editRebuildCards(
        bot,
        manifest.payloadJson,
        manifest.backendChatId,
        manifest.ingestMsgId,
        failHtml
      );
    });
    throw err;
  }

  // Step 4: Crash-safe D1 atomic commit BEFORE deleting the old topic
  const totalBytes = manifest.tracks.reduce((sum, t) => sum + (t.file_size_bytes || 0), 0);
  await step.do("commit-d1", async () => {
    const now = nowSec();
    const headStmts: D1PreparedStatement[] = [
      env.DB.prepare(
        "UPDATE playlists SET frontend_thread_id = NULL WHERE frontend_thread_id = ? AND slug != ?"
      ).bind(newThreadId, slug),
      env.DB.prepare(
        "UPDATE playlists SET frontend_thread_id = ?, header_msg_id = ?, status = 'active', track_count = ?, total_size_bytes = ?, last_synced_at = ? WHERE slug = ?"
      ).bind(newThreadId, headerMsgId, publishedRows.length, totalBytes, now, slug),
      env.DB.prepare("DELETE FROM playlist_tracks WHERE playlist_slug = ?").bind(slug),
    ];

    const ROWS_PER_INSERT = 16;
    const trackStmts: D1PreparedStatement[] = [];
    for (let i = 0; i < publishedRows.length; i += ROWS_PER_INSERT) {
      const chunk = publishedRows.slice(i, i + ROWS_PER_INSERT);
      const placeholders = chunk.map(() => "(?, ?, ?, ?, ?, ?)").join(",");
      const args: (string | number)[] = [];
      for (const r of chunk) {
        args.push(slug, r.position, r.spotify_uri, r.frontend_msg_id, r.bundle_index, r.posted_at);
      }
      trackStmts.push(
        env.DB.prepare(
          `INSERT OR REPLACE INTO playlist_tracks (playlist_slug, position, spotify_uri, frontend_msg_id, bundle_index, posted_at) VALUES ${placeholders}`
        ).bind(...args)
      );
    }

    const leaseStmt = env.DB.prepare(
      "UPDATE jobs SET lease_expires = ?, updated_at = ? WHERE id = ? AND status = 'running'"
    ).bind(now + LEASE_REFRESH_SEC, now, params.jobId);

    const allStmts = [...headStmts, ...trackStmts, leaseStmt];
    let deltaReads = 0;
    let deltaWrites = 0;
    let dbSize = 0;
    const absorb = (res: D1Result<unknown> | D1Result<unknown>[]) => {
      const m = extractD1Meta(res);
      deltaReads += m.rowsRead;
      deltaWrites += m.rowsWritten;
      if (m.dbSizeBytes > dbSize) dbSize = m.dbSizeBytes;
    };
    if (allStmts.length <= 200) {
      absorb(await env.DB.batch(allStmts));
    } else {
      absorb(await env.DB.batch(headStmts));
      for (let i = 0; i < trackStmts.length; i += 200) {
        absorb(await env.DB.batch(trackStmts.slice(i, i + 200)));
      }
      absorb(await leaseStmt.run());
    }
    await recordD1Usage(
      env.DB,
      { rowsRead: deltaReads, rowsWritten: deltaWrites, dbSizeBytes: dbSize },
      { force: deltaWrites > 0 }
    );
  });

  // Step 5: Dedicated retryable old topic deletion (handles 429 rate-limit backoff after final publish burst)
  let deleteResult: { attempted: boolean; deleted: boolean; warning: string | null } = {
    attempted: false,
    deleted: false,
    warning: null,
  };
  if (
    !inPlace &&
    manifest.oldThreadId !== null &&
    manifest.oldThreadId !== newThreadId &&
    manifest.oldThreadId !== 1
  ) {
    const oldThreadId = manifest.oldThreadId;
    deleteResult = await step.do(
      "delete-old-topic",
      { retries: { limit: 4, delay: "15 seconds", backoff: "exponential" } },
      async () => {
        const bot = createBot(env);
        await editRebuildCards(
          bot,
          manifest.payloadJson,
          manifest.backendChatId,
          manifest.ingestMsgId,
          renderSoftRebuildCardHtml({
            displayName: manifest.displayName,
            inPlace: false,
            activeStageKey: "deleting_old_topic",
            stageLabel: "Old Topic Deletion",
            done: publishedRows.length,
            total: totalTracks,
            etaLabel: "Removing old topic...",
          })
        );

        try {
          await bot.api.deleteForumTopic(feChatId, oldThreadId);
          return { attempted: true, deleted: true, warning: null };
        } catch (err: unknown) {
          const msg = String(err);
          const low = msg.toLowerCase();
          if (
            low.includes("topic_id_invalid") ||
            low.includes("message thread not found") ||
            low.includes("topic_deleted")
          ) {
            return { attempted: true, deleted: true, warning: null };
          }
          if (
            low.includes("chat_admin_required") ||
            low.includes("not enough rights") ||
            low.includes("can't delete") ||
            low.includes("forbidden")
          ) {
            logWarn("cloud_soft_rebuild_delete_old_permission_denied", {
              jobId: params.jobId,
              oldThreadId,
              error: msg.slice(0, 140),
            });
            return {
              attempted: true,
              deleted: false,
              warning:
                "Old topic could not be deleted (verify Melora has Manage Topics and Delete Messages admin rights in Frontend).",
            };
          }
          // Rate limit (429) or transient Telegram error — rethrow so Workflow retries with backoff
          logWarn("cloud_soft_rebuild_delete_old_retry", {
            jobId: params.jobId,
            oldThreadId,
            error: msg.slice(0, 140),
          });
          throw err;
        }
      }
    );
  }

  // Step 6: Update pinned header, mark job done, update final card, and write Ops Log
  await step.do("finalize-and-notify", async () => {
    const now = nowSec();
    const bot = createBot(env);

    if (inPlace) {
      await editRebuildCards(
        bot,
        manifest.payloadJson,
        manifest.backendChatId,
        manifest.ingestMsgId,
        renderSoftRebuildCardHtml({
          displayName: manifest.displayName,
          inPlace: true,
          activeStageKey: "updating_header",
          stageLabel: "Updating Pinned Header",
          done: publishedRows.length,
          total: totalTracks,
          etaLabel: "Finalizing...",
        })
      );
    }

    if (headerMsgId) {
      const totalDurationMs = manifest.tracks.reduce((sum, t) => sum + (t.duration_ms || 0), 0);
      const losslessCount = manifest.tracks.filter(
        (t) =>
          ["local", "lossless", "mirror", "account", "override"].includes(t.match_source) &&
          t.duration_ms > 0 &&
          (t.file_size_bytes * 8.0) / t.duration_ms >= 450.0
      ).length;
      const finalHeaderHtml = renderPlaylistHeaderHtml({
        slug,
        displayName: manifest.displayName,
        description: manifest.description,
        status: "active",
        trackCount: publishedRows.length,
        losslessCount,
        totalDurationMs,
        totalSizeBytes: totalBytes,
        lastSyncedAt: now,
        syncing: false,
      });
      await bot.api
        .editMessageText(feChatId, headerMsgId, finalHeaderHtml, {
          parse_mode: "HTML",
          link_preview_options: { is_disabled: true },
        })
        .catch(() => {});
    }

    await env.DB.prepare(
      "UPDATE jobs SET status = 'done', lease_expires = NULL, updated_at = ? WHERE id = ?"
    )
      .bind(now, params.jobId)
      .run();

    const elapsed = fmtElapsed(now - startedAt);
    const modeNote = inPlace
      ? "In-place · topic & icon preserved"
      : deleteResult.attempted && !deleteResult.deleted
        ? "Topic rotated · old topic requires manual cleanup"
        : "Topic rotated · old topic removed";

    const completeLines = [
      "<b>Cloud Soft Rebuild · Complete</b>",
      `<b>Playlist</b> · <code>${esc(manifest.displayName)}</code>`,
      ...renderStageChecklist(inPlace ? INPLACE_STEPS : ROTATION_STEPS, null, { allDone: true }),
      "",
      `<b>Duration</b> · <code>${esc(elapsed)}</code> · <code>${publishedRows.length} tracks</code>`,
      `<b>Result</b> · <i>${esc(modeNote)}</i>`,
    ];
    if (iconFallbackNote) {
      completeLines.push(`<b>Icon Note</b> · <i>${esc(iconFallbackNote)}</i>`);
    }
    if (deleteResult.warning) {
      completeLines.push(`<b>Warning</b> · <i>${esc(deleteResult.warning)}</i>`);
    }

    await editRebuildCards(
      bot,
      manifest.payloadJson,
      manifest.backendChatId,
      manifest.ingestMsgId,
      completeLines.join("\n")
    );

    await upsertFrontendLobbyCard(bot, env, { allowCreate: false }).catch(() => {});

    if (manifest.changelogOutput !== "silent") {
      const topicLine = inPlace
        ? `#${newThreadId} preserved`
        : deleteResult.attempted && !deleteResult.deleted
          ? `Rotated to #${newThreadId} · Old topic #${manifest.oldThreadId} requires manual cleanup`
          : manifest.oldThreadId && manifest.oldThreadId !== newThreadId
            ? `Rotated to #${newThreadId} · Old topic #${manifest.oldThreadId} deleted`
            : `Created #${newThreadId}`;
      const iconLine = inPlace
        ? manifest.iconCustomEmojiId
          ? "Custom emoji preserved"
          : "Default mood color"
        : iconApplied
          ? "Custom emoji preserved"
          : iconFallbackNote
            ? "Fallback to mood color"
            : "Playlist mood color";
      const headerLine = headerMsgId ? "Pinned card updated" : "Skipped";

      const logLines = [
        "<b>Melora › Ops Log · Cloud Soft Rebuild</b>",
        `<code>● Complete · Time Taken ${esc(elapsed)}</code>`,
        "",
        `<b>Playlist</b> · <code>${esc(manifest.displayName)}</code>`,
        `<b>Mode</b> · <code>${inPlace ? "In-Place Refresh (<47h window)" : "Topic Rotation"}</code>`,
        `<b>Tracks</b> · <code>${publishedRows.length} / ${totalTracks} republished${inPlace ? "" : " in order"}</code>`,
        `<b>Topic</b> · <code>${esc(topicLine)}</code>`,
        `<b>Icon</b> · <code>${esc(iconLine)}</code>`,
        `<b>Header</b> · <code>${esc(headerLine)}</code>`,
      ];
      if (iconFallbackNote) {
        logLines.push(`<b>Icon Note</b> · <i>${esc(iconFallbackNote)}</i>`);
      }
      if (deleteResult.warning) {
        logLines.push(`<b>Warning</b> · <i>${esc(deleteResult.warning)}</i>`);
      }
      if (manifest.backendChatId && manifest.topicOpsLogs) {
        await bot.api
          .sendMessage(manifest.backendChatId, logLines.join("\n"), {
            message_thread_id: manifest.topicOpsLogs,
            parse_mode: "HTML",
          })
          .catch(() => {});
      }
    }

    logInfo("cloud_soft_rebuild_complete", {
      jobId: params.jobId,
      slug,
      tracks: publishedRows.length,
      newThreadId,
      inPlace,
      oldTopicDeleted: deleteResult.deleted,
    });
  });

  return { status: "done", synced: publishedRows.length, threadId: newThreadId };
}

export class SoftRebuildWorkflow extends WorkflowEntrypoint<Env, SoftRebuildParams> {
  async run(event: WorkflowEvent<SoftRebuildParams>, step: WorkflowStep): Promise<void> {
    await runSoftRebuildWorkflow(this.env, event.payload, step as unknown as WorkflowStepLike);
  }
}
