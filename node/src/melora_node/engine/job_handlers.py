"""Job-type handlers (sync, soft/hard rebuild, override), rename/removal policies, and cross-playlist fan-out."""

from __future__ import annotations

import asyncio
import html
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..config import NodeConfig
from .bundler import (
    DELETE_WINDOW_SEC,
    ExistingTrackRef,
    TargetTrackRef,
    apply_in_place_edits,
    execute_zero_downtime_rotation,
    plan_bundle_update,
    publish_bundles_to_topic,
)
from .local_lib import playlist_folder_path, remove_local_playlist
from .media import BotCheckError, download_direct_audio_url, prepare_override_bytes
from .models import (
    _fmt_bytes_short,
    extract_yt_video_id,
    format_backend_caption,
    format_playlist_header_html,
)
from .parser import (
    CsvTrack,
    ParsedPlaylist,
    extract_selected_from_zip,
    parse_exportify_csv_bytes,
    slug_to_title,
)

if TYPE_CHECKING:
    from .runner import NodeRunner


class JobHandlersMixin:
    """Handlers for leased sync, rebuild, and override jobs."""

    async def _detect_rename_candidate(
        self: NodeRunner,
        pl: ParsedPlaylist,
        missing_active: dict[str, dict[str, Any]],
        missing_states: dict[str, dict[str, Any]],
    ) -> tuple[str, dict[str, Any], list[ExistingTrackRef]] | None:
        new_uris = {t.spotify_uri for t in pl.tracks}
        if not new_uris:
            return None

        # Fetch uncached missing playlist states concurrently (bounded to 4 in flight)
        uncached_slugs = [slug for slug in missing_active if slug not in missing_states]
        if len(uncached_slugs) == 1:
            only_slug = uncached_slugs[0]
            missing_states[only_slug] = await self.worker.fetch_playlist_state(
                only_slug, [], include_cached=False
            )
        elif len(uncached_slugs) > 1:
            sem = asyncio.Semaphore(4)

            async def _fetch_state(cand_slug: str) -> tuple[str, dict[str, Any]]:
                async with sem:
                    st = await self.worker.fetch_playlist_state(
                        cand_slug, [], include_cached=False
                    )
                    return cand_slug, st

            results = await asyncio.gather(*(_fetch_state(s) for s in uncached_slugs))
            for cand_slug, st in results:
                missing_states[cand_slug] = st

        best: tuple[float, str, dict[str, Any], list[ExistingTrackRef]] | None = None
        for cand_slug, cand_pl in missing_active.items():
            state = missing_states[cand_slug]
            refs = [ExistingTrackRef(**r) for r in state["playlist_tracks"]]
            old_uris = {r.spotify_uri for r in refs}
            if len(old_uris) < 3:
                continue
            overlap_old = len(new_uris & old_uris) / len(old_uris)
            overlap_new = len(new_uris & old_uris) / len(new_uris)
            if overlap_old >= 0.75 and overlap_new >= 0.50:
                score = (overlap_old + overlap_new) / 2.0
                if best is None or score > best[0]:
                    best = (score, cand_slug, cand_pl, refs)

        if best is None:
            return None

        score, cand_slug, cand_pl, refs = best
        dec = await self._await_confirmation(
            "Possible Playlist Rename",
            pl.display_name,
            (
                f"<b>Possible Playlist Rename · {html.escape(cand_pl['display_name'])}</b>\n"
                f"<code>{html.escape(cand_slug)}</code> → <code>{html.escape(pl.slug)}</code> "
                f"<i>({score * 100:.0f}% track overlap).</i>\n\n"
                "<i>Migrate existing Frontend topic and rename it cleanly, or create a new topic?</i>"
            ),
            "Migrate & Rename Topic",
            "Create New Playlist",
        )
        if dec == "ok":
            return cand_slug, cand_pl, refs
        return None

    async def _apply_removal_policy(
        self: NodeRunner,
        missing_active: dict[str, dict[str, Any]],
        policy: str,
        fe_chat: int,
    ) -> list[str]:
        sections: list[str] = []
        if policy not in ("archive", "delete") or not missing_active:
            return sections

        lib_dir = self.worker.cfg.vault_dir
        lib_layout = "playlist"
        sync_local_pl = bool(lib_dir and self.worker.cfg.mirror_playlists)

        for m_slug, m_pl in missing_active.items():
            if self._abort_job or self._stop_event.is_set():
                break
            title = str(m_pl.get("display_name") or m_slug)
            thread_id = m_pl.get("frontend_thread_id")
            if policy == "archive":
                if thread_id:
                    await self.tg.close_forum_topic(fe_chat, int(thread_id))
                await self.worker.update_playlist_status(m_slug, "archive")
                self.emit("INFO", f"Archived missing playlist: {title}")
                sections.append(
                    f"<b>{html.escape(title)}</b> · <i>Archived (removed from export)</i>"
                )
            elif policy == "delete":
                if thread_id:
                    await self.tg.delete_forum_topic(fe_chat, int(thread_id))
                await self.worker.update_playlist_status(m_slug, "delete")
                if sync_local_pl and lib_dir:
                    try:
                        remove_local_playlist(lib_dir, title, layout=lib_layout)
                    except Exception as exc:
                        self.emit("WARN", f"Local playlist cleanup skipped ({title}): {exc}")
                self.emit("WARN", f"Deleted missing playlist topic: {title}")
                sections.append(
                    f"<b>{html.escape(title)}</b> · <i>Deleted (removed from export)</i>"
                )
        return sections

    async def _fanout_upgraded_tracks(
        self: NodeRunner,
        upgraded_file_ids: dict[str, str],
        exclude_slug: str,
        fe_chat: int,
    ) -> int:
        """Propagate quality-upgraded tracks to all other active Frontend playlists via surgical editMessageMedia."""
        if not upgraded_file_ids:
            return 0
        refs = await self.worker.fetch_track_refs(
            list(upgraded_file_ids.keys()),
            exclude_slug=exclude_slug,
        )
        if not refs:
            return 0

        updates: list[dict[str, Any]] = []
        touched_playlists: set[str] = set()
        now_stamp = int(time.time())
        for ref in refs:
            if self._abort_job or self._stop_event.is_set():
                break
            uri = str(ref.get("spotify_uri") or "")
            new_fid = upgraded_file_ids.get(uri)
            msg_id = int(ref.get("frontend_msg_id") or 0)
            if not new_fid or msg_id <= 0:
                continue
            try:
                await self.tg.edit_frontend_audio(fe_chat, msg_id, new_fid)
                updates.append(
                    {
                        "playlist_slug": str(ref["playlist_slug"]).lower(),
                        "position": int(ref["position"]),
                        "posted_at": now_stamp,
                    }
                )
                touched_playlists.add(str(ref.get("display_name") or ref["playlist_slug"]))
            except Exception as exc:
                self.emit(
                    "WARN",
                    f"Cross-playlist upgrade skipped ({ref.get('display_name')} #{msg_id}): {exc}",
                )

        if updates:
            for i in range(0, len(updates), 200):
                await self.worker.touch_playlist_refs(updates[i : i + 200])
            self.emit(
                "PUBLISH",
                f"Propagated {len(updates)} quality upgrade(s) across {len(touched_playlists)} other playlist(s)",
            )
        return len(updates)

    async def _run_sync_job(
        self: NodeRunner, job: dict[str, Any], boot: dict[str, Any]
    ) -> tuple[list[str], int]:
        groups = boot["groups"]
        settings = boot["settings"]
        fe_chat = int(groups["frontendChatId"])
        be_chat = int(groups["backendChatId"])
        be_topic = int(groups["topicBackend"])
        payload = job["payload"]
        topic_icons = settings.get("topicIcons") if isinstance(settings.get("topicIcons"), dict) else None

        self.snapshot.stage = "Downloading Exportify archive"
        self.push_snapshot()
        raw = await self.tg.download_file_bytes(job["ingest_file_id"])

        playlists: list[ParsedPlaylist] = (
            extract_selected_from_zip(raw, payload["selected_files"])
            if payload.get("is_zip")
            else [parse_exportify_csv_bytes(payload["file_name"], raw)]
        )

        existing_by_slug = {p["slug"].lower(): p for p in boot["playlists"]}
        archive_slugs = {
            str(s).lower() for s in payload.get("archive_slugs", []) if isinstance(s, str)
        }
        missing_active: dict[str, dict[str, Any]] = {}
        if payload.get("is_zip") and archive_slugs:
            missing_active = {
                slug: pl_row
                for slug, pl_row in existing_by_slug.items()
                if pl_row.get("status") == "active" and slug not in archive_slugs
            }
        missing_states: dict[str, dict[str, Any]] = {}

        lib_dir = self.worker.cfg.vault_dir
        lib_layout = "playlist"
        sync_local_pl = bool(lib_dir and self.worker.cfg.mirror_playlists)
        auto_upgrade = bool(
            lib_dir
            and self.worker.cfg.auto_upgrade_lossless
            and self.local_index.entries
        )
        newest_local_sec = (
            max((e.mtime_ns for e in self.local_index.entries), default=0) // 1_000_000_000
            if auto_upgrade
            else 0
        )

        self.snapshot.playlist_total = len(playlists)
        sections: list[str] = []
        unchanged = 0

        for idx, pl in enumerate(playlists, start=1):
            if self._abort_job or self._stop_event.is_set():
                break
            await self._wait_if_paused()

            self.snapshot.playlist_idx = idx
            self.snapshot.playlist_name = pl.display_name
            self.snapshot.done = 0
            self.snapshot.total = len(pl.tracks)
            self.push_snapshot()

            db_pl = existing_by_slug.get(pl.slug)
            if pl.skipped_non_tracks > 0:
                self.emit(
                    "INFO",
                    f"{pl.display_name}: skipped {pl.skipped_non_tracks} non-track row(s)",
                )
            if not pl.tracks and not db_pl:
                skip_note = (
                    f"skipped {pl.skipped_non_tracks} non-track row(s)"
                    if pl.skipped_non_tracks > 0
                    else "0 playable tracks"
                )
                self.emit("WARN", f"Skipped {pl.display_name} ({skip_note})")
                sections.append(
                    f"<b>{html.escape(pl.display_name)}</b> · <i>Skipped ({html.escape(skip_note)})</i>"
                )
                continue
            previous_slug: str | None = None
            previous_display_name: str | None = None
            preloaded_refs: list[ExistingTrackRef] | None = None

            if not db_pl and settings.get("renameCheck", True) and missing_active:
                renamed = await self._detect_rename_candidate(pl, missing_active, missing_states)
                if renamed:
                    cand_slug, cand_pl, refs = renamed
                    db_pl = cand_pl
                    previous_slug = cand_slug
                    previous_display_name = str(cand_pl.get("display_name") or "") or None
                    preloaded_refs = refs
                    missing_active.pop(cand_slug, None)
                    if cand_pl.get("frontend_thread_id"):
                        await self.tg.edit_forum_topic(
                            fe_chat,
                            int(cand_pl["frontend_thread_id"]),
                            pl.display_name,
                        )

            display_name = (
                pl.display_name
                if previous_slug
                else (db_pl["display_name"] if db_pl else pl.display_name)
            )
            needs_local_folder = bool(
                sync_local_pl
                and lib_dir
                and not playlist_folder_path(lib_dir, display_name, layout=lib_layout).is_dir()
            )
            last_synced_at = int(db_pl.get("last_synced_at") or 0) if db_pl else 0
            has_newer_local_files = bool(auto_upgrade and newest_local_sec > last_synced_at)

            if (
                not previous_slug
                and db_pl
                and db_pl.get("last_csv_sha256") == pl.sha256
                and db_pl.get("status") == "active"
                and int(db_pl.get("track_count") or 0) == len(pl.tracks)
                and not needs_local_folder
                and not has_newer_local_files
            ):
                unchanged += 1
                self.emit("INFO", f"SHA-256 unchanged · skipped {pl.display_name}")
                continue

            state = await self.worker.fetch_playlist_state(
                previous_slug or pl.slug, [t.spotify_uri for t in pl.tracks]
            )
            existing_refs = (
                preloaded_refs
                if preloaded_refs is not None
                else [ExistingTrackRef(**r) for r in state["playlist_tracks"]]
            )
            cached_map: dict[str, dict[str, Any]] = state["cached_tracks"]

            # Safety Fuse check (> threshold % removed)
            old_uris = {r.spotify_uri for r in existing_refs}
            new_uris = {t.spotify_uri for t in pl.tracks}
            removed_uris = old_uris - new_uris
            fuse_pct = int(settings.get("massRemovalFuse", 50))
            if fuse_pct > 0 and len(old_uris) >= 5:
                drop_pct = (len(removed_uris) / len(old_uris)) * 100.0
                if drop_pct > fuse_pct:
                    dec = await self._await_confirmation(
                        "Safety Fuse Triggered",
                        display_name,
                        (
                            f"<b>Safety Fuse Triggered · {html.escape(display_name)}</b>\n"
                            f"<i>This export removes</i> <code>{len(removed_uris)} of {len(old_uris)}</code> "
                            f"<i>tracks ({drop_pct:.1f}%), exceeding your {fuse_pct}% threshold.</i>"
                        ),
                        "Confirm Removal",
                        "Keep Existing",
                    )
                    if dec != "ok":
                        self.emit("WARN", f"Skipped {display_name} due to Safety Fuse")
                        continue

            sec = await self._sync_single_playlist(
                job_id=int(job["id"]),
                slug=pl.slug,
                previous_slug=previous_slug,
                display_name=display_name,
                csv_sha256=pl.sha256,
                tracks=pl.tracks,
                existing_refs=existing_refs,
                cached_map=cached_map,
                old_thread_id=db_pl.get("frontend_thread_id") if db_pl else None,
                fe_chat=fe_chat,
                be_chat=be_chat,
                be_topic=be_topic,
                reorder_guard=int(settings.get("reorderGuard", 50)),
                force_rotation=False,
                topic_icons=topic_icons,
                previous_display_name=previous_display_name,
                playlist_description=db_pl.get("description") if db_pl else None,
                playlist_icon_custom_emoji_id=db_pl.get("icon_custom_emoji_id") if db_pl else None,
            )
            if sec:
                sections.append(sec)

        if not self._abort_job and not self._stop_event.is_set() and missing_active:
            removal_policy = str(settings.get("removalPolicy", "archive"))
            sections.extend(
                await self._apply_removal_policy(missing_active, removal_policy, fe_chat)
            )

        return sections, unchanged

    async def _run_rebuild_job(
        self: NodeRunner, job: dict[str, Any], boot: dict[str, Any], *, hard: bool
    ) -> str:
        groups = boot["groups"]
        settings = boot["settings"]
        fe_chat = int(groups["frontendChatId"])
        be_chat = int(groups["backendChatId"])
        be_topic = int(groups["topicBackend"])
        payload = job["payload"]
        slug = str(payload["playlist_slug"]).lower()
        display_name = str(payload["display_name"])
        rotation_mode = str(payload.get("rotation_mode") or "inplace").strip().lower()
        force_rotation = rotation_mode == "rotate"
        topic_icons = settings.get("topicIcons") if isinstance(settings.get("topicIcons"), dict) else None

        db_pl = next((p for p in boot["playlists"] if p["slug"].lower() == slug), None)
        if not db_pl:
            raise RuntimeError(f"Playlist {slug} not found in D1")

        self.snapshot.playlist_idx = 1
        self.snapshot.playlist_total = 1
        self.snapshot.playlist_name = display_name
        self.snapshot.queued_playlists = 0
        if hard:
            self.snapshot.phase = "downloading"
            self.snapshot.stage = "Downloading"
        elif force_rotation:
            self.snapshot.phase = "creating_topic"
            self.snapshot.stage = "New Topic Creation"
        else:
            self.snapshot.phase = "clearing_messages"
            self.snapshot.stage = "Clearing Existing Messages"
        self.snapshot.eta_label = "Calculating..."

        state = await self.worker.fetch_playlist_state(slug, [], include_cached=True)
        existing_refs = [ExistingTrackRef(**r) for r in state["playlist_tracks"]]
        all_cached = state["cached_tracks"]
        cached_map: dict[str, dict[str, Any]] = {} if hard else all_cached

        tracks = [
            CsvTrack(
                position=i,
                spotify_uri=r.spotify_uri,
                title=all_cached.get(r.spotify_uri, {}).get("title", r.spotify_uri),
                artists=all_cached.get(r.spotify_uri, {}).get("artists", "Unknown"),
                album=all_cached.get(r.spotify_uri, {}).get("album") or "",
                release_year="",
                album_image_url="",
                duration_ms=int(all_cached.get(r.spotify_uri, {}).get("duration_ms") or 180000),
                isrc=all_cached.get(r.spotify_uri, {}).get("isrc"),
            )
            for i, r in enumerate(existing_refs)
        ]

        return await self._sync_single_playlist(
            job_id=int(job["id"]),
            slug=slug,
            previous_slug=None,
            display_name=display_name,
            csv_sha256=db_pl.get("last_csv_sha256"),
            tracks=tracks,
            existing_refs=existing_refs,
            cached_map=cached_map,
            old_thread_id=db_pl.get("frontend_thread_id"),
            fe_chat=fe_chat,
            be_chat=be_chat,
            be_topic=be_topic,
            reorder_guard=0,
            force_rotation=force_rotation,
            force_republish_all=True,
            pre_approved_rotation=True,
            replace_backend=all_cached if hard else None,
            topic_icons=topic_icons,
            playlist_description=db_pl.get("description"),
            playlist_icon_custom_emoji_id=db_pl.get("icon_custom_emoji_id"),
        )

    @staticmethod
    def _stale_backend_msg_id(
        entry: dict[str, Any] | None, new_msg_id: int, now_ts: float
    ) -> int | None:
        if not entry:
            return None
        old_id = entry.get("backend_msg_id")
        if not old_id or int(old_id) <= 0 or int(old_id) == new_msg_id:
            return None
        updated_at = entry.get("updated_at")
        if updated_at is not None and (now_ts - int(updated_at)) >= DELETE_WINDOW_SEC:
            return None
        return int(old_id)

    def _reload_cookies_config(self: NodeRunner) -> None:
        """Best-effort reload of cookies_browser / cookies_file from config.json after BotCheckError pause."""
        try:
            fresh = NodeConfig.load()
            self.worker.cfg.cookies_browser = fresh.cookies_browser
            self.worker.cfg.cookies_file = fresh.cookies_file
        except Exception:
            pass

    def _mirror_audio_to_local(
        self: NodeRunner,
        track: CsvTrack,
        *,
        src_path: Path | None = None,
        raw_bytes: bytes | None = None,
        overwrite: bool = False,
        playlist_name: str | None = None,
    ) -> Path | None:
        lib_dir = self.worker.cfg.vault_dir
        if not (lib_dir and self.worker.cfg.mirror_playlists):
            return None
        try:
            return self.local_index.archive_file(
                lib_dir,
                track,
                src_path=src_path,
                raw_bytes=raw_bytes,
                overwrite=overwrite,
                layout="playlist",
                playlist_name=playlist_name,
            )
        except Exception as exc:
            self.emit("WARN", f"Local archive save failed ({track.title}): {exc}")
            return None

    async def _run_override_job(
        self: NodeRunner, job: dict[str, Any], boot: dict[str, Any]
    ) -> tuple[int | None, str]:
        groups = boot["groups"]
        settings = boot["settings"]
        fe_chat = int(groups["frontendChatId"])
        be_chat = int(groups["backendChatId"])
        be_topic = int(groups["topicBackend"])
        topic_icons = settings.get("topicIcons") if isinstance(settings.get("topicIcons"), dict) else None
        p = job["payload"]
        dl_raw = p.get("dead_letter_id")
        dl_id = int(dl_raw) if dl_raw else None
        slug = str(p.get("playlist_slug") or "").lower()
        override_kind = str(p.get("override_kind") or "").lower()

        track = CsvTrack(
            position=0,
            spotify_uri=p["spotify_uri"],
            title=p["title"],
            artists=p["artists"],
            album=str(p.get("album") or ""),
            release_year="",
            album_image_url="",
            duration_ms=int(p.get("duration_ms") or 180000),
            isrc=p.get("isrc"),
        )

        self.snapshot.playlist_idx = 1
        self.snapshot.playlist_total = 1
        self.snapshot.playlist_name = slug
        self.snapshot.queued_playlists = 0
        self.snapshot.done = 0
        self.snapshot.total = 1
        self.snapshot.track_label = f"{track.title} — {track.artists}"
        self.snapshot.track_isrc = track.isrc or "None"
        self.snapshot.track_size_label = "Pending"
        self.snapshot.eta_label = "Finalizing..."
        self.snapshot.stage = "Preparing Override Media"
        self._reset_file_transfer("DL")
        self.push_snapshot()

        loop = asyncio.get_running_loop()
        transfer_cb = self._make_transfer_cb(loop)

        yt_url = p.get("override_url")
        source = "override"
        vid = extract_yt_video_id(yt_url)
        score: float | None = None

        if override_kind == "tg_file" and p.get("override_file_id"):
            self.snapshot.stage = "Downloading Telegram Override Audio"
            self.push_snapshot()
            raw_bytes = await self.tg.download_file_bytes(str(p["override_file_id"]))
            fname = str(p.get("override_file_name") or "override.m4a")
            self.snapshot.stage = "Packaging Override Audio"
            self._reset_file_transfer("PREP")
            self.push_snapshot()
            media = await loop.run_in_executor(
                self.executor,
                lambda: prepare_override_bytes(
                    int(job["id"]),
                    track,
                    raw_bytes,
                    fname,
                    rich_metadata=self._rich_metadata,
                ),
            )
            source = "override"
            vid = None
            yt_url = None
        elif override_kind == "direct_url" and yt_url:
            self.snapshot.stage = "Downloading Direct Override URL"
            self.push_snapshot()
            media = await loop.run_in_executor(
                self.executor,
                lambda: download_direct_audio_url(
                    int(job["id"]),
                    track,
                    str(yt_url),
                    transfer_cb,
                    rich_metadata=self._rich_metadata,
                ),
            )
            source = "override"
            vid = None
        else:
            if not yt_url:
                match, reason = await loop.run_in_executor(
                    self.executor, self.matcher.match, track
                )
                if not match:
                    raise RuntimeError(f"Retry match failed: {reason}")
                yt_url = match.url
                source = match.source
                vid = match.video_id
                score = match.score
                if not track.album_image_url and match.thumb_url:
                    track = replace(track, album_image_url=match.thumb_url)

            while True:
                try:
                    media = await loop.run_in_executor(
                        self.executor,
                        lambda: self._download_media(
                            int(job["id"]),
                            track,
                            str(yt_url),
                            transfer_cb,
                            rich_metadata=self._rich_metadata,
                        ),
                    )
                    break
                except BotCheckError as exc:
                    self.snapshot.paused = True
                    self.snapshot.pause_reason = "YouTube Sign-In Check"
                    self.snapshot.stage = "Paused · YouTube Sign-In Check"
                    self._reset_file_transfer("-")
                    self.emit(
                        "WARN",
                        f"YouTube sign-in check triggered on override '{track.title}'. Refresh cookies and press Resume. ({exc})",
                    )
                    try:
                        await self.worker.send_alert(
                            "bot_check",
                            "YouTube Sign-In Check",
                            f"Paused on override '{track.title}': {exc}",
                            job_id=int(job["id"]),
                        )
                    except Exception:
                        pass
                    self.push_snapshot()
                    await self._wait_if_paused()
                    if self._abort_job or self._stop_event.is_set():
                        raise RuntimeError("Override aborted during sign-in pause")
                    self.snapshot.pause_reason = ""
                    self._reload_cookies_config()
                    self.snapshot.stage = "Downloading M4A + HD Art"
                    self._reset_file_transfer("DL")
                    self.push_snapshot()

        self.snapshot.track_size_label = _fmt_bytes_short(media.file_size_bytes)
        self.snapshot.stage = "Uploading to #backend"
        self._reset_file_transfer("UP")
        self.push_snapshot()
        try:
            db_pl_match = next(
                (pl for pl in boot["playlists"] if pl["slug"].lower() == slug), None
            )
            pl_label = str(db_pl_match["display_name"]) if db_pl_match else slug_to_title(slug)
            caption = format_backend_caption(
                track,
                match_source=source,
                playlist_name=pl_label,
                file_size_bytes=media.file_size_bytes,
                score=score,
                video_id=vid,
                yt_url=yt_url,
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
            self._mirror_audio_to_local(
                track,
                src_path=media.audio_path,
                overwrite=True,
                playlist_name=pl_label,
            )
            await self.worker.commit_tracks(
                [
                    {
                        "spotify_uri": track.spotify_uri,
                        "isrc": track.isrc,
                        "title": track.title,
                        "artists": track.artists,
                        "album": track.album or None,
                        "duration_ms": track.duration_ms,
                        "yt_video_id": vid,
                        "backend_file_id": up.file_id,
                        "backend_msg_id": up.message_id,
                        "file_size_bytes": up.file_size_bytes,
                        "match_source": source,
                    }
                ]
            )
            stale_id = self._stale_backend_msg_id(
                {"backend_msg_id": p.get("old_backend_msg_id"), "updated_at": p.get("old_updated_at")},
                up.message_id,
                time.time(),
            )
            if stale_id:
                await self.tg.delete_messages_batched(be_chat, [stale_id], ignore_errors=True)
                self.emit("BACKEND", f"Removed superseded #{stale_id} from #backend")
            else:
                old_bid = p.get("old_backend_msg_id")
                if old_bid and int(old_bid) > 0 and int(old_bid) != up.message_id:
                    self._stale_backend_48h_count += 1
            self.snapshot.uploaded += 1
            self.snapshot.done = 1
            self.emit(
                "BACKEND", f"Override indexed: {track.title} ({up.file_size_bytes // 1024} KB)"
            )
        finally:
            media.cleanup()

        # Auto-publish resolved override track into active Frontend playlist topics (prefer surgical editMessageMedia)
        raw_slugs = p.get("affected_slugs") or ([slug] if slug else [])
        target_slugs = [str(s).lower() for s in raw_slugs if str(s).strip()]
        pl_by_slug = {pl["slug"].lower(): pl for pl in boot["playlists"]}
        updated_playlists: list[str] = []
        fe_note = "<i>Backend indexed</i>"

        for target_slug in target_slugs:
            db_pl = pl_by_slug.get(target_slug)
            if not (db_pl and db_pl.get("status") == "active" and db_pl.get("frontend_thread_id")):
                continue
            state = await self.worker.fetch_playlist_state(target_slug, [], include_cached=True)
            existing_refs = [ExistingTrackRef(**r) for r in state["playlist_tracks"]]
            all_cached = state["cached_tracks"]
            targets: list[TargetTrackRef] = []
            replaced = False
            for r in existing_refs:
                if r.spotify_uri == track.spotify_uri:
                    targets.append(
                        TargetTrackRef(
                            position=len(targets),
                            spotify_uri=r.spotify_uri,
                            backend_file_id=up.file_id,
                            file_size_bytes=up.file_size_bytes,
                        )
                    )
                    replaced = True
                elif r.spotify_uri in all_cached:
                    c = all_cached[r.spotify_uri]
                    targets.append(
                        TargetTrackRef(
                            position=len(targets),
                            spotify_uri=r.spotify_uri,
                            backend_file_id=c["backend_file_id"],
                            file_size_bytes=int(c.get("file_size_bytes") or 0),
                        )
                    )
            if not replaced and target_slug == slug:
                targets.append(
                    TargetTrackRef(
                        position=len(targets),
                        spotify_uri=track.spotify_uri,
                        backend_file_id=up.file_id,
                        file_size_bytes=up.file_size_bytes,
                    )
                )

            old_tid = int(db_pl["frontend_thread_id"])
            disp = str(db_pl["display_name"])
            total_sz = sum(t.file_size_bytes for t in targets)

            plan = plan_bundle_update(
                existing_refs,
                targets,
                force_dirty_uris={track.spotify_uri},
                allow_in_place_edit=True,
            )

            if plan.in_place_edits:
                try:
                    await apply_in_place_edits(
                        self.tg,
                        fe_chat,
                        existing_refs,
                        plan.in_place_edits,
                    )
                    now_stamp = int(time.time())
                    await self.worker.patch_playlist_tracks(
                        {
                            "slug": target_slug,
                            "display_name": disp,
                            "csv_sha256": None,
                            "total_size_bytes": total_sz,
                            "patches": [
                                {
                                    "position": old_ref.position,
                                    "spotify_uri": new_t.spotify_uri,
                                    "posted_at": now_stamp,
                                }
                                for old_ref, new_t in plan.in_place_edits
                            ],
                        }
                    )
                    updated_playlists.append(disp)
                    continue
                except Exception as exc:
                    self.emit(
                        "WARN",
                        f"In-place override edit failed on {disp} ({exc}); falling back to bundle update",
                    )
                    plan = plan_bundle_update(
                        existing_refs,
                        targets,
                        force_dirty_uris={track.spotify_uri},
                        allow_in_place_edit=False,
                    )

            if plan.republish_count > 0:
                override_header_id: int | None = None

                def _capture_hdr(mid: int) -> None:
                    nonlocal override_header_id
                    override_header_id = mid

                async def _commit_override_rotation(new_tid: int, all_rows: list[dict[str, Any]]) -> None:
                    body: dict[str, Any] = {
                        "slug": target_slug,
                        "display_name": disp,
                        "frontend_thread_id": new_tid,
                        "status": "active",
                        "csv_sha256": None,
                        "total_size_bytes": total_sz,
                        "tracks": all_rows,
                    }
                    if override_header_id is not None:
                        body["header_msg_id"] = override_header_id
                    await self.worker.commit_playlist(body)

                needs_rot = plan.needs_topic_rotation
                if not needs_rot and plan.stale_msg_ids:
                    try:
                        await self.tg.delete_messages_batched(fe_chat, plan.stale_msg_ids)
                    except RuntimeError as exc:
                        if "can't be deleted" in str(exc).lower():
                            needs_rot = True
                        else:
                            raise

                if needs_rot:
                    dec = await self._await_confirmation(
                        "Topic Rotation Required",
                        disp,
                        (
                            f"<b>Topic Rotation Required · {html.escape(disp)}</b>\n"
                            "<i>Updating this override affects a bundle older than 47 hours.</i>"
                        ),
                        "Rotate Topic",
                        "Backend Only",
                    )
                    if dec == "ok":
                        total_dur_ms = sum(
                            int(all_cached.get(t.spotify_uri, {}).get("duration_ms") or 0)
                            for t in targets
                        )
                        syncing_hdr_html = format_playlist_header_html(
                            slug=target_slug,
                            display_name=disp,
                            track_count=len(targets),
                            lossless_count=0,
                            total_duration_ms=total_dur_ms,
                            total_size_bytes=total_sz,
                            description=db_pl.get("description"),
                            syncing=True,
                        )
                        final_hdr_html = format_playlist_header_html(
                            slug=target_slug,
                            display_name=disp,
                            track_count=len(targets),
                            lossless_count=0,
                            total_duration_ms=total_dur_ms,
                            total_size_bytes=total_sz,
                            description=db_pl.get("description"),
                            syncing=False,
                        )
                        await execute_zero_downtime_rotation(
                            self.tg,
                            fe_chat,
                            old_tid,
                            disp,
                            targets,
                            topic_icons=topic_icons,
                            icon_custom_emoji_id=db_pl.get("icon_custom_emoji_id"),
                            header_html=syncing_hdr_html,
                            final_header_html=final_hdr_html,
                            on_header_created=_capture_hdr,
                            on_before_delete_old=_commit_override_rotation,
                        )
                        updated_playlists.append(disp)
                else:
                    new_tail = await publish_bundles_to_topic(
                        self.tg,
                        fe_chat,
                        old_tid,
                        plan.tail_targets,
                        start_position=plan.unchanged_prefix_count,
                    )
                    await self.worker.commit_playlist(
                        {
                            "slug": target_slug,
                            "display_name": disp,
                            "frontend_thread_id": old_tid,
                            "status": "active",
                            "csv_sha256": None,
                            "total_size_bytes": total_sz,
                            "replace_from_position": plan.unchanged_prefix_count,
                            "track_count": len(targets),
                            "tracks": new_tail,
                        }
                    )
                    updated_playlists.append(disp)

        if updated_playlists:
            fe_note = f"<i>Published to {html.escape(', '.join(updated_playlists))}</i>"

        return dl_id, f"<b>Override Indexed</b> · <code>{html.escape(track.title)}</code> · {fe_note}"

    async def _run_rotate_backend_job(
        self: NodeRunner, job: dict[str, Any], boot: dict[str, Any]
    ) -> str:
        groups = boot["groups"]
        be_chat = int(groups["backendChatId"])
        old_be_topic_raw = groups.get("topicBackend") or job["payload"].get("old_topic_backend")
        old_be_topic = int(old_be_topic_raw) if old_be_topic_raw else None

        self.snapshot.playlist_idx = 1
        self.snapshot.playlist_total = 1
        self.snapshot.playlist_name = "#backend"
        self.snapshot.queued_playlists = 0
        self.snapshot.phase = "creating_backend_topic"
        self.snapshot.stage = "New #backend Topic Creation"
        self.snapshot.done = 0
        self.snapshot.total = int(job["payload"].get("total_tracks") or 0)
        self.snapshot.eta_label = "Calculating..."
        self.push_snapshot()
        await self._push_stage_heartbeat()

        all_rows: list[dict[str, Any]] = []
        cursor_uri: str | None = None
        while True:
            if self._abort_job or self._stop_event.is_set():
                return "<b>#backend Rotation</b> · <i>Aborted before topic creation</i>"
            page = await self.worker.fetch_backend_tracks(cursor_uri=cursor_uri, limit=200)
            batch = list(page.get("tracks") or [])
            if page.get("total") is not None:
                self.snapshot.total = int(page["total"])
            all_rows.extend(batch)
            if not page.get("has_more") or not page.get("next_cursor"):
                break
            cursor_uri = str(page["next_cursor"])

        total_tracks = len(all_rows)
        self.snapshot.total = total_tracks

        new_be_topic = await self.tg.create_backend_topic(be_chat, "backend")
        self.emit("BACKEND", f"Created fresh #backend topic #{new_be_topic}")
        switched_topic = False
        migrated = 0
        failed_count = 0
        pending_commits: list[dict[str, Any]] = []
        t0_started = time.monotonic()

        try:
            self.snapshot.phase = "migrating_backend"
            self.snapshot.stage = "Migrating Active Archive"
            self.push_snapshot()
            await self._push_stage_heartbeat()

            for idx, row in enumerate(all_rows, start=1):
                if self._abort_job or self._stop_event.is_set():
                    break
                await self._wait_if_paused()
                if self._abort_job or self._stop_event.is_set():
                    break

                track = CsvTrack(
                    position=idx - 1,
                    spotify_uri=str(row["spotify_uri"]),
                    title=str(row.get("title") or "Unknown Track"),
                    artists=str(row.get("artists") or "Unknown Artist"),
                    album=str(row.get("album") or ""),
                    release_year="",
                    album_image_url="",
                    duration_ms=int(row.get("duration_ms") or 0),
                    isrc=row.get("isrc"),
                )
                self.snapshot.track_label = f"{track.title} — {track.artists}"
                self.push_snapshot()

                caption = format_backend_caption(
                    track,
                    match_source=str(row.get("match_source") or "isrc"),
                    playlist_name=row.get("playlist_name"),
                    file_size_bytes=int(row.get("file_size_bytes") or 0),
                    video_id=row.get("yt_video_id"),
                )
                try:
                    up = await self.tg.repost_backend_audio(
                        be_chat,
                        new_be_topic,
                        file_id=str(row["backend_file_id"]),
                        title=track.title,
                        performer=track.artists,
                        duration_sec=max(1, track.duration_ms // 1000) if track.duration_ms else 180,
                        caption=caption,
                    )
                    pending_commits.append(
                        {
                            "spotify_uri": track.spotify_uri,
                            "isrc": track.isrc,
                            "title": track.title,
                            "artists": track.artists,
                            "album": track.album or None,
                            "duration_ms": track.duration_ms,
                            "yt_video_id": row.get("yt_video_id"),
                            "backend_file_id": up.file_id,
                            "backend_msg_id": up.message_id,
                            "file_size_bytes": up.file_size_bytes or int(row.get("file_size_bytes") or 0),
                            "match_source": str(row.get("match_source") or "isrc"),
                        }
                    )
                    migrated += 1
                    self.snapshot.uploaded = migrated
                except Exception as exc:
                    failed_count += 1
                    self.snapshot.failed = failed_count
                    self.emit("WARN", f"#backend migration skipped ({track.title}): {exc}")

                if len(pending_commits) >= 15:
                    await self.worker.commit_tracks(pending_commits)
                    pending_commits.clear()

                self.snapshot.done = idx
                elapsed_s = max(0.2, time.monotonic() - t0_started)
                rem_tracks = max(0, total_tracks - idx)
                if rem_tracks == 0:
                    self.snapshot.eta_label = "Finalizing..."
                else:
                    avg_per_track = elapsed_s / idx
                    self.snapshot.eta_label = f"~{max(1, int((avg_per_track * rem_tracks + 59) // 60))}m"
                self.push_snapshot()

            if self._abort_job or self._stop_event.is_set():
                raise RuntimeError("#backend rotation aborted before topic switch")

            if total_tracks > 0 and migrated == 0:
                raise RuntimeError("No active tracks could be migrated into the new #backend topic")

            if pending_commits:
                await self.worker.commit_tracks(pending_commits)
                pending_commits.clear()

            self.snapshot.phase = "switching_backend_topic"
            self.snapshot.stage = "Switching #backend Pointer"
            self.snapshot.track_label = ""
            self.snapshot.eta_label = "Updating D1..."
            self.push_snapshot()
            await self._push_stage_heartbeat()

            await self.worker.set_backend_topic(new_be_topic)
            switched_topic = True
            self.emit("BACKEND", f"Switched active #backend pointer to #{new_be_topic}")
        except Exception:
            if not switched_topic:
                try:
                    await self.tg.delete_forum_topic(
                        be_chat, new_be_topic, limiter=self.tg.backend_limiter
                    )
                except Exception:
                    pass
            if self._abort_job or self._stop_event.is_set():
                return (
                    f"<b>#backend Rotation · Aborted</b> · "
                    f"<code>{migrated}/{total_tracks} migrated; old #backend preserved</code>"
                )
            raise

        old_delete_warn: str | None = None
        if old_be_topic and old_be_topic != new_be_topic and old_be_topic != 1:
            self.snapshot.phase = "deleting_old_backend_topic"
            self.snapshot.stage = "Deleting Old #backend Topic"
            self.snapshot.eta_label = "Removing old #backend..."
            self.push_snapshot()
            await self._push_stage_heartbeat()
            try:
                await self.tg.delete_forum_topic(
                    be_chat, old_be_topic, limiter=self.tg.backend_limiter
                )
                self.emit("BACKEND", f"Deleted superseded #backend topic #{old_be_topic}")
            except Exception as exc:
                old_delete_warn = (
                    f"Old #backend topic #{old_be_topic} could not be deleted ({str(exc)[:120]})."
                )
                self.emit("WARN", old_delete_warn)

        msg = (
            f"<b>#backend Archive Rotated</b> · <code>{migrated}/{total_tracks} active tracks</code> · "
            f"<code>#{new_be_topic}</code>"
        )
        if failed_count > 0:
            msg += f" · <code>{failed_count} failed</code>"
        if old_delete_warn:
            msg += f"\n<b>Warning</b> · <i>{html.escape(old_delete_warn)}</i>"
        return msg
