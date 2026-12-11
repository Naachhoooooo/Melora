"""Prefix-Match 10-Track Bundle Planner & Crash-Safe 47-Hour Zero-Downtime Topic Rotation."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, Callable

if TYPE_CHECKING:
    from .tg_upload import TelegramMediaClient

DELETE_WINDOW_SEC = 47 * 3600  # 1-hour safety buffer below Telegram's hard 48h bot deletion cutoff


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


def plan_bundle_update(
    existing: list[ExistingTrackRef],
    targets: list[TargetTrackRef],
    *,
    force_full_rotation: bool = False,
    force_dirty_uris: set[str] | None = None,
    now_sec: int | None = None,
) -> BundlePlan:
    """
    Compute exact Prefix-Match bundle plan:
    - Keeps every intact 10-track bundle before the first divergent position.
    - Treats any URI in `force_dirty_uris` (e.g., in-place #backend track replacement) as divergent
      even when position and spotify_uri are unchanged.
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
    on_bundle_sent: Callable[[int, int, int], Awaitable[None]] | None = None,
    on_before_delete_old: Callable[[int, list[dict[str, Any]]], Awaitable[None]] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """
    Crash-Safe Zero-Downtime Topic Rotation:
    1. Create `<Name> (Syncing)` topic so listeners keep the live playlist during upload.
    2. Publish all tracks in exact CSV order as clean 10-track bundles.
    3. Optionally persist new thread_id to D1 (`on_before_delete_old`) BEFORE deleting old topic so
       a commit failure never leaves D1 pointing at a deleted topic.
    4. Delete old topic via deleteForumTopic (bypasses 48h message cutoff).
    5. Rename new topic cleanly to `<Name>`.
    """
    temp_name = f"{display_name[:115]} (Syncing)" if old_thread_id else display_name
    new_thread_id = await tg.create_forum_topic(frontend_chat_id, temp_name)

    try:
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
        # Clean up orphaned (Syncing) topic if publishing or D1 commit fails partway through
        try:
            await tg.delete_forum_topic(frontend_chat_id, new_thread_id)
        except Exception:
            pass
        raise

    if old_thread_id is not None:
        try:
            await tg.delete_forum_topic(frontend_chat_id, old_thread_id)
        except Exception:
            pass
        try:
            await tg.edit_forum_topic(frontend_chat_id, new_thread_id, display_name)
        except Exception:
            pass

    return new_thread_id, rows
