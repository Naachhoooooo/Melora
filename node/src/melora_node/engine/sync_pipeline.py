"""Per-playlist track resolution, pipelined lookahead, quality auto-upgrade, backend upload, and bundle publication."""

from __future__ import annotations

import asyncio
import html
import time
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..config import DEFAULT_PREFETCH_DEPTH, MAX_PREFETCH_DEPTH, MIN_PREFETCH_DEPTH
from .bundler import (
    ExistingTrackRef,
    TargetTrackRef,
    apply_in_place_edits,
    execute_zero_downtime_rotation,
    plan_bundle_update,
    publish_bundles_to_topic,
)
from .local_lib import is_higher_quality_than_cached, sync_local_playlist
from .matcher import MatchResult
from .media import (
    MAX_BOT_GETFILE_BYTES,
    BotCheckError,
    PreparedMedia,
    prepare_lossless_dual_output,
)
from .models import (
    _fmt_bytes_short,
    _fmt_eta_seconds,
    format_backend_caption,
    format_playlist_header_html,
)
from .parser import CsvTrack

if TYPE_CHECKING:
    from .runner import NodeRunner


class SyncPipelineMixin:
    """Playlist-level sync pipeline with configurable lookahead, local quality upgrades, batched D1 commits, and surgical edits."""

    async def _sync_single_playlist(
        self: NodeRunner,
        *,
        job_id: int,
        slug: str,
        previous_slug: str | None,
        display_name: str,
        csv_sha256: str | None,
        tracks: list[CsvTrack],
        existing_refs: list[ExistingTrackRef],
        cached_map: dict[str, dict[str, Any]],
        old_thread_id: int | None,
        fe_chat: int,
        be_chat: int,
        be_topic: int,
        reorder_guard: int,
        force_rotation: bool,
        force_republish_all: bool = False,
        pre_approved_rotation: bool = False,
        replace_backend: dict[str, dict[str, Any]] | None = None,
        topic_icons: dict[str, str] | None = None,
        previous_display_name: str | None = None,
        playlist_description: str | None = None,
        playlist_icon_custom_emoji_id: str | None = None,
    ) -> str:
        loop = asyncio.get_running_loop()
        resolved_targets: list[TargetTrackRef] = []
        diff_lines: list[str] = []
        fe_added: list[str] = []
        fe_upgraded: list[str] = []
        playlist_failed = 0
        playlist_cached = 0
        playlist_uploaded = 0
        old_uris = {r.spotify_uri for r in existing_refs}
        new_uris = {t.spotify_uri for t in tracks}
        removed_uris = old_uris - new_uris
        removed_count = len(removed_uris)
        self.snapshot.removed += removed_count

        fe_removed: list[str] = []
        for uri in sorted(removed_uris):
            c = cached_map.get(uri)
            if c and c.get("title"):
                fe_removed.append(f"{c['title']} — {c.get('artists') or 'Unknown'}")
            else:
                fe_removed.append(uri)

        pending_track_commits: list[dict[str, Any]] = []
        stale_be_msg_ids: list[int] = []
        upgraded_uris: set[str] = set()
        upgraded_file_ids: dict[str, str] = {}
        local_ordered_tracks: list[tuple[CsvTrack, Path]] = []
        local_extra_managed: set[Path] = set()
        commit_lock = asyncio.Lock()
        active_commit_task: asyncio.Task[None] | None = None
        last_commit_ts = time.monotonic()
        commit_batch_size = 10
        commit_max_age_sec = 15.0
        raw_depth = getattr(self.worker.cfg, "prefetch_depth", DEFAULT_PREFETCH_DEPTH)
        prefetch_depth = max(MIN_PREFETCH_DEPTH, min(MAX_PREFETCH_DEPTH, int(raw_depth)))
        now_ts = time.time()
        track_durations: deque[float] = deque(maxlen=15)
        self.snapshot.eta_label = "Calculating..." if tracks else "-"

        lib_dir = self.worker.cfg.vault_dir
        lib_layout = "playlist"
        auto_upgrade = bool(
            lib_dir
            and self.worker.cfg.auto_upgrade_lossless
            and self.local_index.entries
        )
        sync_local_pl = bool(lib_dir and self.worker.cfg.mirror_playlists)
        write_m3u8 = bool(self.worker.cfg.write_m3u8)

        async def _flush_pending_commits(*, raise_on_error: bool = False) -> None:
            nonlocal last_commit_ts
            async with commit_lock:
                if not pending_track_commits:
                    return
                batch = list(pending_track_commits)
                stale_batch = list(stale_be_msg_ids)
                try:
                    await self.worker.commit_tracks(batch)
                    del pending_track_commits[: len(batch)]
                    last_commit_ts = time.monotonic()
                    if stale_batch:
                        await self.tg.delete_messages_batched(
                            be_chat, stale_batch, ignore_errors=True
                        )
                        del stale_be_msg_ids[: len(stale_batch)]
                except Exception as exc:
                    if raise_on_error:
                        raise
                    self.emit("WARN", f"Deferred track commit (will retry): {exc}")

        def _update_eta(done_idx: int, iter_t0: float, *, min_sec: float = 0.2) -> None:
            self.snapshot.done = done_idx + 1
            track_durations.append(max(min_sec, time.monotonic() - iter_t0))
            rem = max(0, len(tracks) - (done_idx + 1))
            if rem == 0:
                self.snapshot.eta_label = "Finalizing..."
            elif len(track_durations) >= 2:
                avg_s = sum(track_durations) / len(track_durations)
                self.snapshot.eta_label = _fmt_eta_seconds(avg_s * rem)

        def _try_lossless_engine(
            cand: CsvTrack, progress_cb: Any
        ) -> tuple[MatchResult, PreparedMedia, str] | None:
            if not self.lossless_engine.enabled:
                return None
            acq = self.lossless_engine.acquire(job_id, cand, on_progress=progress_cb)
            if acq is None:
                return None
            try:
                prep = prepare_lossless_dual_output(
                    job_id,
                    cand,
                    acq.flac_path,
                    on_progress=progress_cb,
                    rich_metadata=self._rich_metadata,
                    source_spec=acq.info.spec_label,
                )
                match = MatchResult(
                    video_id="",
                    url="",
                    source=acq.provider_kind,  # "account" | "mirror"
                    score=100.0,
                    matched_title=acq.provider_name,
                )
                return match, prep, acq.provider_name
            finally:
                acq.cleanup()

        async def _prepare_uncached(
            cand: CsvTrack, progress_cb: Any
        ) -> tuple[str, Any, PreparedMedia | None, Path | None]:
            local_hit = await loop.run_in_executor(self.executor, self.local_index.find, cand)
            if local_hit is not None:
                try:
                    prep = await loop.run_in_executor(
                        self.executor,
                        lambda: self._prepare_local_media(
                            job_id,
                            cand,
                            local_hit.path,
                            progress_cb,
                            is_lossless=local_hit.is_lossless,
                            rich_metadata=self._rich_metadata,
                        ),
                    )
                    m_local = MatchResult(
                        video_id="",
                        url="",
                        source="local",
                        score=100.0,
                        matched_title=local_hit.path.name,
                    )
                    return "ok", m_local, prep, local_hit.path
                except Exception as exc:
                    self.emit(
                        "WARN",
                        f"Local file prep failed ({local_hit.path.name}): {exc}; falling back to network",
                    )

            if self.lossless_engine.enabled:
                ll_hit = await loop.run_in_executor(
                    self.executor, _try_lossless_engine, cand, progress_cb
                )
                if ll_hit is not None:
                    ll_match, ll_media, _prov_name = ll_hit
                    return "ok", ll_match, ll_media, ll_media.local_master_path

            match, reason = await loop.run_in_executor(self.executor, self.matcher.match, cand)
            if not match:
                return "match_fail", reason, None, None
            dl_track = (
                replace(cand, album_image_url=match.thumb_url)
                if not cand.album_image_url and match.thumb_url
                else cand
            )
            try:
                prep = await loop.run_in_executor(
                    self.executor,
                    lambda: self._download_media(
                        job_id,
                        dl_track,
                        match.url,
                        progress_cb,
                        rich_metadata=self._rich_metadata,
                    ),
                )
                return "ok", match, prep, None
            except BotCheckError as exc:
                return "bot_check", (match, str(exc)), None, None
            except Exception as exc:
                if match.source != "ytdlp":
                    alt = await loop.run_in_executor(
                        self.executor,
                        lambda: self.matcher.find_ytdlp_fallback(
                            cand,
                            exclude_video_ids={match.video_id} if match.video_id else None,
                        ),
                    )
                    if alt is not None:
                        alt_track = (
                            replace(cand, album_image_url=alt.thumb_url)
                            if not cand.album_image_url and alt.thumb_url
                            else cand
                        )
                        try:
                            prep_alt = await loop.run_in_executor(
                                self.executor,
                                lambda: self._download_media(
                                    job_id,
                                    alt_track,
                                    alt.url,
                                    progress_cb,
                                    rich_metadata=self._rich_metadata,
                                ),
                            )
                            return "ok", alt, prep_alt, None
                        except BotCheckError as bot_exc:
                            return "bot_check", (alt, str(bot_exc)), None, None
                        except Exception:
                            pass
                return "dl_fail", (match, str(exc)[:180]), None, None

        prefetch_queue: dict[
            int, asyncio.Task[tuple[str, Any, PreparedMedia | None, Path | None]]
        ] = {}

        async def _cancel_all_prefetches() -> None:
            if not prefetch_queue:
                return
            items = list(prefetch_queue.values())
            prefetch_queue.clear()
            for task in items:
                if not task.done():
                    task.cancel()
            for task in items:
                try:
                    _, _, orphan, _ = await task
                    if orphan is not None:
                        orphan.cleanup()
                except BaseException:
                    pass

        def _schedule_prefetches(current_idx: int) -> None:
            if self.snapshot.paused or self._abort_job or self._stop_event.is_set():
                return
            scheduled_uris = {tracks[current_idx].spotify_uri}
            for p_idx in prefetch_queue:
                scheduled_uris.add(tracks[p_idx].spotify_uri)
            scan = current_idx + 1
            while scan < len(tracks) and len(prefetch_queue) < prefetch_depth:
                cand = tracks[scan]
                if (
                    scan not in prefetch_queue
                    and cand.spotify_uri not in cached_map
                    and cand.spotify_uri not in scheduled_uris
                ):
                    scheduled_uris.add(cand.spotify_uri)
                    prefetch_queue[scan] = asyncio.create_task(_prepare_uncached(cand, None))
                scan += 1

        # Bounded backfill queue prevents unbounded Task RAM growth on large cached playlists
        backfill_queue: asyncio.Queue[tuple[CsvTrack, str] | None] = asyncio.Queue(maxsize=32)
        backfill_workers: list[asyncio.Task[None]] = []
        backfill_enabled = bool(lib_dir and self.worker.cfg.mirror_playlists)
        backfilled_paths: dict[str, Path] = {}
        backfill_skipped_oversize = 0

        async def _backfill_worker() -> None:
            while True:
                item = await backfill_queue.get()
                try:
                    if item is None:
                        return
                    tr, fid = item
                    if self._stop_event.is_set() or self._abort_job:
                        continue
                    already = await loop.run_in_executor(self.executor, self.local_index.find, tr)
                    if already is not None:
                        backfilled_paths[tr.spotify_uri] = already.path
                        if lib_layout == "playlist" and lib_dir:
                            target_dir = self.local_index.resolve_target_dir(
                                lib_dir,
                                tr,
                                lib_layout,
                                playlist_name=display_name,
                            )
                            try:
                                in_target = already.path.parent.resolve() == target_dir.resolve()
                            except OSError:
                                in_target = already.path.parent == target_dir
                            if in_target:
                                continue
                            if already.path.suffix.lower() == ".m4a" and not already.is_lossless:
                                saved = await loop.run_in_executor(
                                    self.executor,
                                    lambda t=tr, p=already.path: self._mirror_audio_to_local(
                                        t, src_path=p, playlist_name=display_name
                                    ),
                                )
                                if saved is not None:
                                    backfilled_paths[tr.spotify_uri] = saved
                                continue
                        else:
                            continue
                    raw = await self.tg.download_file_bytes(fid)
                    saved = await loop.run_in_executor(
                        self.executor,
                        lambda t=tr, b=raw: self._mirror_audio_to_local(
                            t, raw_bytes=b, playlist_name=display_name
                        ),
                    )
                    if saved is not None:
                        backfilled_paths[tr.spotify_uri] = saved
                except Exception as exc:
                    if item is not None:
                        self.emit("WARN", f"Local backfill skipped ({item[0].title}): {exc}")
                finally:
                    backfill_queue.task_done()

        if backfill_enabled:
            backfill_workers = [asyncio.create_task(_backfill_worker()) for _ in range(2)]

        normal_completion = False
        try:
            for idx, track in enumerate(tracks):
                if self._abort_job or self._stop_event.is_set():
                    return ""
                await self._wait_if_paused()
                iter_t0 = time.monotonic()

                self.snapshot.track_label = f"{track.title} — {track.artists}"
                self.snapshot.track_isrc = track.isrc or "None"
                self.snapshot.track_cover_url = track.album_image_url or ""
                self.snapshot.source_provider = ""
                self.snapshot.audio_spec = ""
                cached = cached_map.get(track.spotify_uri)
                upgrading_cached = False
                upgrade_local_hit = None
                if cached and auto_upgrade:
                    cand_local = await loop.run_in_executor(
                        self.executor, self.local_index.find, track
                    )
                    if cand_local is not None and is_higher_quality_than_cached(
                        cand_local, cached, track.duration_ms
                    ):
                        upgrading_cached = True
                        upgrade_local_hit = cand_local

                if cached and not upgrading_cached:
                    cached_size = int(cached.get("file_size_bytes") or 0)
                    if lib_dir and (backfill_enabled or sync_local_pl):
                        existing_local = await loop.run_in_executor(
                            self.executor, self.local_index.find, track
                        )
                        if existing_local is not None:
                            local_path = existing_local.path
                            if lib_layout == "vault":
                                local_path = await loop.run_in_executor(
                                    self.executor,
                                    lambda t=track, p=local_path: self.local_index.promote_to_vault(
                                        lib_dir, t, p, layout="vault"
                                    ),
                                )
                            local_ordered_tracks.append((track, local_path))
                        elif backfill_enabled and 0 < cached_size <= MAX_BOT_GETFILE_BYTES:
                            await backfill_queue.put((track, str(cached["backend_file_id"])))
                        elif backfill_enabled and cached_size > MAX_BOT_GETFILE_BYTES:
                            backfill_skipped_oversize += 1
                    playlist_cached += 1
                    self.snapshot.cached += 1
                    self.snapshot.stage = "Reusing #backend cache"
                    self.snapshot.track_size_label = (
                        _fmt_bytes_short(cached_size) if cached_size > 0 else "Cached"
                    )
                    self._reset_file_transfer("CACHED")
                    _update_eta(idx, iter_t0, min_sec=0.02)
                    if track.spotify_uri not in old_uris:
                        diff_lines.append(
                            f"~ {html.escape(track.title)} — {html.escape(track.artists)} (cached)"
                        )
                        fe_added.append(f"{track.title} — {track.artists}")
                    resolved_targets.append(
                        TargetTrackRef(
                            position=len(resolved_targets),
                            spotify_uri=track.spotify_uri,
                            backend_file_id=cached["backend_file_id"],
                            file_size_bytes=cached_size,
                        )
                    )
                    self.push_snapshot()
                    continue

                local_master_path: Path | None = None
                if upgrading_cached and upgrade_local_hit is not None:
                    self.snapshot.track_size_label = "Pending"
                    self.snapshot.phase = "converting"
                    self.snapshot.stage = "Converting"
                    self._reset_file_transfer("PREP")
                    self.push_snapshot()
                    try:
                        media = await loop.run_in_executor(
                            self.executor,
                            lambda hit=upgrade_local_hit: self._prepare_local_media(
                                job_id,
                                track,
                                hit.path,
                                self._make_transfer_cb(loop),
                                is_lossless=hit.is_lossless,
                                rich_metadata=self._rich_metadata,
                            ),
                        )
                        m_upg = MatchResult(
                            video_id="",
                            url="",
                            source="local",
                            score=100.0,
                            matched_title=upgrade_local_hit.path.name,
                        )
                        self.emit(
                            "MATCH",
                            f"UPGRADE {media.codec_label} · {track.title} ({upgrade_local_hit.path.name})",
                        )
                        self.snapshot.track_meta = f"UPGRADE · {media.codec_label}"
                        prep_kind, prep_info = "ok", m_upg
                        local_master_path = upgrade_local_hit.path
                    except Exception as exc:
                        self.emit(
                            "WARN",
                            f"Local quality upgrade prep failed ({upgrade_local_hit.path.name}): {exc}; keeping cached track",
                        )
                        cached_size = int(cached.get("file_size_bytes") or 0) if cached else 0
                        playlist_cached += 1
                        self.snapshot.cached += 1
                        resolved_targets.append(
                            TargetTrackRef(
                                position=len(resolved_targets),
                                spotify_uri=track.spotify_uri,
                                backend_file_id=cached["backend_file_id"],
                                file_size_bytes=cached_size,
                            )
                        )
                        _update_eta(idx, iter_t0, min_sec=0.05)
                        self.push_snapshot()
                        continue
                elif idx in prefetch_queue:
                    task = prefetch_queue.pop(idx)
                    if not task.done():
                        self.snapshot.track_size_label = "Pending"
                        self.snapshot.phase = "downloading"
                        self.snapshot.stage = "Downloading"
                        self._reset_file_transfer("DL")
                        self.push_snapshot()
                    prep_kind, prep_info, media, local_master_path = await task
                    if prep_kind in ("ok", "bot_check", "dl_fail"):
                        m_obj = prep_info[0] if isinstance(prep_info, tuple) else prep_info
                        isrc_tag = f" · {track.isrc}" if track.isrc else ""
                        if m_obj.source == "local":
                            codec_tag = media.codec_label if media else "LOCAL"
                            self.emit(
                                "MATCH",
                                f"LOCAL {codec_tag} · {track.title}{isrc_tag} ({m_obj.matched_title})",
                            )
                            self.snapshot.track_meta = f"LOCAL · {codec_tag}"
                        elif not m_obj.video_id:
                            self.emit(
                                "MATCH",
                                f"{m_obj.source.upper()} · {track.title}{isrc_tag}",
                            )
                            self.snapshot.track_meta = m_obj.source.upper()
                        else:
                            self.emit(
                                "MATCH",
                                f"{m_obj.source.upper()} {m_obj.score:.0f}% · {track.title}{isrc_tag} (yt:{m_obj.video_id})",
                            )
                            self.snapshot.track_meta = f"{m_obj.source.upper()} · yt:{m_obj.video_id}"
                else:
                    self.snapshot.track_size_label = "Pending"
                    self.snapshot.phase = "downloading"
                    self.snapshot.stage = "Downloading"
                    self._reset_file_transfer("-")
                    self.push_snapshot()

                    local_hit = await loop.run_in_executor(self.executor, self.local_index.find, track)
                    prep_kind = ""
                    prep_info = None
                    media = None
                    if local_hit is not None:
                        isrc_tag = f" · {track.isrc}" if track.isrc else ""
                        self.snapshot.phase = "converting"
                        self.snapshot.stage = "Converting"
                        self._reset_file_transfer("PREP")
                        self.push_snapshot()
                        try:
                            media = await loop.run_in_executor(
                                self.executor,
                                lambda: self._prepare_local_media(
                                    job_id,
                                    track,
                                    local_hit.path,
                                    self._make_transfer_cb(loop),
                                    is_lossless=local_hit.is_lossless,
                                    rich_metadata=self._rich_metadata,
                                ),
                            )
                            m_local = MatchResult(
                                video_id="",
                                url="",
                                source="local",
                                score=100.0,
                                matched_title=local_hit.path.name,
                            )
                            self.emit(
                                "MATCH",
                                f"LOCAL {media.codec_label} · {track.title}{isrc_tag} ({local_hit.path.name})",
                            )
                            self.snapshot.track_meta = f"LOCAL · {media.codec_label}"
                            prep_kind, prep_info = "ok", m_local
                            local_master_path = local_hit.path
                        except Exception as exc:
                            self.emit(
                                "WARN",
                                f"Local file prep failed ({local_hit.path.name}): {exc}; falling back to network",
                            )
                            media = None

                    if prep_kind != "ok" and self.lossless_engine.enabled:
                        self.snapshot.phase = "downloading"
                        self.snapshot.stage = "Downloading"
                        self._reset_file_transfer("DL")
                        self.push_snapshot()
                        ll_hit = await loop.run_in_executor(
                            self.executor,
                            _try_lossless_engine,
                            track,
                            self._make_transfer_cb(loop),
                        )
                        if ll_hit is not None:
                            ll_match, media, prov_name = ll_hit
                            self.emit(
                                "MATCH",
                                f"LOSSLESS ({prov_name}) · {track.title}",
                            )
                            self.snapshot.source_provider = prov_name
                            self.snapshot.audio_spec = media.audio_spec or media.codec_label
                            self.snapshot.track_meta = f"{prov_name} · {self.snapshot.audio_spec}"
                            prep_kind, prep_info = "ok", ll_match
                            local_master_path = media.local_master_path

                    if prep_kind != "ok":
                        match, reason = await loop.run_in_executor(
                            self.executor, self.matcher.match, track
                        )
                        if not match:
                            prep_kind, prep_info, media = "match_fail", reason, None
                        else:
                            isrc_tag = f" · {track.isrc}" if track.isrc else ""
                            self.emit(
                                "MATCH",
                                f"{match.source.upper()} {match.score:.0f}% · {track.title}{isrc_tag} (yt:{match.video_id})",
                            )
                            self.snapshot.phase = "downloading"
                            self.snapshot.stage = "Downloading"
                            self.snapshot.track_meta = f"{match.source.upper()} · yt:{match.video_id}"
                            self._reset_file_transfer("DL")
                            self.push_snapshot()
                            dl_track = (
                                replace(track, album_image_url=match.thumb_url)
                                if not track.album_image_url and match.thumb_url
                                else track
                            )
                            transfer_cb = self._make_transfer_cb(loop)
                            try:
                                media = await loop.run_in_executor(
                                    self.executor,
                                    lambda: self._download_media(
                                        job_id,
                                        dl_track,
                                        match.url,
                                        transfer_cb,
                                        rich_metadata=self._rich_metadata,
                                    ),
                                )
                                prep_kind, prep_info = "ok", match
                            except BotCheckError as exc:
                                prep_kind, prep_info, media = "bot_check", (match, str(exc)), None
                            except Exception as exc:
                                alt = (
                                    await loop.run_in_executor(
                                        self.executor,
                                        lambda: self.matcher.find_ytdlp_fallback(
                                            track,
                                            exclude_video_ids={match.video_id}
                                            if match.video_id
                                            else None,
                                        ),
                                    )
                                    if match.source != "ytdlp"
                                    else None
                                )
                                if alt is not None:
                                    self.emit(
                                        "MATCH",
                                        f"YTDLP-FALLBACK {alt.score:.0f}% · {track.title} (yt:{alt.video_id})",
                                    )
                                    alt_track = (
                                        replace(track, album_image_url=alt.thumb_url)
                                        if not track.album_image_url and alt.thumb_url
                                        else track
                                    )
                                    try:
                                        media = await loop.run_in_executor(
                                            self.executor,
                                            lambda: self._download_media(
                                                job_id,
                                                alt_track,
                                                alt.url,
                                                transfer_cb,
                                                rich_metadata=self._rich_metadata,
                                            ),
                                        )
                                        prep_kind, prep_info = "ok", alt
                                    except BotCheckError as bot_exc:
                                        prep_kind, prep_info, media = (
                                            "bot_check",
                                            (alt, str(bot_exc)),
                                            None,
                                        )
                                    except Exception as alt_exc:
                                        prep_kind, prep_info, media = (
                                            "dl_fail",
                                            (alt, str(alt_exc)[:180]),
                                            None,
                                        )
                                else:
                                    prep_kind, prep_info, media = "dl_fail", (match, str(exc)[:180]), None

                if prep_kind == "match_fail":
                    reason = str(prep_info)
                    self.snapshot.failed += 1
                    playlist_failed += 1
                    self.emit("WARN", f"{track.title} · {reason} -> #dead-letter")
                    await self.worker.report_dead_letter(
                        {
                            "playlist_slug": slug,
                            "playlist_name": display_name,
                            "spotify_uri": track.spotify_uri,
                            "title": track.title,
                            "artists": track.artists,
                            "isrc": track.isrc,
                            "duration_ms": track.duration_ms,
                            "reason": reason,
                        }
                    )
                    _schedule_prefetches(idx)
                    _update_eta(idx, iter_t0)
                    self.push_snapshot()
                    continue

                if prep_kind == "bot_check":
                    # Stop lookahead immediately so queued tracks do not hammer YouTube during sign-in gate
                    await _cancel_all_prefetches()
                    match, bot_err = prep_info
                    dl_track = (
                        replace(track, album_image_url=match.thumb_url)
                        if not track.album_image_url and match.thumb_url
                        else track
                    )
                    transfer_cb = self._make_transfer_cb(loop)
                    while True:
                        self.snapshot.paused = True
                        self.snapshot.pause_reason = "YouTube Sign-In Check"
                        self.snapshot.stage = "Paused · YouTube Sign-In Check"
                        self._reset_file_transfer("-")
                        self.emit(
                            "WARN",
                            f"YouTube sign-in check triggered on '{track.title}'. Refresh cookies in Settings or config.json, then press Resume. ({bot_err})",
                        )
                        try:
                            await self.worker.send_alert(
                                "bot_check",
                                "YouTube Sign-In Check",
                                f"Paused on '{track.title}' in {display_name}: {bot_err}",
                                job_id=job_id,
                            )
                        except Exception:
                            pass
                        self.push_snapshot()
                        await self._wait_if_paused()
                        if self._abort_job or self._stop_event.is_set():
                            return ""
                        self.snapshot.pause_reason = ""
                        self._reload_cookies_config()
                        self.snapshot.phase = "downloading"
                        self.snapshot.stage = "Downloading"
                        self._reset_file_transfer("DL")
                        self.push_snapshot()
                        try:
                            media = await loop.run_in_executor(
                                self.executor,
                                lambda: self._download_media(
                                    job_id,
                                    dl_track,
                                    match.url,
                                    transfer_cb,
                                    rich_metadata=self._rich_metadata,
                                ),
                            )
                            prep_kind, prep_info = "ok", match
                            break
                        except BotCheckError as exc:
                            bot_err = str(exc)
                        except Exception as exc:
                            prep_kind, prep_info, media = "dl_fail", (match, str(exc)[:180]), None
                            break

                if prep_kind == "dl_fail" or media is None:
                    dl_failed_reason = (
                        prep_info[1] if isinstance(prep_info, tuple) else "Download failed"
                    )
                    self.snapshot.failed += 1
                    playlist_failed += 1
                    self.emit("WARN", f"Download failed ({track.title}): {dl_failed_reason}")
                    await self.worker.report_dead_letter(
                        {
                            "playlist_slug": slug,
                            "playlist_name": display_name,
                            "spotify_uri": track.spotify_uri,
                            "title": track.title,
                            "artists": track.artists,
                            "isrc": track.isrc,
                            "duration_ms": track.duration_ms,
                            "reason": dl_failed_reason or "Download failed",
                        }
                    )
                    _schedule_prefetches(idx)
                    _update_eta(idx, iter_t0)
                    self.push_snapshot()
                    continue

                match = prep_info
                try:
                    # Maintain configurable lookahead while uploading current track to Telegram
                    _schedule_prefetches(idx)

                    # Commit local FLAC vault copy BEFORE Telegram upload so local archive is always durable
                    final_local_path: Path | None = local_master_path
                    if lib_dir:
                        if match.source == "local" and local_master_path is not None:
                            pass
                        elif backfill_enabled:
                            archive_source = media.local_master_path or media.audio_path
                            mirrored = await loop.run_in_executor(
                                self.executor,
                                lambda tr=track, ap=archive_source: self._mirror_audio_to_local(
                                    tr, src_path=ap, playlist_name=display_name
                                ),
                            )
                            if mirrored is not None:
                                final_local_path = mirrored
                                local_extra_managed.add(mirrored)
                        if final_local_path is not None:
                            local_ordered_tracks.append((track, final_local_path))

                    if match.source in ("mirror", "account") or (
                        match.source == "local" and media.codec_label.startswith("ALAC")
                    ):
                        self.snapshot.lossless_count += 1
                        if not self.snapshot.source_provider:
                            self.snapshot.source_provider = (
                                match.matched_title if match.source in ("mirror", "account") else "Local FLAC Vault"
                            )
                        if not self.snapshot.audio_spec:
                            self.snapshot.audio_spec = media.audio_spec or media.codec_label
                    else:
                        self.snapshot.fallback_count += 1
                        self.snapshot.source_provider = "YouTube Music"
                        self.snapshot.audio_spec = media.codec_label

                    size_str = _fmt_bytes_short(media.file_size_bytes)
                    self.snapshot.phase = "uploading"
                    self.snapshot.stage = "Uploading"
                    self.snapshot.track_size_label = size_str
                    self.snapshot.track_meta = f"{self.snapshot.audio_spec} · {size_str}"
                    self._reset_file_transfer("UP")
                    self.snapshot.file_total_bytes = media.file_size_bytes
                    self.push_snapshot()
                    caption = format_backend_caption(
                        track,
                        match_source=match.source,
                        playlist_name=display_name,
                        file_size_bytes=media.file_size_bytes,
                        score=match.score,
                        video_id=match.video_id or None,
                        yt_url=match.url or None,
                        codec_label=media.codec_label,
                    )
                    up = await self.tg.upload_to_backend(
                        be_chat,
                        be_topic,
                        audio_path=media.audio_path,
                        thumb_path=media.thumb_path,
                        title=track.title,
                        performer=track.artists,
                        duration_sec=media.duration_sec,
                        caption=caption,
                        on_progress=self._apply_transfer_progress,
                    )
                    self.emit(
                        "BACKEND",
                        f"#{up.message_id} · {track.title} · {_fmt_bytes_short(up.file_size_bytes)}",
                    )
                    prev_cached_entry = cached if upgrading_cached else (
                        replace_backend.get(track.spotify_uri) if replace_backend else None
                    )
                    cached_map[track.spotify_uri] = {
                        "backend_file_id": up.file_id,
                        "backend_msg_id": up.message_id,
                        "file_size_bytes": up.file_size_bytes,
                        "match_source": match.source,
                        "title": track.title,
                        "artists": track.artists,
                        "duration_ms": track.duration_ms,
                    }
                    pending_track_commits.append(
                        {
                            "spotify_uri": track.spotify_uri,
                            "isrc": track.isrc,
                            "title": track.title,
                            "artists": track.artists,
                            "album": track.album or None,
                            "duration_ms": track.duration_ms,
                            "yt_video_id": match.video_id or None,
                            "backend_file_id": up.file_id,
                            "backend_msg_id": up.message_id,
                            "file_size_bytes": up.file_size_bytes,
                            "match_source": match.source,
                        }
                    )
                    if prev_cached_entry:
                        stale_id = self._stale_backend_msg_id(
                            prev_cached_entry, up.message_id, now_ts
                        )
                        if stale_id:
                            stale_be_msg_ids.append(stale_id)
                        else:
                            old_bid = prev_cached_entry.get("backend_msg_id")
                            if old_bid and int(old_bid) > 0 and int(old_bid) != up.message_id:
                                self._stale_backend_48h_count += 1

                    if upgrading_cached:
                        upgraded_uris.add(track.spotify_uri)
                        upgraded_file_ids[track.spotify_uri] = up.file_id
                        fe_upgraded.append(f"{track.title} — {track.artists}")
                        diff_lines.append(
                            f"^ {html.escape(track.title)} — {html.escape(track.artists)} ({html.escape(media.codec_label)})"
                        )
                    else:
                        fe_added.append(f"{track.title} — {track.artists}")
                        diff_lines.append(f"+ {html.escape(track.title)} — {html.escape(track.artists)}")

                    # Batch D1 track commits (every 10 tracks or 15s) to cut Worker calls & auth_nonces by ~90%
                    should_flush = (
                        len(pending_track_commits) >= commit_batch_size
                        or (time.monotonic() - last_commit_ts) >= commit_max_age_sec
                    )
                    if should_flush and (active_commit_task is None or active_commit_task.done()):
                        if active_commit_task is not None and active_commit_task.done():
                            await active_commit_task
                        active_commit_task = asyncio.create_task(_flush_pending_commits())

                    playlist_uploaded += 1
                    self.snapshot.uploaded += 1
                    resolved_targets.append(
                        TargetTrackRef(
                            position=len(resolved_targets),
                            spotify_uri=track.spotify_uri,
                            backend_file_id=up.file_id,
                            file_size_bytes=up.file_size_bytes,
                        )
                    )
                finally:
                    media.cleanup()
                    _update_eta(idx, iter_t0)
                    self.push_snapshot()
            normal_completion = True
        finally:
            await _cancel_all_prefetches()
            if active_commit_task is not None:
                try:
                    await active_commit_task
                except Exception as exc:
                    self.emit("WARN", f"Deferred track commit check: {exc}")
            if backfill_workers:
                for _ in backfill_workers:
                    await backfill_queue.put(None)
                await asyncio.gather(*backfill_workers, return_exceptions=True)
            if backfill_skipped_oversize > 0:
                self.emit(
                    "INFO",
                    f"Skipped local getFile backfill for {backfill_skipped_oversize} track"
                    f"{'s' if backfill_skipped_oversize != 1 else ''} > 19 MB "
                    f"(Telegram 20 MB bot download limit); #backend file_ids reused in Telegram",
                )
            if not normal_completion and pending_track_commits:
                try:
                    await _flush_pending_commits(raise_on_error=False)
                except Exception:
                    pass

        # P0 Safety Gate: Guarantee every uploaded track exists in D1 BEFORE mutating Frontend topics
        if pending_track_commits:
            await _flush_pending_commits(raise_on_error=True)

        # Sync local ordered playlist folder / manifest / optional .m3u8
        if sync_local_pl and lib_dir:
            ordered_for_disk: list[tuple[CsvTrack, Path]] = []
            local_by_uri = {tr.spotify_uri: p for tr, p in local_ordered_tracks}
            local_by_uri.update(backfilled_paths)
            for tr in tracks:
                p = local_by_uri.get(tr.spotify_uri)
                if p is not None and p.exists():
                    ordered_for_disk.append((tr, p))
            if ordered_for_disk:
                try:
                    await loop.run_in_executor(
                        self.executor,
                        lambda: sync_local_playlist(
                            lib_dir,
                            display_name,
                            ordered_for_disk,
                            layout=lib_layout,
                            playlist_slug=slug,
                            previous_display_name=previous_display_name,
                            extra_managed_paths=local_extra_managed,
                            write_m3u8=write_m3u8,
                        ),
                    )
                except Exception as exc:
                    self.emit("WARN", f"Local playlist folder sync skipped ({display_name}): {exc}")

        # Cross-playlist upgrade fan-out: update any OTHER active playlists containing upgraded tracks in-place
        if upgraded_file_ids:
            try:
                await self._fanout_upgraded_tracks(upgraded_file_ids, slug, fe_chat)
            except Exception as exc:
                self.emit("WARN", f"Cross-playlist upgrade fan-out skipped: {exc}")

        plan = plan_bundle_update(
            existing_refs,
            resolved_targets,
            force_full_rotation=force_rotation,
            force_republish_all=force_republish_all,
            force_dirty_uris=upgraded_uris if upgraded_uris else None,
            allow_in_place_edit=(
                old_thread_id is not None and not previous_slug and not force_republish_all
            ),
        )

        if plan.republish_count == 0 and old_thread_id is not None and not previous_slug:
            return ""

        total_size = sum(t.file_size_bytes for t in resolved_targets)
        total_duration_ms = sum(t.duration_ms for t in tracks if t.spotify_uri in {rt.spotify_uri for rt in resolved_targets})
        lossless_count = sum(
            1
            for rt in resolved_targets
            if str(cached_map.get(rt.spotify_uri, {}).get("match_source") or "").lower()
            in ("local", "lossless", "mirror", "account")
            and rt.file_size_bytes >= 12 * 1024 * 1024
        )
        playlist_stats = {
            "cached": playlist_cached,
            "uploaded": playlist_uploaded,
            "removed": removed_count,
            "failed": playlist_failed,
        }

        # Surgical in-place editMessageMedia fast path (<= 10 track swaps, bypasses 48h delete cutoff)
        if plan.in_place_edits and old_thread_id is not None and not previous_slug:
            self.snapshot.prefix_note = (
                f"In-Place Surgical Swap ({len(plan.in_place_edits)} track{'s' if len(plan.in_place_edits) != 1 else ''})"
            )
            self.push_snapshot()

            async def _on_edit(e_idx: int, e_tot: int) -> None:
                self.snapshot.stage = f"Swapping Track {e_idx} / {e_tot} In-Place"
                self.emit("PUBLISH", f"Swapped track {e_idx}/{e_tot} in {display_name}")
                self.push_snapshot()

            try:
                await apply_in_place_edits(
                    self.tg,
                    fe_chat,
                    existing_refs,
                    plan.in_place_edits,
                    on_edit_done=_on_edit,
                )
                now_stamp = int(time.time())
                patches = [
                    {
                        "position": old_ref.position,
                        "spotify_uri": new_t.spotify_uri,
                        "posted_at": now_stamp,
                    }
                    for old_ref, new_t in plan.in_place_edits
                ]
                await self.worker.patch_playlist_tracks(
                    {
                        "slug": slug,
                        "display_name": display_name,
                        "csv_sha256": csv_sha256 if playlist_failed == 0 else "",
                        "total_size_bytes": total_size,
                        "notify": True,
                        "stats": playlist_stats,
                        "patches": patches,
                    }
                )
                self._frontend_report_sections.append(
                    {
                        "slug": slug,
                        "display_name": display_name,
                        "thread_id": old_thread_id,
                        "added": fe_added[:40],
                        "removed": fe_removed[:40],
                        "upgraded": fe_upgraded[:40],
                    }
                )
                delta_tag = f"~{len(plan.in_place_edits)} swapped"
                body = "\n".join(diff_lines[:60]) if diff_lines else ""
                if len(diff_lines) > 60:
                    body += f"\n… and {len(diff_lines) - 60} more"
                return (
                    f"<b>{html.escape(display_name)}</b> · <code>{delta_tag}</code>\n"
                    f"<blockquote expandable>{body}</blockquote>"
                    if body
                    else f"<b>{html.escape(display_name)}</b> · <code>{delta_tag}</code>"
                )
            except Exception as exc:
                self.emit(
                    "WARN",
                    f"In-place editMessageMedia failed on {display_name} ({exc}); falling back to bundle update",
                )
                plan = plan_bundle_update(
                    existing_refs,
                    resolved_targets,
                    force_full_rotation=force_rotation,
                    force_dirty_uris=upgraded_uris if upgraded_uris else None,
                    allow_in_place_edit=False,
                )

        if plan.needs_topic_rotation and old_thread_id is not None and not pre_approved_rotation:
            est_min = max(1, (len(resolved_targets) + 19) // 20)
            dec = await self._await_confirmation(
                "Topic Rotation Required",
                display_name,
                (
                    f"<b>Topic Rotation Required · {html.escape(display_name)}</b>\n"
                    "<i>This edit affects tracks older than 47 hours, which Telegram blocks bots from deleting in place.</i>\n\n"
                    f"<b>Tracks to Republish</b> · <code>{len(resolved_targets)} tracks</code>\n"
                    f"<b>Estimated Time</b> · <code>~{est_min} minutes</code>\n"
                    "<i>Melora will build a fresh topic from Backend in exact CSV order, then replace the old topic with zero downtime.</i>"
                ),
                "Rotate Topic",
                "Skip Playlist",
            )
            if dec != "ok":
                self.emit("WARN", f"Topic rotation skipped for {display_name}")
                return f"<b>{html.escape(display_name)}</b> · <i>Rotation skipped</i>"

        elif (
            not plan.needs_topic_rotation
            and reorder_guard > 0
            and plan.republish_count > reorder_guard
            and len(plan.stale_msg_ids) > 0
        ):
            est_min = max(1, (plan.republish_count + 19) // 20)
            dec = await self._await_confirmation(
                "Reorder Guard",
                display_name,
                (
                    f"<b>Reorder Guard · {html.escape(display_name)}</b>\n"
                    f"<i>This edit requires republishing</i> <code>{plan.republish_count} tracks</code> "
                    f"<i>(~{est_min} min) to maintain exact CSV order.</i>"
                ),
                "Continue Sync",
                "Skip Playlist",
            )
            if dec != "ok":
                return f"<b>{html.escape(display_name)}</b> · <i>Reorder skipped</i>"

        published_in_topic = 0

        async def _on_bundle(b_idx: int, b_tot: int, count: int) -> None:
            nonlocal published_in_topic
            published_in_topic += count
            if needs_rotation_now:
                self.snapshot.phase = "rotating_topic"
                self.snapshot.stage = "Topic Rotation"
            elif force_republish_all:
                self.snapshot.phase = "republishing"
                self.snapshot.stage = "Republishing Tracks"
            else:
                self.snapshot.phase = "rotating_topic"
                self.snapshot.stage = "Topic Rotation"
            self.snapshot.track_label = ""
            if len(resolved_targets) > 0:
                self.snapshot.done = min(len(resolved_targets), published_in_topic)
                self.snapshot.total = len(resolved_targets)
            rem_batches = max(0, b_tot - b_idx)
            self.snapshot.eta_label = (
                f"~{max(1, (rem_batches * 32 + 59) // 60)}m" if rem_batches > 0 else "Finalizing..."
            )
            self.emit("PUBLISH", f"Published {published_in_topic}/{len(resolved_targets)} tracks to {display_name}")
            self.push_snapshot()

        if not resolved_targets and old_thread_id is None:
            self.emit(
                "WARN",
                f"Skipped topic creation for {display_name} (0 tracks resolved; {playlist_failed} failed)",
            )
            return (
                f"<b>{html.escape(display_name)}</b> · "
                f"<i>Skipped ({playlist_failed} failed)</i>"
            )

        created_header_msg_id: int | None = None

        def _on_header_created(msg_id: int) -> None:
            nonlocal created_header_msg_id
            created_header_msg_id = msg_id

        async def _commit_full_playlist(target_tid: int, rows_payload: list[dict[str, Any]]) -> None:
            commit_body: dict[str, Any] = {
                "slug": slug,
                "previous_slug": previous_slug,
                "display_name": display_name,
                "frontend_thread_id": target_tid,
                "status": "active",
                "csv_sha256": csv_sha256 if playlist_failed == 0 else "",
                "total_size_bytes": total_size,
                "tracks": rows_payload,
                "notify": True,
                "stats": playlist_stats,
            }
            if created_header_msg_id is not None:
                commit_body["header_msg_id"] = created_header_msg_id
            await self.worker.commit_playlist(commit_body)

        needs_rotation_now = plan.needs_topic_rotation or old_thread_id is None
        if not needs_rotation_now and plan.stale_msg_ids:
            if force_republish_all:
                self.snapshot.phase = "clearing_messages"
                self.snapshot.stage = "Clearing Existing Messages"
                self.snapshot.track_label = ""
                self.snapshot.done = 0
                self.snapshot.total = len(resolved_targets)
                self.snapshot.prefix_note = "In-Place Replacement (<47h)"
                self.push_snapshot()
                await self._push_stage_heartbeat()
            try:
                await self.tg.delete_messages_batched(fe_chat, plan.stale_msg_ids)
                self.emit(
                    "BUNDLE", f"Wiped {len(plan.stale_msg_ids)} stale tail msgs via deleteMessages"
                )
            except RuntimeError as exc:
                if "can't be deleted" in str(exc).lower():
                    self.emit(
                        "WARN",
                        f"48h Telegram delete cutoff hit on {display_name}; falling back to Zero-Downtime Rotation",
                    )
                    needs_rotation_now = True
                else:
                    raise

        old_topic_delete_warning: str | None = None
        icon_fallback_note: str | None = None

        if needs_rotation_now:
            self.snapshot.prefix_note = "Zero-Downtime Topic Rotation"
            self.push_snapshot()
            syncing_header_html = format_playlist_header_html(
                slug=slug,
                display_name=display_name,
                track_count=len(resolved_targets),
                lossless_count=lossless_count,
                total_duration_ms=total_duration_ms,
                total_size_bytes=total_size,
                description=playlist_description,
                syncing=True,
            )
            final_header_html = format_playlist_header_html(
                slug=slug,
                display_name=display_name,
                track_count=len(resolved_targets),
                lossless_count=lossless_count,
                total_duration_ms=total_duration_ms,
                total_size_bytes=total_size,
                description=playlist_description,
                syncing=False,
            )

            async def _on_rotation_stage(phase_key: str, stage_label: str) -> None:
                self.snapshot.phase = phase_key
                self.snapshot.stage = stage_label
                self.snapshot.track_label = ""
                if phase_key == "creating_topic":
                    self.snapshot.done = 0
                    self.snapshot.total = len(resolved_targets)
                elif phase_key == "deleting_old_topic":
                    self.snapshot.done = len(resolved_targets)
                    self.snapshot.total = len(resolved_targets)
                    self.snapshot.eta_label = "Removing old topic..."
                self.push_snapshot()
                await self._push_stage_heartbeat()

            def _on_old_delete_err(exc: Exception) -> None:
                nonlocal old_topic_delete_warning
                old_topic_delete_warning = (
                    f"Old topic #{old_thread_id} could not be deleted ({str(exc)[:120]}). "
                    "Verify Melora has Manage Topics and Delete Messages admin rights in Frontend."
                )
                self.emit("WARN", old_topic_delete_warning)

            def _on_icon_fallback(exc: Exception) -> None:
                nonlocal icon_fallback_note
                icon_fallback_note = (
                    "Previous custom emoji was rejected by Telegram Bot API; "
                    "created with mood color (pick an official icon via /playlists -> Set Icon)."
                )
                self.emit("WARN", f"{display_name}: {icon_fallback_note} ({str(exc)[:100]})")

            thread_id, all_rows = await execute_zero_downtime_rotation(
                self.tg,
                fe_chat,
                old_thread_id,
                display_name,
                resolved_targets,
                topic_icons=topic_icons,
                icon_custom_emoji_id=playlist_icon_custom_emoji_id,
                header_html=syncing_header_html,
                final_header_html=final_header_html,
                on_header_created=_on_header_created,
                on_bundle_sent=_on_bundle,
                on_before_delete_old=_commit_full_playlist,
                on_stage=_on_rotation_stage,
                on_old_topic_delete_error=_on_old_delete_err,
                on_icon_fallback=_on_icon_fallback,
            )
            synced_count = len(all_rows)
        else:
            thread_id = old_thread_id
            assert thread_id is not None
            if force_republish_all:
                self.snapshot.phase = "republishing"
                self.snapshot.stage = "Republishing Tracks"
                self.snapshot.track_label = ""
                self.snapshot.prefix_note = "In-Place Replacement (<47h)"
                self.snapshot.done = 0
                self.snapshot.total = len(resolved_targets)
                self.push_snapshot()
                await self._push_stage_heartbeat()
            else:
                intact_bundles = plan.unchanged_prefix_count // 10
                self.snapshot.prefix_note = (
                    f"Bundles 0-{max(0, intact_bundles - 1)} intact · Tail from #{plan.unchanged_prefix_count}"
                )
                self.push_snapshot()
            new_tail_rows = await publish_bundles_to_topic(
                self.tg,
                fe_chat,
                thread_id,
                plan.tail_targets,
                start_position=plan.unchanged_prefix_count,
                on_bundle_sent=_on_bundle,
            )
            if force_republish_all:
                self.snapshot.phase = "updating_header"
                self.snapshot.stage = "Updating Pinned Header"
                self.snapshot.eta_label = "Finalizing..."
                self.push_snapshot()
                await self._push_stage_heartbeat()
            if previous_slug:
                preserved = [
                    {
                        "position": e.position,
                        "spotify_uri": e.spotify_uri,
                        "frontend_msg_id": e.frontend_msg_id,
                        "bundle_index": e.bundle_index,
                        "posted_at": e.posted_at,
                    }
                    for e in existing_refs
                    if e.position < plan.unchanged_prefix_count
                ]
                await _commit_full_playlist(thread_id, preserved + new_tail_rows)
                synced_count = len(preserved) + len(new_tail_rows)
            else:
                # Incremental tail-only D1 write preserves intact prefix rows cleanly
                synced_count = len(resolved_targets)
                await self.worker.commit_playlist(
                    {
                        "slug": slug,
                        "previous_slug": None,
                        "display_name": display_name,
                        "frontend_thread_id": thread_id,
                        "status": "active",
                        "csv_sha256": csv_sha256 if playlist_failed == 0 else "",
                        "total_size_bytes": total_size,
                        "replace_from_position": plan.unchanged_prefix_count,
                        "track_count": synced_count,
                        "tracks": new_tail_rows,
                        "notify": True,
                        "stats": playlist_stats,
                    }
                )

        if fe_added or fe_removed or fe_upgraded:
            self._frontend_report_sections.append(
                {
                    "slug": slug,
                    "display_name": display_name,
                    "thread_id": thread_id,
                    "added": fe_added[:40],
                    "removed": fe_removed[:40],
                    "upgraded": fe_upgraded[:40],
                }
            )

        notes_suffix = ""
        if icon_fallback_note:
            notes_suffix += f"\n<b>Icon Note</b> · <i>{html.escape(icon_fallback_note)}</i>"
        if old_topic_delete_warning:
            notes_suffix += f"\n<b>Warning</b> · <i>{html.escape(old_topic_delete_warning)}</i>"
        if replace_backend is not None and self._stale_backend_48h_count > 0:
            notes_suffix += (
                f"\n<b>Backend Archive</b> · <code>{self._stale_backend_48h_count} superseded "
                "file(s) &gt;=48h kept in #backend (tap Rotate #backend to purge)</code>"
            )
        warn_suffix = notes_suffix
        delta_tag = f"+{len(diff_lines)}" + (f" / -{removed_count}" if removed_count else "")
        if not diff_lines:
            return (
                f"<b>{html.escape(display_name)}</b> · <code>{synced_count} tracks</code> "
                f"<i>(rebuilt in exact CSV order)</i>{warn_suffix}"
            )
        body = "\n".join(diff_lines[:60])
        if len(diff_lines) > 60:
            body += f"\n… and {len(diff_lines) - 60} more"
        return (
            f"<b>{html.escape(display_name)}</b> · <code>{delta_tag}</code>\n"
            f"<blockquote expandable>{body}</blockquote>{warn_suffix}"
        )
