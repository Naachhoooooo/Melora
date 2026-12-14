import { Bot, Context, InlineKeyboard } from "grammy";
import { Env } from "../../types";
import { getGroupConfig, searchTracks } from "../../db/queries";
import {
  ackSilent,
  ackToast,
  esc,
  formatDuration,
  formatFileSize,
  menuHeader,
  renderOrEdit,
  truncateLabel,
} from "../ui";

const PAGE_SIZE = 5;
const MAX_CB_QUERY_BYTES = 48;

function clampUtf8(text: string, maxBytes: number): string {
  const enc = new TextEncoder();
  let out = text.trim();
  while (out.length > 0 && enc.encode(out).length > maxBytes) {
    out = out.slice(0, -1);
  }
  return out.trim();
}

export function formatFindAudioCaption(track: {
  title: string;
  artists: string;
  album?: string | null;
  file_size_bytes: number;
  isrc: string | null;
  spotify_uri: string;
  yt_video_id: string | null;
}): string {
  const lines: string[] = [
    `<b>Track</b> · <code>${esc(track.title)}</code>`,
    `<b>Artist</b> · <code>${esc(track.artists)}</code>`,
  ];
  const alb = (track.album ?? "").trim();
  if (alb) {
    lines.push(`<b>Album</b> · <code>${esc(alb)}</code>`);
  }
  if (track.file_size_bytes > 0) {
    lines.push(`<b>File Size</b> · <code>${esc(formatFileSize(track.file_size_bytes))}</code>`);
  }

  const meta: string[] = [];
  if (track.isrc) {
    meta.push(`<b>ISRC</b> · <code>${esc(track.isrc)}</code>`);
  }
  if (track.spotify_uri.startsWith("spotify:track:")) {
    const spId = track.spotify_uri.slice("spotify:track:".length);
    meta.push(`<a href="https://open.spotify.com/track/${esc(spId)}">Spotify</a>`);
  }
  if (track.yt_video_id) {
    meta.push(`<a href="https://music.youtube.com/watch?v=${esc(track.yt_video_id)}">YouTube</a>`);
  }
  if (meta.length > 0) {
    lines.push(meta.join(" · "));
  }
  return lines.join("\n");
}

export async function startFindCommand(
  ctx: Context,
  bot: Bot,
  env: Env,
  rawQuery: string
): Promise<void> {
  if (ctx.chat?.type !== "private") {
    const cfg = await getGroupConfig(env.DB);
    if (cfg.backendChatId === null || ctx.chat?.id !== cfg.backendChatId) {
      if (cfg.frontendChatId !== null && ctx.chat?.id === cfg.frontendChatId) {
        await ctx.deleteMessage().catch(() => {});
        await bot.api
          .sendMessage(
            Number(env.OWNER_ID),
            "<i>Use /find in DM or Backend to keep Frontend showcase topics clean.</i>",
            { parse_mode: "HTML" }
          )
          .catch(() => {});
      }
      return;
    }
  }

  const q = clampUtf8(rawQuery, MAX_CB_QUERY_BYTES);
  if (!q) {
    await ctx.reply(
      menuHeader(["Melora Search"], "<i>Usage:</i> <code>/find hanumankind</code>", false).join(
        "\n"
      ),
      { parse_mode: "HTML" }
    );
    return;
  }
  await renderFindPage(ctx, env, q, 1);
}

async function renderFindPage(
  ctx: Context,
  env: Env,
  query: string,
  page: number
): Promise<void> {
  const { rows, total, query: clamped } = await searchTracks(env.DB, query, page, PAGE_SIZE);
  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const safePage = Math.min(Math.max(1, page), totalPages);
  const cbQuery = clampUtf8(clamped, MAX_CB_QUERY_BYTES);

  const html = [
    `<b>Melora › Search</b> · <code>${esc(clamped)}</code>`,
    total > 0
      ? `<code>${total} match${total === 1 ? "" : "es"}</code> · <i>Tap a track to send audio.</i>`
      : "<i>No indexed tracks matched your query.</i>",
  ].join("\n");

  const kb = new InlineKeyboard();
  for (const t of rows) {
    const trackId = t.spotify_uri.startsWith("spotify:track:")
      ? t.spotify_uri.slice("spotify:track:".length)
      : t.spotify_uri;
    const label = truncateLabel(
      `${t.title} — ${t.artists} · ${formatDuration(t.duration_ms)}`,
      54
    );
    kb.text(label, `fn:s:${trackId}`).row();
  }

  if (totalPages > 1) {
    if (safePage > 1) kb.text("Prev", `fn:p:${safePage - 1}:${cbQuery}`);
    kb.text(`${safePage} / ${totalPages}`, "noop");
    if (safePage < totalPages) kb.text("Next", `fn:p:${safePage + 1}:${cbQuery}`);
    kb.row();
  }
  kb.text("Close", "ui:close");

  await renderOrEdit(ctx, html, kb);
}

export async function handleFindCallback(
  ctx: Context,
  env: Env,
  parts: string[]
): Promise<void> {
  const action = parts[1];

  if (action === "p") {
    const page = Number(parts[2] ?? "1");
    const query = parts.slice(3).join(":").trim();
    if (!Number.isInteger(page) || page < 1 || !query) {
      await ackSilent(ctx);
      return;
    }
    await ackSilent(ctx);
    await renderFindPage(ctx, env, query, page);
    return;
  }

  if (action === "s") {
    const rawId = parts.slice(2).join(":").trim();
    if (!rawId) {
      await ackToast(ctx, "Track unavailable");
      return;
    }
    const uri = rawId.startsWith("spotify:") ? rawId : `spotify:track:${rawId}`;
    const track = await env.DB.prepare(
      "SELECT spotify_uri, title, artists, album, isrc, yt_video_id, backend_file_id, file_size_bytes FROM tracks WHERE spotify_uri = ?"
    )
      .bind(uri)
      .first<{
        spotify_uri: string;
        title: string;
        artists: string;
        album: string | null;
        isrc: string | null;
        yt_video_id: string | null;
        backend_file_id: string;
        file_size_bytes: number;
      }>();

    if (!track) {
      await ackToast(ctx, "Track not indexed");
      return;
    }

    await ctx.replyWithAudio(track.backend_file_id, {
      caption: formatFindAudioCaption(track),
      parse_mode: "HTML",
    });
    await ackToast(ctx, "Track sent");
  }
}
