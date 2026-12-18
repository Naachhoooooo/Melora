"""Clean-slate Melora Node v3.0 unit and integration test suite."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import shutil
import subprocess
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from melora_node.api_client import WorkerClient
from melora_node.auth import Ed25519KeyStore, ProviderCredentialStore, SessionVault
from melora_node.cache import LocalCacheDB
from melora_node.config import SCHEMA_VERSION, NodeConfig, validate_manifest_url
from melora_node.engine.bundler import ExistingTrackRef, TargetTrackRef, plan_bundle_update
from melora_node.engine.local_lib import LocalLibraryIndex
from melora_node.engine.lossless.mirrors import MirrorPool, _extract_stream_url_from_json
from melora_node.engine.lossless.resolver import CrossPlatformResolver, ResolvedTrackIds
from melora_node.engine.lossless.verifier import verify_lossless_flac
from melora_node.engine.matcher import normalize_title
from melora_node.engine.media import _validate_public_http_url, prepare_lossless_dual_output
from melora_node.engine.models import format_backend_caption
from melora_node.engine.parser import CsvTrack, extract_selected_from_zip, parse_exportify_csv_bytes
from melora_node.sidecar import SidecarController, SidecarServer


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

    headers = ks.sign_headers(
        "GET", "https://worker.example/api/node/session/poll?session_id=ses_99", ""
    )
    canonical = (
        f"GET\n/api/node/session/poll?session_id=ses_99\n"
        f"{headers['X-Node-Timestamp']}\n{headers['X-Node-Nonce']}\n"
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    )
    pub.verify(base64.b64decode(headers["X-Node-Signature"]), canonical.encode("utf-8"))


def test_v3_config_strict_schema_rejects_v2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import melora_node.config as cfg_mod

    cfg_file = tmp_path / "config.json"
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", cfg_file)

    cfg = NodeConfig(
        worker_url="https://melora.example.workers.dev/",
        key_id="ed25519_abc123",
        device_name="studio-node",
    )
    assert cfg.schema_version == SCHEMA_VERSION
    assert cfg.hostname == "studio-node"
    assert cfg.worker_url == "https://melora.example.workers.dev"
    cfg.save()

    loaded = NodeConfig.load()
    assert loaded.schema_version == 3
    assert loaded.lossless_enabled is True
    assert loaded.source_priority == ["accounts", "mirrors", "ytm"]

    # Reject legacy v2 config schema cleanly
    cfg_file.write_text(
        json.dumps({"worker_url": "https://x.dev", "key_id": "k1", "hostname": "old"}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Unsupported config schema version"):
        NodeConfig.load()

    with pytest.raises(ValueError):
        validate_manifest_url("http://insecure.example/mirrors.json")


@pytest.mark.asyncio
async def test_worker_client_regenerates_nonce_on_5xx_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    priv = Ed25519PrivateKey.generate()
    cfg = NodeConfig(worker_url="https://worker.example", key_id="ed25519_test", device_name="pc")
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
        "spotify:episode:ep1,Podcast Ep,,Podcast Show,2024-01-01,,98460,\n"
    ).encode("utf-8-sig")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("__MACOSX/._Gym_Mix.csv", b"junk")
        zf.writestr("Playlists/Gym_Mix.csv", csv_text)

    parsed = extract_selected_from_zip(buf.getvalue(), ["gym_mix.csv"])
    assert len(parsed) == 1
    assert parsed[0].slug == "gym_mix.csv"
    assert len(parsed[0].tracks) == 1
    assert parsed[0].tracks[0].isrc == "USRC1"
    assert normalize_title('Song Title (From "Movie") - 2023 Remaster') == "Song Title"

    empty = parse_exportify_csv_bytes("empty.csv", b"Album URI,Album Name\nspotify:album:1,A\n")
    assert empty.tracks == []


def test_bundler_prefix_match_and_47h_rotation() -> None:
    now = 1_800_000_000
    old = now - (48 * 3600)
    existing = [
        ExistingTrackRef(
            position=i,
            spotify_uri=f"uri:{i}",
            frontend_msg_id=100 + i,
            bundle_index=i // 10,
            posted_at=old,
        )
        for i in range(10)
    ]
    targets_append = [
        TargetTrackRef(
            position=i,
            spotify_uri=f"uri:{i}",
            backend_file_id=f"f:{i}",
            file_size_bytes=1000,
        )
        for i in range(12)
    ]
    plan_append = plan_bundle_update(existing, targets_append, now_sec=now)
    assert not plan_append.needs_topic_rotation
    assert plan_append.unchanged_prefix_count == 10
    assert len(plan_append.tail_targets) == 2

    targets_edit = list(targets_append[:10])
    targets_edit[3] = TargetTrackRef(3, "uri:new3", "f:new3", 1000)
    plan_edit = plan_bundle_update(existing, targets_edit, now_sec=now)
    assert plan_edit.needs_topic_rotation


def test_sqlite_cache_db_circuit_breaker_and_vault_queries(tmp_path: Path) -> None:
    db = LocalCacheDB(tmp_path / "cache.db")
    try:
        db.put_resolved_ids(
            spotify_uri="spotify:track:abc",
            isrc="USRC17607839",
            tidal_id="12345",
            qobuz_id="67890",
            deezer_id="54321",
        )
        hit = db.get_resolved_ids("spotify:track:abc")
        assert hit is not None
        assert hit.tidal_id == "12345"
        assert hit.qobuz_id == "67890"

        # Circuit breaker failure progression
        rec1 = db.record_mirror_result(
            mirror_id="m1",
            name="Relay 1",
            provider="tidal",
            ok=False,
            latency_ms=400,
            error="429",
        )
        assert rec1.status == "cooldown"
        assert rec1.consecutive_failures == 1
        assert rec1.cooldown_until > int(time.time())

        rec_ok = db.record_mirror_result(
            mirror_id="m1",
            name="Relay 1",
            provider="tidal",
            ok=True,
            latency_ms=42,
        )
        assert rec_ok.status == "ready"
        assert rec_ok.consecutive_failures == 0
        assert rec_ok.latency_ms == 42

        # Parameterized vault search + stats
        db.replace_vault_tracks(
            [
                {
                    "path": "In Rainbows/Radiohead - Nude.flac",
                    "spotify_uri": "spotify:track:1",
                    "isrc": "GBBKS0700014",
                    "title": "Nude",
                    "artists": "Radiohead",
                    "album": "In Rainbows",
                    "duration_sec": 255,
                    "codec": "FLAC",
                    "bits_per_sample": 16,
                    "sample_rate": 44100,
                    "bitrate_kbps": 0,
                    "is_lossless": True,
                    "file_size": 25_000_000,
                    "mtime_ns": 1,
                    "playlist_hint": "Night",
                },
                {
                    "path": "Overflow/Rival Consoles - Solaris.m4a",
                    "spotify_uri": "spotify:track:2",
                    "isrc": "GBE8S2100192",
                    "title": "Solaris",
                    "artists": "Rival Consoles",
                    "album": "Overflow",
                    "duration_sec": 210,
                    "codec": "AAC",
                    "bits_per_sample": 16,
                    "sample_rate": 44100,
                    "bitrate_kbps": 256,
                    "is_lossless": False,
                    "file_size": 8_000_000,
                    "mtime_ns": 1,
                    "playlist_hint": "Night",
                },
            ]
        )
        stats = db.vault_stats()
        assert stats["total_tracks"] == 2
        assert stats["lossless_tracks"] == 1
        assert stats["lossy_tracks"] == 1
        assert stats["total_bytes"] == 33_000_000

        only_flac = db.query_vault_tracks(format_filter="flac")
        assert len(only_flac) == 1
        assert only_flac[0]["title"] == "Nude"

        by_search = db.query_vault_tracks(search="Radiohead")
        assert len(by_search) == 1
    finally:
        db.close()


def test_cross_platform_resolver_and_mirror_manifest_extraction(tmp_path: Path) -> None:
    db = LocalCacheDB(tmp_path / "cache.db")

    def handler(request: httpx.Request) -> httpx.Response:
        if "song.link" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "linksByPlatform": {
                        "tidal": {"url": "https://listen.tidal.com/track/99887766"},
                        "deezer": {"url": "https://www.deezer.com/track/11223344"},
                    }
                },
            )
        return httpx.Response(404)

    http = httpx.Client(transport=httpx.MockTransport(handler))
    resolver = CrossPlatformResolver(db, http_client=http)
    try:
        track = CsvTrack(
            0,
            "spotify:track:4cOdK2wGLETKBW3PvgPWqT",
            "Nude",
            "Radiohead",
            "In Rainbows",
            "2007",
            "",
            255000,
            "GBBKS0700014",
        )
        res = resolver.resolve(track)
        assert res.tidal_id == "99887766"
        assert res.deezer_id == "11223344"

        # Verify base64 Tidal manifest extraction
        manifest = base64.b64encode(
            json.dumps({"urls": ["https://cdn.example.com/audio.flac"]}).encode("utf-8")
        ).decode("ascii")
        extracted = _extract_stream_url_from_json({"data": {"manifest": manifest}})
        assert extracted == "https://cdn.example.com/audio.flac"

        # SSRF guard blocks loopback and metadata IPs
        with pytest.raises(ValueError):
            _validate_public_http_url("http://127.0.0.1:8080/internal")
        with pytest.raises(ValueError):
            _validate_public_http_url("http://169.254.169.254/latest/meta-data/")
    finally:
        http.close()
        db.close()


def test_flac_verifier_and_dual_flac_alac_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")

    import melora_node.engine.media as media_mod
    from mutagen.flac import FLAC
    from mutagen.mp4 import MP4

    monkeypatch.setattr(media_mod, "STAGING_ROOT", tmp_path / "staging")

    # 1. Fake text file must fail FLAC magic header verification
    fake = tmp_path / "fake.flac"
    fake.write_bytes(b"NOT_A_FLAC_FILE_AT_ALL" * 100)
    bad_info, bad_reason = verify_lossless_flac(fake, expected_duration_ms=2000)
    assert bad_info is None
    assert bad_reason

    # 2. Generate real 24-bit/48kHz stereo FLAC and verify dual output (tagged FLAC + 16-bit ALAC M4A)
    src_flac = tmp_path / "master_24bit.flac"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=2",
            "-ac",
            "2",
            "-sample_fmt",
            "s32",
            "-ar",
            "48000",
            str(src_flac),
        ],
        check=True,
    )
    ok_info, ok_reason = verify_lossless_flac(src_flac, expected_duration_ms=2000)
    assert ok_info is not None, ok_reason
    assert ok_info.sample_rate == 48000

    track = CsvTrack(
        0,
        "spotify:track:m83",
        "Midnight City",
        "M83",
        "Hurry Up",
        "2011",
        "",
        2000,
        "FR9W11103667",
    )
    prep = prepare_lossless_dual_output(
        99,
        track,
        src_flac,
        rich_metadata=False,
        source_spec="FLAC 24-bit · 48 kHz",
    )
    try:
        assert prep.local_master_path is not None and prep.local_master_path.suffix == ".flac"
        assert prep.audio_path.suffix == ".m4a"
        assert prep.codec_label == "ALAC 16-bit"
        assert "FLAC" in prep.audio_spec and "ALAC" in prep.audio_spec

        # Verify Vorbis tags on native FLAC master
        fl = FLAC(str(prep.local_master_path))
        assert fl["title"] == ["Midnight City"]
        assert fl["isrc"] == ["FR9W11103667"]

        # Verify 16-bit ALAC M4A for Telegram
        mp4 = MP4(str(prep.audio_path))
        assert mp4.info.codec == "alac"
        assert mp4["\xa9nam"] == ["Midnight City"]

        # Verify archiving preserves .flac and LocalLibraryIndex indexes it cleanly
        vault_root = tmp_path / "vault"
        vault_index = LocalLibraryIndex([])
        archived = vault_index.archive_file(
            vault_root,
            track,
            src_path=prep.local_master_path,
            playlist_name="Night Drive",
            layout="flat",
        )
        assert archived is not None and archived.suffix == ".flac"
        idx = LocalLibraryIndex.scan(vault_root)
        assert len(idx.entries) == 1
        assert idx.entries[0].is_lossless is True
    finally:
        prep.cleanup()


def test_backend_caption_lossless_badge() -> None:
    track = CsvTrack(
        0,
        "spotify:track:5FRIaaCcAlC3GBjqYkVBbm",
        "Dreamcatcher",
        "Bahramji",
        "Call of the Mystic",
        "2004",
        "",
        462000,
        "DEBL60843489",
    )
    cap = format_backend_caption(
        track,
        match_source="lossless",
        playlist_name="Liminal",
        file_size_bytes=24 * 1024 * 1024,
        codec_label="ALAC 16-bit",
    )
    assert "FLAC -&gt; ALAC 16-BIT" in cap
    assert "<b>Playlist</b> · <code>Liminal</code>" in cap


@pytest.mark.asyncio
async def test_sidecar_enforces_bearer_token_and_origin_allowlist(tmp_path: Path) -> None:
    cache_db = LocalCacheDB(tmp_path / "sidecar_cache.db")

    class MemoryCredStore(ProviderCredentialStore):
        def __init__(self) -> None:
            super().__init__("test-mem")
            self._mem: dict[str, dict[str, Any]] = {}

        def save_credentials(self, provider: str, data: dict[str, Any]) -> None:
            self._mem[self._validate_provider(provider)] = dict(data)

        def load_credentials(self, provider: str) -> dict[str, Any] | None:
            return self._mem.get(self._validate_provider(provider))

        def delete_credentials(self, provider: str) -> None:
            self._mem.pop(self._validate_provider(provider), None)

    ctrl = SidecarController(cache_db=cache_db, cred_store=MemoryCredStore())
    token = "a" * 64
    server = SidecarServer(ctrl, token, port=0)
    port = await server.start()
    base_url = f"http://127.0.0.1:{port}"

    try:
        async with httpx.AsyncClient() as client:
            # 1. Missing token -> 401
            r_unauth = await client.get(f"{base_url}/api/bootstrap")
            assert r_unauth.status_code == 401

            # 2. Disallowed Origin -> 403
            r_evil = await client.get(
                f"{base_url}/api/bootstrap",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Origin": "https://evil.example",
                },
            )
            assert r_evil.status_code == 403

            # 3. Valid Bearer token + allowed Origin -> 200
            r_ok = await client.get(
                f"{base_url}/api/bootstrap",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Origin": "tauri://localhost",
                },
            )
            assert r_ok.status_code == 200
            data = r_ok.json()
            assert data["version"] == "3.0.0"
            assert "sources" in data
            assert r_ok.headers.get("access-control-allow-origin") == "tauri://localhost"

            # 4. Authenticated /api/health -> 200
            r_health = await client.get(
                f"{base_url}/api/health",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r_health.status_code == 200
            assert r_health.json()["ok"] is True

            # 5. Connect Qobuz credential -> stored safely, never leaked in response
            r_qobuz = await client.post(
                f"{base_url}/api/sources/accounts/qobuz",
                headers={"Authorization": f"Bearer {token}"},
                json={"auth_token": "secret_tok_999", "app_id": "12345", "label": "Studio"},
            )
            assert r_qobuz.status_code == 200
            body_text = r_qobuz.text
            assert "secret_tok_999" not in body_text
            assert r_qobuz.json()["accounts"]["qobuz"]["connected"] is True

        # Non-loopback binding rejected unless allow_remote=True
        with pytest.raises(ValueError):
            SidecarServer(ctrl, token, host="0.0.0.0", port=0)
    finally:
        await server.stop()


def test_mirror_pool_skips_cooled_down_endpoint(tmp_path: Path) -> None:
    db = LocalCacheDB(tmp_path / "mirror_cache.db")
    try:
        pool = MirrorPool(db)
        db.record_mirror_result(
            mirror_id="hifi-tidal-1",
            name="Hi-Fi Tidal Relay A",
            provider="tidal",
            ok=False,
            latency_ms=500,
            error="HTTP 429",
        )
        candidates = pool._ordered_candidates(
            ResolvedTrackIds(
                spotify_uri="spotify:track:abc",
                spotify_id="abc",
                isrc="",
                tidal_id="12345",
            )
        )
        ids = [c.mirror_id for c in candidates]
        assert "hifi-tidal-1" not in ids
        assert "hifi-tidal-2" in ids
        pool.close()
    finally:
        db.close()


@pytest.mark.asyncio
async def test_zero_downtime_rotation_stages_icon_and_old_topic_deletion() -> None:
    from melora_node.engine.bundler import TargetTrackRef, execute_zero_downtime_rotation

    class FakeTg:
        def __init__(self, *, fail_delete: bool = False) -> None:
            self.fail_delete = fail_delete
            self.created_calls: list[dict[str, Any]] = []
            self.deleted_threads: list[int] = []

        async def create_forum_topic(
            self,
            chat_id: int,
            name: str,
            *,
            icon_color: int | None = None,
            icon_custom_emoji_id: str | None = None,
        ) -> int:
            self.created_calls.append(
                {
                    "chat_id": chat_id,
                    "name": name,
                    "icon_color": icon_color,
                    "icon_custom_emoji_id": icon_custom_emoji_id,
                }
            )
            return 777

        async def send_and_pin_header(self, chat_id: int, thread_id: int, html_text: str) -> int:
            del chat_id, thread_id, html_text
            return 9001

        async def send_frontend_bundle(
            self, frontend_chat_id: int, frontend_thread_id: int, file_ids: list[str]
        ) -> list[int]:
            del frontend_chat_id, frontend_thread_id
            return [100 + i for i in range(len(file_ids))]

        async def delete_forum_topic(self, chat_id: int, thread_id: int) -> None:
            del chat_id
            if self.fail_delete:
                raise RuntimeError("Telegram API deleteForumTopic failed (400): CHAT_ADMIN_REQUIRED")
            self.deleted_threads.append(thread_id)

        async def edit_header_card(self, frontend_chat_id: int, message_id: int, html_text: str) -> None:
            del frontend_chat_id, message_id, html_text

    stages: list[tuple[str, str]] = []

    async def on_stage(phase_key: str, label: str) -> None:
        stages.append((phase_key, label))

    targets = [
        TargetTrackRef(position=0, spotify_uri="spotify:track:1", backend_file_id="BF1", file_size_bytes=1000),
        TargetTrackRef(position=1, spotify_uri="spotify:track:2", backend_file_id="BF2", file_size_bytes=2000),
    ]
    tg = FakeTg()
    new_tid, rows = await execute_zero_downtime_rotation(
        tg,  # type: ignore[arg-type]
        -100111,
        404,
        "Liminal",
        targets,
        icon_custom_emoji_id="53900016",
        header_html="<b>Syncing</b>",
        final_header_html="<b>Done</b>",
        on_stage=on_stage,
    )
    assert new_tid == 777
    assert len(rows) == 2
    assert tg.created_calls[0]["icon_custom_emoji_id"] == "53900016"
    assert tg.deleted_threads == [404]
    assert stages == [
        ("creating_topic", "New Topic Creation"),
        ("rotating_topic", "Topic Rotation"),
        ("deleting_old_topic", "Old Topic Deletion"),
    ]

    # When Telegram refuses deletion, on_old_topic_delete_error is surfaced instead of swallowed
    errors: list[str] = []
    tg_err = FakeTg(fail_delete=True)
    await execute_zero_downtime_rotation(
        tg_err,  # type: ignore[arg-type]
        -100111,
        404,
        "Liminal",
        targets,
        on_old_topic_delete_error=lambda exc: errors.append(str(exc)),
    )
    assert len(errors) == 1
    assert "CHAT_ADMIN_REQUIRED" in errors[0]


@pytest.mark.asyncio
async def test_github_updater_semver_and_sidecar_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from melora_node.config import DEFAULT_GITHUB_REPO
    from melora_node.updater import (
        check_github_release_update,
        clear_update_cache,
        is_newer_version,
    )

    clear_update_cache()
    cfg = NodeConfig(
        worker_url="https://melora.example.workers.dev",
        key_id="ed25519_upd",
        device_name="updater-test",
        github_repo="",
    )
    assert cfg.github_repo == DEFAULT_GITHUB_REPO

    assert is_newer_version("v3.0.1", "3.0.0") is True
    assert is_newer_version("v3.0.0", "3.0.0") is False
    assert is_newer_version("v3.1.0-rc1", "3.1.0") is False
    assert is_newer_version("v3.1.0", "3.1.0-rc1") is True

    def gh_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/repos/{DEFAULT_GITHUB_REPO}/releases/latest"
        return httpx.Response(
            200,
            json={
                "tag_name": "v3.1.0",
                "name": "Melora Node v3.1.0",
                "html_url": f"https://github.com/{DEFAULT_GITHUB_REPO}/releases/tag/v3.1.0",
                "published_at": "2026-12-16T00:00:00Z",
                "body": "Installer release",
                "assets": [
                    {
                        "name": "Melora-Node_3.1.0_x64-setup.exe",
                        "browser_download_url": f"https://github.com/{DEFAULT_GITHUB_REPO}/releases/download/v3.1.0/Melora-Node_3.1.0_x64-setup.exe",
                    },
                    {
                        "name": "Melora-Node-android-arm64.apk",
                        "browser_download_url": f"https://github.com/{DEFAULT_GITHUB_REPO}/releases/download/v3.1.0/Melora-Node-android-arm64.apk",
                    },
                    {
                        "name": "SHA256SUMS.txt",
                        "browser_download_url": f"https://github.com/{DEFAULT_GITHUB_REPO}/releases/download/v3.1.0/SHA256SUMS.txt",
                    },
                ],
            },
        )

    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(gh_handler))
    try:
        res = await check_github_release_update(
            DEFAULT_GITHUB_REPO, "3.0.0", force=True, http_client=mock_http
        )
        assert res["ok"] is True
        assert res["update_available"] is True
        assert res["latest_version"] == "3.1.0"
        assert res["assets"]["windows_exe"].endswith(".exe")
        assert res["assets"]["android_apk"].endswith(".apk")
        assert res["assets"]["sha256_sums"].endswith("SHA256SUMS.txt")
    finally:
        await mock_http.aclose()

    cache_db = LocalCacheDB(tmp_path / "upd_cache.db")
    ctrl = SidecarController(cache_db=cache_db)

    async def fake_check(*, force: bool = False, repo: str = "") -> dict[str, Any]:
        del force
        return {
            "ok": True,
            "repo": repo or DEFAULT_GITHUB_REPO,
            "current_version": "3.0.0",
            "latest_version": "3.1.0",
            "tag_name": "v3.1.0",
            "update_available": True,
            "release_name": "Melora Node v3.1.0",
            "release_url": f"https://github.com/{DEFAULT_GITHUB_REPO}/releases/tag/v3.1.0",
            "release_notes": "",
            "published_at": "",
            "checked_at": 1,
            "assets": {
                "windows_exe": "",
                "linux_appimage": "",
                "linux_deb": "",
                "android_apk": "",
                "sha256_sums": "",
            },
            "error": "",
        }

    monkeypatch.setattr(ctrl, "check_updates", fake_check)
    token = "b" * 64
    server = SidecarServer(ctrl, token, port=0)
    port = await server.start()
    try:
        async with httpx.AsyncClient() as client:
            r = await client.get(
                f"http://127.0.0.1:{port}/api/updates/check?force=1",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 200
            body = r.json()
            assert body["update_available"] is True
            assert body["repo"] == DEFAULT_GITHUB_REPO
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_create_forum_topic_transient_vs_permanent_icon_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from melora_node.auth import SessionVault
    from melora_node.engine.tg_upload import TelegramMediaClient

    vault = SessionVault()
    vault.bot_token = "test:token"
    tg = TelegramMediaClient(vault)
    try:
        # 1. Transient / non-icon RuntimeError must NOT silently strip icon_custom_emoji_id
        async def fake_call_transient(method: str, **kwargs: Any) -> Any:
            del method, kwargs
            raise RuntimeError("Telegram API createForumTopic rate-limited (429): retry_after=5s")

        monkeypatch.setattr(tg, "_call", fake_call_transient)
        with pytest.raises(RuntimeError, match="429"):
            await tg.create_forum_topic(
                -100111,
                "Night Drive",
                icon_color=0x6FB9F0,
                icon_custom_emoji_id="53900016",
            )

        # 2. Permanent TOPIC_ICON_INVALID triggers color-only creation, editForumTopic attempt, and on_icon_fallback
        calls: list[tuple[str, dict[str, Any]]] = []

        async def fake_call_permanent(method: str, **kwargs: Any) -> Any:
            body = dict(kwargs.get("json_body") or {})
            calls.append((method, body))
            if "icon_custom_emoji_id" in body:
                raise RuntimeError(f"Telegram API {method} failed (400): Bad Request: TOPIC_ICON_INVALID")
            return {"message_thread_id": 888}

        monkeypatch.setattr(tg, "_call", fake_call_permanent)
        fallbacks: list[str] = []
        tid = await tg.create_forum_topic(
            -100111,
            "Night Drive",
            icon_color=0x6FB9F0,
            icon_custom_emoji_id="999999",
            on_icon_fallback=lambda exc: fallbacks.append(str(exc)),
        )
        assert tid == 888
        assert [m for m, _ in calls] == ["createForumTopic", "createForumTopic", "editForumTopic"]
        assert len(fallbacks) == 1
        assert "TOPIC_ICON_INVALID" in fallbacks[0]
    finally:
        await tg.aclose()


def test_bundler_force_republish_all_inplace_vs_47h_and_opt_in_rotate() -> None:
    now = 1_800_000_000
    recent = now - 3600
    old = now - (48 * 3600)

    existing_recent = [
        ExistingTrackRef(
            position=i,
            spotify_uri=f"uri:{i}",
            frontend_msg_id=100 + i,
            bundle_index=i // 10,
            posted_at=recent,
        )
        for i in range(5)
    ]
    targets = [
        TargetTrackRef(
            position=i,
            spotify_uri=f"uri:{i}",
            backend_file_id=f"f:{i}",
            file_size_bytes=1000,
        )
        for i in range(5)
    ]

    # Default In-Place rebuild under 47h deletes all old msgs and republishes in same topic
    inplace_plan = plan_bundle_update(
        existing_recent,
        targets,
        force_full_rotation=False,
        force_republish_all=True,
        allow_in_place_edit=False,
        now_sec=now,
    )
    assert not inplace_plan.needs_topic_rotation
    assert inplace_plan.unchanged_prefix_count == 0
    assert inplace_plan.stale_msg_ids == [100, 101, 102, 103, 104]
    assert len(inplace_plan.tail_targets) == 5
    assert inplace_plan.republish_count == 5

    # Opt-in Rotate Topic forces topic rotation even under 47h
    opt_rotate_plan = plan_bundle_update(
        existing_recent,
        targets,
        force_full_rotation=True,
        force_republish_all=True,
        now_sec=now,
    )
    assert opt_rotate_plan.needs_topic_rotation

    # Tracks >=47h old automatically escalate to Topic Rotation even when force_full_rotation=False
    existing_old = [
        ExistingTrackRef(
            position=i,
            spotify_uri=f"uri:{i}",
            frontend_msg_id=200 + i,
            bundle_index=i // 10,
            posted_at=old,
        )
        for i in range(5)
    ]
    auto_rotate_plan = plan_bundle_update(
        existing_old,
        targets,
        force_full_rotation=False,
        force_republish_all=True,
        now_sec=now,
    )
    assert auto_rotate_plan.needs_topic_rotation
    assert auto_rotate_plan.republish_count == 5


@pytest.mark.asyncio
async def test_rotate_backend_job_migrates_tracks_and_deletes_old_topic() -> None:
    from types import SimpleNamespace
    from melora_node.engine.job_handlers import JobHandlersMixin
    from melora_node.engine.models import LiveSnapshot
    from melora_node.engine.tg_upload import BackendUploadResult

    class _FakeWorker:
        def __init__(self) -> None:
            self.committed: list[dict[str, Any]] = []
            self.new_topic: int | None = None

        async def fetch_backend_tracks(
            self, *, cursor_uri: str | None = None, limit: int = 200
        ) -> dict[str, Any]:
            del cursor_uri, limit
            return {
                "total": 2,
                "has_more": False,
                "next_cursor": None,
                "tracks": [
                    {
                        "spotify_uri": "spotify:track:1",
                        "title": "One",
                        "artists": "Artist",
                        "album": "Alb",
                        "isrc": "US1",
                        "duration_ms": 180000,
                        "yt_video_id": "v1",
                        "backend_file_id": "BF_1",
                        "backend_msg_id": 101,
                        "file_size_bytes": 5_000_000,
                        "match_source": "isrc",
                        "playlist_name": "Mix",
                    },
                    {
                        "spotify_uri": "spotify:track:2",
                        "title": "Two",
                        "artists": "Artist",
                        "album": "",
                        "isrc": None,
                        "duration_ms": 200000,
                        "yt_video_id": None,
                        "backend_file_id": "BF_2",
                        "backend_msg_id": 102,
                        "file_size_bytes": 4_000_000,
                        "match_source": "fuzzy",
                        "playlist_name": None,
                    },
                ],
            }

        async def commit_tracks(self, tracks: list[dict[str, Any]]) -> None:
            self.committed.extend(tracks)

        async def set_backend_topic(self, topic_backend: int) -> None:
            self.new_topic = topic_backend

    class _FakeTg:
        def __init__(self) -> None:
            self.backend_limiter = object()
            self.deleted_topics: list[int] = []
            self.reposted: list[str] = []

        async def create_backend_topic(self, chat_id: int, name: str = "backend") -> int:
            assert chat_id == -100222
            assert name == "backend"
            return 777

        async def repost_backend_audio(
            self,
            backend_chat_id: int,
            backend_thread_id: int,
            *,
            file_id: str,
            title: str,
            performer: str,
            duration_sec: int,
            caption: str,
        ) -> BackendUploadResult:
            del backend_chat_id, title, performer, duration_sec, caption
            assert backend_thread_id == 777
            self.reposted.append(file_id)
            return BackendUploadResult(
                file_id=file_id,
                message_id=900 + len(self.reposted),
                file_size_bytes=5_000_000,
            )

        async def delete_forum_topic(
            self, chat_id: int, thread_id: int, *, limiter: Any = None
        ) -> None:
            del chat_id, limiter
            self.deleted_topics.append(thread_id)

    class _Harness(JobHandlersMixin):
        def __init__(self) -> None:
            self.worker = _FakeWorker()
            self.tg = _FakeTg()
            self.snapshot = LiveSnapshot()
            self._abort_job = False
            self._stop_event = asyncio.Event()
            self.events: list[str] = []

        def emit(self, kind: str, msg: str) -> None:
            self.events.append(f"{kind}:{msg}")

        def push_snapshot(self) -> None:
            pass

        async def _push_stage_heartbeat(self) -> None:
            pass

        async def _wait_if_paused(self) -> None:
            pass

    h = _Harness()
    summary = await h._run_rotate_backend_job(
        {"id": 1, "payload": {"old_topic_backend": 10, "total_tracks": 2}},
        {"groups": {"backendChatId": -100222, "topicBackend": 10}},
    )
    assert "2/2 active tracks" in summary
    assert h.worker.new_topic == 777
    assert [c["backend_msg_id"] for c in h.worker.committed] == [901, 902]
    assert h.tg.deleted_topics == [10]


def _load_prepare_tauri_android_module() -> Any:
    import importlib.util

    script = Path(__file__).resolve().parents[1] / "scripts" / "prepare_tauri_android.py"
    spec = importlib.util.spec_from_file_location("prepare_tauri_android", script)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_prepare_tauri_android_resolves_dotted_37_and_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_prepare_tauri_android_module()
    sdk_root = tmp_path / "sdk"
    sdkmanager = sdk_root / "cmdline-tools" / "latest" / "bin" / "sdkmanager"
    sdkmanager.parent.mkdir(parents=True)
    sdkmanager.write_text("#!/bin/sh\n", encoding="utf-8")
    (sdk_root / "platforms").mkdir(parents=True)
    (sdk_root / "build-tools" / "36.0.0").mkdir(parents=True)

    android_dir = tmp_path / "gen" / "android"
    (android_dir / "app" / "src" / "main").mkdir(parents=True)
    gradle_kts = android_dir / "app" / "build.gradle.kts"
    gradle_kts.write_text(
        "android {\n    compileSdk = 37\n    defaultConfig {\n        targetSdk = 37\n    }\n}\n",
        encoding="utf-8",
    )
    (android_dir / "app" / "src" / "main" / "AndroidManifest.xml").write_text(
        '<manifest><application android:label="Melora"></application></manifest>\n',
        encoding="utf-8",
    )

    installed_calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--list" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=(
                    "Available Packages:\n"
                    "  platforms;android-36 | 2 | Android SDK Platform 36\n"
                    "  platforms;android-37.0 | 1 | Android SDK Platform 37\n"
                    "  build-tools;36.0.0 | 36.0.0 | Android SDK Build-Tools 36\n"
                ),
                stderr="",
            )
        if "--install" in cmd:
            installed_calls.append(cmd)
            (sdk_root / "platforms" / "android-37.0").mkdir(parents=True, exist_ok=True)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setenv("ANDROID_HOME", str(sdk_root))
    monkeypatch.setattr(mod.subprocess, "run", fake_run)

    mod.prepare(android_dir)

    assert len(installed_calls) == 1
    assert "platforms;android-37.0" in installed_calls[0]
    assert "platforms;android-37" not in installed_calls[0]
    assert (sdk_root / "platforms" / "android-37").is_dir()
    assert "compileSdk = 37" in gradle_kts.read_text(encoding="utf-8")
    props = (android_dir / "gradle.properties").read_text(encoding="utf-8")
    assert "android.suppressUnsupportedCompileSdk=37" in props
    assert 'android:usesCleartextTraffic="true"' in (
        android_dir / "app" / "src" / "main" / "AndroidManifest.xml"
    ).read_text(encoding="utf-8")


def test_prepare_tauri_android_falls_back_to_installed_api_36(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_prepare_tauri_android_module()
    sdk_root = tmp_path / "sdk"
    sdkmanager = sdk_root / "cmdline-tools" / "latest" / "bin" / "sdkmanager"
    sdkmanager.parent.mkdir(parents=True)
    sdkmanager.write_text("#!/bin/sh\n", encoding="utf-8")
    (sdk_root / "platforms" / "android-36").mkdir(parents=True)
    (sdk_root / "build-tools" / "36.0.0").mkdir(parents=True)

    android_dir = tmp_path / "gen" / "android"
    (android_dir / "app" / "src" / "main").mkdir(parents=True)
    gradle_kts = android_dir / "app" / "build.gradle.kts"
    gradle_kts.write_text(
        "android {\n    compileSdk = 37\n    defaultConfig {\n        targetSdk = 37\n    }\n}\n",
        encoding="utf-8",
    )
    (android_dir / "app" / "src" / "main" / "AndroidManifest.xml").write_text(
        '<manifest><application android:label="Melora"></application></manifest>\n',
        encoding="utf-8",
    )

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "--list" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="Installed packages:\n  platforms;android-36 | 2 | Android SDK Platform 36\n",
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Failed to find package")

    monkeypatch.setenv("ANDROID_HOME", str(sdk_root))
    monkeypatch.setattr(mod.subprocess, "run", fake_run)

    mod.prepare(android_dir)

    updated_gradle = gradle_kts.read_text(encoding="utf-8")
    assert "compileSdk = 36" in updated_gradle
    assert "targetSdk = 36" in updated_gradle
    props = (android_dir / "gradle.properties").read_text(encoding="utf-8")
    assert "android.suppressUnsupportedCompileSdk=36" in props
