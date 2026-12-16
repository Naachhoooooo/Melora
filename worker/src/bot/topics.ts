import type { Bot } from "grammy";
import { getUiState, saveUiState } from "../db/queries";
import type { Env } from "../types";

/** Telegram Bot API's 6 permitted RGB icon_color values for forum topics (emoji-free styling). */
export const TOPIC_COLORS = {
  BLUE: 0x6fb9f0,
  YELLOW: 0xffd67e,
  PURPLE: 0xcb86db,
  GREEN: 0x8eee98,
  PINK: 0xff93b2,
  RED: 0xfb6f5f,
} as const;

export type TopicIconColor = (typeof TOPIC_COLORS)[keyof typeof TOPIC_COLORS];

export interface TopicIconOption {
  emoji: string;
  id: string;
}

export interface BackendTopicSpec {
  readonly key: "topic_backend" | "topic_ingest" | "topic_ops_logs" | "topic_dead_letter";
  readonly name: string;
  readonly iconColor: TopicIconColor;
}

export const BACKEND_TOPIC_SPECS: readonly BackendTopicSpec[] = [
  {
    key: "topic_backend",
    name: "backend",
    iconColor: TOPIC_COLORS.BLUE,
  },
  {
    key: "topic_ingest",
    name: "ingest",
    iconColor: TOPIC_COLORS.GREEN,
  },
  {
    key: "topic_ops_logs",
    name: "ops-logs",
    iconColor: TOPIC_COLORS.YELLOW,
  },
  {
    key: "topic_dead_letter",
    name: "dead-letter",
    iconColor: TOPIC_COLORS.RED,
  },
] as const;

export function parseTopicIconMap(raw: string | undefined): Record<string, string> {
  if (!raw) return {};
  try {
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    const out: Record<string, string> = {};
    for (const [k, v] of Object.entries(parsed as Record<string, unknown>)) {
      if (typeof k === "string" && typeof v === "string" && v.trim()) {
        out[k.trim()] = v.trim();
      }
    }
    return out;
  } catch {
    return {};
  }
}

export function normalizeEmojiKey(raw: string): string {
  return raw.trim().replace(/\uFE0F/g, "");
}

export function isPermanentTopicIconError(err: unknown): boolean {
  const low = String(err).toLowerCase();
  return (
    low.includes("topic_icon_invalid") ||
    low.includes("document_invalid") ||
    low.includes("custom_emoji_invalid") ||
    low.includes("icon_custom_emoji_id") ||
    low.includes("sticker_invalid") ||
    (low.includes("400") && (low.includes("custom emoji") || low.includes("topic icon")))
  );
}

export async function fetchTopicIconOptions(bot: Bot, env: Env): Promise<TopicIconOption[]> {
  const cacheKey = `ico_catalog_${env.OWNER_ID}`;
  const cached = await getUiState<TopicIconOption[]>(env.DB, cacheKey);
  if (Array.isArray(cached) && cached.length > 0) {
    return cached;
  }
  try {
    const stickers = await bot.api.getForumTopicIconStickers();
    if (!Array.isArray(stickers)) return [];
    const seen = new Set<string>();
    const options: TopicIconOption[] = [];
    for (const s of stickers) {
      const id = typeof s.custom_emoji_id === "string" ? s.custom_emoji_id.trim() : "";
      const emoji = typeof s.emoji === "string" ? s.emoji.trim() : "";
      if (!id || !emoji || seen.has(id)) continue;
      seen.add(id);
      options.push({ emoji, id });
    }
    if (options.length > 0) {
      await saveUiState(env.DB, cacheKey, "icon_catalog", options, 900);
    }
    return options;
  } catch {
    return [];
  }
}

export async function resolveOfficialTopicEmojiId(
  bot: Bot,
  env: Env,
  rawId: string | null | undefined,
  fallbackEmojiText?: string | null
): Promise<{ id: string | null; emoji: string | null; official: boolean }> {
  const cleanId = rawId?.trim() || "";
  if (!cleanId) {
    return { id: null, emoji: null, official: false };
  }

  const options = await fetchTopicIconOptions(bot, env);
  if (options.length === 0) {
    return { id: cleanId, emoji: null, official: true };
  }

  const direct = options.find((o) => o.id === cleanId);
  if (direct) {
    return { id: direct.id, emoji: direct.emoji, official: true };
  }

  const fallbackKey = fallbackEmojiText ? normalizeEmojiKey(fallbackEmojiText) : "";
  if (fallbackKey) {
    const byFallback = options.find((o) => normalizeEmojiKey(o.emoji) === fallbackKey);
    if (byFallback) {
      return { id: byFallback.id, emoji: byFallback.emoji, official: true };
    }
  }

  try {
    const customStickers = await bot.api.getCustomEmojiStickers([cleanId]);
    if (Array.isArray(customStickers)) {
      const firstEmoji =
        typeof customStickers[0]?.emoji === "string"
          ? normalizeEmojiKey(customStickers[0].emoji)
          : "";
      if (firstEmoji) {
        const byStickerEmoji = options.find((o) => normalizeEmojiKey(o.emoji) === firstEmoji);
        if (byStickerEmoji) {
          return { id: byStickerEmoji.id, emoji: byStickerEmoji.emoji, official: true };
        }
      }
    }
  } catch {
    // Best-effort lookup; fall through with the raw ID.
  }

  return { id: cleanId, emoji: null, official: false };
}

export async function resolveSavedTopicIconEmoji(
  bot: Bot,
  env: Env,
  iconCustomEmojiId: string | null | undefined
): Promise<string | null> {
  const cleanId = iconCustomEmojiId?.trim() || "";
  if (!cleanId) return null;
  const options = await fetchTopicIconOptions(bot, env);
  const direct = options.find((o) => o.id === cleanId);
  return direct?.emoji ?? null;
}

const CHILL_RE =
  /\b(chill|sleep|ambient|liminal|lofi|lo-fi|night|calm|acoustic|slow|rain|zero\s+gravity)\b/i;
const ENERGY_RE =
  /\b(workout|gym|octane|hype|run|running|trap|rage|pump|cardio|beast|grind)\b/i;

export function resolvePlaylistTopicStyle(
  displayName: string,
  syncing = false
): { iconColor: TopicIconColor } {
  if (syncing) {
    return { iconColor: TOPIC_COLORS.YELLOW };
  }
  if (ENERGY_RE.test(displayName)) {
    return { iconColor: TOPIC_COLORS.RED };
  }
  if (CHILL_RE.test(displayName)) {
    return { iconColor: TOPIC_COLORS.BLUE };
  }
  return { iconColor: TOPIC_COLORS.PURPLE };
}
