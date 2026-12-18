"""Prefix-Match 10-Track Bundle Planner, Surgical In-Place Edits, & Zero-Downtime Topic Rotation."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from .topics import resolve_playlist_topic_style

if TYPE_CHECKING:
    from .tg_upload import TelegramMediaClient

DELETE_WINDOW_SEC = 47 * 3600  # 1-hour safety buffer below Telegram's hard 48h bot deletion cutoff
MAX_IN_PLACE_EDITS = 10


@dataclass
class ExistingTrackRef:
    position: int
    spotify_uri: str
    frontend_msg_id: int
    bundle_index: int
    posted_at: int


@dataclass
class TargetTrackRef:
    position: int
    spotify_uri: str
    backend_file_id: str
    file_size_bytes: int


@dataclass
class BundlePlan:
    unchanged_prefix_count: int
    stale_msg_ids: list[int]
    tail_targets: list[TargetTrackRef]
    needs_topic_rotation: bool
    republish_count: int
    in_place_edits: list[tuple[ExistingTrackRef, TargetTrackRef]] = field(default_factory=list)


def plan_bundle_update(
    existing: list[ExistingTrackRef],
    targets: list[TargetTrackRef],
    *,
    force_full_rotation: bool = False,
    force_republish_all: bool = False,
    force_dirty_uris: set[str] | None = None,
    allow_in_place_edit: bool = False,
    now_sec: int | None = None,
) -> BundlePlan:
    """
    Compute exact Prefix-Match bundle plan:
    - Keeps every intact 10-track bundle before the first divergent position.
    - When `force_republish_all=True` (In-Place Soft/Hard Rebuild), marks position 0 as divergent so
      every old Frontend message is deleted and every track is republished under <47h, or rotated if >=47h.
    - Treats any URI in `force_dirty_uris` (e.g., in-place #backend track replacement) as divergent
      even when position and spotify_uri are unchanged.
    - When `allow_in_place_edit=True`, playlist length is unchanged, and <= 10 tracks differ, uses
      surgical Telegram `editMessageMedia` swaps (bypasses 48h delete cutoff & preserves bundles).
    - Checks whether any message to delete is >= 47h old; if so, flags Topic Rotation.
    - Pure appends after a full 10-track boundary require zero deletions regardless of age.
    """
    now = now_sec or int(time.time())
    if force_full_rotation:
        return BundlePlan(
            unchanged_prefix_count=0,
            stale_msg_ids=[e.frontend_msg_id for e in existing],
            tail_targets=targets,
            needs_topic_rotation=True,
            republish_count=len(targets),
        )

    existing_sorted = sorted(existing, key=lambda x: x.position)
    min_len = min(len(existing_sorted), len(targets))
    dirty = force_dirty_uris or set()

    if force_republish_all:
        first_diff = 0
    else:
        first_diff = min_len
        for i in range(min_len):
            if (
                existing_sorted[i].spotify_uri != targets[i].spotify_uri
                or targets[i].spotify_uri in dirty
            ):
                first_diff = i
                break

        # No changes at all
        if first_diff == len(existing_sorted) == len(targets):
            return BundlePlan(
                unchanged_prefix_count=len(existing_sorted),
                stale_msg_ids=[],
                tail_targets=[],
                needs_topic_rotation=False,
                republish_count=0,
            )

        # Surgical in-place fast path: when playlist length is unchanged and <= 10 positions differ,
        # swap audio via Telegram editMessageMedia (no 48h cutoff, preserves 10-track bundles & order).
        if allow_in_place_edit and len(existing_sorted) == len(targets):
            diffs = [
                (existing_sorted[i], targets[i])
                for i in range(len(targets))
                if existing_sorted[i].spotify_uri != targets[i].spotify_uri
                or targets[i].spotify_uri in dirty
            ]
            if 1 <= len(diffs) <= MAX_IN_PLACE_EDITS:
                return BundlePlan(
                    unchanged_prefix_count=len(existing_sorted) - len(diffs),
                    stale_msg_ids=[],
                    tail_targets=[],
                    needs_topic_rotation=False,
                    republish_count=len(diffs),
                    in_place_edits=diffs,
                )

    # Align rewrite start to the start of its 10-track bundle
    bundle_start = (first_diff // 10) * 10
    stale = [e for e in existing_sorted if e.position >= bundle_start]
    stale_ids = [e.frontend_msg_id for e in stale]

    # Check Telegram 48h bot deletion cutoff
    too_old = any((now - e.posted_at) >= DELETE_WINDOW_SEC for e in stale)
    if too_old:
        return BundlePlan(
            unchanged_prefix_count=0,
            stale_msg_ids=[e.frontend_msg_id for e in existing_sorted],
            tail_targets=targets,
            needs_topic_rotation=True,
            republish_count=len(targets),
        )

    tail = [t for t in targets if t.position >= bundle_start]
    return BundlePlan(
        unchanged_prefix_count=bundle_start,
        stale_msg_ids=stale_ids,
        tail_targets=tail,
        needs_topic_rotation=False,
        republish_count=len(tail),
    )


async def apply_in_place_edits(
    tg: TelegramMediaClient,
    frontend_chat_id: int,
    existing: list[ExistingTrackRef],
    edits: list[tuple[ExistingTrackRef, TargetTrackRef]],
    *,
    on_edit_done: Callable[[int, int], Awaitable[None]] | None = None,
) -> list[dict[str, Any]]:
    """Apply surgical editMessageMedia swaps and return full updated playlist_tracks rows."""
    edited_by_pos: dict[int, TargetTrackRef] = {}
    total = len(edits)
    for idx, (old_ref, new_target) in enumerate(edits, start=1):
        await tg.edit_frontend_audio(
            frontend_chat_id,
            old_ref.frontend_msg_id,
            new_target.backend_file_id,
        )
        edited_by_pos[old_ref.position] = new_target
        if on_edit_done is not None:
            await on_edit_done(idx, total)

    rows: list[dict[str, Any]] = []
    for ref in sorted(existing, key=lambda r: r.position):
        upd = edited_by_pos.get(ref.position)
        rows.append(
            {
                "position": ref.position,
                "spotify_uri": upd.spotify_uri if upd else ref.spotify_uri,
                "frontend_msg_id": ref.frontend_msg_id,
                "bundle_index": ref.bundle_index,
                "posted_at": ref.posted_at,
            }
        )
    return rows


async def publish_bundles_to_topic(
    tg: TelegramMediaClient,
    frontend_chat_id: int,
    thread_id: int,
    targets: list[TargetTrackRef],
    *,
    start_position: int = 0,
    on_bundle_sent: Callable[[int, int, int], Awaitable[None]] | None = None,
) -> list[dict[str, Any]]:
    """Publish tracks in exact CSV order as 10-track bundles (single sendAudio for tail of 1)."""
    rows: list[dict[str, Any]] = []
    total_bundles = (len(targets) + 9) // 10
    for idx in range(0, len(targets), 10):
        chunk = targets[idx : idx + 10]
        msg_ids = await tg.send_frontend_bundle(
            frontend_chat_id,
            thread_id,
            [t.backend_file_id for t in chunk],
        )
        posted_at = int(time.time())
        bundle_num = (idx // 10) + 1
        for offset, (t, mid) in enumerate(zip(chunk, msg_ids)):
            pos = start_position + idx + offset
            rows.append(
                {
                    "position": pos,
                    "spotify_uri": t.spotify_uri,
                    "frontend_msg_id": mid,
                    "bundle_index": pos // 10,
                    "posted_at": posted_at,
                }
            )
        if on_bundle_sent is not None:
            await on_bundle_sent(bundle_num, total_bundles, len(chunk))
    return rows


async def execute_zero_downtime_rotation(
    tg: TelegramMediaClient,
    frontend_chat_id: int,
    old_thread_id: int | None,
    display_name: str,
    targets: list[TargetTrackRef],
    *,
    topic_icons: dict[str, str] | None = None,
    icon_custom_emoji_id: str | None = None,
    header_html: str | None = None,
    final_header_html: str | None = None,
    on_header_created: Callable[[int], None] | None = None,
    on_bundle_sent: Callable[[int, int, int], Awaitable[None]] | None = None,
    on_before_delete_old: Callable[[int, list[dict[str, Any]]], Awaitable[None]] | None = None,
    on_stage: Callable[[str, str], Awaitable[None]] | None = None,
    on_old_topic_delete_error: Callable[[Exception], None] | None = None,
    on_icon_fallback: Callable[[Exception], None] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """
    Crash-Safe Zero-Downtime Topic Rotation:
    1. Create replacement topic directly with the final clean display_name, playlist mood color,
       and optional user-saved `icon_custom_emoji_id` (avoids Telegram iOS's stuck topic-title
       cache bug and permanent yellow icon lock).
    2. Optionally pin Message #1 playlist header card (showing Status · Syncing...) before publishing.
    3. Publish all tracks in exact CSV order.
    4. Optionally persist new thread_id to D1 (`on_before_delete_old`) BEFORE deleting old topic so
       a commit failure never leaves D1 pointing at a deleted topic.
    5. Delete old topic via rate-limited deleteForumTopic (bypasses 48h message cutoff) with zero
       rename service messages, then finalize Message #1's pinned header card in place.
    """
    if on_stage is not None:
        await on_stage("creating_topic", "New Topic Creation")

    topic_name = display_name[:128]
    init_color, _ = resolve_playlist_topic_style(
        display_name, topic_icons, syncing=False
    )
    create_kwargs: dict[str, Any] = {
        "icon_color": init_color,
        "icon_custom_emoji_id": (icon_custom_emoji_id or "").strip() or None,
    }
    if on_icon_fallback is not None:
        create_kwargs["on_icon_fallback"] = on_icon_fallback
    new_thread_id = await tg.create_forum_topic(
        frontend_chat_id,
        topic_name,
        **create_kwargs,
    )

    header_msg_id: int | None = None
    try:
        if header_html:
            header_msg_id = await tg.send_and_pin_header(
                frontend_chat_id, new_thread_id, header_html
            )
            if header_msg_id is not None and on_header_created is not None:
                on_header_created(header_msg_id)
        if on_stage is not None:
            await on_stage("rotating_topic", "Topic Rotation")
        rows = await publish_bundles_to_topic(
            tg,
            frontend_chat_id,
            new_thread_id,
            targets,
            start_position=0,
            on_bundle_sent=on_bundle_sent,
        )
        if on_before_delete_old is not None:
            await on_before_delete_old(new_thread_id, rows)
    except Exception:
        # Clean up orphaned replacement topic if publishing or D1 commit fails partway through
        try:
            await tg.delete_forum_topic(frontend_chat_id, new_thread_id)
        except Exception:
            pass
        raise

    if (
        old_thread_id is not None
        and old_thread_id != new_thread_id
        and old_thread_id != 1
    ):
        if on_stage is not None:
            await on_stage("deleting_old_topic", "Old Topic Deletion")
        try:
            await tg.delete_forum_topic(frontend_chat_id, old_thread_id)
        except Exception as exc:
            if on_old_topic_delete_error is not None:
                on_old_topic_delete_error(exc)

    if header_msg_id is not None and final_header_html:
        try:
            await tg.edit_header_card(frontend_chat_id, header_msg_id, final_header_html)
        except Exception:
            pass

    return new_thread_id, rows
