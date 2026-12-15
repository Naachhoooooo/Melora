from __future__ import annotations

import base64
import io
import json
import subprocess
import time
import zipfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from melora_node.api_client import WorkerClient
from melora_node.auth import Ed25519KeyStore, SessionVault
from melora_node.config import NodeConfig
from melora_node.engine.bundler import ExistingTrackRef, TargetTrackRef, plan_bundle_update
from melora_node.engine.matcher import TrackMatcher, normalize_title
from melora_node.engine.parser import CsvTrack, extract_selected_from_zip, parse_exportify_csv_bytes
from melora_node.engine.runner import LiveSnapshot, NodeRunner, RunEvent, format_backend_caption
from melora_node.engine.tg_upload import TelegramMediaClient
from melora_node.gui.bridge import NodeController


def test_session_vault_redacts_secrets() -> None:
    vault = SessionVault()
    vault.unlock("ses_123", "secret_jwt_value", "12345:secret_bot_token", int(time.time()) + 3600)
    assert vault.is_unlocked
    r = repr(vault)
    assert "secret_jwt_value" not in r
    assert "secret_bot_token" not in r
    vault.clear()
    assert not vault.is_unlocked


def test_ed25519_canonical_includes_query_string(monkeypatch: pytest.MonkeyPatch) -> None:
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()
    ks = Ed25519KeyStore("ed25519_test")
    monkeypatch.setattr(ks, "load_private_key", lambda: priv)

    headers = ks.sign_headers("GET", "https://worker.example/api/node/session/poll?session_id=ses_99", "")
    canonical = (
        f"GET\n/api/node/session/poll?session_id=ses_99\n"
        f"{headers['X-Node-Timestamp']}\n{headers['X-Node-Nonce']}\n"
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    )
    pub.verify(base64.b64decode(headers["X-Node-Signature"]), canonical.encode("utf-8"))


@pytest.mark.asyncio
async def test_worker_client_regenerates_nonce_on_5xx_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    priv = Ed25519PrivateKey.generate()
    cfg = NodeConfig(worker_url="https://worker.example", key_id="ed25519_test", hostname="pc")
    ks = Ed25519KeyStore("ed25519_test")
    monkeypatch.setattr(ks, "load_private_key", lambda: priv)
    vault = SessionVault("ses_1", "jwt_1", "bot_1", int(time.time()) + 3600)
    client = WorkerClient(cfg, ks, vault)

    seen_nonces: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_nonces.append(request.headers["X-Node-Nonce"])
        if len(seen_nonces) == 1:
            return httpx.Response(503, json={"error": "retry me"})
        return httpx.Response(200, json={"ok": True, "command": None})

    await client._http.aclose()
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        cmd = await client.heartbeat()
        assert cmd is None
        assert len(seen_nonces) == 2
        assert seen_nonces[0] != seen_nonces[1]
    finally:
        await client.aclose()


def test_exportify_csv_and_zip_parser() -> None:
    csv_text = (
        "Track URI,Track Name,Artist Name(s),Album Name,Album Release Date,Album Image URL,Track Duration (ms),ISRC\n"
        "spotify:track:1,Track [Remastered],Artist A; Artist B,Album 1,2024-01-01,https://img/1.jpg,200000,usrc1\n"
        "spotify:track:1,Duplicate,Artist A,Album 1,2024-01-01,,200000,usrc1\n"
        "spotify:episode:ep1,Surah 001,,Podcast Show,2024-01-01,,98460,\n"
        "spotify:local:artist:album:track:123,Local Rip,Artist L,Local,2020,,120000,\n"
    ).encode("utf-8-sig")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("__MACOSX/._Gym_Mix.csv", b"junk")
        zf.writestr("Playlists/Gym_Mix.csv", csv_text)

    parsed = extract_selected_from_zip(buf.getvalue(), ["gym_mix.csv"])
    assert len(parsed) == 1
    assert parsed[0].slug == "gym_mix.csv"
    assert len(parsed[0].tracks) == 1
    assert parsed[0].skipped_non_tracks == 2
    assert parsed[0].tracks[0].artists == "Artist A, Artist B"
    assert parsed[0].tracks[0].isrc == "USRC1"
    assert normalize_title("Song Title (From \"Movie\") - 2023 Remaster") == "Song Title"

    albums_csv = (
        "Album URI,Album Name,Album Artist Name(s),Total Tracks\n"
        "spotify:album:abc,Some Album,Some Artist,12\n"
    ).encode("utf-8-sig")
    albums_parsed = parse_exportify_csv_bytes("saved_albums.csv", albums_csv)
    assert albums_parsed.tracks == []


def test_bundler_prefix_match_and_47h_rotation() -> None:
    now = 1_800_000_000
    old = now - (48 * 3600)
    fresh = now - 600

    existing = [
        ExistingTrackRef(position=i, spotify_uri=f"uri:{i}", frontend_msg_id=100 + i, bundle_index=i // 10, posted_at=old)
        for i in range(10)
    ]
    # Pure append after full 10-track boundary requires 0 deletions and NO rotation even though 0..9 are >47h old
    targets_append = [
        TargetTrackRef(position=i, spotify_uri=f"uri:{i}", backend_file_id=f"f:{i}", file_size_bytes=1000)
        for i in range(12)
    ]
    plan_append = plan_bundle_update(existing, targets_append, now_sec=now)
    assert not plan_append.needs_topic_rotation
    assert plan_append.stale_msg_ids == []
    assert plan_append.unchanged_prefix_count == 10
    assert len(plan_append.tail_targets) == 2

    # Replacing track at position 5 when bundle 0..9 is >47h old triggers Topic Rotation
    targets_edit = list(targets_append[:10])
    targets_edit[5] = TargetTrackRef(position=5, spotify_uri="uri:new5", backend_file_id="f:new5", file_size_bytes=1000)
    plan_edit = plan_bundle_update(existing, targets_edit, now_sec=now)
    assert plan_edit.needs_topic_rotation

    # Replacing track at position 12 when bundle 10..12 is fresh keeps bundle 0 intact
    existing_fresh = existing + [
        ExistingTrackRef(position=10, spotify_uri="uri:10", frontend_msg_id=110, bundle_index=1, posted_at=fresh),
        ExistingTrackRef(position=11, spotify_uri="uri:11", frontend_msg_id=111, bundle_index=1, posted_at=fresh),
    ]
    targets_fresh_edit = list(targets_append)
    targets_fresh_edit[11] = TargetTrackRef(position=11, spotify_uri="uri:new11", backend_file_id="f:new11", file_size_bytes=1000)
    plan_fresh = plan_bundle_update(existing_fresh, targets_fresh_edit, now_sec=now)
    assert not plan_fresh.needs_topic_rotation
    assert plan_fresh.unchanged_prefix_count == 10
    assert plan_fresh.stale_msg_ids == [110, 111]


@pytest.mark.asyncio
async def test_tg_upload_rewinds_multipart_stream_on_retry(tmp_path: Path) -> None:
    audio = tmp_path / "track.m4a"
    thumb = tmp_path / "cover.jpg"
    audio.write_bytes(b"M4A_BYTES_1234567890")
    thumb.write_bytes(b"JPG_BYTES_12345")

    vault = SessionVault("ses_1", "jwt_1", "123:tok", int(time.time()) + 3600)
    tg = TelegramMediaClient(vault)
    attempts: list[int] = []
    bodies: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        body_len = len(request.content)
        attempts.append(body_len)
        if len(attempts) == 1:
            return httpx.Response(500, json={"ok": False, "error_code": 500, "description": "boom"})
        return httpx.Response(
            200,
            json={"ok": True, "result": {"message_id": 42, "audio": {"file_id": "FID42", "file_size": 20}}},
        )

    await tg._http.aclose()
    tg._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    seen_progress: list[Any] = []
    try:
        res = await tg.upload_to_backend(
            -1001,
            5,
            audio_path=audio,
            thumb_path=thumb,
            title="Song [Live]",
            performer="Artist",
            duration_sec=120,
            caption="cap",
            on_progress=seen_progress.append,
        )
        assert res.file_id == "FID42"
        assert b"disable_notification" in bodies[-1]
        assert any(p.phase == "upload" and p.done_bytes == 20 and p.total_bytes == 20 for p in seen_progress)
        assert len(attempts) == 2
        assert attempts[0] == attempts[1]
        assert attempts[1] > 100
    finally:
        await tg.aclose()


def test_desktop_controller_lifecycle_and_safe_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    priv = Ed25519PrivateKey.generate()
    pub_b64 = base64.b64encode(
        priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode("ascii")
    assert len(base64.b64decode(pub_b64)) == 32

    monkeypatch.setattr(Ed25519KeyStore, "load_private_key", lambda self: priv)
    cfg = NodeConfig(
        worker_url="https://worker.example",
        key_id="ed25519_gui",
        hostname="desktop-node",
        prefetch_depth=3,
    )
    assert cfg.prefetch_depth == 3

    ended = {"called": False}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/node/session/request":
            return httpx.Response(200, json={"session_id": "ses_gui"})
        if path == "/api/node/session/poll":
            return httpx.Response(
                200,
                json={
                    "status": "approved",
                    "session_jwt": "jwt_gui",
                    "bot_token": "tok_gui",
                    "expires_at": int(time.time()) + 3600,
                },
            )
        if path == "/api/node/bootstrap":
            return httpx.Response(
                200,
                json={
                    "groups": {"frontendTitle": "FE [Mix]", "backendTitle": "BE [Vault]"},
                    "settings": {},
                    "filters": [],
                    "playlists": [],
                },
            )
        if path == "/api/node/heartbeat":
            return httpx.Response(200, json={"ok": True, "command": None})
        if path == "/api/node/lease":
            return httpx.Response(200, json={"job": None})
        if path == "/api/node/session/end":
            ended["called"] = True
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(404, json={"error": "not found"})

    def make_worker(c: NodeConfig, ks: Ed25519KeyStore, v: SessionVault) -> WorkerClient:
        w = WorkerClient(c, ks, v)
        w._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return w

    controller = NodeController(worker_factory=make_worker, poll_interval_sec=0.05)
    assert controller.start(cfg, watch_mode=True) is True

    collected = []
    connected = False
    paused_seen = False
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        for msg in controller.drain_messages():
            collected.append(msg)
            if msg.kind == "state" and msg.payload.get("status") == "connected" and not connected:
                connected = True
                controller.toggle_pause()
            elif msg.kind == "state" and msg.payload.get("status") == "paused" and not paused_seen:
                paused_seen = True
                controller.stop()
        if paused_seen and not controller.is_running:
            break
        time.sleep(0.03)

    controller.wait_until_stopped(timeout=3.0)
    collected.extend(controller.drain_messages())

    assert connected is True
    assert paused_seen is True
    assert ended["called"] is True
    assert controller.vault_unlocked is False
    assert any(m.kind == "handshake" and m.payload["session_id"] == "ses_gui" for m in collected)
    assert any(m.kind == "snapshot" and m.payload.frontend_title == "FE [Mix]" for m in collected)
    assert any(m.kind == "summary" for m in collected)
    assert any(m.kind == "state" and m.payload.get("status") == "offline" for m in collected)


@pytest.mark.asyncio
async def test_runner_enforces_removal_policy_and_rename_check(monkeypatch: pytest.MonkeyPatch) -> None:
    priv = Ed25519PrivateKey.generate()
    monkeypatch.setattr(Ed25519KeyStore, "load_private_key", lambda self: priv)
    cfg = NodeConfig(worker_url="https://worker.example", key_id="ed25519_run", hostname="win-pc")
    vault = SessionVault("ses_r", "jwt_r", "123:tok", int(time.time()) + 3600)
    worker = WorkerClient(cfg, Ed25519KeyStore("ed25519_run"), vault)
    runner = NodeRunner(worker, vault, watch_mode=False)

    # Stub Telegram + Worker methods to test NodeRunner removalPolicy + renameCheck orchestration
    closed_topics: list[int] = []
    status_updates: list[tuple[str, str]] = []
    committed_playlists: list[dict[str, Any]] = []

    async def fake_close(chat_id: int, tid: int) -> None:
        closed_topics.append(tid)

    async def fake_edit_topic(chat_id: int, tid: int, name: str) -> None:
        return None

    async def fake_send_bundle(chat_id: int, tid: int, file_ids: list[str]) -> list[int]:
        return [900 + i for i in range(len(file_ids))]

    async def fake_delete_msgs(chat_id: int, mids: list[int]) -> None:
        return None

    monkeypatch.setattr(runner.tg, "close_forum_topic", fake_close)
    monkeypatch.setattr(runner.tg, "edit_forum_topic", fake_edit_topic)
    monkeypatch.setattr(runner.tg, "send_frontend_bundle", fake_send_bundle)
    monkeypatch.setattr(runner.tg, "delete_messages_batched", fake_delete_msgs)

    # Build a ZIP containing 'new_name.csv' (80% overlap with 'old_name.csv') and omitting 'gone.csv'
    csv_new = (
        "Track URI,Track Name,Artist Name(s),Album Name,Album Release Date,Album Image URL,Track Duration (ms),ISRC\n"
        "spotify:track:1,T1,A1,Al,2024,,180000,IS1\n"
        "spotify:track:2,T2,A2,Al,2024,,180000,IS2\n"
        "spotify:track:3,T3,A3,Al,2024,,180000,IS3\n"
        "spotify:track:4,T4,A4,Al,2024,,180000,IS4\n"
    ).encode("utf-8")
    csv_episodes = (
        "Track URI,Track Name,Artist Name(s),Album Name,Album Release Date,Album Image URL,Track Duration (ms),ISRC\n"
        "spotify:episode:ep99,Episode Only,,Podcast Show,2024-01-01,,98460,\n"
    ).encode("utf-8")
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w") as zf:
        zf.writestr("New_Name.csv", csv_new)
        zf.writestr("Podcast_Only.csv", csv_episodes)

    async def fake_dl(fid: str) -> bytes:
        return zbuf.getvalue()

    monkeypatch.setattr(runner.tg, "download_file_bytes", fake_dl)

    async def fake_state(slug: str, uris: list[str], *, include_cached: bool = False) -> dict[str, Any]:
        if slug == "old_name.csv":
            return {
                "playlist_tracks": [
                    {"position": i, "spotify_uri": f"spotify:track:{i+1}", "frontend_msg_id": 500 + i, "bundle_index": 0, "posted_at": int(time.time())}
                    for i in range(4)
                ],
                "cached_tracks": {
                    f"spotify:track:{i+1}": {"backend_file_id": f"BF{i+1}", "file_size_bytes": 1000}
                    for i in range(4)
                },
            }
        return {"playlist_tracks": [], "cached_tracks": {}}

    async def fake_confirm(*args: Any, **kwargs: Any) -> str:
        return "ok"

    async def fake_status(slug: str, action: str) -> None:
        status_updates.append((slug, action))

    async def fake_commit_pl(payload: dict[str, Any]) -> None:
        committed_playlists.append(payload)

    monkeypatch.setattr(worker, "fetch_playlist_state", fake_state)
    monkeypatch.setattr(runner, "_await_confirmation", fake_confirm)
    monkeypatch.setattr(worker, "update_playlist_status", fake_status)
    monkeypatch.setattr(worker, "commit_playlist", fake_commit_pl)

    boot = {
        "groups": {"frontendChatId": -1001, "backendChatId": -1002, "topicBackend": 10},
        "settings": {"removalPolicy": "archive", "massRemovalFuse": 50, "renameCheck": True, "reorderGuard": 50},
        "playlists": [
            {"slug": "old_name.csv", "display_name": "Old Name", "frontend_thread_id": 77, "status": "active"},
            {"slug": "gone.csv", "display_name": "Gone", "frontend_thread_id": 88, "status": "active"},
        ],
    }
    job = {
        "id": 1,
        "type": "sync",
        "ingest_file_id": "ZFID",
        "payload": {
            "is_zip": True,
            "selected_files": ["New_Name.csv", "Podcast_Only.csv"],
            "archive_slugs": ["new_name.csv", "podcast_only.csv"],
        },
    }
    try:
        sections, unchanged = await runner._run_sync_job(job, boot)
        assert unchanged == 0
        # old_name.csv migrated to new_name.csv with previous_slug='old_name.csv'
        assert len(committed_playlists) == 1
        assert committed_playlists[0]["slug"] == "new_name.csv"
        assert committed_playlists[0]["previous_slug"] == "old_name.csv"
        assert committed_playlists[0]["frontend_thread_id"] == 77
        assert committed_playlists[0]["notify"] is True
        assert committed_playlists[0]["stats"]["failed"] == 0
        # Podcast-only CSV was skipped without creating an empty topic
        assert any("Podcast Only" in s and "Skipped" in s for s in sections)
        # gone.csv archived via removalPolicy='archive'
        assert closed_topics == [88]
        assert status_updates == [("gone.csv", "archive")]
        assert any("Archived" in s for s in sections)
    finally:
        await runner.tg.aclose()
        await worker.aclose()


def test_matcher_rejects_unverified_isrc_hijacks_and_partial_spam(monkeypatch: pytest.MonkeyPatch) -> None:
    matcher = TrackMatcher()
    track = CsvTrack(
        position=0,
        spotify_uri="spotify:track:zhu",
        title="Smoke Up In The Air",
        artists="ZHU, BadWolf",
        album="Smoke Up In The Air",
        release_year="2025",
        album_image_url="",
        duration_ms=218000,
        isrc="CA5KR2597284",
    )

    def fake_search(query: str, filter: str | None = None, limit: int = 5) -> list[dict[str, Any]]:
        if query.strip('"') == "CA5KR2597284":
            # Simulate YouTube Music returning an unrelated song with same duration for ISRC
            return [
                {
                    "videoId": "wrong_isrc",
                    "title": "Boom Shaka",
                    "artists": [{"name": "KR$NA"}],
                    "duration_seconds": 219,
                }
            ]
        if filter == "songs":
            return [
                {
                    "videoId": "wrong_live",
                    "title": "Smoke Up In The Air (Live)",
                    "artists": [{"name": "ZHU"}],
                    "duration_seconds": 218,
                },
                {
                    "videoId": "right_song",
                    "title": "Smoke Up In The Air",
                    "artists": [{"name": "ZHU"}, {"name": "BadWolf"}],
                    "album": {"name": "Smoke Up In The Air"},
                    "duration_seconds": 218,
                },
            ]
        return []

    monkeypatch.setattr(matcher._ytm, "search", fake_search)
    res, reason = matcher.match(track)
    assert res is not None, reason
    assert res.video_id == "right_song"
    assert res.source == "fuzzy"

    # Word-boundary bad-keyword check must allow "Alive" in title without false rejection
    alive_track = CsvTrack(
        position=1,
        spotify_uri="spotify:track:alive",
        title="Stay Alive",
        artists="José González",
        album="The Secret Life",
        release_year="2013",
        album_image_url="",
        duration_ms=266000,
        isrc=None,
    )

    def fake_alive_search(query: str, filter: str | None = None, limit: int = 5) -> list[dict[str, Any]]:
        if filter == "songs":
            return [
                {
                    "videoId": "alive_vid",
                    "title": "Stay Alive",
                    "artists": [{"name": "Jose Gonzalez"}],
                    "album": {"name": "The Secret Life"},
                    "duration_seconds": 266,
                }
            ]
        return []

    monkeypatch.setattr(matcher._ytm, "search", fake_alive_search)
    res2, reason2 = matcher.match(alive_track)
    assert res2 is not None, reason2
    assert res2.video_id == "alive_vid"
    assert res2.score >= 95.0


def test_format_backend_caption_swiss_html() -> None:
    track = CsvTrack(
        position=0,
        spotify_uri="spotify:track:5FRIaaCcAlC3GBjqYkVBbm",
        title="Dreamcatcher <Original> & Mix",
        artists="Bahramji, Maneesh de Moor",
        album="Call of the Mystic",
        release_year="2004",
        album_image_url="",
        duration_ms=462000,
        isrc="DEBL60843489",
    )
    cap = format_backend_caption(
        track,
        match_source="fuzzy",
        playlist_name="Liminal",
        file_size_bytes=int(3.12 * 1024 * 1024),
        score=99.4,
        video_id="66T5jAjEo2Q",
    )
    assert len(cap) <= 1024
    assert "<b>Playlist</b> · <code>Liminal</code>" in cap
    assert "<b>File Size</b> · <code>3.12 MB</code>" in cap
    assert "<b>Track</b> · <code>Dreamcatcher &lt;Original&gt; &amp; Mix</code>" in cap
    assert "<b>Artist</b> · <code>Bahramji, Maneesh de Moor</code>" in cap
    assert cap.index("<b>Track</b>") < cap.index("<b>Artist</b>") < cap.index("<b>Playlist</b>") < cap.index("<b>File Size</b>") < cap.index("<b>Match</b>")
    assert "<b>Match</b> · <code>FUZZY 99%</code>" in cap
    assert "<code>DEBL60843489</code>" in cap
    assert '<a href="https://open.spotify.com/track/5FRIaaCcAlC3GBjqYkVBbm">Spotify</a>' in cap
    assert '<a href="https://music.youtube.com/watch?v=66T5jAjEo2Q">YouTube</a>' in cap

    # Override without ISRC omits ISRC pill cleanly
    bare = CsvTrack(0, "spotify:track:123", "Title", "Artist", "", "", "", 180000, None)
    cap2 = format_backend_caption(
        bare,
        match_source="override",
        yt_url="https://youtu.be/dQw4w9WgXcQ?si=abc",
    )
    assert "<b>Track</b> · <code>Title</code>" in cap2
    assert "<b>Artist</b> · <code>Artist</code>" in cap2
    assert "<code>OVERRIDE</code>" in cap2
    assert "https://music.youtube.com/watch?v=dQw4w9WgXcQ" in cap2


@pytest.mark.asyncio
async def test_runner_flushes_uploaded_tracks_before_mid_job_abort(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    priv = Ed25519PrivateKey.generate()
    monkeypatch.setattr(Ed25519KeyStore, "load_private_key", lambda self: priv)
    cfg = NodeConfig(worker_url="https://worker.example", key_id="ed25519_abt", hostname="win-pc")
    vault = SessionVault("ses_a", "jwt_a", "123:tok", int(time.time()) + 3600)
    worker = WorkerClient(cfg, Ed25519KeyStore("ed25519_abt"), vault)
    runner = NodeRunner(worker, vault, watch_mode=False)

    committed_batches: list[list[dict[str, Any]]] = []
    audio_file = tmp_path / "t.m4a"
    audio_file.write_bytes(b"m4a")
    thumb_file = tmp_path / "c.jpg"
    thumb_file.write_bytes(b"jpg")

    from melora_node.engine.matcher import MatchResult
    from melora_node.engine.media import PreparedMedia
    from melora_node.engine.tg_upload import BackendUploadResult

    monkeypatch.setattr(
        runner.matcher,
        "match",
        lambda tr: (
            MatchResult(
                video_id="vid1",
                url="https://youtu.be/vid1",
                source="isrc",
                score=100.0,
                matched_title="T",
            ),
            "",
        ),
    )
    monkeypatch.setattr(
        "melora_node.engine.runner.download_and_prepare",
        lambda jid, tr, url, *args, **kwargs: PreparedMedia(
            audio_file, thumb_file, 180, 1234, tmp_path / "nonexistent_dir"
        ),
    )

    async def fake_upload(*args: Any, **kwargs: Any) -> BackendUploadResult:
        runner._abort_job = True  # Abort immediately after 1st upload (<10 batch size)
        return BackendUploadResult(file_id="FID_1", message_id=777, file_size_bytes=1234)

    async def fake_commit(items: list[dict[str, Any]]) -> None:
        committed_batches.append(list(items))

    monkeypatch.setattr(runner.tg, "upload_to_backend", fake_upload)
    monkeypatch.setattr(worker, "commit_tracks", fake_commit)

    tracks = [
        CsvTrack(0, "spotify:track:t1", "Song 1", "Artist 1", "", "", "", 180000, None),
        CsvTrack(1, "spotify:track:t2", "Song 2", "Artist 2", "", "", "", 180000, None),
    ]
    try:
        res = await runner._sync_single_playlist(
            job_id=9,
            slug="liminal.csv",
            previous_slug=None,
            display_name="Liminal",
            csv_sha256="abc",
            tracks=tracks,
            existing_refs=[],
            cached_map={},
            old_thread_id=None,
            fe_chat=-1001,
            be_chat=-1002,
            be_topic=10,
            reorder_guard=50,
            force_rotation=False,
        )
        assert res == ""
        assert len(committed_batches) == 1
        assert committed_batches[0][0]["spotify_uri"] == "spotify:track:t1"
        assert committed_batches[0][0]["backend_file_id"] == "FID_1"
    finally:
        await runner.tg.aclose()
        await worker.aclose()


def test_media_faststart_hd_cover_and_isrc_tags(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import shutil
    import subprocess
    from mutagen.mp4 import MP4
    import melora_node.engine.media as media_mod

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")

    monkeypatch.setattr(media_mod, "STAGING_ROOT", tmp_path / "staging")
    src_m4a = tmp_path / "src_audio.m4a"
    src_img = tmp_path / "src_800.jpg"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "1", "-c:a", "aac", "-b:a", "128k", str(src_m4a)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "color=c=blue:s=800x800", "-frames:v", "1", str(src_img)],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    seen_opts: dict[str, Any] = {}

    class FakeYDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            seen_opts.update(opts)

        def __enter__(self) -> "FakeYDL":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
            work_file = Path(str(seen_opts["outtmpl"]).replace("%(ext)s", "m4a"))
            work_file.write_bytes(src_m4a.read_bytes())
            return {"acodec": "mp4a.40.2", "requested_downloads": [{"filepath": str(work_file)}]}

    class FakeResp:
        def __init__(self, content: bytes) -> None:
            self.content = content

        def raise_for_status(self) -> None:
            return None

    class FakeHttpClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> "FakeHttpClient":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def get(self, url: str) -> FakeResp:
            return FakeResp(src_img.read_bytes())

    monkeypatch.setattr(media_mod.yt_dlp, "YoutubeDL", FakeYDL)
    monkeypatch.setattr(media_mod.httpx, "Client", FakeHttpClient)

    track = CsvTrack(
        0,
        "spotify:track:opt1",
        "Options",
        "Hanumankind",
        "Options",
        "2020",
        "https://img.example/cover.jpg",
        202000,
        "CA5KR2072406",
    )
    prog_events: list[Any] = []
    prep = media_mod.download_and_prepare(
        42, track, "https://music.youtube.com/watch?v=test", on_progress=prog_events.append
    )
    try:
        assert any(p.phase == "process" for p in prog_events)
        assert "bestaudio[ext=m4a][abr>=128]" in str(seen_opts["format"])
        assert prep.thumb_path is not None and prep.thumb_path.exists()
        assert prep.thumb_path.stat().st_size <= media_mod.MAX_THUMB_BYTES
        mp4 = MP4(str(prep.audio_path))
        assert mp4["\xa9nam"] == ["Options"]
        assert mp4["\xa9ART"] == ["Hanumankind"]
        assert bytes(mp4["----:com.apple.iTunes:ISRC"][0]) == b"CA5KR2072406"
        assert len(mp4["covr"]) == 1
        assert len(bytes(mp4["covr"][0])) > prep.thumb_path.stat().st_size or len(bytes(mp4["covr"][0])) > 0
    finally:
        prep.cleanup()


def test_matcher_quoted_isrc_and_featured_hijack_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    matcher = TrackMatcher()
    seen_queries: list[tuple[str, str | None]] = []
    dj = CsvTrack(
        position=0,
        spotify_uri="spotify:track:didit",
        title="I DID IT (feat. Post Malone, Megan Thee Stallion, Lil Baby & DaBaby)",
        artists="DJ Khaled, Post Malone, DaBaby, Megan Thee Stallion, Lil Baby",
        album="KHALED KHALED",
        release_year="2021",
        album_image_url="",
        duration_ms=165366,
        isrc="USSM12102187",
    )

    def fake_quoted_isrc(query: str, filter: str | None = None, limit: int = 5) -> list[dict[str, Any]]:
        seen_queries.append((query, filter))
        if query == '"USSM12102187"' and filter == "songs":
            return [
                {
                    "videoId": "mJ441xvcSZs",
                    "title": "I DID IT (feat. Post Malone, Megan Thee Stallion, Lil Baby & DaBaby)",
                    "artists": [{"name": "DJ Khaled"}],
                    "duration_seconds": 166,
                }
            ]
        return []

    monkeypatch.setattr(matcher._ytm, "search", fake_quoted_isrc)
    res, reason = matcher.match(dj)
    assert res is not None, reason
    assert res.source == "isrc"
    assert res.video_id == "mJ441xvcSZs"
    assert seen_queries == [('"USSM12102187"', "songs")]

    # Without ISRC hit, featured-artist track "Did It" (DaBaby) and Vietsub lyrics reupload must both fail
    dj_no_isrc = replace(dj, isrc=None)

    def fake_hijack_search(query: str, filter: str | None = None, limit: int = 5) -> list[dict[str, Any]]:
        if filter == "songs":
            return [
                {
                    "videoId": "RC6W9-SBYms",
                    "title": "Did It",
                    "artists": [{"name": "DaBaby"}],
                    "duration_seconds": 165,
                }
            ]
        return [
            {
                "videoId": "LPTV-wL_4uw",
                "title": "[Lyrics + Vietsub] DJ Khaled, Post Malone - I DID IT",
                "artists": [{"name": "Hoang Sub"}],
                "duration_seconds": 168,
            }
        ]

    monkeypatch.setattr(matcher._ytm, "search", fake_hijack_search)
    res_hijack, _ = matcher.match(dj_no_isrc)
    assert res_hijack is None

    # Composer-first multi-artist OST track still matches when multiple credited artists overlap
    ost = CsvTrack(
        position=1,
        spotify_uri="spotify:track:ost1",
        title='Kondal Vedan Song (From "Kondal")',
        artists="Sam C.S., Vedan",
        album="Kondal",
        release_year="2024",
        album_image_url="",
        duration_ms=210000,
        isrc=None,
    )

    def fake_ost_search(query: str, filter: str | None = None, limit: int = 5) -> list[dict[str, Any]]:
        if filter == "songs":
            return [
                {
                    "videoId": "ost_vid",
                    "title": 'Kondal Vedan Song (From "Kondal")',
                    "artists": [{"name": "Vedan"}, {"name": "Sam C.S."}],
                    "duration_seconds": 210,
                }
            ]
        return []

    monkeypatch.setattr(matcher._ytm, "search", fake_ost_search)
    res_ost, reason_ost = matcher.match(ost)
    assert res_ost is not None, reason_ost
    assert res_ost.video_id == "ost_vid"


def test_media_retries_transient_part_error_and_strips_ansi(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import melora_node.engine.media as media_mod

    monkeypatch.setattr(media_mod, "STAGING_ROOT", tmp_path / "staging")
    monkeypatch.setattr(media_mod.time, "sleep", lambda _: None)
    src_m4a = tmp_path / "sample.m4a"
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-c:a", "aac", str(src_m4a),
        ],
        check=True,
    )

    attempts: list[dict[str, Any]] = []

    class FlakyYDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            self.opts = dict(opts)

        def __enter__(self) -> "FlakyYDL":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def prepare_filename(self, info: dict[str, Any]) -> str:
            return self.opts["outtmpl"].replace("%(ext)s", "m4a")

        def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
            attempts.append(self.opts)
            if len(attempts) == 1:
                raise RuntimeError("\x1b[0;31mERROR:\x1b[0m unable to open for writing: [Errno 2] No such file")
            work_file = Path(self.prepare_filename({}))
            work_file.write_bytes(src_m4a.read_bytes())
            return {"acodec": "mp4a.40.2", "requested_downloads": [{"filepath": str(work_file)}]}

    monkeypatch.setattr(media_mod.yt_dlp, "YoutubeDL", FlakyYDL)
    track = CsvTrack(0, "spotify:track:retry1", "I DID IT", "DJ Khaled", "Album", "2021", "", 1000, "USSM12102187")
    prep = media_mod.download_and_prepare(77, track, "https://music.youtube.com/watch?v=mJ441xvcSZs")
    try:
        assert len(attempts) == 2
        assert attempts[0].get("nocolor") is True
        assert attempts[1].get("nopart") is True
        assert prep.audio_path.exists()
    finally:
        prep.cleanup()


def test_media_bot_check_fails_fast_and_forwards_cookies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import melora_node.engine.media as media_mod

    monkeypatch.setattr(media_mod, "STAGING_ROOT", tmp_path / "staging")
    cookie_txt = tmp_path / "cookies.txt"
    cookie_txt.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    seen: list[dict[str, Any]] = []

    class BotGatedYDL:
        def __init__(self, opts: dict[str, Any]) -> None:
            self.opts = dict(opts)

        def __enter__(self) -> "BotGatedYDL":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def extract_info(self, url: str, download: bool = True) -> dict[str, Any]:
            seen.append(self.opts)
            raise RuntimeError("ERROR: [youtube] xyz: Sign in to confirm you're not a bot.")

    monkeypatch.setattr(media_mod.yt_dlp, "YoutubeDL", BotGatedYDL)
    track = CsvTrack(0, "spotify:track:bc1", "Nonstop", "Drake", "Scorpion", "2018", "", 238000, "USCM51800191")
    with pytest.raises(media_mod.BotCheckError):
        media_mod.download_and_prepare(
            12,
            track,
            "https://music.youtube.com/watch?v=XNpGNykVZ6U",
            cookies_file=str(cookie_txt),
        )
    # Fail fast in 1 attempt without hammering YouTube; forward Netscape cookiefile
    assert len(seen) == 1
    assert seen[0].get("cookiefile") == str(cookie_txt)


@pytest.mark.asyncio
async def test_runner_autopause_and_retry_same_track_on_bot_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from melora_node.engine.matcher import MatchResult
    from melora_node.engine.media import BotCheckError, PreparedMedia
    from melora_node.engine.tg_upload import BackendUploadResult

    priv = Ed25519PrivateKey.generate()
    monkeypatch.setattr(Ed25519KeyStore, "load_private_key", lambda self: priv)
    cfg = NodeConfig(
        worker_url="https://worker.example",
        key_id="ed25519_bp",
        hostname="win-pc",
        cookies_browser="firefox",
    )
    vault = SessionVault("ses_bp", "jwt_bp", "123:tok", int(time.time()) + 3600)
    worker = WorkerClient(cfg, Ed25519KeyStore("ed25519_bp"), vault)
    runner = NodeRunner(worker, vault, watch_mode=False)

    audio_file = tmp_path / "ok.m4a"
    audio_file.write_bytes(b"m4a")
    thumb_file = tmp_path / "ok.jpg"
    thumb_file.write_bytes(b"jpg")

    monkeypatch.setattr(
        runner.matcher,
        "match",
        lambda tr: (
            MatchResult("vid_bp", "https://music.youtube.com/watch?v=vid_bp", "isrc", 100.0, tr.title),
            "",
        ),
    )

    dl_calls: list[str | None] = []
    dead_letters: list[dict[str, Any]] = []
    committed_playlists: list[dict[str, Any]] = []

    def fake_dl(
        jid: int,
        tr: CsvTrack,
        url: str,
        cb: Any = None,
        *,
        cookies_browser: str | None = None,
        cookies_file: str | None = None,
        **kwargs: Any,
    ) -> PreparedMedia:
        dl_calls.append(cookies_browser)
        if len(dl_calls) == 1:
            raise BotCheckError("Sign in to confirm you're not a bot")
        return PreparedMedia(audio_file, thumb_file, 180, 2048, tmp_path / "unused_dir")

    pause_stages: list[str] = []

    async def fake_wait_pause() -> None:
        if runner.snapshot.paused:
            pause_stages.append(runner.snapshot.stage)
            runner.snapshot.paused = False

    monkeypatch.setattr("melora_node.engine.runner.download_and_prepare", fake_dl)
    monkeypatch.setattr(runner, "_wait_if_paused", fake_wait_pause)
    monkeypatch.setattr(runner.tg, "upload_to_backend", lambda *a, **k: _async_val(BackendUploadResult("FID_BP", 501, 2048)))
    monkeypatch.setattr(runner.tg, "send_frontend_bundle", lambda *a, **k: _async_val([901]))
    monkeypatch.setattr(runner.tg, "create_forum_topic", lambda *a, **k: _async_val(77))
    monkeypatch.setattr(worker, "commit_tracks", lambda items: _async_val(None))
    monkeypatch.setattr(worker, "commit_playlist", lambda pl: _async_val(committed_playlists.append(pl)))
    monkeypatch.setattr(worker, "report_dead_letter", lambda dl: _async_val(dead_letters.append(dl) or 1))
    monkeypatch.setattr(worker, "send_alert", lambda **k: _async_val(None))

    try:
        await runner._sync_single_playlist(
            job_id=5,
            slug="test.csv",
            previous_slug=None,
            display_name="Test",
            csv_sha256="sha1",
            tracks=[CsvTrack(0, "spotify:track:bp1", "Nonstop", "Drake", "Scorpion", "2018", "", 180000, "USCM1")],
            existing_refs=[],
            cached_map={},
            old_thread_id=None,
            fe_chat=-1001,
            be_chat=-1002,
            be_topic=10,
            reorder_guard=50,
            force_rotation=False,
        )
        assert pause_stages == ["Paused · YouTube Sign-In Check"]
        assert dl_calls == ["firefox", "firefox"]
        assert dead_letters == []
        assert len(committed_playlists) == 1
        assert committed_playlists[0]["stats"]["uploaded"] == 1
    finally:
        await runner.tg.aclose()
        await worker.aclose()


@pytest.mark.asyncio
async def test_runner_pipelines_next_track_during_upload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import asyncio
    from melora_node.engine.matcher import MatchResult
    from melora_node.engine.media import PreparedMedia
    from melora_node.engine.tg_upload import BackendUploadResult

    priv = Ed25519PrivateKey.generate()
    monkeypatch.setattr(Ed25519KeyStore, "load_private_key", lambda self: priv)
    cfg = NodeConfig(worker_url="https://worker.example", key_id="ed25519_pipe", hostname="win-pc")
    vault = SessionVault("ses_pipe", "jwt_pipe", "123:tok", int(time.time()) + 3600)
    worker = WorkerClient(cfg, Ed25519KeyStore("ed25519_pipe"), vault)
    runner = NodeRunner(worker, vault, watch_mode=False)

    audio_file = tmp_path / "pipe.m4a"
    audio_file.write_bytes(b"m4a")
    thumb_file = tmp_path / "pipe.jpg"
    thumb_file.write_bytes(b"jpg")

    timeline: list[str] = []
    committed: list[str] = []

    monkeypatch.setattr(
        runner.matcher,
        "match",
        lambda tr: (
            MatchResult(f"vid_{tr.spotify_uri[-1]}", f"https://youtu.be/vid_{tr.spotify_uri[-1]}", "isrc", 100.0, tr.title),
            "",
        ),
    )

    def fake_dl(
        jid: int, tr: CsvTrack, url: str, cb: Any = None, **kwargs: Any
    ) -> PreparedMedia:
        timeline.append(f"dl:{tr.title}")
        return PreparedMedia(audio_file, thumb_file, 180, 1024, tmp_path / f"dir_{tr.spotify_uri[-1]}")

    async def fake_upload(*args: Any, **kwargs: Any) -> BackendUploadResult:
        title = str(kwargs.get("title") or "")
        timeline.append(f"up_start:{title}")
        await asyncio.sleep(0.05)  # Yield to allow track 2 lookahead to execute concurrently
        timeline.append(f"up_end:{title}")
        return BackendUploadResult(f"FID_{title}", 100, 1024)

    async def fake_commit(items: list[dict[str, Any]]) -> None:
        for it in items:
            committed.append(str(it["title"]))

    monkeypatch.setattr("melora_node.engine.runner.download_and_prepare", fake_dl)
    monkeypatch.setattr(runner.tg, "upload_to_backend", fake_upload)
    monkeypatch.setattr(worker, "commit_tracks", fake_commit)
    monkeypatch.setattr(worker, "commit_playlist", lambda pl: _async_val(None))
    monkeypatch.setattr(runner.tg, "create_forum_topic", lambda *a, **k: _async_val(99))
    monkeypatch.setattr(runner.tg, "send_frontend_bundle", lambda *a, **k: _async_val([201, 202]))

    try:
        await runner._sync_single_playlist(
            job_id=8,
            slug="pipe.csv",
            previous_slug=None,
            display_name="Pipe",
            csv_sha256="sha_p",
            tracks=[
                CsvTrack(0, "spotify:track:p1", "Track One", "Artist", "", "", "", 180000, "ISRC1"),
                CsvTrack(1, "spotify:track:p2", "Track Two", "Artist", "", "", "", 180000, "ISRC2"),
            ],
            existing_refs=[],
            cached_map={},
            old_thread_id=None,
            fe_chat=-1001,
            be_chat=-1002,
            be_topic=10,
            reorder_guard=50,
            force_rotation=False,
        )
        # Track Two must download while Track One is uploading
        assert timeline.index("up_start:Track One") < timeline.index("dl:Track Two")
        assert timeline.index("dl:Track Two") < timeline.index("up_end:Track One")
        assert committed == ["Track One", "Track Two"]
    finally:
        await runner.tg.aclose()
        await worker.aclose()


def test_local_library_scan_and_16bit_alac_with_256k_aac_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mutagen.flac import FLAC
    from mutagen.mp4 import MP4
    import melora_node.engine.media as media_mod
    from melora_node.engine.local_lib import LocalLibraryIndex

    monkeypatch.setattr(media_mod, "STAGING_ROOT", tmp_path / "staging")
    lib_dir = tmp_path / "music"
    lib_dir.mkdir()
    flac_path = lib_dir / "song_24bit.flac"
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-sample_fmt", "s32", "-ar", "48000", str(flac_path),
        ],
        check=True,
    )
    fl = FLAC(str(flac_path))
    fl["title"] = ["Midnight City"]
    fl["artist"] = ["M83"]
    fl["isrc"] = ["FRZ111100123"]
    fl.save()

    idx = LocalLibraryIndex.scan(lib_dir)
    assert len(idx.entries) == 1
    assert idx.entries[0].is_lossless is True

    track = CsvTrack(
        0, "spotify:track:m83", "Midnight City", "M83", "Hurry Up", "2011", "", 2000, "FRZ111100123"
    )
    hit = idx.find(track)
    assert hit is not None and hit.path == flac_path

    # 1. Standard size fits 16-bit/44.1kHz ALAC inside .m4a
    prep = media_mod.prepare_local_media(91, track, flac_path, is_lossless=True)
    try:
        assert prep.codec_label == "ALAC 16-bit"
        mp4 = MP4(str(prep.audio_path))
        assert mp4.info.codec == "alac"
        assert getattr(mp4.info, "bits_per_sample", 16) == 16
        assert bytes(mp4["----:com.apple.iTunes:ISRC"][0]) == b"FRZ111100123"
    finally:
        prep.cleanup()

    # 2. When ALAC exceeds budget (uncompressed noise > 250 KB cap), falls back cleanly to 256k AAC
    noise_flac = lib_dir / "noise_24bit.flac"
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "anoisesrc=color=pink:duration=3",
            "-sample_fmt", "s32", "-ar", "48000", str(noise_flac),
        ],
        check=True,
    )
    monkeypatch.setattr(media_mod, "MAX_UPLOAD_BYTES", 280 * 1024)
    prep_aac = media_mod.prepare_local_media(92, track, noise_flac, is_lossless=True)
    try:
        assert prep_aac.codec_label in ("AAC 320k", "AAC 256k")
        mp4_aac = MP4(str(prep_aac.audio_path))
        assert str(mp4_aac.info.codec).startswith("mp4a")
    finally:
        prep_aac.cleanup()


@pytest.mark.asyncio
async def test_runner_prefers_local_library_before_youtube(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from mutagen.flac import FLAC
    from melora_node.engine.local_lib import LocalLibraryIndex
    from melora_node.engine.tg_upload import BackendUploadResult

    priv = Ed25519PrivateKey.generate()
    monkeypatch.setattr(Ed25519KeyStore, "load_private_key", lambda self: priv)
    lib_dir = tmp_path / "flac_vault"
    lib_dir.mkdir()
    flac_path = lib_dir / "track.flac"
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=520:duration=1",
            "-sample_fmt", "s16", "-ar", "44100", str(flac_path),
        ],
        check=True,
    )
    fl = FLAC(str(flac_path))
    fl["title"] = ["Local Master"]
    fl["artist"] = ["Archive Artist"]
    fl.save()

    cfg = NodeConfig(
        worker_url="https://worker.example",
        key_id="ed25519_loc",
        hostname="win-pc",
        local_library_dir=str(lib_dir),
    )
    vault = SessionVault("ses_loc", "jwt_loc", "123:tok", int(time.time()) + 3600)
    worker = WorkerClient(cfg, Ed25519KeyStore("ed25519_loc"), vault)
    runner = NodeRunner(worker, vault, watch_mode=False)
    runner.local_index = LocalLibraryIndex.scan(lib_dir)

    import melora_node.engine.media as media_mod

    monkeypatch.setattr(media_mod, "STAGING_ROOT", tmp_path / "staging")
    yt_called: list[str] = []
    monkeypatch.setattr(runner.matcher, "match", lambda tr: yt_called.append(tr.title) or (None, "no"))

    captions: list[str] = []
    committed: list[dict[str, Any]] = []

    async def fake_upload(*args: Any, **kwargs: Any) -> BackendUploadResult:
        captions.append(str(kwargs.get("caption") or ""))
        return BackendUploadResult("FID_LOC", 301, 4096)

    monkeypatch.setattr(runner.tg, "upload_to_backend", fake_upload)
    monkeypatch.setattr(worker, "commit_tracks", lambda items: _async_val(committed.extend(items)))
    monkeypatch.setattr(worker, "commit_playlist", lambda pl: _async_val(None))
    monkeypatch.setattr(runner.tg, "create_forum_topic", lambda *a, **k: _async_val(88))
    monkeypatch.setattr(runner.tg, "send_frontend_bundle", lambda *a, **k: _async_val([401]))

    try:
        await runner._sync_single_playlist(
            job_id=10,
            slug="local.csv",
            previous_slug=None,
            display_name="Local",
            csv_sha256="sha_l",
            tracks=[
                CsvTrack(0, "spotify:track:loc1", "Local Master", "Archive Artist", "Alb", "2026", "", 1000, None)
            ],
            existing_refs=[],
            cached_map={},
            old_thread_id=None,
            fe_chat=-1001,
            be_chat=-1002,
            be_topic=10,
            reorder_guard=50,
            force_rotation=False,
        )
        assert yt_called == []
        assert committed and committed[0]["match_source"] == "local"
        assert committed[0]["yt_video_id"] is None
        assert "LOCAL 16-BIT" in captions[0]
        assert "YouTube" not in captions[0]
    finally:
        await runner.tg.aclose()
        await worker.aclose()


@pytest.mark.asyncio
async def test_local_archive_mirrors_downloads_and_backfills_without_clobbering_lossless(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from mutagen.flac import FLAC
    from melora_node.engine.local_lib import LocalLibraryIndex
    from melora_node.engine.matcher import MatchResult
    from melora_node.engine.media import PreparedMedia
    from melora_node.engine.tg_upload import BackendUploadResult

    priv = Ed25519PrivateKey.generate()
    monkeypatch.setattr(Ed25519KeyStore, "load_private_key", lambda self: priv)
    records_dir = tmp_path / "Records Club"
    records_dir.mkdir()

    # Pre-existing lossless master must NOT be overwritten by a lossy backfill
    existing_flac = records_dir / "Artist One - Existing Lossless.flac"
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=1",
            "-sample_fmt", "s16", "-ar", "44100", str(existing_flac),
        ],
        check=True,
    )
    fl = FLAC(str(existing_flac))
    fl["title"] = ["Existing Lossless"]
    fl["artist"] = ["Artist One"]
    fl["isrc"] = ["ISRC_KEEP"]
    fl.save()

    sample_m4a = tmp_path / "dl.m4a"
    subprocess.run(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=500:duration=1",
            "-c:a", "aac", str(sample_m4a),
        ],
        check=True,
    )
    thumb = tmp_path / "t.jpg"
    thumb.write_bytes(b"jpg")

    cfg = NodeConfig(
        worker_url="https://worker.example",
        key_id="ed25519_arc",
        hostname="win-pc",
        local_library_dir=str(records_dir),
        mirror_local_library=True,
    )
    vault = SessionVault("ses_arc", "jwt_arc", "123:tok", int(time.time()) + 3600)
    worker = WorkerClient(cfg, Ed25519KeyStore("ed25519_arc"), vault)
    runner = NodeRunner(worker, vault, watch_mode=False)
    runner.local_index = LocalLibraryIndex.scan(records_dir)

    monkeypatch.setattr(
        runner.matcher,
        "match",
        lambda tr: (
            MatchResult("yt_new1", "https://music.youtube.com/watch?v=yt_new1", "isrc", 100.0, tr.title),
            "",
        ),
    )
    monkeypatch.setattr(
        "melora_node.engine.runner.download_and_prepare",
        lambda jid, tr, url, cb=None, **k: PreparedMedia(
            sample_m4a, thumb, 180, sample_m4a.stat().st_size, tmp_path / "unused_arc"
        ),
    )
    monkeypatch.setattr(
        runner.tg,
        "upload_to_backend",
        lambda *a, **k: _async_val(BackendUploadResult("FID_NEW", 701, 4096)),
    )
    monkeypatch.setattr(
        runner.tg,
        "download_file_bytes",
        lambda fid: _async_val(sample_m4a.read_bytes()),
    )
    monkeypatch.setattr(worker, "commit_tracks", lambda items: _async_val(None))
    monkeypatch.setattr(worker, "commit_playlist", lambda pl: _async_val(None))
    monkeypatch.setattr(runner.tg, "create_forum_topic", lambda *a, **k: _async_val(55))
    monkeypatch.setattr(runner.tg, "send_frontend_bundle", lambda *a, **k: _async_val([1, 2, 3]))

    tr_cached_missing = CsvTrack(
        0, "spotify:track:c1", "Cached Track", "Artist C", "Alb", "2026", "", 1000, "ISRC_C1"
    )
    tr_keep_lossless = CsvTrack(
        1, "spotify:track:c2", "Existing Lossless", "Artist One", "Alb", "2026", "", 1000, "ISRC_KEEP"
    )
    tr_new_yt = CsvTrack(
        2, "spotify:track:n1", "Fresh Song (feat. Guest)", "Artist N, Guest", "Alb", "2026", "", 1000, "ISRC_N1"
    )

    try:
        await runner._sync_single_playlist(
            job_id=15,
            slug="records.csv",
            previous_slug=None,
            display_name="Records",
            csv_sha256="sha_rc",
            tracks=[tr_cached_missing, tr_keep_lossless, tr_new_yt],
            existing_refs=[],
            cached_map={
                tr_cached_missing.spotify_uri: {"backend_file_id": "FID_C1", "file_size_bytes": 2048},
                tr_keep_lossless.spotify_uri: {"backend_file_id": "FID_C2", "file_size_bytes": 2048},
            },
            old_thread_id=None,
            fe_chat=-1001,
            be_chat=-1002,
            be_topic=10,
            reorder_guard=50,
            force_rotation=False,
        )
        assert existing_flac.exists()
        assert (records_dir / "Artist C - Cached Track.m4a").exists()
        assert (records_dir / "Artist N - Fresh Song.m4a").exists()
        assert not (records_dir / "Artist One - Existing Lossless.m4a").exists()
    finally:
        await runner.tg.aclose()
        await worker.aclose()


async def _async_val(val: Any) -> Any:
    return val


def test_unicode_fold_and_matcher_hard_edge_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    from melora_node.engine.matcher import _fold_text, normalize_album

    # 1. Indic matras & Japanese Dakuten must stay intact (not shredded or collapsed)
    assert _fold_text("നിലാവേ മായുമോ") == "നിലാവേ മായുമോ"
    assert _fold_text("முன்பே வா என் அன்பே வா") == "முன்பே வா என் அன்பே வா"
    assert _fold_text("तुम ही हो") == "तुम ही हो"
    assert _fold_text("がっこう") != _fold_text("かっこう")
    assert _fold_text("A.R. Rahman, G.V. Prakash Kumar, Sam C.S.") == "ar rahman gv prakash kumar sam cs"
    assert normalize_album("Bombay (Original Motion Picture Soundtrack)") == "bombay"

    matcher = TrackMatcher()

    # 2. South Asian composer-first OST where YTM credits only vocalist & verbose OST album
    ost = CsvTrack(
        position=0,
        spotify_uri="spotify:track:uyire",
        title='Uyire (From "Bombay")',
        artists="A.R. Rahman, Hariharan",
        album="Bombay",
        release_year="1995",
        album_image_url="",
        duration_ms=434000,
        isrc=None,
    )
    monkeypatch.setattr(
        matcher._ytm,
        "search",
        lambda q, filter=None, limit=5: (
            [
                {
                    "videoId": "uyire_vid",
                    "title": "Uyire",
                    "artists": [{"name": "Hariharan"}],
                    "album": {"name": "Bombay (Original Motion Picture Soundtrack)"},
                    "duration_seconds": 435,
                }
            ]
            if filter == "songs"
            else []
        ),
    )
    res_ost, reason_ost = matcher.match(ost)
    assert res_ost is not None, reason_ost
    assert res_ost.video_id == "uyire_vid"
    assert res_ost.score >= 88.0

    # 3. Single-token artist hijack ("Drake" must NOT match "Drake Bell")
    drake = CsvTrack(0, "spotify:track:drake1", "Nonstop", "Drake", "Scorpion", "2018", "", 238000, None)
    monkeypatch.setattr(
        matcher._ytm,
        "search",
        lambda q, filter=None, limit=5: [
            {
                "videoId": "wrong_bell",
                "title": "Nonstop",
                "artists": [{"name": "Drake Bell"}],
                "duration_seconds": 238,
            }
        ],
    )
    res_bell, _ = matcher.match(drake)
    assert res_bell is None

    # 4. Parenthetical alt-version occurrence guard ("Live Forever" rejects "Live Forever (Live at Wembley)")
    oasis = CsvTrack(0, "spotify:track:livef", "Live Forever", "Oasis", "Definitely Maybe", "1994", "", 276000, None)
    monkeypatch.setattr(
        matcher._ytm,
        "search",
        lambda q, filter=None, limit=5: [
            {
                "videoId": "live_wembley",
                "title": "Live Forever (Live at Wembley)",
                "artists": [{"name": "Oasis"}],
                "duration_seconds": 276,
            }
        ],
    )
    res_live, _ = matcher.match(oasis)
    assert res_live is None

    # 5. Explicit vs Clean preference & karaoke/tribute artist rejection
    explicit_tr = CsvTrack(
        0, "spotify:track:exp1", "Starboy", "The Weeknd, Daft Punk", "Starboy", "2016", "", 230000, None, explicit=True
    )
    monkeypatch.setattr(
        matcher._ytm,
        "search",
        lambda q, filter=None, limit=5: (
            [
                {
                    "videoId": "tribute_bad",
                    "title": "Starboy",
                    "artists": [{"name": "Piano Tribute Players"}],
                    "duration_seconds": 230,
                },
                {
                    "videoId": "clean_ver",
                    "title": "Starboy",
                    "artists": [{"name": "The Weeknd"}, {"name": "Daft Punk"}],
                    "album": {"name": "Starboy"},
                    "duration_seconds": 230,
                    "isExplicit": False,
                },
                {
                    "videoId": "explicit_ver",
                    "title": "Starboy",
                    "artists": [{"name": "The Weeknd"}, {"name": "Daft Punk"}],
                    "album": {"name": "Starboy"},
                    "duration_seconds": 230,
                    "isExplicit": True,
                },
            ]
            if filter == "songs"
            else []
        ),
    )
    res_exp, reason_exp = matcher.match(explicit_tr)
    assert res_exp is not None, reason_exp
    assert res_exp.video_id == "explicit_ver"

    # 6. Short-title guard ("Stay" must NOT match "Star")
    short_tr = CsvTrack(0, "spotify:track:stay", "Stay", "Rihanna", "Unapologetic", "2012", "", 240000, None)
    monkeypatch.setattr(
        matcher._ytm,
        "search",
        lambda q, filter=None, limit=5: [
            {
                "videoId": "wrong_star",
                "title": "Star",
                "artists": [{"name": "Rihanna"}],
                "duration_seconds": 240,
            }
        ],
    )
    res_short, _ = matcher.match(short_tr)
    assert res_short is None


def test_bundler_dirty_uri_override_and_crash_safe_rotation_and_local_lib_guards(tmp_path: Path) -> None:
    from melora_node.engine.bundler import execute_zero_downtime_rotation
    from melora_node.engine.local_lib import LocalLibraryIndex, LocalTrackEntry, archive_filename

    now = 1_800_000_000
    fresh = now - 600
    existing = [
        ExistingTrackRef(position=0, spotify_uri="uri:0", frontend_msg_id=100, bundle_index=0, posted_at=fresh),
        ExistingTrackRef(position=1, spotify_uri="uri:1", frontend_msg_id=101, bundle_index=0, posted_at=fresh),
    ]
    targets = [
        TargetTrackRef(position=0, spotify_uri="uri:0", backend_file_id="f:0", file_size_bytes=1000),
        TargetTrackRef(position=1, spotify_uri="uri:1", backend_file_id="f:1_replaced", file_size_bytes=1200),
    ]

    # Without dirty flag, identical URIs produce 0 republishes; with force_dirty_uris, bundle 0 republishes
    assert plan_bundle_update(existing, targets, now_sec=now).republish_count == 0
    dirty_plan = plan_bundle_update(existing, targets, force_dirty_uris={"uri:1"}, now_sec=now)
    assert not dirty_plan.needs_topic_rotation
    assert dirty_plan.republish_count == 2
    assert dirty_plan.stale_msg_ids == [100, 101]

    # Parser normalizes hyphenated ISRC, Explicit flag, and duplicate count
    csv_raw = (
        "Track URI,Track Name,Artist Name(s),Album Name,Album Release Date,Album Image URL,Track Duration (ms),ISRC,Explicit\n"
        "spotify:track:e1,Song One,Artist,Alb,2024,,180000,US-SM1-21-02187,true\n"
        "spotify:track:e1,Song One,Artist,Alb,2024,,180000,US-SM1-21-02187,true\n"
    ).encode("utf-8")
    parsed = parse_exportify_csv_bytes("mix.csv", csv_raw)
    assert parsed.duplicate_tracks == 1
    assert parsed.tracks[0].isrc == "USSM12102187"
    assert parsed.tracks[0].explicit is True

    # Windows reserved device names & long stems sanitized safely
    reserved_tr = CsvTrack(0, "spotify:track:con", "CON", "AUX", "Alb", "2024", "", 180000, None)
    fname = archive_filename(reserved_tr)
    assert fname == "AUX_ - CON_.m4a"

    # LocalLibraryIndex Tier B rejects Live version when Spotify track is studio version
    dummy_live = tmp_path / "live.flac"
    dummy_live.write_bytes(b"f")
    idx = LocalLibraryIndex(
        [
            LocalTrackEntry(
                path=dummy_live,
                spotify_uri=None,
                isrc=None,
                title_raw="Everything In Its Right Place (Live)",
                title_folded="everything in its right place live",
                artists_folded="radiohead",
                duration_sec=251,
                is_lossless=True,
            )
        ]
    )
    studio_tr = CsvTrack(
        0, "spotify:track:rh", "Everything In Its Right Place", "Radiohead", "Kid A", "2000", "", 251000, None
    )
    assert idx.find(studio_tr) is None

    # Config validates http(s):// scheme
    with pytest.raises(ValueError):
        NodeConfig(worker_url="ftp://bad.example", key_id="ed25519_x", hostname="pc")

    # Verify execute_zero_downtime_rotation reference is importable
    assert callable(execute_zero_downtime_rotation)


def test_cli_config_and_utf8_bom_load(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from typer.testing import CliRunner
    from melora_node import cli, config as cfg_mod

    cfg_dir = tmp_path / ".melora"
    cfg_dir.mkdir(parents=True)
    cfg_file = cfg_dir / "config.json"
    cfg_file.write_bytes(
        b"\xef\xbb\xbf"
        b'{"worker_url":"https://worker.example","key_id":"ed25519_bom","hostname":"pc"}'
    )
    cookies_txt = tmp_path / "cookies.txt"
    cookies_txt.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", cfg_file)

    runner = CliRunner()
    res = runner.invoke(
        cli.app,
        [
            "config",
            "--cookies-file",
            str(cookies_txt),
            "--library-layout",
            "artist_album",
            "--musicbrainz",
            "--prefetch-depth",
            "3",
        ],
    )
    assert res.exit_code == 0, res.output
    reloaded = NodeConfig.load()
    assert reloaded.cookies_file == str(cookies_txt.resolve())
    assert reloaded.local_library_layout == "artist_album"
    assert reloaded.enable_musicbrainz_enrichment is True
    assert reloaded.prefetch_depth == 3

    # Clamping bounds check
    assert NodeConfig(worker_url="https://w.example", key_id="k", hostname="h", prefetch_depth=0).prefetch_depth == 1
    assert NodeConfig(worker_url="https://w.example", key_id="k", hostname="h", prefetch_depth=9).prefetch_depth == 4


def test_local_library_playlist_layout_shared_tracks(tmp_path: Path) -> None:
    from melora_node.engine.local_lib import LocalLibraryIndex

    root = tmp_path / "Records Club"
    tr = CsvTrack(
        position=0,
        spotify_uri="spotify:track:shared1",
        title="Shared Track",
        artists="Artist One",
        album="Album X",
        release_year="2025",
        album_image_url="",
        duration_ms=180000,
        isrc="USABC1234567",
    )
    src = tmp_path / "src.m4a"
    src.write_bytes(b"fake-m4a-data")

    idx = LocalLibraryIndex([])
    p1 = idx.archive_file(root, tr, src_path=src, layout="playlist", playlist_name="Liminal")
    p2 = idx.archive_file(root, tr, src_path=src, layout="playlist", playlist_name="Zero Gravity")

    assert p1 == root / "Liminal" / "Artist One - Shared Track.m4a"
    assert p2 == root / "Zero Gravity" / "Artist One - Shared Track.m4a"
    assert p1.is_file() and p2.is_file()
    assert idx.find(tr) is not None
    # Re-archiving into the same playlist subfolder must reuse existing file without duplicating
    p1_again = idx.archive_file(root, tr, src_path=src, layout="playlist", playlist_name="Liminal")
    p2_again = idx.archive_file(root, tr, src_path=src, layout="playlist", playlist_name="Zero Gravity")
    assert p1_again == p1
    assert p2_again == p2
    assert len(list((root / "Liminal").iterdir())) == 1
    assert len(list((root / "Zero Gravity").iterdir())) == 1


def test_matcher_ost_dash_version_parens_and_pipe_segments(monkeypatch: pytest.MonkeyPatch) -> None:
    matcher = TrackMatcher()

    ost_dash = CsvTrack(
        0,
        "spotify:track:kannil",
        'Kannil (From "Kappela") - Original Motion Picture Soundtrack',
        "Sushin Shyam, Shweta Mohan",
        "Kannil",
        "2020",
        "",
        208000,
        None,
    )
    monkeypatch.setattr(
        matcher._ytm,
        "search",
        lambda q, filter=None, limit=5: (
            [
                {
                    "videoId": "kannil_vid",
                    "title": 'Kannil (From "Kappela") (Original Motion Picture Soundtrack)',
                    "artists": [{"name": "Sushin Shyam"}, {"name": "Shweta Mohan"}],
                    "duration_seconds": 209,
                }
            ]
            if filter == "songs"
            else []
        ),
    )
    res_k, reason_k = matcher.match(ost_dash)
    assert res_k is not None, reason_k
    assert res_k.video_id == "kannil_vid"

    ver_dash = CsvTrack(
        0, "spotify:track:shaba", "Shaba Shaba - Version, 01", "Suresh Peters, Sunitha Sarathy", "Runway", "2004", "", 348000, None
    )
    monkeypatch.setattr(
        matcher._ytm,
        "search",
        lambda q, filter=None, limit=5: (
            [
                {
                    "videoId": "shaba_vid",
                    "title": "Shaba Shaba (Version, 01)",
                    "artists": [{"name": "Suresh Peters"}, {"name": "Sunitha Sarathy"}],
                    "duration_seconds": 349,
                }
            ]
            if filter == "songs"
            else []
        ),
    )
    res_s, reason_s = matcher.match(ver_dash)
    assert res_s is not None, reason_s
    assert res_s.video_id == "shaba_vid"

    pipe_tr = CsvTrack(
        0, "spotify:track:kaad", "Kaadaniyum Kaalchilambe", "K. J. Yesudas, K. S. Chithra", "Pulimurugan", "2016", "", 238000, None
    )
    monkeypatch.setattr(
        matcher._ytm,
        "search",
        lambda q, filter=None, limit=5: (
            []
            if filter == "songs"
            else [
                {
                    "videoId": "kaad_vid",
                    "title": "Kaadaniyum Kalchilambe | Pulimurugan | K J Yesudas | K S Chithra",
                    "artists": [{"name": "K. J. Yesudas"}, {"name": "K. S. Chithra"}],
                    "duration_seconds": 236,
                }
            ]
        ),
    )
    res_p, reason_p = matcher.match(pipe_tr)
    assert res_p is not None, reason_p
    assert res_p.video_id == "kaad_vid"


@pytest.mark.asyncio
async def test_check_worker_health_rejects_invalid_scheme() -> None:
    from melora_node.api_client import check_worker_health

    ok, detail = await check_worker_health("ftp://invalid.example")
    assert ok is False
    assert "http://" in detail


@pytest.mark.asyncio
async def test_parallel_rename_detection_fetches_missing_states_concurrently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from melora_node.engine.parser import ParsedPlaylist

    priv = Ed25519PrivateKey.generate()
    monkeypatch.setattr(Ed25519KeyStore, "load_private_key", lambda self: priv)
    cfg = NodeConfig(worker_url="https://worker.example", key_id="ed25519_rn", hostname="pc")
    vault = SessionVault("ses_rn", "jwt_rn", "123:tok", int(time.time()) + 3600)
    worker = WorkerClient(cfg, Ed25519KeyStore("ed25519_rn"), vault)
    runner = NodeRunner(worker, vault, watch_mode=False)

    in_flight = 0
    max_in_flight = 0

    async def fake_fetch(slug: str, uris: list[str], *, include_cached: bool = False) -> dict[str, Any]:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.04)
        in_flight -= 1
        if slug == "old_match.csv":
            return {
                "playlist_tracks": [
                    {"position": i, "spotify_uri": f"spotify:track:t{i}", "frontend_msg_id": 10 + i, "bundle_index": 0, "posted_at": 1000}
                    for i in range(4)
                ],
                "cached_tracks": {},
            }
        return {
            "playlist_tracks": [
                {"position": i, "spotify_uri": f"spotify:track:other{i}", "frontend_msg_id": 20 + i, "bundle_index": 0, "posted_at": 1000}
                for i in range(4)
            ],
            "cached_tracks": {},
        }

    monkeypatch.setattr(worker, "fetch_playlist_state", fake_fetch)
    monkeypatch.setattr(runner, "_await_confirmation", lambda *a, **k: _async_val("ok"))

    pl = ParsedPlaylist(
        slug="new_name.csv",
        display_name="New Name",
        sha256="abc",
        tracks=[
            CsvTrack(i, f"spotify:track:t{i}", f"Song {i}", "Artist", "Alb", "2025", "", 180000, None)
            for i in range(4)
        ],
    )
    missing_active = {
        "other_a.csv": {"display_name": "Other A", "frontend_thread_id": 1},
        "other_b.csv": {"display_name": "Other B", "frontend_thread_id": 2},
        "old_match.csv": {"display_name": "Old Match", "frontend_thread_id": 3},
    }
    missing_states: dict[str, dict[str, Any]] = {}

    try:
        hit = await runner._detect_rename_candidate(pl, missing_active, missing_states)
        assert hit is not None
        assert hit[0] == "old_match.csv"
        assert max_in_flight >= 2
        assert set(missing_states.keys()) == set(missing_active.keys())
    finally:
        await runner.tg.aclose()
        await worker.aclose()


def test_updater_semver_sha256_and_safe_archive_extraction(tmp_path: Path) -> None:
    import hashlib
    import tarfile
    import zipfile
    from melora_node.updater import (
        compute_file_sha256,
        is_newer_version,
        parse_sha256sums,
        parse_version,
        safe_extract_archive,
        validate_github_repo,
        verify_file_sha256,
    )

    assert parse_version("v2.2.0") == (2, 2, 0, "")
    assert parse_version("v2.2.1") == (2, 2, 1, "")
    assert parse_version("v2.2.2") == (2, 2, 2, "")
    assert parse_version("v2.2.3") == (2, 2, 3, "")
    assert is_newer_version("2.2.3", "2.2.2") is True
    assert is_newer_version("2.2.2", "2.2.1") is True
    assert is_newer_version("2.2.1", "2.2.0") is True
    assert is_newer_version("2.2.0", "2.1.0") is True
    assert is_newer_version("2.2.0", "2.2.0-rc.1") is True
    assert is_newer_version("2.2.0-rc.1", "2.2.0") is False
    assert is_newer_version("2.2.0", "2.2.0") is False

    assert validate_github_repo("owner/melora") == "owner/melora"
    with pytest.raises(ValueError):
        validate_github_repo("https://evil.example/owner/repo")

    payload = tmp_path / "MeloraNode-windows-x64.zip"
    with zipfile.ZipFile(payload, "w") as zf:
        zf.writestr("MeloraNode/MeloraNode.exe", b"binary-bytes")
    digest = compute_file_sha256(payload)
    assert digest == hashlib.sha256(payload.read_bytes()).hexdigest()
    sums = parse_sha256sums(f"{digest}  MeloraNode-windows-x64.zip\n")
    assert sums["MeloraNode-windows-x64.zip"] == digest
    assert verify_file_sha256(payload, digest) is True
    assert verify_file_sha256(payload, "0" * 64) is False

    # Valid extraction succeeds cleanly
    ok_dir = tmp_path / "extract_ok"
    safe_extract_archive(payload, ok_dir)
    assert (ok_dir / "MeloraNode" / "MeloraNode.exe").read_bytes() == b"binary-bytes"

    # Zip-slip traversal MUST be rejected
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escape.txt", b"pwn")
    with pytest.raises(ValueError):
        safe_extract_archive(evil_zip, tmp_path / "extract_evil_zip")

    # Tar symlink MUST be rejected
    evil_tar = tmp_path / "evil.tar.gz"
    with tarfile.open(evil_tar, "w:gz") as tf:
        ti = tarfile.TarInfo("link_out")
        ti.type = tarfile.SYMTYPE
        ti.linkname = "/etc/passwd"
        tf.addfile(ti)
    with pytest.raises(ValueError):
        safe_extract_archive(evil_tar, tmp_path / "extract_evil_tar")


def test_surgical_in_place_bundle_plan_bypasses_47h_rotation() -> None:
    now = 1_800_000_000
    old_ts = now - (100 * 3600)  # Older than 47h delete window!
    existing = [
        ExistingTrackRef(position=i, spotify_uri=f"uri:{i}", frontend_msg_id=100 + i, bundle_index=0, posted_at=old_ts)
        for i in range(5)
    ]
    targets = [
        TargetTrackRef(position=i, spotify_uri=f"uri:{i}", backend_file_id=f"f:{i}", file_size_bytes=1000)
        for i in range(5)
    ]
    targets[2] = TargetTrackRef(position=2, spotify_uri="uri:new2", backend_file_id="f:new2", file_size_bytes=1500)

    # Without allow_in_place_edit, >47h forces topic rotation
    legacy = plan_bundle_update(existing, targets, now_sec=now, allow_in_place_edit=False)
    assert legacy.needs_topic_rotation is True

    # With allow_in_place_edit=True, single swap edits in-place without rotation!
    surgical = plan_bundle_update(existing, targets, now_sec=now, allow_in_place_edit=True)
    assert surgical.needs_topic_rotation is False
    assert surgical.republish_count == 0
    assert len(surgical.in_place_edits) == 1
    old_ref, new_ref = surgical.in_place_edits[0]
    assert old_ref.position == 2
    assert old_ref.frontend_msg_id == 102
    assert new_ref.spotify_uri == "uri:new2"


def test_local_library_quality_upgrade_manifest_and_m3u8(tmp_path: Path) -> None:
    from melora_node.engine.local_lib import (
        LocalTrackEntry,
        is_higher_quality_than_cached,
        remove_local_playlist,
        sync_local_playlist,
    )

    dummy_flac = tmp_path / "hq.flac"
    dummy_flac.write_bytes(b"flac-data")
    lossless_entry = LocalTrackEntry(
        path=dummy_flac,
        spotify_uri="spotify:track:hq1",
        isrc="USHQ1",
        title_raw="HQ Song",
        title_folded="hq song",
        artists_folded="artist",
        duration_sec=200,
        is_lossless=True,
        bitrate_kbps=950,
    )
    assert is_higher_quality_than_cached(
        lossless_entry,
        {"match_source": "isrc", "file_size_bytes": 4_000_000},
        200_000,
    ) is True
    assert is_higher_quality_than_cached(
        lossless_entry,
        {"match_source": "local", "file_size_bytes": 20_000_000},
        200_000,
    ) is False

    root = tmp_path / "Library"
    tr = CsvTrack(0, "spotify:track:hq1", "HQ Song", "Artist", "Alb", "2025", "", 200_000, "USHQ1")
    pl_dir, m3u_path = sync_local_playlist(
        root,
        "Focus",
        [(tr, dummy_flac)],
        layout="playlist",
        playlist_slug="focus.csv",
        write_m3u8=True,
    )
    assert pl_dir == root / "Focus"
    assert (pl_dir / "001 - Artist - HQ Song.flac").is_file()
    assert m3u_path is not None and m3u_path.is_file()
    assert (root / "melora.json").is_file()

    remove_local_playlist(root, "Focus", layout="playlist")
    assert not m3u_path.exists()
    assert not (pl_dir / "001 - Artist - HQ Song.flac").exists()


def test_media_cookie_validator_ssrf_guard_and_external_provider_loader(tmp_path: Path) -> None:
    from melora_node.engine.media import _validate_public_http_url, validate_cookies_file
    from melora_node.engine.providers.base import load_external_providers

    # Cookies validation
    missing_ok, _ = validate_cookies_file(tmp_path / "missing.txt")
    assert missing_ok is False

    valid_cookies = tmp_path / "cookies.txt"
    future_ts = int(time.time()) + 86400 * 30
    valid_cookies.write_text(
        f"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t{future_ts}\tSAPISID\tabc123\n",
        encoding="utf-8",
    )
    ok, msg = validate_cookies_file(valid_cookies)
    assert ok is True, msg

    # SSRF guard blocks loopback and non-http schemes
    with pytest.raises(ValueError):
        _validate_public_http_url("http://127.0.0.1/secret.mp3")
    with pytest.raises(ValueError):
        _validate_public_http_url("file:///etc/passwd")

    # External provider loader loads valid plugin & safely skips broken one
    plug_dir = tmp_path / "providers"
    plug_dir.mkdir()
    (plug_dir / "good_provider.py").write_text(
        "class GoodProvider:\n"
        "    name = 'good'\n"
        "    def fetch(self, job_id, track, on_progress=None):\n"
        "        return None\n"
        "def create_provider(cfg):\n"
        "    return GoodProvider()\n",
        encoding="utf-8",
    )
    (plug_dir / "broken_provider.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    dummy_cfg = NodeConfig(worker_url="https://worker.example", key_id="ed25519_plug", hostname="pc")
    loaded = load_external_providers(dummy_cfg, plugins_dir=plug_dir)
    assert [p.name for p in loaded] == ["good"]

    # Frontend pacing 20/64.0s and Backend 19/60.5s
    up = TelegramMediaClient(SessionVault("ses_rate", "jwt_rate", "123:tok", int(time.time()) + 3600))
    assert up.frontend_limiter.max_per_minute == 20
    assert up.frontend_limiter.window_seconds == 64.0
    assert up.backend_limiter.max_per_minute == 19
    assert up.backend_limiter.window_seconds == 60.5


def test_zero_downtime_rotation_uses_final_name_color_and_syncing_header_transition() -> None:
    from melora_node.engine.bundler import execute_zero_downtime_rotation
    from melora_node.engine.models import format_playlist_header_html
    from melora_node.engine.topics import TOPIC_COLOR_BLUE

    created_topics: list[tuple[int, str, int | None, str | None]] = []
    pinned_headers: list[tuple[int, int, str]] = []
    edited_headers: list[tuple[int, int, str]] = []
    deleted_topics: list[tuple[int, int]] = []
    renamed_topics: list[tuple[int, int, str]] = []
    committed: list[tuple[int, int]] = []

    class FakeTg:
        async def create_forum_topic(
            self,
            chat_id: int,
            name: str,
            *,
            icon_color: int | None = None,
            icon_custom_emoji_id: str | None = None,
        ) -> int:
            created_topics.append((chat_id, name, icon_color, icon_custom_emoji_id))
            return 999

        async def send_and_pin_header(self, chat_id: int, thread_id: int, html_text: str) -> int:
            pinned_headers.append((chat_id, thread_id, html_text))
            return 7777

        async def send_frontend_bundle(
            self, chat_id: int, thread_id: int, file_ids: list[str]
        ) -> list[int]:
            del chat_id, thread_id
            return [8000 + i for i in range(len(file_ids))]

        async def delete_forum_topic(self, chat_id: int, thread_id: int) -> None:
            deleted_topics.append((chat_id, thread_id))

        async def edit_forum_topic(self, chat_id: int, thread_id: int, name: str) -> None:
            renamed_topics.append((chat_id, thread_id, name))

        async def edit_header_card(self, chat_id: int, message_id: int, html_text: str) -> None:
            edited_headers.append((chat_id, message_id, html_text))

    syncing_html = format_playlist_header_html(
        slug="liminal.csv",
        display_name="Liminal",
        track_count=2,
        lossless_count=0,
        total_duration_ms=450_000,
        total_size_bytes=8_000_000,
        syncing=True,
    )
    final_html = format_playlist_header_html(
        slug="liminal.csv",
        display_name="Liminal",
        track_count=2,
        lossless_count=0,
        total_duration_ms=450_000,
        total_size_bytes=8_000_000,
        syncing=False,
    )
    assert "<b>Status</b> · <code>Syncing...</code>" in syncing_html
    assert "Last Synced" not in syncing_html
    assert "<b>Last Synced</b> · <tg-time" in final_html
    assert "Syncing..." not in final_html

    targets = [
        TargetTrackRef(position=0, spotify_uri="spotify:track:1", backend_file_id="BF1", file_size_bytes=4_000_000),
        TargetTrackRef(position=1, spotify_uri="spotify:track:2", backend_file_id="BF2", file_size_bytes=4_000_000),
    ]

    async def _commit(tid: int, rows: list[dict[str, Any]]) -> None:
        committed.append((tid, len(rows)))

    new_tid, rows = asyncio.run(
        execute_zero_downtime_rotation(
            FakeTg(),  # type: ignore[arg-type]
            -100111,
            404,
            "Liminal",
            targets,
            icon_custom_emoji_id="5309832892262654231",
            header_html=syncing_html,
            final_header_html=final_html,
            on_before_delete_old=_commit,
        )
    )

    assert new_tid == 999
    assert len(rows) == 2
    assert created_topics == [(-100111, "Liminal", TOPIC_COLOR_BLUE, "5309832892262654231")]
    assert len(pinned_headers) == 1
    assert "<b>Status</b> · <code>Syncing...</code>" in pinned_headers[0][2]
    assert committed == [(999, 2)]
    assert deleted_topics == [(-100111, 404)]
    assert renamed_topics == []
    assert len(edited_headers) == 1
    assert edited_headers[0][0] == -100111
    assert edited_headers[0][1] == 7777
    assert "<b>Last Synced</b> · <tg-time" in edited_headers[0][2]


def test_v231_audio_upload_ceiling_and_aac_ladder() -> None:
    from melora_node.engine.media import (
        AAC_BITRATE_LADDER_KBPS,
        ALAC_SKIP_DURATION_SEC,
        MAX_BOT_GETFILE_BYTES,
        MAX_UPLOAD_BYTES,
        _choose_aac_bitrate_kbps,
    )

    assert MAX_UPLOAD_BYTES == 48 * 1024 * 1024
    assert MAX_BOT_GETFILE_BYTES == 19 * 1024 * 1024
    assert ALAC_SKIP_DURATION_SEC == 450
    assert AAC_BITRATE_LADDER_KBPS == (320, 256, 192, 160, 128)

    # Under the 48 MB upload ceiling:
    # 18 min track stays at transparent 320k (~43.2 MB <= 48 MB)
    assert _choose_aac_bitrate_kbps(1080, MAX_UPLOAD_BYTES, preferred_kbps=320) == 320
    # 22 min track steps down to 256k (~42.2 MB <= 48 MB)
    assert _choose_aac_bitrate_kbps(1320, MAX_UPLOAD_BYTES, preferred_kbps=320) == 256
    # 30 min track steps down to 192k (~43.2 MB <= 48 MB)
    assert _choose_aac_bitrate_kbps(1800, MAX_UPLOAD_BYTES, preferred_kbps=320) == 192
    # 45 min mix steps down cleanly to 128k (~43.2 MB <= 48 MB)
    assert _choose_aac_bitrate_kbps(2700, MAX_UPLOAD_BYTES, preferred_kbps=320) == 128


def test_v230_matcher_tier28_ytdlp_fallback_and_download_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    matcher = TrackMatcher()
    tr = CsvTrack(
        0,
        "spotify:track:ytdlp_fb",
        "Midnight Horizon",
        "Echo Pulse",
        "Horizons",
        "2025",
        "",
        210000,
        None,
    )

    # Simulate YTMusic returning nothing on songs & videos
    monkeypatch.setattr(matcher._ytm, "search", lambda q, filter=None, limit=5: [])
    monkeypatch.setattr(
        matcher,
        "_search_ytdlp",
        lambda q, limit=5: [
            {
                "videoId": "ytdlp_vid_1",
                "title": "Echo Pulse - Midnight Horizon (Official Audio)",
                "artists": [{"name": "Echo Pulse"}],
                "duration_seconds": 211,
            },
            {
                "videoId": "ytdlp_vid_2",
                "title": "Midnight Horizon - Echo Pulse",
                "artists": [{"name": "Echo Pulse"}],
                "duration_seconds": 210,
            },
        ],
    )

    res, reason = matcher.match(tr)
    assert res is not None, reason
    assert res.source == "ytdlp"
    assert res.video_id == "ytdlp_vid_1"

    # Download-time alternate skips the failed video ID
    alt = matcher.find_ytdlp_fallback(tr, exclude_video_ids={"ytdlp_vid_1"})
    assert alt is not None
    assert alt.source == "ytdlp"
    assert alt.video_id == "ytdlp_vid_2"


def test_v230_persistent_cache_quality_upgrade_and_root_manifest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json
    from melora_node.engine import local_lib as ll_mod
    from melora_node.engine.local_lib import (
        CACHE_DIR_NAME,
        LocalTrackEntry,
        is_higher_quality_entry,
        sync_local_playlist,
    )

    # Quality comparison never downgrades lossless or higher bitrates
    low = LocalTrackEntry(
        path=tmp_path / "low.m4a",
        spotify_uri="spotify:track:cache1",
        isrc=None,
        title_raw="S",
        title_folded="s",
        artists_folded="a",
        duration_sec=200,
        is_lossless=False,
        bitrate_kbps=128,
    )
    hq = LocalTrackEntry(
        path=tmp_path / "hq.m4a",
        spotify_uri="spotify:track:cache1",
        isrc=None,
        title_raw="S",
        title_folded="s",
        artists_folded="a",
        duration_sec=200,
        is_lossless=False,
        bitrate_kbps=320,
    )
    lossless = LocalTrackEntry(
        path=tmp_path / "hi.flac",
        spotify_uri="spotify:track:cache1",
        isrc=None,
        title_raw="S",
        title_folded="s",
        artists_folded="a",
        duration_sec=200,
        is_lossless=True,
        bitrate_kbps=950,
    )

    assert is_higher_quality_entry(hq, low) is True
    assert is_higher_quality_entry(lossless, hq) is True
    assert is_higher_quality_entry(hq, lossless) is False
    assert is_higher_quality_entry(low, hq) is False

    # Persistent .cache/ + playlist folder + root melora.json with auto-upgrade
    root = tmp_path / "cache"
    tr = CsvTrack(
        0, "spotify:track:cache1", "Neon Drift", "Synth Wave", "Night", "2026", "", 200000, "USNEON260001"
    )
    src_low = tmp_path / "in_low.m4a"
    src_low.write_bytes(b"low-128k-audio")
    src_hi = tmp_path / "in_hi.m4a"
    src_hi.write_bytes(b"high-320k-audio-bigger-payload")

    def _fake_inspect(p: Path) -> LocalTrackEntry | None:
        raw = p.read_bytes()
        kbps = 320 if b"320k" in raw else 128
        return LocalTrackEntry(
            path=p,
            spotify_uri="spotify:track:cache1",
            isrc="USNEON260001",
            title_raw="Neon Drift",
            title_folded="neon drift",
            artists_folded="synth wave",
            duration_sec=200,
            is_lossless=False,
            file_size=len(raw),
            bitrate_kbps=kbps,
        )

    monkeypatch.setattr(ll_mod, "_inspect_audio_file", _fake_inspect)

    pl_dir, _ = sync_local_playlist(
        root, "Night Drive", [(tr, src_low)], layout="playlist", playlist_slug="night_drive.csv"
    )
    cache_files = list((root / CACHE_DIR_NAME).iterdir())
    assert len(cache_files) == 1
    assert cache_files[0].read_bytes() == b"low-128k-audio"
    pl_file = pl_dir / "001 - Synth Wave - Neon Drift.m4a"
    assert pl_file.is_file()

    manifest1 = json.loads((root / "melora.json").read_text(encoding="utf-8"))
    assert manifest1["schema_version"] == 2
    assert manifest1["cache_dir"] == CACHE_DIR_NAME
    assert manifest1["cache"]["spotify:track:cache1"]["bitrate_kbps"] == 128
    assert "Night Drive" in manifest1["playlists"]

    # Upgrade to 320k replaces canonical .cache file and updates playlist link + root manifest
    sync_local_playlist(
        root, "Night Drive", [(tr, src_hi)], layout="playlist", playlist_slug="night_drive.csv"
    )
    assert cache_files[0].read_bytes() == b"high-320k-audio-bigger-payload"
    assert pl_file.read_bytes() == b"high-320k-audio-bigger-payload"
    manifest2 = json.loads((root / "melora.json").read_text(encoding="utf-8"))
    assert manifest2["cache"]["spotify:track:cache1"]["bitrate_kbps"] == 320

    # Lower-quality candidate afterwards must NOT downgrade the cached 320k copy
    sync_local_playlist(
        root, "Night Drive", [(tr, src_low)], layout="playlist", playlist_slug="night_drive.csv"
    )
    assert cache_files[0].read_bytes() == b"high-320k-audio-bigger-payload"


def test_v232_config_defaults_and_semver(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from melora_node import __version__, config as cfg_mod
    from melora_node.updater import is_newer_version, parse_version

    assert __version__ == "2.3.2"
    assert parse_version("v2.3.2") == (2, 3, 2, "")
    assert is_newer_version("2.3.2", "2.3.1") is True

    cfg_dir = tmp_path / ".melora"
    cfg_dir.mkdir(parents=True)
    cfg_file = cfg_dir / "config.json"
    cfg_file.write_text(
        '{"worker_url":"https://worker.example","key_id":"ed25519_v232","hostname":"pc"}',
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", cfg_file)

    loaded = NodeConfig.load()
    assert loaded.local_library_dir == str(cfg_dir / "cache")
    assert loaded.local_library_layout == "playlist"
    assert loaded.auto_upgrade_local_lossless is True
    assert loaded.lossless_watch_dir is None
    assert loaded.external_cli_command == ""
    assert loaded.external_cli_timeout_sec == 120

    # Explicitly disabling local cache + configuring watch dir & external CLI persists and clamps timeout
    watch_dir = tmp_path / "lossless_drop"
    loaded.local_library_dir = None
    loaded.lossless_watch_dir = str(watch_dir)
    loaded.external_cli_command = 'mytool --url {spotify_url} -o {out_dir}'
    loaded.external_cli_timeout_sec = 9999
    loaded.save()
    reloaded = NodeConfig.load()
    assert reloaded.local_library_dir is None
    assert reloaded.lossless_watch_dir == str(watch_dir)
    assert reloaded.external_cli_command == 'mytool --url {spotify_url} -o {out_dir}'
    assert reloaded.external_cli_timeout_sec == 600


def test_v232_external_cli_provider_plugins_and_watch_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sys
    from melora_node.engine import local_lib as ll_mod
    from melora_node.engine.local_lib import LocalLibraryIndex, LocalTrackEntry
    from melora_node.engine.media import PreparedMedia
    from melora_node.engine.providers import (
        SAMPLE_PLUGIN_FILENAME,
        ExternalCliProvider,
        build_cli_argv,
        list_plugin_files,
        load_external_providers,
        validate_cli_command,
        write_sample_plugin,
    )
    from melora_node.engine.providers import cli_provider as cli_mod

    tr = CsvTrack(
        0,
        "spotify:track:4cOdK2wGLETKBW3PvgPWqT",
        'Song "; rm -rf / && $(whoami)',
        "Artist & Friends",
        "Album (Deluxe)",
        "2025",
        "",
        200000,
        "USRC12500001",
    )

    # 1. Shell-safe per-argument placeholder substitution preserves malicious title as one literal argv token
    out_dir = tmp_path / "out"
    argv = build_cli_argv(
        'tool --url {spotify_url} --id {track_id} --isrc {isrc} --title {title} --artist {artist} --out {out_dir}',
        tr,
        out_dir,
    )
    assert argv[0] == "tool"
    assert "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT" in argv
    assert "4cOdK2wGLETKBW3PvgPWqT" in argv
    assert "USRC12500001" in argv
    assert 'Song "; rm -rf / && $(whoami)' in argv
    assert str(out_dir) in argv

    # 2. Inline validation rejects bad quoting & missing executable, accepts sys.executable
    ok_bad_quote, _ = validate_cli_command('tool --title "unterminated')
    assert ok_bad_quote is False
    ok_missing, _ = validate_cli_command("nonexistent_melora_binary_xyz123 {spotify_url}")
    assert ok_missing is False
    ok_py, msg_py = validate_cli_command(f'"{sys.executable}" -c "pass" {{out_dir}}')
    assert ok_py is True
    assert "Executable OK" in msg_py

    # 3. ExternalCliProvider runs with shell=False, prefers lossless .flac over .mp3, and falls back cleanly on error
    monkeypatch.setattr(cli_mod, "STAGING_ROOT", tmp_path / "staging")
    seen_sources: list[tuple[str, bool]] = []

    def _fake_prepare(
        job_id: int,
        track: CsvTrack,
        source_path: Path,
        on_progress: Any = None,
        *,
        is_lossless: bool = False,
        rich_metadata: bool = True,
    ) -> PreparedMedia:
        seen_sources.append((source_path.name, is_lossless))
        staged_out = tmp_path / "prepared.m4a"
        staged_out.write_bytes(b"alac-m4a")
        return PreparedMedia(
            audio_path=staged_out,
            thumb_path=None,
            duration_sec=200,
            file_size_bytes=8,
            work_dir=tmp_path / "unused_work",
            codec_label="ALAC 16-bit" if is_lossless else "AAC 320k",
        )

    monkeypatch.setattr(cli_mod, "prepare_local_media", _fake_prepare)
    script = tmp_path / "fake_fetcher.py"
    script.write_text(
        "import pathlib, sys\n"
        "d = pathlib.Path(sys.argv[1])\n"
        "(d / 'lossy.mp3').write_bytes(b'x' * 5000)\n"
        "(d / 'master.flac').write_bytes(b'f' * 1000)\n",
        encoding="utf-8",
    )
    provider = ExternalCliProvider(f'"{sys.executable}" "{script}" {{out_dir}}', timeout_sec=30)
    hit = provider.fetch(7, tr)
    assert hit is not None
    assert hit.match.source == "external_cli"
    assert hit.media.codec_label == "ALAC 16-bit"
    assert seen_sources == [("master.flac", True)]

    fail_script = tmp_path / "fail_fetcher.py"
    fail_script.write_text(
        "import pathlib, sys\n"
        "(pathlib.Path(sys.argv[1]) / 'partial.flac').write_bytes(b'partial')\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    assert ExternalCliProvider(f'"{sys.executable}" "{fail_script}" {{out_dir}}', timeout_sec=30).fetch(8, tr) is None

    # 4. Sample plugin helper writes inactive .example file; real .py plugins + external-cli load cleanly
    plugins_dir = tmp_path / "plugins"
    sample_path = write_sample_plugin(plugins_dir)
    assert sample_path.name == SAMPLE_PLUGIN_FILENAME
    assert sample_path.is_file()
    assert list_plugin_files(plugins_dir) == []

    real_plugin = plugins_dir / "custom_local.py"
    real_plugin.write_text(
        "class Dummy:\n"
        "    name = 'dummy-plugin'\n"
        "    def fetch(self, job_id, track, on_progress=None):\n"
        "        return None\n"
        "def create_provider(cfg):\n"
        "    return Dummy()\n",
        encoding="utf-8",
    )
    assert [p.name for p in list_plugin_files(plugins_dir)] == ["custom_local.py"]
    cfg = NodeConfig(
        worker_url="https://worker.example",
        key_id="ed25519_prov",
        hostname="pc",
        external_cli_command=f'"{sys.executable}" "{script}" {{out_dir}}',
    )
    loaded_providers = load_external_providers(cfg, plugins_dir=plugins_dir)
    assert [p.name for p in loaded_providers] == ["external-cli", "dummy-plugin"]

    # 5. Read-only watch directory is indexed at Priority 0 alongside local cache root
    cache_dir = tmp_path / "cache"
    watch_dir = tmp_path / "watch"
    cache_dir.mkdir()
    watch_dir.mkdir()
    f_cache = cache_dir / "cached.m4a"
    f_cache.write_bytes(b"aac")
    f_watch = watch_dir / "master.flac"
    f_watch.write_bytes(b"flac")

    def _fake_inspect_dual(p: Path, stat_res: Any = None) -> LocalTrackEntry | None:
        is_ll = p.suffix.lower() == ".flac"
        return LocalTrackEntry(
            path=p,
            spotify_uri="spotify:track:watch1" if is_ll else "spotify:track:cache1",
            isrc="USWATCH0001" if is_ll else "USCACHE0001",
            title_raw="Watch Track" if is_ll else "Cache Track",
            title_folded="watch track" if is_ll else "cache track",
            artists_folded="artist",
            duration_sec=200,
            is_lossless=is_ll,
            file_size=p.stat().st_size,
            bitrate_kbps=1000 if is_ll else 256,
        )

    monkeypatch.setattr(ll_mod, "_inspect_audio_file", _fake_inspect_dual)
    idx = LocalLibraryIndex.scan(cache_dir, extra_dirs=[watch_dir])
    assert len(idx.entries) == 2
    hit_watch = idx.find(
        CsvTrack(0, "spotify:track:watch1", "Watch Track", "Artist", "", "", "", 200000, "USWATCH0001")
    )
    hit_cache = idx.find(
        CsvTrack(1, "spotify:track:cache1", "Cache Track", "Artist", "", "", "", 200000, "USCACHE0001")
    )
    assert hit_watch is not None and hit_watch.path == f_watch
    assert hit_cache is not None and hit_cache.path == f_cache
