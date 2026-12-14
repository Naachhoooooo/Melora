"""Telegram Forum Topic color-only resolver (zero emojis)."""

from __future__ import annotations

import re

TOPIC_COLOR_BLUE = 0x6FB9F0
TOPIC_COLOR_YELLOW = 0xFFD67E
TOPIC_COLOR_PURPLE = 0xCB86DB
TOPIC_COLOR_GREEN = 0x8EEE98
TOPIC_COLOR_PINK = 0xFF93B2
TOPIC_COLOR_RED = 0xFB6F5F

_CHILL_RE = re.compile(
    r"\b(chill|sleep|ambient|liminal|lofi|lo-fi|night|calm|acoustic|slow|rain|zero\s+gravity)\b",
    re.IGNORECASE,
)
_ENERGY_RE = re.compile(
    r"\b(workout|gym|octane|hype|run|running|trap|rage|pump|cardio|beast|grind)\b",
    re.IGNORECASE,
)


def resolve_playlist_topic_style(
    display_name: str,
    icon_map: dict[str, str] | None = None,
    *,
    syncing: bool = False,
) -> tuple[int, str | None]:
    """Return (icon_color, None) using restrained color-only topic semantics without UI emojis."""
    del icon_map  # Color-only policy: never bind custom emoji icons to forum topics.
    if syncing:
        return TOPIC_COLOR_YELLOW, None
    if _ENERGY_RE.search(display_name or ""):
        return TOPIC_COLOR_RED, None
    if _CHILL_RE.search(display_name or ""):
        return TOPIC_COLOR_BLUE, None
    return TOPIC_COLOR_PURPLE, None
