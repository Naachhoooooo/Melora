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
import { resolvePlaylistTopicStyle } from "../bot/topics";
import { esc, renderProgressBar, resolveSyncCardTargets } from "../bot/ui";
import { logInfo, logWarn } from "../utils/log";

export interface SoftRebuildParams {
  jobId: number;
  playlistSlug: string;
  displayName: string;
  ingestMsgId: number | null;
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
const BATCH_SIZE = 20; // Two 10-track sendMediaGroup bundles per 64s window
const DELETE_WINDOW_SEC = 47 * 3600; // 1h safety buffer below Telegram's hard 48h bot delete cutoff

function fmtElapsed(sec: number): string {
  const s = Math.max(1, Math.round(sec));
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return m > 0 ? `${m}m ${String(rem).padStart(2, "0")}s` : `${rem}s`;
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
): Promise<number> {
  const topicName = displayName.slice(0, 128);
  const style = resolvePlaylistTopicStyle(displayName, false);
  const customId = iconCustomEmojiId?.trim() || null;
  if (customId) {
    try {
      const created = await bot.api.createForumTopic(feChatId, topicName, {
        icon_color: style.iconColor,
        icon_custom_emoji_id: customId,
      });
      return created.message_thread_id;
    } catch (err: unknown) {
      logWarn("cloud_soft_rebuild_custom_icon_fallback", {
        error: String(err).slice(0, 140),
      });
    }
  }
  const created = await bot.api.createForumTopic(feChatId, topicName, {
    icon_color: style.iconColor,
  });
  return created.message_thread_id;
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
          t.match_source === "local" &&
          t.duration_ms > 0 &&
          (t.file_size_bytes * 8.0) / t.duration_ms >= 450.0
      ).length;
      const syncingHeaderHtml = renderPlaylistHeaderHtml({
        slug,
        displayName: manifest.displayName,
        description: manifest.description,
        status: "active",
        trackCount: manifest.tracks.length,
        losslessCount,
        totalDurationMs,
        totalSizeBytes: totalBytes,
        lastSyncedAt: null,
        syncing: true,
      });

      const now = nowSec();
      const existingMsgIds = manifest.tracks
        .map((t) => t.frontend_msg_id)
        .filter((id) => Number.isSafeInteger(id) && id > 0);
      const allWithinDeleteWindow =
        manifest.oldThreadId !== null &&
        existingMsgIds.length > 0 &&
        manifest.tracks.every((t) => t.posted_at > 0 && now - t.posted_at < DELETE_WINDOW_SEC);

      if (allWithinDeleteWindow && manifest.oldThreadId !== null) {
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
          return { threadId: manifest.oldThreadId, headerMsgId, inPlace: true };
        }
        logWarn("cloud_soft_rebuild_inplace_cutoff_fallback", {
          jobId: params.jobId,
          slug,
        });
      }

      const newTid = await createPlaylistTopic(
        bot,
        feChatId,
        manifest.displayName,
        manifest.iconCustomEmojiId
      );
      const headerMsgId = await createAndPinHeaderCard(bot, feChatId, newTid, syncingHeaderHtml);
      return { threadId: newTid, headerMsgId, inPlace: false };
    }
  );
  const newThreadId = topicSetup.threadId;
  const headerMsgId = topicSetup.headerMsgId;
  const inPlace = topicSetup.inPlace;

  // Step 3: Publish in 20-track bursts (two 10-track sendMediaGroup calls) with durable 64s sleeps
  const publishedRows: PublishedTrackRow[] = [];
  const totalTracks = manifest.tracks.length;
  const totalBatches = Math.ceil(totalTracks / BATCH_SIZE);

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

          const targets = resolveSyncCardTargets(
            manifest.payloadJson,
            manifest.backendChatId,
            manifest.ingestMsgId
          );
          if (targets.length > 0) {
            const remBatches = totalBatches - (batchIdx + 1);
            const etaLabel =
              remBatches > 0 ? `~${Math.max(1, Math.ceil((remBatches * 64) / 60))}m` : "Finalizing...";
            const cardHtml = [
              `<b>Cloud Soft Rebuild · Job #${params.jobId}</b>`,
              `<b>Playlist</b> · <code>${esc(manifest.displayName)}</code>`,
              `<b>Stage</b> · <code>${inPlace ? "In-Place Rebuild (keeping topic & icon)" : "Topic Rotation (10-track bundles)"}</code>`,
              `<code>${renderProgressBar(doneCount, totalTracks)}</code> · <code>${doneCount} / ${totalTracks}</code>`,
              `<b>ETA</b> · <code>${esc(etaLabel)}</code>`,
            ].join("\n");
            const kb = new InlineKeyboard().text("Abort Run", `job:abort:${params.jobId}`);
            await Promise.all(
              targets.map((t) =>
                bot.api
                  .editMessageText(t.chatId, t.msgId, cardHtml, {
                    parse_mode: "HTML",
                    reply_markup: kb,
                  })
                  .catch(() => {})
              )
            );
          }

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
          const targets = resolveSyncCardTargets(
            manifest.payloadJson,
            manifest.backendChatId,
            manifest.ingestMsgId
          );
          const abortHtml = inPlace
            ? `<b>Cloud Soft Rebuild Aborted · Job #${params.jobId}</b>\n<i>Existing topic kept intact; run Soft Rebuild again to finish republishing.</i>`
            : `<b>Cloud Soft Rebuild Aborted · Job #${params.jobId}</b>\n<i>Temporary replacement topic cleaned up.</i>`;
          await Promise.all(
            targets.map((t) =>
              bot.api
                .editMessageText(t.chatId, t.msgId, abortHtml, { parse_mode: "HTML" })
                .catch(() => {})
            )
          );
        });
        return { status: "aborted", synced: publishedRows.length, threadId: inPlace ? newThreadId : null };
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
      const targets = resolveSyncCardTargets(
        manifest.payloadJson,
        manifest.backendChatId,
        manifest.ingestMsgId
      );
      const failHtml = `<b>Cloud Soft Rebuild Failed · Job #${params.jobId}</b>\n<code>${esc(String(err).slice(0, 180))}</code>`;
      await Promise.all(
        targets.map((t) =>
          bot.api
            .editMessageText(t.chatId, t.msgId, failHtml, { parse_mode: "HTML" })
            .catch(() => {})
        )
      );
    });
    throw err;
  }

  // Step 4: Crash-safe D1 atomic commit BEFORE deleting old topic, then swap & notify
  await step.do("commit-and-swap", async () => {
    const now = nowSec();
    const totalBytes = manifest.tracks.reduce((sum, t) => sum + (t.file_size_bytes || 0), 0);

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

    const doneJobStmt = env.DB.prepare(
      "UPDATE jobs SET status = 'done', lease_expires = NULL, updated_at = ? WHERE id = ?"
    ).bind(now, params.jobId);

    const allStmts = [...headStmts, ...trackStmts, doneJobStmt];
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
      absorb(await doneJobStmt.run());
    }
    await recordD1Usage(
      env.DB,
      { rowsRead: deltaReads, rowsWritten: deltaWrites, dbSizeBytes: dbSize },
      { force: deltaWrites > 0 }
    );

    const bot = createBot(env);
    if (!inPlace && manifest.oldThreadId && manifest.oldThreadId !== newThreadId) {
      await bot.api.deleteForumTopic(feChatId, manifest.oldThreadId).catch((e: unknown) => {
        logWarn("cloud_soft_rebuild_delete_old_failed", { error: String(e).slice(0, 140) });
      });
    }

    if (headerMsgId) {
      const totalDurationMs = manifest.tracks.reduce((sum, t) => sum + (t.duration_ms || 0), 0);
      const losslessCount = manifest.tracks.filter(
        (t) =>
          t.match_source === "local" &&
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

    const elapsed = fmtElapsed(now - startedAt);
    const targets = resolveSyncCardTargets(
      manifest.payloadJson,
      manifest.backendChatId,
      manifest.ingestMsgId
    );
    const modeNote = inPlace ? "In-place · topic & icon preserved" : "Topic rotated · zero re-downloads";
    const completeCard = [
      `<b>Cloud Soft Rebuild Complete · Job #${params.jobId}</b>`,
      `<code>${esc(elapsed)}</code> · <code>${publishedRows.length}</code> tracks · <i>${modeNote}</i>`,
    ].join("\n");
    await Promise.all(
      targets.map((t) =>
        bot.api.editMessageText(t.chatId, t.msgId, completeCard, { parse_mode: "HTML" }).catch(() => {})
      )
    );

    await upsertFrontendLobbyCard(bot, env, { allowCreate: false }).catch(() => {});

    if (manifest.changelogOutput !== "silent") {
      const logHtml = [
        `<b>Melora › Ops Log · Job #${params.jobId}</b>`,
        `<code>● Complete · Cloud Soft Rebuild · ${esc(elapsed)}</code>`,
        "",
        `<b>${esc(manifest.displayName)}</b> · <code>${publishedRows.length} tracks</code> <i>(${inPlace ? "rebuilt in place" : "topic rotated in exact CSV order"})</i>`,
      ].join("\n");
      if (manifest.backendChatId && manifest.topicOpsLogs) {
        await bot.api
          .sendMessage(manifest.backendChatId, logHtml, {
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
    });
  });

  return { status: "done", synced: publishedRows.length, threadId: newThreadId };
}

export class SoftRebuildWorkflow extends WorkflowEntrypoint<Env, SoftRebuildParams> {
  async run(event: WorkflowEvent<SoftRebuildParams>, step: WorkflowStep): Promise<void> {
    await runSoftRebuildWorkflow(this.env, event.payload, step as unknown as WorkflowStepLike);
  }
}
