import { Bot, Context, InlineKeyboard } from "grammy";
import type { ReactionType } from "grammy/types";
import { Env, PlaylistRow } from "../../types";
import { getGroupConfig, listPlaylists, nowSec } from "../../db/queries";
import { ackSilent, ackToast, esc, menuHeader, renderOrEdit, truncateLabel } from "../ui";
import { formatFindAudioCaption } from "./find";

// Native Telegram message_reaction emoji sets used strictly for reaction signal scoring (never rendered in UI buttons)
const HIGH_BOOST_EMOJIS = new Set(["🔥", "❤️", "❤", "❤️‍🔥", "⚡", "🤩", "💯", "🏆"]);
const NEGATIVE_EMOJIS = new Set(["👎", "🤮", "💩"]);

export interface RandomCandidate {
  spotify_uri: string;
  title: string;
  artists: string;
  album: string | null;
  isrc: string | null;
  yt_video_id: string | null;
  backend_file_id: string;
  file_size_bytes: number;
  score: number;
  ownerDownvoted: boolean;
  emojiCounts: Map<string, number>;
}

/** Weight per native Telegram reaction: high-boost (+2), standard positive (+1), negative (-3). */
export function scoreReactionEmoji(emoji: string, isOwner: boolean): number {
  const mult = isOwner ? 2 : 1;
  if (NEGATIVE_EMOJIS.has(emoji)) return -3 * mult;
  if (HIGH_BOOST_EMOJIS.has(emoji)) return 2 * mult;
  return 1 * mult;
}

function extractStandardEmojis(list: ReactionType[] | undefined): Set<string> {
  const out = new Set<string>();
  if (!Array.isArray(list)) return out;
  for (const item of list) {
    if (item && item.type === "emoji" && typeof item.emoji === "string" && item.emoji.trim()) {
      out.add(item.emoji.trim());
    }
  }
  return out;
}

/**
 * Record per-user native Telegram reactions from Frontend or Backend audio messages,
 * keyed by permanent `spotify_uri` so signals survive Topic Rotations & Soft Rebuilds.
 * Non-track messages (Lobby card, Release Cards, Ops Logs) return cleanly with 0 D1 writes.
 */
export async function handleTrackReactionUpdate(ctx: Context, env: Env): Promise<boolean> {
  const mr = ctx.update.message_reaction;
  if (!mr || !mr.chat) return false;

  const cfg = await getGroupConfig(env.DB);
  const chatId = mr.chat.id;
  const isFrontend = cfg.frontendChatId !== null && chatId === cfg.frontendChatId;
  const isBackend = cfg.backendChatId !== null && chatId === cfg.backendChatId;
  if (!isFrontend && !isBackend) return false;

  const actorId = mr.user?.id ?? mr.actor_chat?.id;
  if (typeof actorId !== "number" || !Number.isSafeInteger(actorId)) return false;

  const msgId = mr.message_id;
  const trackHit = isFrontend
    ? await env.DB.prepare(
        "SELECT spotify_uri FROM playlist_tracks WHERE frontend_msg_id = ? LIMIT 1"
      )
        .bind(msgId)
        .first<{ spotify_uri: string }>()
    : await env.DB.prepare("SELECT spotify_uri FROM tracks WHERE backend_msg_id = ? LIMIT 1")
        .bind(msgId)
        .first<{ spotify_uri: string }>();

  if (!trackHit?.spotify_uri) return false;

  const oldSet = extractStandardEmojis(mr.old_reaction);
  const newSet = extractStandardEmojis(mr.new_reaction);
  const added = [...newSet].filter((e) => !oldSet.has(e));
  const removed = [...oldSet].filter((e) => !newSet.has(e));
  if (added.length === 0 && removed.length === 0) return true;

  const ownerId = Number(env.OWNER_ID);
  const isOwner = Number.isSafeInteger(ownerId) && actorId === ownerId ? 1 : 0;
  const ts = nowSec();

  const stmts: D1PreparedStatement[] = [];
  for (const emoji of added) {
    stmts.push(
      env.DB.prepare(
        `INSERT INTO track_reactions (spotify_uri, user_id, emoji, is_owner, updated_at)
         VALUES (?, ?, ?, ?, ?)
         ON CONFLICT(spotify_uri, user_id, emoji) DO UPDATE SET
           is_owner = excluded.is_owner,
           updated_at = excluded.updated_at`
      ).bind(trackHit.spotify_uri, actorId, emoji, isOwner, ts)
    );
  }
  for (const emoji of removed) {
    stmts.push(
      env.DB.prepare(
        "DELETE FROM track_reactions WHERE spotify_uri = ? AND user_id = ? AND emoji = ?"
      ).bind(trackHit.spotify_uri, actorId, emoji)
    );
  }

  if (stmts.length > 0) {
    await env.DB.batch(stmts);
  }
  return true;
}

/** Plain-text reaction summary for captions (emoji-free UI output). */
export function formatReactionSignals(
  emojiCounts: Map<string, number>,
  score?: number
): string | null {
  let positiveTotal = 0;
  for (const [emoji, count] of emojiCounts.entries()) {
    if (count > 0 && !NEGATIVE_EMOJIS.has(emoji)) {
      positiveTotal += count;
    }
  }
  if (positiveTotal === 0) return null;
  const countLabel = `${positiveTotal} positive reaction${positiveTotal === 1 ? "" : "s"}`;
  if (typeof score === "number" && score > 0) {
    return `${countLabel} · score +${score}`;
  }
  return countLabel;
}

function trackShortId(spotifyUri: string): string {
  const raw = spotifyUri.startsWith("spotify:track:")
    ? spotifyUri.slice("spotify:track:".length)
    : spotifyUri;
  return raw.slice(0, 8);
}

/**
 * Cryptographically unbiased weighted random picker avoiding immediate back-to-back repeats
 * whenever the candidate pool has 2+ eligible tracks.
 */
export function pickWeightedCandidate(
  candidates: RandomCandidate[],
  mode: "top" | "playlist",
  excludePrefix?: string,
  randFloat: () => number = () => {
    const buf = new Uint32Array(1);
    crypto.getRandomValues(buf);
    return buf[0]! / 4_294_967_296;
  }
): RandomCandidate | null {
  const eligible = candidates.filter((c) => {
    if (c.ownerDownvoted) return false;
    if (mode === "top") return c.score > 0;
    return true;
  });
  if (eligible.length === 0) return null;

  let pool = eligible;
  if (excludePrefix && eligible.length > 1) {
    const filtered = eligible.filter((c) => trackShortId(c.spotify_uri) !== excludePrefix);
    if (filtered.length > 0) pool = filtered;
  }

  const weights = pool.map((c) =>
    mode === "top" ? Math.max(1, c.score) : 1 + Math.max(0, c.score)
  );
  const totalWeight = weights.reduce((a, b) => a + b, 0);
  if (totalWeight <= 0) return pool[0]!;

  let cursor = randFloat() * totalWeight;
  for (let i = 0; i < pool.length; i++) {
    cursor -= weights[i]!;
    if (cursor < 0) return pool[i]!;
  }
  return pool[pool.length - 1]!;
}

async function aggregateSignalsByUri(
  db: D1Database,
  playlistSlug?: string
): Promise<
  Map<string, { score: number; ownerDownvoted: boolean; emojiCounts: Map<string, number> }>
> {
  const rows = playlistSlug
    ? (
        await db
          .prepare(
            `SELECT r.spotify_uri, r.emoji, r.is_owner
             FROM track_reactions r
             JOIN playlist_tracks pt ON pt.spotify_uri = r.spotify_uri
             WHERE pt.playlist_slug = ?`
          )
          .bind(playlistSlug.toLowerCase())
          .all<{ spotify_uri: string; emoji: string; is_owner: number }>()
      ).results
    : (
        await db
          .prepare("SELECT spotify_uri, emoji, is_owner FROM track_reactions")
          .all<{ spotify_uri: string; emoji: string; is_owner: number }>()
      ).results;

  const map = new Map<
    string,
    { score: number; ownerDownvoted: boolean; emojiCounts: Map<string, number> }
  >();
  for (const r of rows) {
    let agg = map.get(r.spotify_uri);
    if (!agg) {
      agg = { score: 0, ownerDownvoted: false, emojiCounts: new Map<string, number>() };
      map.set(r.spotify_uri, agg);
    }
    const isOwner = r.is_owner === 1;
    if (isOwner && NEGATIVE_EMOJIS.has(r.emoji)) {
      agg.ownerDownvoted = true;
    }
    agg.score += scoreReactionEmoji(r.emoji, isOwner);
    agg.emojiCounts.set(r.emoji, (agg.emojiCounts.get(r.emoji) ?? 0) + 1);
  }
  return map;
}

async function loadTopCandidates(db: D1Database): Promise<RandomCandidate[]> {
  const sigMap = await aggregateSignalsByUri(db);
  const positiveUris = [...sigMap.entries()]
    .filter(([, s]) => !s.ownerDownvoted && s.score > 0)
    .map(([uri]) => uri);
  if (positiveUris.length === 0) return [];

  const rows = (
    await db
      .prepare(
        `SELECT DISTINCT t.spotify_uri, t.title, t.artists, t.album, t.isrc, t.yt_video_id, t.backend_file_id, t.file_size_bytes
         FROM tracks t
         JOIN track_reactions r ON r.spotify_uri = t.spotify_uri`
      )
      .all<{
        spotify_uri: string;
        title: string;
        artists: string;
        album: string | null;
        isrc: string | null;
        yt_video_id: string | null;
        backend_file_id: string;
        file_size_bytes: number;
      }>()
  ).results;

  return rows.map((t) => {
    const sig = sigMap.get(t.spotify_uri);
    return {
      ...t,
      score: sig?.score ?? 0,
      ownerDownvoted: sig?.ownerDownvoted ?? false,
      emojiCounts: sig?.emojiCounts ?? new Map(),
    };
  });
}

async function loadPlaylistCandidates(
  db: D1Database,
  playlistSlug: string
): Promise<RandomCandidate[]> {
  const norm = playlistSlug.toLowerCase();
  const [tracksRes, sigMap] = await Promise.all([
    db
      .prepare(
        `SELECT t.spotify_uri, t.title, t.artists, t.album, t.isrc, t.yt_video_id, t.backend_file_id, t.file_size_bytes
         FROM playlist_tracks pt
         JOIN tracks t ON t.spotify_uri = pt.spotify_uri
         WHERE pt.playlist_slug = ?`
      )
      .bind(norm)
      .all<{
        spotify_uri: string;
        title: string;
        artists: string;
        album: string | null;
        isrc: string | null;
        yt_video_id: string | null;
        backend_file_id: string;
        file_size_bytes: number;
      }>(),
    aggregateSignalsByUri(db, norm),
  ]);

  return tracksRes.results.map((t) => {
    const sig = sigMap.get(t.spotify_uri);
    return {
      ...t,
      score: sig?.score ?? 0,
      ownerDownvoted: sig?.ownerDownvoted ?? false,
      emojiCounts: sig?.emojiCounts ?? new Map(),
    };
  });
}

function matchPlaylistByQuery(playlists: PlaylistRow[], rawQuery: string): PlaylistRow | null {
  const q = rawQuery.trim().toLowerCase();
  if (!q) return null;
  const qNoCsv = q.replace(/\.csv$/i, "");

  for (const p of playlists) {
    const slugStem = p.slug.toLowerCase().replace(/\.csv$/i, "");
    if (
      p.slug.toLowerCase() === q ||
      slugStem === qNoCsv ||
      p.display_name.toLowerCase() === q
    ) {
      return p;
    }
  }
  const prefixHits = playlists.filter(
    (p) =>
      p.display_name.toLowerCase().startsWith(q) || p.slug.toLowerCase().startsWith(qNoCsv)
  );
  if (prefixHits.length === 1) return prefixHits[0]!;
  const subHits = playlists.filter(
    (p) => p.display_name.toLowerCase().includes(q) || p.slug.toLowerCase().includes(qNoCsv)
  );
  if (subHits.length === 1) return subHits[0]!;
  return null;
}

async function renderRandomMenu(
  ctx: Context,
  env: Env,
  note?: string
): Promise<void> {
  const playlists = (await listPlaylists(env.DB)).filter((p) => p.track_count > 0);
  const subtitle = note
    ? `<i>${esc(note)}</i>`
    : "<i>Pick Top Rated or a playlist to pull a reaction-weighted track.</i>";
  const html = menuHeader(["Melora Random"], subtitle, false).join("\n");

  const kb = new InlineKeyboard().text("Top Rated", "rnd:t").row();
  playlists.slice(0, 12).forEach((p, idx) => {
    kb.text(truncateLabel(p.display_name, 26), `rnd:p:${p.id}`);
    if (idx % 2 === 1 || idx === Math.min(playlists.length, 12) - 1) {
      kb.row();
    }
  });
  kb.text("Close", "ui:close");
  await renderOrEdit(ctx, html, kb);
}

async function sendRandomTrack(
  ctx: Context,
  picked: RandomCandidate,
  opts: { mode: "top" } | { mode: "playlist"; playlist: PlaylistRow }
): Promise<void> {
  let caption = formatFindAudioCaption(picked);
  const sigLine = formatReactionSignals(picked.emojiCounts, picked.score);
  if (sigLine) {
    caption += `\n<b>Signals</b> · <code>${esc(sigLine)}</code>`;
  }

  const lastId = trackShortId(picked.spotify_uri);
  const kb = new InlineKeyboard();
  if (opts.mode === "top") {
    kb.text("Roll Top", `rnd:t:${lastId}`).text("Playlists", "rnd:m");
  } else {
    kb.text(
      truncateLabel(`Roll ${opts.playlist.display_name}`, 28),
      `rnd:p:${opts.playlist.id}:${lastId}`
    ).text("Top Rated", "rnd:t");
  }

  await ctx.replyWithAudio(picked.backend_file_id, {
    caption,
    parse_mode: "HTML",
    reply_markup: kb,
  });
}

export async function startRandomCommand(
  ctx: Context,
  bot: Bot,
  env: Env,
  rawArg: string
): Promise<void> {
  if (ctx.chat?.type !== "private") {
    const cfg = await getGroupConfig(env.DB);
    if (cfg.backendChatId === null || ctx.chat?.id !== cfg.backendChatId) {
      if (cfg.frontendChatId !== null && ctx.chat?.id === cfg.frontendChatId) {
        await ctx.deleteMessage().catch(() => {});
        await bot.api
          .sendMessage(
            Number(env.OWNER_ID),
            "<i>Use /random in DM or Backend to keep Frontend showcase topics clean.</i>",
            { parse_mode: "HTML" }
          )
          .catch(() => {});
      }
      return;
    }
  }

  const arg = rawArg.trim();
  if (!arg) {
    await renderRandomMenu(ctx, env);
    return;
  }

  if (arg.toLowerCase() === "top") {
    const candidates = await loadTopCandidates(env.DB);
    const picked = pickWeightedCandidate(candidates, "top");
    if (!picked) {
      await renderRandomMenu(
        ctx,
        env,
        "No tracks have positive reactions yet. React on tracks in Frontend or Backend first, or pick a playlist below."
      );
      return;
    }
    await sendRandomTrack(ctx, picked, { mode: "top" });
    return;
  }

  const playlists = await listPlaylists(env.DB);
  const matched = matchPlaylistByQuery(playlists, arg);
  if (!matched) {
    await renderRandomMenu(
      ctx,
      env,
      `No playlist matched "${arg.slice(0, 40)}". Choose a playlist below:`
    );
    return;
  }

  const candidates = await loadPlaylistCandidates(env.DB, matched.slug);
  const picked = pickWeightedCandidate(candidates, "playlist");
  if (!picked) {
    await ctx.reply(
      `<i>No playable tracks found in</i> <b>${esc(matched.display_name)}</b>.`,
      { parse_mode: "HTML" }
    );
    return;
  }
  await sendRandomTrack(ctx, picked, { mode: "playlist", playlist: matched });
}

export async function handleRandomCallback(
  ctx: Context,
  env: Env,
  parts: string[]
): Promise<void> {
  const action = parts[1];

  if (action === "m") {
    await ackSilent(ctx);
    await renderRandomMenu(ctx, env);
    return;
  }

  if (action === "t") {
    const excludePrefix = parts[2] || undefined;
    const candidates = await loadTopCandidates(env.DB);
    const picked = pickWeightedCandidate(candidates, "top", excludePrefix);
    if (!picked) {
      await ackToast(ctx, "No reacted tracks yet");
      return;
    }
    await sendRandomTrack(ctx, picked, { mode: "top" });
    await ackToast(ctx, "Top pick sent");
    return;
  }

  if (action === "p") {
    const plId = Number(parts[2]);
    const excludePrefix = parts[3] || undefined;
    if (!Number.isInteger(plId) || plId <= 0) {
      await ackToast(ctx, "Playlist unavailable");
      return;
    }
    const playlist = await env.DB.prepare("SELECT * FROM playlists WHERE id = ?")
      .bind(plId)
      .first<PlaylistRow>();
    if (!playlist) {
      await ackToast(ctx, "Playlist not found");
      return;
    }
    const candidates = await loadPlaylistCandidates(env.DB, playlist.slug);
    const picked = pickWeightedCandidate(candidates, "playlist", excludePrefix);
    if (!picked) {
      await ackToast(ctx, "No eligible tracks");
      return;
    }
    await sendRandomTrack(ctx, picked, { mode: "playlist", playlist });
    await ackToast(ctx, `${truncateLabel(playlist.display_name, 22)} sent`);
  }
}
