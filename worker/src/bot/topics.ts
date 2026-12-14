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
