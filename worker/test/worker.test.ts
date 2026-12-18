/// <reference path="../node_modules/@cloudflare/vitest-plugin/types/cloudflare-test.d.ts" />
import { env, exports } from "cloudflare:workers";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { listZipCsvEntries, matchesWildcard, slugToDisplayName } from "../src/utils/zip";
import { consumeUiState, getActiveIgnorePatterns, saveUiState, searchTracks } from "../src/db/queries";
import { splitHtmlSafely } from "../src/api/node";
import { menuHeader } from "../src/bot/ui";
import { TOPIC_COLORS } from "../src/bot/topics";
import { runSoftRebuildWorkflow } from "../src/workflows/soft_rebuild";
import { ensureSchemaReady, resetSchemaGuardForTests } from "../src/db/schema_guard";

function buildMinimalZip(entries: string[]): ArrayBuffer {
  const enc = new TextEncoder();
  const cdChunks: Uint8Array[] = [];
  let offset = 0;
  const localChunks: Uint8Array[] = [];

  for (const name of entries) {
    const nameBytes = enc.encode(name);
    const localHeader = new Uint8Array(30 + nameBytes.length);
    const lv = new DataView(localHeader.buffer);
    lv.setUint32(0, 0x04034b50, true);
    lv.setUint16(26, nameBytes.length, true);
    localHeader.set(nameBytes, 30);
    localChunks.push(localHeader);

    const cd = new Uint8Array(46 + nameBytes.length);
    const cv = new DataView(cd.buffer);
    cv.setUint32(0, 0x02014b50, true);
    cv.setUint16(28, nameBytes.length, true);
    cv.setUint32(42, offset, true);
    cd.set(nameBytes, 46);
    cdChunks.push(cd);
    offset += localHeader.length;
  }

  const cdSize = cdChunks.reduce((a, b) => a + b.length, 0);
  const eocd = new Uint8Array(22);
  const ev = new DataView(eocd.buffer);
  ev.setUint32(0, 0x06054b50, true);
  ev.setUint16(8, entries.length, true);
  ev.setUint16(10, entries.length, true);
  ev.setUint32(12, cdSize, true);
  ev.setUint32(16, offset, true);

  const total = offset + cdSize + eocd.length;
  const out = new Uint8Array(total);
  let pos = 0;
  for (const ch of [...localChunks, ...cdChunks, eocd]) {
    out.set(ch, pos);
    pos += ch.length;
  }
  return out.buffer;
}

async function createEd25519Identity(): Promise<{
  keyId: string;
  pubB64: string;
  privateKey: CryptoKey;
}> {
  const kp = (await crypto.subtle.generateKey({ name: "Ed25519" }, true, [
    "sign",
    "verify",
  ])) as CryptoKeyPair;
  const rawPub = new Uint8Array((await crypto.subtle.exportKey("raw", kp.publicKey)) as ArrayBuffer);
  let bin = "";
  for (const b of rawPub) bin += String.fromCharCode(b);
  const pubB64 = btoa(bin);
  const keyId = `ed25519_${crypto.randomUUID().slice(0, 8)}`;
  return { keyId, pubB64, privateKey: kp.privateKey };
}

async function signHeaders(
  keyId: string,
  privateKey: CryptoKey,
  method: string,
  pathAndQuery: string,
  bodyText = "",
  tsOverride?: number,
  nonceOverride?: string
): Promise<Record<string, string>> {
  const ts = String(tsOverride ?? Math.floor(Date.now() / 1000));
  const nonce = nonceOverride ?? crypto.randomUUID().replace(/-/g, "");
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(bodyText));
  const bodyHash = [...new Uint8Array(digest)]
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
  const canonical = `${method.toUpperCase()}\n${pathAndQuery}\n${ts}\n${nonce}\n${bodyHash}`;
  const sig = new Uint8Array(
    await crypto.subtle.sign("Ed25519", privateKey, new TextEncoder().encode(canonical))
  );
  let bin = "";
  for (const b of sig) bin += String.fromCharCode(b);
  return {
    "X-Node-KeyId": keyId,
    "X-Node-Timestamp": ts,
    "X-Node-Nonce": nonce,
    "X-Node-Signature": btoa(bin),
  };
}

function mockTelegramFetch(zipBytes?: ArrayBuffer): { calls: { url: string; body: string }[] } {
  const calls: { url: string; body: string }[] = [];
  const origFetch = globalThis.fetch;
  vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
    const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
    if (url.startsWith("https://api.telegram.org/file/") && zipBytes) {
      calls.push({ url, body: "" });
      return new Response(zipBytes, { status: 200 });
    }
    if (url.startsWith("https://api.telegram.org/")) {
      const body = typeof init?.body === "string" ? init.body : "";
      calls.push({ url, body });
      if (url.includes("/getFile") && zipBytes) {
        return new Response(
          JSON.stringify({ ok: true, result: { file_path: "docs/test.zip", file_size: zipBytes.byteLength } }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      return new Response(
        JSON.stringify({ ok: true, result: { message_id: 7000 + calls.length } }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    return origFetch(input, init);
  });
  return { calls };
}

describe("Melora Worker Production Suite", () => {
  beforeEach(async () => {
    resetSchemaGuardForTests();
    await env.DB.batch([
      env.DB.prepare("DELETE FROM playlist_tracks"),
      env.DB.prepare("DELETE FROM playlists"),
      env.DB.prepare("DELETE FROM tracks"),
      env.DB.prepare("DELETE FROM dead_letter"),
      env.DB.prepare("DELETE FROM jobs"),
      env.DB.prepare("DELETE FROM node_sessions"),
      env.DB.prepare("DELETE FROM node_keys"),
      env.DB.prepare("DELETE FROM auth_nonces"),
      env.DB.prepare("DELETE FROM ui_state"),
      env.DB.prepare("DELETE FROM d1_usage_daily"),
      env.DB.prepare("DELETE FROM track_reactions"),
      env.DB.prepare(
        "DELETE FROM settings WHERE key IN ('frontend_chat_id','frontend_title','backend_chat_id','backend_title','topic_backend','topic_ingest','topic_ops_logs','topic_dead_letter','frontend_lobby_msg_id')"
      ),
    ]);
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("serves /health and enforces constant-time secret checks on /setup and /telegram/webhook", async () => {
    const health = await exports.default.fetch("https://example.com/health");
    expect(health.status).toBe(200);
    expect(health.headers.get("X-Content-Type-Options")).toBe("nosniff");
    expect(health.headers.get("Cache-Control")).toBe("no-store");
    expect(health.headers.get("X-Robots-Tag")).toBe("noindex, nofollow");
    expect(health.headers.get("X-Frame-Options")).toBe("DENY");
    expect(await health.json()).toEqual({ ok: true });

    const badSetup = await exports.default.fetch("https://example.com/setup", {
      method: "POST",
      headers: { "X-Setup-Secret": env.TG_WEBHOOK_SECRET },
    });
    expect(badSetup.status).toBe(401);

    const badHook = await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: { "X-Telegram-Bot-Api-Secret-Token": "wrong" },
      body: "{}",
    });
    expect(badHook.status).toBe(401);
  });

  it("ignores non-owner updates and handles owner /status and /find scoping", async () => {
    const tg = mockTelegramFetch();

    // Non-owner should be ignored with 0 Telegram API calls
    const intruder = await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 1,
        message: {
          message_id: 10,
          date: 1700000000,
          chat: { id: 555, type: "private" },
          from: { id: 555, is_bot: false, first_name: "Intruder" },
          text: "/status",
        },
      }),
    });
    expect(intruder.status).toBe(200);
    expect(tg.calls.length).toBe(0);

    // Owner /status in DM should render status card
    const ownerRes = await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 2,
        message: {
          message_id: 11,
          date: 1700000001,
          chat: { id: Number(env.OWNER_ID), type: "private" },
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          text: "/status",
          entities: [{ offset: 0, length: 7, type: "bot_command" }],
        },
      }),
    });
    expect(ownerRes.status).toBe(200);
    expect(
      tg.calls.some(
        (c) =>
          c.url.endsWith("/sendMessage") &&
          c.body.includes("<b>Melora Dashboard</b>") &&
          c.body.includes("<b>Cloudflare Worker</b> · <code>● Online</code>")
      )
    ).toBe(true);
    expect(menuHeader(["Melora Server", "Keys & <Auth>"], "<i>Sub</i>")).toEqual([
      "<b>Melora Server › Keys &amp; &lt;Auth&gt;</b>",
      "<i>Sub</i>",
      "",
    ]);
  });

  it("parses Exportify ZIP central directory without decompression", () => {
    const zip = buildMinimalZip([
      "playlists/",
      "playlists/Chill_Vibes.csv",
      "__MACOSX/playlists/._Chill_Vibes.csv",
      ".DS_Store",
      "liked_songs.csv",
      "Playlists/chill_vibes.csv",
      "Workout.CSV",
    ]);
    expect(listZipCsvEntries(zip)).toEqual(["Chill_Vibes.csv", "liked_songs.csv", "Workout.CSV"]);
    expect(matchesWildcard("daily_mix_1.csv", "daily_mix_*.csv")).toBe(true);
    expect(matchesWildcard("chill_vibes.csv", "daily_mix_*.csv")).toBe(false);
    expect(slugToDisplayName("quran_malayalam_.csv")).toBe("Quran Malayalam");
    expect(slugToDisplayName("mishary_al-afasy.csv")).toBe("Mishary Al Afasy");
  });

  it("ships built-in Exportify defaults matching real bulk archive library files", async () => {
    const patterns = await getActiveIgnorePatterns(env.DB);
    const matchesAny = (name: string) => patterns.some((p) => matchesWildcard(name, p));

    expect(matchesAny("liked.csv")).toBe(true);
    expect(matchesAny("liked_songs.csv")).toBe(true);
    expect(matchesAny("saved_albums.csv")).toBe(true);
    expect(matchesAny("daylist_friday_evening.csv")).toBe(true);
    expect(matchesAny("on_repeat.csv")).toBe(true);
    expect(matchesAny("repeat_rewind.csv")).toBe(true);
    expect(matchesAny("your_top_songs_2025.csv")).toBe(true);

    expect(matchesAny("liminal.csv")).toBe(false);
    expect(matchesAny("indexed.csv")).toBe(false);
    expect(matchesAny("my_shazam_tracks.csv")).toBe(false);
    expect(matchesAny("quran_malayalam_.csv")).toBe(false);
  });

  it("verifies Ed25519 signature before storing nonces, binds query strings, and rejects replays", async () => {
    const { keyId, pubB64, privateKey } = await createEd25519Identity();
    await env.DB.prepare(
      "INSERT INTO node_keys (key_id, public_key_b64, label, created_at) VALUES (?, ?, 'test', 1)"
    )
      .bind(keyId, pubB64)
      .run();

    // Forged signature must fail 401 WITHOUT inserting into auth_nonces
    const badHeaders = await signHeaders(
      keyId,
      privateKey,
      "GET",
      "/api/node/session/poll?session_id=ses_1"
    );
    badHeaders["X-Node-Signature"] = btoa("x".repeat(64));
    const forged = await exports.default.fetch(
      "https://example.com/api/node/session/poll?session_id=ses_1",
      { headers: badHeaders }
    );
    expect(forged.status).toBe(401);
    const noncesAfterForge = await env.DB.prepare("SELECT COUNT(*) AS cnt FROM auth_nonces").first<{
      cnt: number;
    }>();
    expect(noncesAfterForge?.cnt).toBe(0);

    // Valid signature bound to ?session_id=ses_1 fails if query is altered
    const queryHeaders = await signHeaders(
      keyId,
      privateKey,
      "GET",
      "/api/node/session/poll?session_id=ses_1"
    );
    const tampered = await exports.default.fetch(
      "https://example.com/api/node/session/poll?session_id=ses_2",
      { headers: queryHeaders }
    );
    expect(tampered.status).toBe(401);

    // Valid request with matching query succeeds (404 because ses_1 doesn't exist), and replay fails 401
    const okHeaders = await signHeaders(
      keyId,
      privateKey,
      "GET",
      "/api/node/session/poll?session_id=ses_1"
    );
    const first = await exports.default.fetch(
      "https://example.com/api/node/session/poll?session_id=ses_1",
      { headers: okHeaders }
    );
    expect(first.status).toBe(404);

    const replay = await exports.default.fetch(
      "https://example.com/api/node/session/poll?session_id=ses_1",
      { headers: okHeaders }
    );
    expect(replay.status).toBe(401);
  });

  it("handles session unlock, expiry guard, FTS5 search, state metadata, and dead-letter dedup", async () => {
    const tg = mockTelegramFetch();
    await env.DB.batch([
      env.DB.prepare("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('backend_chat_id', '-1002', 1)"),
      env.DB.prepare("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('topic_ops_logs', '12', 1)"),
      env.DB.prepare("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('topic_dead_letter', '13', 1)"),
    ]);

    const { keyId, pubB64, privateKey } = await createEd25519Identity();
    await env.DB.prepare(
      "INSERT INTO node_keys (key_id, public_key_b64, label, created_at) VALUES (?, ?, 'dev-pc', 1)"
    )
      .bind(keyId, pubB64)
      .run();

    const reqBody = JSON.stringify({ hostname: "my-pc", mode: "drain" });
    const reqHeaders = await signHeaders(
      keyId,
      privateKey,
      "POST",
      "/api/node/session/request",
      reqBody
    );
    const reqRes = await exports.default.fetch("https://example.com/api/node/session/request", {
      method: "POST",
      headers: { ...reqHeaders, "Content-Type": "application/json" },
      body: reqBody,
    });
    expect(reqRes.status).toBe(200);
    const { session_id } = (await reqRes.json()) as { session_id: string };

    // Approve session in D1
    await env.DB.prepare("UPDATE node_sessions SET status = 'approved' WHERE session_id = ?")
      .bind(session_id)
      .run();

    const pollHeaders = await signHeaders(
      keyId,
      privateKey,
      "GET",
      `/api/node/session/poll?session_id=${session_id}`
    );
    const pollRes = await exports.default.fetch(
      `https://example.com/api/node/session/poll?session_id=${session_id}`,
      { headers: pollHeaders }
    );
    expect(pollRes.status).toBe(200);
    const pollData = (await pollRes.json()) as {
      status: string;
      session_jwt: string;
      bot_token: string;
    };
    expect(pollData.status).toBe("approved");
    expect(pollData.bot_token).toBe(env.BOT_TOKEN);

    // Second /session/poll on already-claimed session must be rejected with 409 and never return tokens
    const poll2Headers = await signHeaders(
      keyId,
      privateKey,
      "GET",
      `/api/node/session/poll?session_id=${session_id}`
    );
    const poll2Res = await exports.default.fetch(
      `https://example.com/api/node/session/poll?session_id=${session_id}`,
      { headers: poll2Headers }
    );
    expect(poll2Res.status).toBe(409);
    const poll2Data = (await poll2Res.json()) as { error?: string; bot_token?: string };
    expect(poll2Data.bot_token).toBeUndefined();

    // Commit track and verify FTS5 + state/playlist returns isrc & duration_ms
    const commitTracksBody = JSON.stringify({
      tracks: [
        {
          spotify_uri: "spotify:track:abc123",
          isrc: "USRC9900001",
          title: "Big Dawgs",
          artists: "Hanumankind, Kalmi",
          album: "Big Dawgs",
          duration_ms: 190000,
          yt_video_id: "hOHKltAiKXQ",
          backend_file_id: "FILE_ID_1",
          backend_msg_id: 101,
          file_size_bytes: 3400000,
          match_source: "isrc",
        },
      ],
    });
    const ctHeaders = await signHeaders(
      keyId,
      privateKey,
      "POST",
      "/api/node/commit/tracks",
      commitTracksBody
    );
    const ctRes = await exports.default.fetch("https://example.com/api/node/commit/tracks", {
      method: "POST",
      headers: {
        ...ctHeaders,
        Authorization: `Bearer ${pollData.session_jwt}`,
        "Content-Type": "application/json",
      },
      body: commitTracksBody,
    });
    expect(ctRes.status).toBe(200);

    // Verify FTS5 prefix search works for partial artist, title, and ISRC
    const ftsHit = await searchTracks(env.DB, "hanuman", 1, 5);
    expect(ftsHit.total).toBe(1);
    expect(ftsHit.rows[0]?.spotify_uri).toBe("spotify:track:abc123");

    const isrcHit = await searchTracks(env.DB, "USRC9900001", 1, 5);
    expect(isrcHit.total).toBe(1);

    // Dead-letter deduplication
    const dlBody = JSON.stringify({
      playlist_slug: "gym.csv",
      playlist_name: "Gym",
      spotify_uri: "spotify:track:missing1",
      title: "Rare Track",
      artists: "Artist X",
      isrc: null,
      duration_ms: 210000,
      reason: "Below threshold",
    });
    const dlH1 = await signHeaders(keyId, privateKey, "POST", "/api/node/dead-letter", dlBody);
    const dl1 = (await (
      await exports.default.fetch("https://example.com/api/node/dead-letter", {
        method: "POST",
        headers: { ...dlH1, Authorization: `Bearer ${pollData.session_jwt}` },
        body: dlBody,
      })
    ).json()) as { dead_letter_id: number };

    const dlH2 = await signHeaders(keyId, privateKey, "POST", "/api/node/dead-letter", dlBody);
    const dl2 = (await (
      await exports.default.fetch("https://example.com/api/node/dead-letter", {
        method: "POST",
        headers: { ...dlH2, Authorization: `Bearer ${pollData.session_jwt}` },
        body: dlBody,
      })
    ).json()) as { dead_letter_id: number; deduplicated?: boolean };
    expect(dl2.dead_letter_id).toBe(dl1.dead_letter_id);
    expect(dl2.deduplicated).toBe(true);

    // Dead-letter notification to Backend #dead-letter must notify normally (not silent)
    const dlMsg = tg.calls
      .filter((c) => c.url.includes("/sendMessage"))
      .map((c) => JSON.parse(c.body) as Record<string, unknown>)
      .find((b) => b.message_thread_id === 13);
    expect(dlMsg).toBeDefined();
    expect(String(dlMsg?.text ?? "")).toContain("Match Failed");
    expect(dlMsg?.disable_notification).toBeUndefined();

    // Commit playlist with notify=true sends Backend #ops-logs completion notification
    const cpBody = JSON.stringify({
      slug: "gym.csv",
      display_name: "Gym",
      frontend_thread_id: 55,
      status: "active",
      total_size_bytes: 3400000,
      notify: true,
      stats: { cached: 0, uploaded: 1, removed: 0, failed: 0 },
      tracks: [
        {
          position: 0,
          spotify_uri: "spotify:track:abc123",
          frontend_msg_id: 301,
          bundle_index: 0,
          posted_at: 1700000000,
        },
      ],
    });
    const cpH = await signHeaders(keyId, privateKey, "POST", "/api/node/commit/playlist", cpBody);
    const cpRes = await exports.default.fetch("https://example.com/api/node/commit/playlist", {
      method: "POST",
      headers: { ...cpH, Authorization: `Bearer ${pollData.session_jwt}` },
      body: cpBody,
    });
    expect(cpRes.status).toBe(200);
    await vi.waitFor(() => {
      const hit = tg.calls
        .filter((c) => c.url.includes("/sendMessage"))
        .map((c) => JSON.parse(c.body) as Record<string, unknown>)
        .find((b) => b.message_thread_id === 12);
      expect(hit).toBeDefined();
    });
    const plMsg = tg.calls
      .filter((c) => c.url.includes("/sendMessage"))
      .map((c) => JSON.parse(c.body) as Record<string, unknown>)
      .find((b) => b.message_thread_id === 12);
    expect(plMsg).toBeDefined();
    expect(String(plMsg?.text ?? "")).toContain("Playlist Complete");
    expect(String(plMsg?.text ?? "")).toContain("Gym");
    expect(String(plMsg?.text ?? "")).toContain("Uploaded: 1");
    expect(plMsg?.disable_notification).toBeUndefined();

    // Verify /state/playlist returns isrc & duration_ms
    const spBody = JSON.stringify({ slug: "gym.csv", uris: ["spotify:track:abc123"] });
    const spH = await signHeaders(keyId, privateKey, "POST", "/api/node/state/playlist", spBody);
    const spRes = await exports.default.fetch("https://example.com/api/node/state/playlist", {
      method: "POST",
      headers: { ...spH, Authorization: `Bearer ${pollData.session_jwt}` },
      body: spBody,
    });
    const spJson = (await spRes.json()) as {
      cached_tracks: Record<string, { isrc: string | null; duration_ms: number }>;
    };
    expect(spJson.cached_tracks["spotify:track:abc123"]?.isrc).toBe("USRC9900001");
    expect(spJson.cached_tracks["spotify:track:abc123"]?.duration_ms).toBe(190000);

    // Committing a previously dead-lettered track via /commit/tracks must auto-resolve it
    const resolveTrackBody = JSON.stringify({
      tracks: [
        {
          spotify_uri: "spotify:track:missing1",
          isrc: null,
          title: "Rare Track",
          artists: "Artist X",
          album: null,
          duration_ms: 210000,
          yt_video_id: "vid_rare1",
          backend_file_id: "FILE_RARE_1",
          backend_msg_id: 202,
          file_size_bytes: 2400000,
          match_source: "fuzzy",
        },
      ],
    });
    const rtHeaders = await signHeaders(keyId, privateKey, "POST", "/api/node/commit/tracks", resolveTrackBody);
    const rtRes = await exports.default.fetch("https://example.com/api/node/commit/tracks", {
      method: "POST",
      headers: {
        ...rtHeaders,
        Authorization: `Bearer ${pollData.session_jwt}`,
        "Content-Type": "application/json",
      },
      body: resolveTrackBody,
    });
    expect(rtRes.status).toBe(200);
    const dlStatusAfterCommit = await env.DB.prepare("SELECT status FROM dead_letter WHERE id = ?")
      .bind(dl1.dead_letter_id)
      .first<{ status: string }>();
    expect(dlStatusAfterCommit?.status).toBe("resolved");

    // Verify expired session poll returns expired instead of leaking BOT_TOKEN
    await env.DB.prepare("UPDATE node_sessions SET expires_at = 1 WHERE session_id = ?")
      .bind(session_id)
      .run();
    const expHeaders = await signHeaders(
      keyId,
      privateKey,
      "GET",
      `/api/node/session/poll?session_id=${session_id}`
    );
    const expRes = await exports.default.fetch(
      `https://example.com/api/node/session/poll?session_id=${session_id}`,
      { headers: expHeaders }
    );
    const expJson = (await expRes.json()) as { status: string; bot_token?: string };
    expect(expJson.status).toBe("expired");
    expect(expJson.bot_token).toBeUndefined();
  });

  it("consumes ui_state atomically and splits oversized blockquotes safely", async () => {
    await saveUiState(env.DB, "pk_test1", "picker", { ok: true }, 60);
    const first = await consumeUiState<{ ok: boolean }>(env.DB, "pk_test1");
    const second = await consumeUiState<{ ok: boolean }>(env.DB, "pk_test1");
    expect(first).toEqual({ ok: true });
    expect(second).toBeNull();

    const longBlock =
      "<b>Gym</b> · <code>+80</code>\n<blockquote expandable>" +
      Array.from({ length: 80 }, (_, i) => `+ Track ${i} — Artist Name Very Long Line`).join("\n") +
      "</blockquote>";
    const chunks = splitHtmlSafely(longBlock, 900);
    expect(chunks.length).toBeGreaterThan(1);
    for (const c of chunks) {
      expect(c.length).toBeLessThanOrEqual(900);
      expect(c.includes("<blockquote expandable>")).toBe(true);
      expect(c.includes("</blockquote>")).toBe(true);
    }
  });

  it("blocks /find in Frontend, deduplicates rebuilds, and delivers graceful SHUTDOWN on srv:kill", async () => {
    const tg = mockTelegramFetch();
    const now = Math.floor(Date.now() / 1000);

    await env.DB.batch([
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('frontend_chat_id', '-100111', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('backend_chat_id', '-100222', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('topic_ingest', '42', ?)").bind(now),
      env.DB.prepare(
        "INSERT INTO playlists (id, slug, display_name, frontend_thread_id, status, track_count, total_size_bytes) VALUES (1, 'gym.csv', 'Gym', 99, 'active', 12, 1000)"
      ),
    ]);

    // 1. /find in Frontend must delete command message & warn in DM without posting to Frontend
    const findFe = await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 20,
        message: {
          message_id: 500,
          date: now,
          chat: { id: -100111, type: "supergroup", title: "FE" },
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          text: "/find dawgs",
          entities: [{ offset: 0, length: 5, type: "bot_command" }],
        },
      }),
    });
    expect(findFe.status).toBe(200);
    expect(tg.calls.some((c) => c.url.endsWith("/deleteMessage"))).toBe(true);
    expect(tg.calls.some((c) => c.url.endsWith("/sendMessage") && c.body.includes(env.OWNER_ID))).toBe(true);

    // 2. Rebuild double-tap must create only 1 queued job
    for (const updId of [21, 22]) {
      await exports.default.fetch("https://example.com/telegram/webhook", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
        },
        body: JSON.stringify({
          update_id: updId,
          callback_query: {
            id: `cb_${updId}`,
            from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
            chat_instance: "inst",
            data: "pl:hrc:1:1",
            message: {
              message_id: 600,
              date: now,
              chat: { id: Number(env.OWNER_ID), type: "private" },
            },
          },
        }),
      });
    }
    const jobsCnt = await env.DB.prepare("SELECT COUNT(*) AS cnt FROM jobs").first<{ cnt: number }>();
    expect(jobsCnt?.cnt).toBe(1);

    // 3. srv:kill sets pending_cmd='SHUTDOWN' while leaving status='approved' so next heartbeat receives SHUTDOWN
    const { keyId, pubB64, privateKey } = await createEd25519Identity();
    await env.DB.batch([
      env.DB.prepare(
        "INSERT INTO node_keys (key_id, public_key_b64, label, created_at) VALUES (?, ?, 'lap', ?)"
      ).bind(keyId, pubB64, now),
      env.DB.prepare(
        "INSERT INTO node_sessions (session_id, key_id, hostname, ip_address, mode, status, expires_at, created_at) VALUES ('ses_k', ?, 'lap', '1.1.1.1', 'watch', 'approved', ?, ?)"
      ).bind(keyId, now + 3600, now),
    ]);
    const pollH = await signHeaders(keyId, privateKey, "GET", "/api/node/session/poll?session_id=ses_k");
    const { session_jwt } = (await (
      await exports.default.fetch("https://example.com/api/node/session/poll?session_id=ses_k", {
        headers: pollH,
      })
    ).json()) as { session_jwt: string };

    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 23,
        callback_query: {
          id: "cb_23",
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          chat_instance: "inst",
          data: "srv:kill:ses_k",
          message: {
            message_id: 601,
            date: now,
            chat: { id: Number(env.OWNER_ID), type: "private" },
          },
        },
      }),
    });

    const hbH = await signHeaders(keyId, privateKey, "POST", "/api/node/heartbeat", "{}");
    const hbRes = await exports.default.fetch("https://example.com/api/node/heartbeat", {
      method: "POST",
      headers: { ...hbH, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
      body: "{}",
    });
    expect(hbRes.status).toBe(200);
    expect(await hbRes.json()).toMatchObject({
      ok: true,
      command: "SHUTDOWN",
      quota_level: "green",
      heartbeat_interval_sec: 20,
    });

    // 4. srv:rk shows confirmation without revoking; srv:rkc performs revocation
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 24,
        callback_query: {
          id: "cb_24",
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          chat_instance: "inst",
          data: `srv:rk:${keyId}:1`,
          message: {
            message_id: 602,
            date: now,
            chat: { id: Number(env.OWNER_ID), type: "private" },
          },
        },
      }),
    });
    const stillActive = await env.DB.prepare("SELECT revoked_at FROM node_keys WHERE key_id = ?")
      .bind(keyId)
      .first<{ revoked_at: number | null }>();
    expect(stillActive?.revoked_at).toBeNull();

    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 25,
        callback_query: {
          id: "cb_25",
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          chat_instance: "inst",
          data: `srv:rkc:${keyId}`,
          message: {
            message_id: 602,
            date: now,
            chat: { id: Number(env.OWNER_ID), type: "private" },
          },
        },
      }),
    });
    const afterConfirm = await env.DB.prepare("SELECT revoked_at FROM node_keys WHERE key_id = ?")
      .bind(keyId)
      .first<{ revoked_at: number | null }>();
    expect(afterConfirm?.revoked_at).not.toBeNull();
  });

  it("auto-approves trusted keys for 7 days of activity and expires after 7d inactivity", async () => {
    const tg = mockTelegramFetch();
    const { keyId, pubB64, privateKey } = await createEd25519Identity();
    const now = Math.floor(Date.now() / 1000);
    await env.DB.prepare(
      "INSERT INTO node_keys (key_id, public_key_b64, label, created_at) VALUES (?, ?, 'trusted-lap', ?)"
    )
      .bind(keyId, pubB64, now)
      .run();

    // 1. First request prompts DM approval
    const req1Body = JSON.stringify({ hostname: "lap", mode: "drain" });
    const req1H = await signHeaders(keyId, privateKey, "POST", "/api/node/session/request", req1Body);
    const req1Res = await exports.default.fetch("https://example.com/api/node/session/request", {
      method: "POST",
      headers: { ...req1H, "Content-Type": "application/json" },
      body: req1Body,
    });
    const req1Json = (await req1Res.json()) as { session_id: string; status: string };
    expect(req1Json.status).toBe("pending");
    expect(tg.calls.filter((c) => c.url.endsWith("/sendMessage")).length).toBe(1);

    // 2. Owner taps Approve -> grants 7-day sliding trust
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 40,
        callback_query: {
          id: "cb_40",
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          chat_instance: "inst",
          data: `srv:app:${req1Json.session_id}`,
          message: {
            message_id: 700,
            date: now,
            chat: { id: Number(env.OWNER_ID), type: "private" },
          },
        },
      }),
    });

    const trustedRow = await env.DB.prepare("SELECT trusted_until FROM node_keys WHERE key_id = ?")
      .bind(keyId)
      .first<{ trusted_until: number | null }>();
    expect(trustedRow?.trusted_until).toBeGreaterThan(now + 6 * 86400);

    // 3. Subsequent request within 7 days auto-approves with zero DM prompt
    const req2H = await signHeaders(keyId, privateKey, "POST", "/api/node/session/request", req1Body);
    const req2Res = await exports.default.fetch("https://example.com/api/node/session/request", {
      method: "POST",
      headers: { ...req2H, "Content-Type": "application/json" },
      body: req1Body,
    });
    const req2Json = (await req2Res.json()) as { session_id: string; status: string };
    expect(req2Json.status).toBe("approved");
    expect(tg.calls.filter((c) => c.url.endsWith("/sendMessage")).length).toBe(1);

    // 4. After 7d inactivity (trusted_until in the past), next request requires approval again
    await env.DB.prepare("UPDATE node_keys SET trusted_until = ? WHERE key_id = ?")
      .bind(now - 10, keyId)
      .run();
    const req3H = await signHeaders(keyId, privateKey, "POST", "/api/node/session/request", req1Body);
    const req3Res = await exports.default.fetch("https://example.com/api/node/session/request", {
      method: "POST",
      headers: { ...req3H, "Content-Type": "application/json" },
      body: req1Body,
    });
    const req3Json = (await req3Res.json()) as { session_id: string; status: string };
    expect(req3Json.status).toBe("pending");
    expect(tg.calls.filter((c) => c.url.endsWith("/sendMessage")).length).toBe(2);
  });

  it("queues in-place replacement when replying with a YouTube URL to a #backend track", async () => {
    const tg = mockTelegramFetch();
    const now = Math.floor(Date.now() / 1000);
    await env.DB.batch([
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('backend_chat_id', '-100222', ?)").bind(now),
      env.DB.prepare(
        "INSERT INTO playlists (id, slug, display_name, frontend_thread_id, status, track_count, total_size_bytes) VALUES (1, 'gym.csv', 'Gym', 99, 'active', 1, 1000)"
      ),
      env.DB.prepare(
        "INSERT INTO tracks (spotify_uri, isrc, title, artists, duration_ms, backend_file_id, backend_msg_id, file_size_bytes, match_source, updated_at) VALUES ('spotify:track:be1', NULL, 'Wrong Remix', 'Artist', 180000, 'OLD_FID', 555, 1000, 'fuzzy', ?)"
      ).bind(now),
      env.DB.prepare(
        "INSERT INTO playlist_tracks (playlist_slug, position, spotify_uri, frontend_msg_id, bundle_index, posted_at) VALUES ('gym.csv', 0, 'spotify:track:be1', 801, 0, ?)"
      ).bind(now),
    ]);

    const res = await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 60,
        message: {
          message_id: 556,
          date: now,
          chat: { id: -100222, type: "supergroup", title: "Backend" },
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          text: "https://music.youtube.com/watch?v=dQw4w9WgXcQ",
          reply_to_message: {
            message_id: 555,
            date: now - 10,
            chat: { id: -100222, type: "supergroup", title: "Backend" },
          },
        },
      }),
    });
    expect(res.status).toBe(200);
    const job = await env.DB.prepare("SELECT type, payload_json FROM jobs ORDER BY id DESC LIMIT 1").first<{
      type: string;
      payload_json: string;
    }>();
    expect(job?.type).toBe("override");
    const payload = JSON.parse(job!.payload_json) as {
      dead_letter_id: number | null;
      old_backend_msg_id: number;
      affected_slugs: string[];
      override_url: string;
    };
    expect(payload.dead_letter_id).toBeNull();
    expect(payload.old_backend_msg_id).toBe(555);
    expect(payload.affected_slugs).toEqual(["gym.csv"]);
    expect(payload.override_url).toBe("https://music.youtube.com/watch?v=dQw4w9WgXcQ");
    expect(tg.calls.some((c) => c.url.endsWith("/sendMessage") && c.body.includes("Track Replace Queued"))).toBe(true);
  });

  it("serves interactive archive menu in DM when uploaded in bot, and Moved to #ingest notice when uploaded in another group", async () => {
    const zip = buildMinimalZip(["liked.csv", "liminal.csv", "alpha_frequency.csv"]);
    const tg = mockTelegramFetch(zip);
    const now = Math.floor(Date.now() / 1000);
    await env.DB.batch([
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('frontend_chat_id', '-100111', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('backend_chat_id', '-100222', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('topic_ingest', '42', ?)").bind(now),
    ]);

    // 1. Upload in bot DM -> archives document in #ingest AND serves picker directly in DM
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 70,
        message: {
          message_id: 801,
          date: now,
          chat: { id: Number(env.OWNER_ID), type: "private" },
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          document: {
            file_id: "ZIP_DM_1",
            file_name: "Spotify_Playlists(1).zip",
            file_size: 2453667,
          },
        },
      }),
    });

    const dmSendCalls = tg.calls.filter(
      (c) => c.url.endsWith("/sendMessage") && c.body.includes(env.OWNER_ID)
    );
    const ingestDocCalls = tg.calls.filter((c) => c.url.endsWith("/sendDocument"));
    expect(ingestDocCalls.length).toBe(1);
    expect(ingestDocCalls[0]!.body).toContain('"disable_notification":true');
    expect(dmSendCalls.length).toBe(1);
    expect(dmSendCalls[0]!.body).toContain("<b>Melora Archive</b>");
    expect(dmSendCalls[0]!.body).toContain("<b>File</b> · <code>Spotify_Playlists(1).zip</code>");
    expect(dmSendCalls[0]!.body).toContain("<code>3 total · 1 hidden · 2 selected</code>");
    expect(dmSendCalls[0]!.body).toContain("[x] Alpha Frequency");
    expect(dmSendCalls[0]!.body).not.toContain("Moved to #ingest");

    // 2. Upload in Frontend -> moves doc to #ingest, puts picker in #ingest, and notifies DM with File Name & File Size
    tg.calls.length = 0;
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 71,
        message: {
          message_id: 802,
          date: now,
          chat: { id: -100111, type: "supergroup", title: "FE" },
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          document: {
            file_id: "ZIP_FE_1",
            file_name: "Spotify_Playlists(1).zip",
            file_size: 2453667,
          },
        },
      }),
    });

    const feDmCalls = tg.calls.filter(
      (c) => c.url.endsWith("/sendMessage") && c.body.includes(env.OWNER_ID)
    );
    const ingestCalls = tg.calls.filter(
      (c) => c.url.endsWith("/sendMessage") && c.body.includes("-100222")
    );
    expect(feDmCalls.length).toBe(1);
    expect(feDmCalls[0]!.body).toContain("<b>Melora Archive › Moved to #ingest</b>");
    expect(feDmCalls[0]!.body).toContain("<b>File</b> · <code>Spotify_Playlists(1).zip</code>");
    expect(feDmCalls[0]!.body).toContain("<b>Size</b> · <code>2.34 MB</code>");
    expect(ingestCalls.length).toBe(1);
    expect(ingestCalls[0]!.body).toContain("<b>Melora Archive</b>");
  });

  it("renders Queued, Running track, and ETA without (1 of N) on heartbeat progress card", async () => {
    const tg = mockTelegramFetch();
    const { keyId, pubB64, privateKey } = await createEd25519Identity();
    const now = Math.floor(Date.now() / 1000);
    await env.DB.batch([
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('backend_chat_id', '-100222', ?)").bind(now),
      env.DB.prepare(
        "INSERT INTO node_keys (key_id, public_key_b64, label, created_at) VALUES (?, ?, 'lap', ?)"
      ).bind(keyId, pubB64, now),
      env.DB.prepare(
        "INSERT INTO node_sessions (session_id, key_id, hostname, ip_address, mode, status, expires_at, created_at) VALUES ('ses_hb', ?, 'lap', '1.1.1.1', 'drain', 'approved', ?, ?)"
      ).bind(keyId, now + 3600, now),
      env.DB.prepare(
        "INSERT INTO jobs (id, type, status, ingest_msg_id, payload_json, created_at, updated_at) VALUES (5, 'sync', 'running', 901, '{\"card_chat_id\":999}', ?, ?)"
      ).bind(now, now),
    ]);

    const pollH = await signHeaders(keyId, privateKey, "GET", "/api/node/session/poll?session_id=ses_hb");
    const { session_jwt } = (await (
      await exports.default.fetch("https://example.com/api/node/session/poll?session_id=ses_hb", {
        headers: pollH,
      })
    ).json()) as { session_jwt: string };

    const hbBody = JSON.stringify({
      job_id: 5,
      progress: {
        playlist: "Alpha Frequency",
        playlist_idx: 1,
        playlist_total: 6,
        queued_playlists: 5,
        stage: "Uploading to #backend",
        track: "Options — Hanumankind",
        eta_label: "~14m 20s",
        done: 62,
        total: 286,
        cached: 0,
        uploaded: 62,
        removed: 0,
        failed: 0,
        paused: false,
      },
    });
    const hbH = await signHeaders(keyId, privateKey, "POST", "/api/node/heartbeat", hbBody);
    const res = await exports.default.fetch("https://example.com/api/node/heartbeat", {
      method: "POST",
      headers: { ...hbH, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
      body: hbBody,
    });
    expect(res.status).toBe(200);
    await vi.waitFor(() => {
      expect(tg.calls.some((c) => c.url.endsWith("/editMessageText"))).toBe(true);
    });
    const editCall = tg.calls.find((c) => c.url.endsWith("/editMessageText"));
    expect(editCall).toBeDefined();
    expect(editCall!.body).toContain("<b>Playlist</b> · <code>Alpha Frequency</code>");
    expect(editCall!.body).not.toContain("(1 of 6)");
    expect(editCall!.body).toContain("<b>Queued</b> · <code>5 playlists</code>");
    expect(editCall!.body).toContain("<b>Stage</b> · <code>Uploading to #backend</code>");
    expect(editCall!.body).toContain("<b>Track</b> · <code>Options — Hanumankind</code>");
    expect(editCall!.body).toContain("<b>ETA</b> · <code>~14m 20s</code>");
  });

  it("mirrors DM-queued sync cards to #ingest on queue, heartbeat, and completion", async () => {
    const tg = mockTelegramFetch();
    const { keyId, pubB64, privateKey } = await createEd25519Identity();
    const now = Math.floor(Date.now() / 1000);
    await env.DB.batch([
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('frontend_chat_id', '-100111', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('backend_chat_id', '-100222', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('topic_ingest', '11', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('topic_ops_logs', '12', ?)").bind(now),
      env.DB.prepare("INSERT INTO node_keys (key_id, public_key_b64, label, created_at) VALUES (?, ?, 'lap', ?)").bind(keyId, pubB64, now),
      env.DB.prepare("INSERT INTO node_sessions (session_id, key_id, hostname, ip_address, mode, status, expires_at, created_at) VALUES ('ses_mir', ?, 'lap', '1.1.1.1', 'drain', 'approved', ?, ?)").bind(keyId, now + 3600, now),
    ]);

    await saveUiState(
      env.DB,
      "pk_deadbeef",
      "picker",
      {
        fileId: "ZIP_FILE_ID",
        fileName: "spotify_playlists.zip",
        movedFrom: null,
        entries: [{ slug: "alpha.csv", title: "Alpha", filtered: false, linked: false, archived: false, selected: true }],
        view: "main",
        page: 1,
        chatId: Number(env.OWNER_ID),
      },
      3600
    );

    const goRes = await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 90,
        callback_query: {
          id: "cb_go_mir",
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          message: {
            message_id: 501,
            date: now,
            chat: { id: Number(env.OWNER_ID), type: "private" },
          },
          data: "pk:go:deadbeef",
        },
      }),
    });
    expect(goRes.status).toBe(200);

    const ingestMirrorSend = tg.calls.find(
      (c) => c.url.endsWith("/sendMessage") && c.body.includes('"message_thread_id":11') && c.body.includes("Sync Queued")
    );
    expect(ingestMirrorSend).toBeDefined();
    expect(ingestMirrorSend!.body).toContain('"disable_notification":true');

    const jobRow = await env.DB.prepare("SELECT id, payload_json FROM jobs ORDER BY id DESC LIMIT 1").first<{ id: number; payload_json: string }>();
    expect(jobRow).not.toBeNull();
    const payload = JSON.parse(jobRow!.payload_json) as { mirror_chat_id?: number; mirror_msg_id?: number };
    expect(payload.mirror_chat_id).toBe(-100222);
    expect(typeof payload.mirror_msg_id).toBe("number");

    await env.DB.prepare("UPDATE jobs SET status = 'running' WHERE id = ?").bind(jobRow!.id).run();
    const pollH = await signHeaders(keyId, privateKey, "GET", "/api/node/session/poll?session_id=ses_mir");
    const { session_jwt } = (await (
      await exports.default.fetch("https://example.com/api/node/session/poll?session_id=ses_mir", { headers: pollH })
    ).json()) as { session_jwt: string };

    tg.calls.length = 0;
    const hbBody = JSON.stringify({
      job_id: jobRow!.id,
      progress: {
        playlist: "Alpha",
        playlist_idx: 1,
        playlist_total: 1,
        queued_playlists: 0,
        stage: "Uploading to #backend",
        track: "Song 1 — Artist 1",
        eta_label: "~1m 00s",
        done: 1,
        total: 2,
        cached: 0,
        uploaded: 1,
        removed: 0,
        failed: 0,
        paused: false,
      },
    });
    const hbH = await signHeaders(keyId, privateKey, "POST", "/api/node/heartbeat", hbBody);
    const hbRes = await exports.default.fetch("https://example.com/api/node/heartbeat", {
      method: "POST",
      headers: { ...hbH, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
      body: hbBody,
    });
    expect(hbRes.status).toBe(200);
    await vi.waitFor(() => {
      expect(tg.calls.filter((c) => c.url.endsWith("/editMessageText")).length).toBe(2);
    });
    const hbEdits = tg.calls.filter((c) => c.url.endsWith("/editMessageText"));
    expect(hbEdits.length).toBe(2);
    expect(hbEdits.some((c) => c.body.includes(`"chat_id":${env.OWNER_ID}`) && c.body.includes(`"message_id":501`))).toBe(true);
    expect(hbEdits.some((c) => c.body.includes(`"chat_id":-100222`) && c.body.includes(`"message_id":${payload.mirror_msg_id}`))).toBe(true);

    tg.calls.length = 0;
    const compBody = JSON.stringify({
      job_id: jobRow!.id,
      status: "done",
      elapsed_label: "45s",
      summary: { cached: 0, uploaded: 2, removed: 0, failed: 0 },
    });
    const compH = await signHeaders(keyId, privateKey, "POST", "/api/node/job/complete", compBody);
    const compRes = await exports.default.fetch("https://example.com/api/node/job/complete", {
      method: "POST",
      headers: { ...compH, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
      body: compBody,
    });
    expect(compRes.status).toBe(200);
    const compEdits = tg.calls.filter((c) => c.url.endsWith("/editMessageText") && c.body.includes("Complete"));
    expect(compEdits.length).toBe(2);
  });

  it("enforces body size guard, validates /commit/tracks schema, and supports incremental replace_from_position", async () => {
    mockTelegramFetch();
    const { keyId, pubB64, privateKey } = await createEd25519Identity();
    const now = Math.floor(Date.now() / 1000);
    await env.DB.batch([
      env.DB.prepare(
        "INSERT INTO node_keys (key_id, public_key_b64, label, created_at) VALUES (?, ?, 'opt', ?)"
      ).bind(keyId, pubB64, now),
      env.DB.prepare(
        "INSERT INTO node_sessions (session_id, key_id, hostname, ip_address, mode, status, expires_at, created_at) VALUES ('ses_opt', ?, 'opt', '1.2.3.4', 'drain', 'approved', ?, ?)"
      ).bind(keyId, now + 3600, now),
    ]);

    const pollH = await signHeaders(keyId, privateKey, "GET", "/api/node/session/poll?session_id=ses_opt");
    const { session_jwt } = (await (
      await exports.default.fetch("https://example.com/api/node/session/poll?session_id=ses_opt", {
        headers: pollH,
      })
    ).json()) as { session_jwt: string };

    // 1. Oversized Content-Length rejected with 413 before hashing or D1 writes
    const hugeH = await signHeaders(keyId, privateKey, "POST", "/api/node/commit/tracks", "{}");
    const hugeRes = await exports.default.fetch("https://example.com/api/node/commit/tracks", {
      method: "POST",
      headers: {
        ...hugeH,
        Authorization: `Bearer ${session_jwt}`,
        "Content-Type": "application/json",
        "Content-Length": String(3 * 1024 * 1024),
      },
      body: "{}",
    });
    expect(hugeRes.status).toBe(413);

    // 2. Malformed track entry returns HTTP 400 (not 500)
    const badBody = JSON.stringify({ tracks: [{ spotify_uri: "spotify:track:bad" }] });
    const badH = await signHeaders(keyId, privateKey, "POST", "/api/node/commit/tracks", badBody);
    const badRes = await exports.default.fetch("https://example.com/api/node/commit/tracks", {
      method: "POST",
      headers: { ...badH, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
      body: badBody,
    });
    expect(badRes.status).toBe(400);

    // 3. Seed 3 tracks and commit initial 2-track playlist, then incrementally append position 2
    const seedTracks = JSON.stringify({
      tracks: [0, 1, 2].map((i) => ({
        spotify_uri: `spotify:track:inc${i}`,
        isrc: null,
        title: `Track ${i}`,
        artists: "Artist",
        album: "Album",
        duration_ms: 180000,
        yt_video_id: `vid${i}`,
        backend_file_id: `BF_${i}`,
        backend_msg_id: 200 + i,
        file_size_bytes: 1000,
        match_source: "fuzzy",
      })),
    });
    const seedH = await signHeaders(keyId, privateKey, "POST", "/api/node/commit/tracks", seedTracks);
    expect(
      (
        await exports.default.fetch("https://example.com/api/node/commit/tracks", {
          method: "POST",
          headers: { ...seedH, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
          body: seedTracks,
        })
      ).status
    ).toBe(200);

    const initPl = JSON.stringify({
      slug: "inc.csv",
      display_name: "Incremental",
      frontend_thread_id: 500,
      status: "active",
      csv_sha256: "sha_init",
      total_size_bytes: 2000,
      tracks: [
        { position: 0, spotify_uri: "spotify:track:inc0", frontend_msg_id: 1000, bundle_index: 0, posted_at: now - 5000 },
        { position: 1, spotify_uri: "spotify:track:inc1", frontend_msg_id: 1001, bundle_index: 0, posted_at: now - 5000 },
      ],
    });
    const initH = await signHeaders(keyId, privateKey, "POST", "/api/node/commit/playlist", initPl);
    expect(
      (
        await exports.default.fetch("https://example.com/api/node/commit/playlist", {
          method: "POST",
          headers: { ...initH, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
          body: initPl,
        })
      ).status
    ).toBe(200);

    const tailPl = JSON.stringify({
      slug: "inc.csv",
      display_name: "Incremental",
      frontend_thread_id: 500,
      status: "active",
      csv_sha256: "sha_tail",
      total_size_bytes: 3000,
      replace_from_position: 2,
      track_count: 3,
      tracks: [
        { position: 2, spotify_uri: "spotify:track:inc2", frontend_msg_id: 1002, bundle_index: 0, posted_at: now },
      ],
    });
    const tailH = await signHeaders(keyId, privateKey, "POST", "/api/node/commit/playlist", tailPl);
    expect(
      (
        await exports.default.fetch("https://example.com/api/node/commit/playlist", {
          method: "POST",
          headers: { ...tailH, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
          body: tailPl,
        })
      ).status
    ).toBe(200);

    const rows = (
      await env.DB.prepare(
        "SELECT position, spotify_uri, frontend_msg_id FROM playlist_tracks WHERE playlist_slug = 'inc.csv' ORDER BY position ASC"
      ).all<{ position: number; spotify_uri: string; frontend_msg_id: number }>()
    ).results;
    expect(rows).toEqual([
      { position: 0, spotify_uri: "spotify:track:inc0", frontend_msg_id: 1000 },
      { position: 1, spotify_uri: "spotify:track:inc1", frontend_msg_id: 1001 },
      { position: 2, spotify_uri: "spotify:track:inc2", frontend_msg_id: 1002 },
    ]);
  });

  it("notifies owner when a trusted key auto-approves from a new IP and accepts mobile/shorts override URLs", async () => {
    const tg = mockTelegramFetch();
    const { keyId, pubB64, privateKey } = await createEd25519Identity();
    const now = Math.floor(Date.now() / 1000);
    await env.DB.batch([
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('backend_chat_id', '-100222', ?)").bind(now),
      env.DB.prepare(
        "INSERT INTO node_keys (key_id, public_key_b64, label, created_at, trusted_until) VALUES (?, ?, 'roam', ?, ?)"
      ).bind(keyId, pubB64, now, now + 86400),
      env.DB.prepare(
        "INSERT INTO node_sessions (session_id, key_id, hostname, ip_address, mode, status, expires_at, created_at) VALUES ('ses_old_ip', ?, 'roam', '203.0.113.10', 'drain', 'revoked', ?, ?)"
      ).bind(keyId, now + 3600, now - 60),
      env.DB.prepare(
        "INSERT INTO dead_letter (id, playlist_slug, spotify_uri, title, artists, isrc, duration_ms, reason, dl_msg_id, status, created_at) VALUES (91, 'mix.csv', 'spotify:track:mob1', 'Short Song', 'Artist', NULL, 120000, 'no match', 777, 'open', ?)"
      ).bind(now),
    ]);

    const reqBody = JSON.stringify({ hostname: "roam", mode: "drain" });
    const reqH = await signHeaders(keyId, privateKey, "POST", "/api/node/session/request", reqBody);
    const reqRes = await exports.default.fetch("https://example.com/api/node/session/request", {
      method: "POST",
      headers: { ...reqH, "Content-Type": "application/json", "CF-Connecting-IP": "198.51.100.42" },
      body: reqBody,
    });
    expect(reqRes.status).toBe(200);
    await vi.waitFor(() => {
      expect(tg.calls.some((c) => c.url.endsWith("/sendMessage") && c.body.includes("Trusted Key New IP"))).toBe(true);
    });

    const dlRes = await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 95,
        message: {
          message_id: 778,
          date: now,
          chat: { id: -100222, type: "supergroup", title: "Backend" },
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          text: "Try this one: (https://m.youtube.com/watch?v=abcDEF12345).",
          reply_to_message: {
            message_id: 777,
            date: now - 10,
            chat: { id: -100222, type: "supergroup", title: "Backend" },
          },
        },
      }),
    });
    expect(dlRes.status).toBe(200);
    const job = await env.DB.prepare("SELECT payload_json FROM jobs ORDER BY id DESC LIMIT 1").first<{ payload_json: string }>();
    const parsed = JSON.parse(job!.payload_json) as { override_url: string };
    expect(parsed.override_url).toBe("https://m.youtube.com/watch?v=abcDEF12345");
  });

  it("reposts dead-letter cards when dl_msg_id was cleared and reopens failed retry jobs", async () => {
    const tg = mockTelegramFetch();
    const { keyId, pubB64, privateKey } = await createEd25519Identity();
    const now = Math.floor(Date.now() / 1000);
    await env.DB.batch([
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('backend_chat_id', '-100222', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('topic_dead_letter', '446', ?)").bind(now),
      env.DB.prepare("INSERT INTO node_keys (key_id, public_key_b64, label, created_at) VALUES (?, ?, 'dl', ?)").bind(keyId, pubB64, now),
      env.DB.prepare("INSERT INTO node_sessions (session_id, key_id, hostname, ip_address, mode, status, expires_at, created_at) VALUES ('ses_dl', ?, 'dl', '1.2.3.4', 'drain', 'approved', ?, ?)").bind(keyId, now + 3600, now),
      env.DB.prepare("INSERT INTO dead_letter (id, playlist_slug, spotify_uri, title, artists, isrc, duration_ms, reason, dl_msg_id, status, created_at) VALUES (501, 'undertow.csv', 'spotify:track:orphan1', 'Orphan Song', 'Artist Y', NULL, 200000, 'Retry failed', NULL, 'queued', ?)").bind(now),
    ]);

    const pollH = await signHeaders(keyId, privateKey, "GET", "/api/node/session/poll?session_id=ses_dl");
    const { session_jwt } = (await (
      await exports.default.fetch("https://example.com/api/node/session/poll?session_id=ses_dl", { headers: pollH })
    ).json()) as { session_jwt: string };

    const dlBody = JSON.stringify({
      playlist_slug: "undertow.csv",
      playlist_name: "Undertow",
      spotify_uri: "spotify:track:orphan1",
      title: "Orphan Song",
      artists: "Artist Y",
      isrc: null,
      duration_ms: 200000,
      reason: "Below threshold",
    });
    const dlH = await signHeaders(keyId, privateKey, "POST", "/api/node/dead-letter", dlBody);
    const dlRes = await exports.default.fetch("https://example.com/api/node/dead-letter", {
      method: "POST",
      headers: { ...dlH, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
      body: dlBody,
    });
    expect(dlRes.status).toBe(200);
    const dlRow = await env.DB.prepare("SELECT status, dl_msg_id FROM dead_letter WHERE id = 501").first<{ status: string; dl_msg_id: number | null }>();
    expect(dlRow?.status).toBe("open");
    expect(dlRow?.dl_msg_id).not.toBeNull();
    expect(tg.calls.some((c) => c.url.endsWith("/sendMessage") && c.body.includes("Orphan Song") && c.body.includes(`"message_thread_id":446`))).toBe(true);
  });

  it("enforces 3-tier D1 quota circuit breaker and pauses /api/node/lease at red tier", async () => {
    mockTelegramFetch();
    const { keyId, pubB64, privateKey } = await createEd25519Identity();
    const now = Math.floor(Date.now() / 1000);
    const todayUtc = new Date().toISOString().slice(0, 10);

    await env.DB.batch([
      env.DB.prepare("INSERT INTO node_keys (key_id, public_key_b64, label, created_at) VALUES (?, ?, 'qnode', ?)").bind(keyId, pubB64, now),
      env.DB.prepare("INSERT INTO node_sessions (session_id, key_id, hostname, ip_address, mode, status, expires_at, created_at) VALUES ('ses_q', ?, 'qnode', '1.2.3.4', 'drain', 'approved', ?, ?)").bind(keyId, now + 3600, now),
      env.DB.prepare("INSERT INTO jobs (type, status, payload_json, created_at, updated_at) VALUES ('sync_csv', 'queued', '{}', ?, ?)").bind(now, now),
      env.DB.prepare("INSERT INTO d1_usage_daily (date_utc, rows_read, rows_written, db_size_bytes, updated_at) VALUES (?, 1000, 95000, 100000, ?)").bind(todayUtc, now),
    ]);

    const pollH = await signHeaders(keyId, privateKey, "GET", "/api/node/session/poll?session_id=ses_q");
    const { session_jwt } = (await (
      await exports.default.fetch("https://example.com/api/node/session/poll?session_id=ses_q", { headers: pollH })
    ).json()) as { session_jwt: string };

    const leaseH = await signHeaders(keyId, privateKey, "POST", "/api/node/lease", "{}");
    const leaseRes = await exports.default.fetch("https://example.com/api/node/lease", {
      method: "POST",
      headers: { ...leaseH, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
      body: "{}",
    });
    expect(leaseRes.status).toBe(200);
    const leaseData = (await leaseRes.json()) as { job: unknown; quota_paused?: boolean; resets_in_sec?: number };
    expect(leaseData.job).toBeNull();
    expect(leaseData.quota_paused).toBe(true);
    expect(typeof leaseData.resets_in_sec).toBe("number");

    const hbH = await signHeaders(keyId, privateKey, "POST", "/api/node/heartbeat", "{}");
    const hbRes = await exports.default.fetch("https://example.com/api/node/heartbeat", {
      method: "POST",
      headers: { ...hbH, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
      body: "{}",
    });
    expect(hbRes.status).toBe(200);
    expect(await hbRes.json()).toMatchObject({
      ok: true,
      quota_level: "red",
      heartbeat_interval_sec: 30,
    });
  });

  it("supports surgical playlist patch-tracks, track-refs lookup, touch-refs, and /api/node/alert", async () => {
    const tg = mockTelegramFetch();
    const { keyId, pubB64, privateKey } = await createEd25519Identity();
    const now = Math.floor(Date.now() / 1000);
    await env.DB.batch([
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('backend_chat_id', '-100222', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('topic_ops_logs', '77', ?)").bind(now),
      env.DB.prepare("INSERT INTO node_keys (key_id, public_key_b64, label, created_at) VALUES (?, ?, 'surg', ?)").bind(keyId, pubB64, now),
      env.DB.prepare("INSERT INTO node_sessions (session_id, key_id, hostname, ip_address, mode, status, expires_at, created_at) VALUES ('ses_s', ?, 'surg', '1.2.3.4', 'drain', 'approved', ?, ?)").bind(keyId, now + 3600, now),
      env.DB.prepare("INSERT INTO playlists (id, slug, display_name, frontend_thread_id, status, track_count, total_size_bytes) VALUES (1, 'mix.csv', 'Mix', 88, 'active', 2, 2000)"),
      env.DB.prepare("INSERT INTO tracks (spotify_uri, title, artists, duration_ms, backend_file_id, backend_msg_id, file_size_bytes, match_source, updated_at) VALUES ('spotify:track:s0', 'Zero', 'A', 180000, 'BF0', 10, 1000, 'fuzzy', ?)").bind(now),
      env.DB.prepare("INSERT INTO tracks (spotify_uri, title, artists, duration_ms, backend_file_id, backend_msg_id, file_size_bytes, match_source, updated_at) VALUES ('spotify:track:s1', 'One', 'B', 180000, 'BF1', 11, 1000, 'fuzzy', ?)").bind(now),
      env.DB.prepare("INSERT INTO playlist_tracks (playlist_slug, position, spotify_uri, frontend_msg_id, bundle_index, posted_at) VALUES ('mix.csv', 0, 'spotify:track:s0', 900, 0, ?)").bind(now - 5000),
      env.DB.prepare("INSERT INTO playlist_tracks (playlist_slug, position, spotify_uri, frontend_msg_id, bundle_index, posted_at) VALUES ('mix.csv', 1, 'spotify:track:s1', 901, 0, ?)").bind(now - 5000),
    ]);

    const pollH = await signHeaders(keyId, privateKey, "GET", "/api/node/session/poll?session_id=ses_s");
    const { session_jwt } = (await (
      await exports.default.fetch("https://example.com/api/node/session/poll?session_id=ses_s", { headers: pollH })
    ).json()) as { session_jwt: string };

    // 1. POST /state/track-refs returns exact playlist slot reference
    const refsBody = JSON.stringify({ uris: ["spotify:track:s1"] });
    const refsH = await signHeaders(keyId, privateKey, "POST", "/api/node/state/track-refs", refsBody);
    const refsRes = await exports.default.fetch("https://example.com/api/node/state/track-refs", {
      method: "POST",
      headers: { ...refsH, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
      body: refsBody,
    });
    expect(refsRes.status).toBe(200);
    const refsData = (await refsRes.json()) as { refs: { playlist_slug: string; frontend_msg_id: number }[] };
    expect(refsData.refs).toHaveLength(1);
    expect(refsData.refs[0]!.frontend_msg_id).toBe(901);

    // 2. /playlist/patch-tracks updates slot 1 in-place
    const patchBody = JSON.stringify({
      slug: "mix.csv",
      display_name: "Mix",
      csv_sha256: "sha_patched",
      total_size_bytes: 2200,
      patches: [{ position: 1, spotify_uri: "spotify:track:s0", posted_at: now }],
    });
    const patchH = await signHeaders(keyId, privateKey, "POST", "/api/node/playlist/patch-tracks", patchBody);
    const patchRes = await exports.default.fetch("https://example.com/api/node/playlist/patch-tracks", {
      method: "POST",
      headers: { ...patchH, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
      body: patchBody,
    });
    expect(patchRes.status).toBe(200);
    const patchedRow = await env.DB.prepare("SELECT spotify_uri FROM playlist_tracks WHERE playlist_slug = 'mix.csv' AND position = 1").first<{ spotify_uri: string }>();
    expect(patchedRow?.spotify_uri).toBe("spotify:track:s0");

    // 3. /playlist/touch-refs bumps posted_at
    const touchBody = JSON.stringify({
      updates: [{ playlist_slug: "mix.csv", position: 0, posted_at: now + 100 }],
    });
    const touchH = await signHeaders(keyId, privateKey, "POST", "/api/node/playlist/touch-refs", touchBody);
    const touchRes = await exports.default.fetch("https://example.com/api/node/playlist/touch-refs", {
      method: "POST",
      headers: { ...touchH, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
      body: touchBody,
    });
    expect(touchRes.status).toBe(200);

    // 4. /alert sends actionable bot_check alert with Resume Job button to #ops-logs
    const alertBody = JSON.stringify({
      kind: "bot_check",
      title: "YouTube Bot Check",
      detail: "Sign in to confirm you are not a bot",
      job_id: 42,
    });
    const alertH = await signHeaders(keyId, privateKey, "POST", "/api/node/alert", alertBody);
    const alertRes = await exports.default.fetch("https://example.com/api/node/alert", {
      method: "POST",
      headers: { ...alertH, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
      body: alertBody,
    });
    expect(alertRes.status).toBe(200);
    expect(tg.calls.some((c) => c.url.endsWith("/sendMessage") && c.body.includes("YouTube Bot Check") && c.body.includes("job:resume:42"))).toBe(true);
  });

  it("tracks native message_reaction scores, serves /random, and guards direct override URLs and Telegram files", async () => {
    const tg = mockTelegramFetch();
    const now = Math.floor(Date.now() / 1000);
    await env.DB.batch([
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('frontend_chat_id', '-100111', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('backend_chat_id', '-100222', ?)").bind(now),
      env.DB.prepare("INSERT INTO playlists (id, slug, display_name, frontend_thread_id, status, track_count, total_size_bytes) VALUES (1, 'vibe.csv', 'Vibe', 55, 'active', 1, 1000)"),
      env.DB.prepare("INSERT INTO tracks (spotify_uri, title, artists, duration_ms, backend_file_id, backend_msg_id, file_size_bytes, match_source, updated_at) VALUES ('spotify:track:fav1', 'Midnight City', 'M83', 243000, 'BF_FAV1', 333, 4000000, 'isrc', ?)").bind(now),
      env.DB.prepare("INSERT INTO playlist_tracks (playlist_slug, position, spotify_uri, frontend_msg_id, bundle_index, posted_at) VALUES ('vibe.csv', 0, 'spotify:track:fav1', 905, 0, ?)").bind(now),
      env.DB.prepare("INSERT INTO dead_letter (id, playlist_slug, spotify_uri, title, artists, isrc, duration_ms, reason, dl_msg_id, status, created_at) VALUES (88, 'vibe.csv', 'spotify:track:dl88', 'Rare Cut', 'Artist Z', NULL, 200000, 'no match', 780, 'open', ?)").bind(now),
    ]);

    // 1. Native Telegram message_reaction updates track_reactions score (+3 for fire)
    const rxRes = await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 201,
        message_reaction: {
          chat: { id: -100111, type: "supergroup", title: "FE" },
          message_id: 905,
          user: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          date: now,
          old_reaction: [],
          new_reaction: [{ type: "emoji", emoji: "🔥" }],
        },
      }),
    });
    expect(rxRes.status).toBe(200);
    const rxRow = await env.DB.prepare("SELECT emoji, is_owner FROM track_reactions WHERE spotify_uri = 'spotify:track:fav1'").first<{ emoji: string; is_owner: number }>();
    expect(rxRow).toEqual({ emoji: "🔥", is_owner: 1 });

    // 2. /random top sends reaction-weighted track audio cleanly
    const rndRes = await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 202,
        message: {
          message_id: 906,
          date: now,
          chat: { id: Number(env.OWNER_ID), type: "private" },
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          text: "/random top",
          entities: [{ offset: 0, length: 7, type: "bot_command" }],
        },
      }),
    });
    expect(rndRes.status).toBe(200);
    expect(tg.calls.some((c) => c.url.endsWith("/sendAudio") && c.body.includes("BF_FAV1"))).toBe(true);

    // 3. Direct SSRF localhost URL reply to dead-letter is rejected (no override job created)
    const ssrfRes = await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 203,
        message: {
          message_id: 781,
          date: now,
          chat: { id: -100222, type: "supergroup", title: "Backend" },
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          text: "http://127.0.0.1:8080/track.flac",
          reply_to_message: {
            message_id: 780,
            date: now - 10,
            chat: { id: -100222, type: "supergroup", title: "Backend" },
          },
        },
      }),
    });
    expect(ssrfRes.status).toBe(200);
    const jobsAfterSsrf = await env.DB.prepare("SELECT COUNT(*) AS cnt FROM jobs WHERE type = 'override'").first<{ cnt: number }>();
    expect(jobsAfterSsrf?.cnt).toBe(0);

    // 4. Direct audio file reply <= 20 MB queues override with override_tg_file_id
    const audioReplyRes = await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 204,
        message: {
          message_id: 782,
          date: now,
          chat: { id: -100222, type: "supergroup", title: "Backend" },
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          audio: {
            file_id: "TG_AUDIO_HOTSWAP_1",
            file_unique_id: "u1",
            duration: 200,
            file_name: "rare_cut.m4a",
            file_size: 8_000_000,
          },
          reply_to_message: {
            message_id: 780,
            date: now - 10,
            chat: { id: -100222, type: "supergroup", title: "Backend" },
          },
        },
      }),
    });
    expect(audioReplyRes.status).toBe(200);
    const ovJob = await env.DB.prepare("SELECT payload_json FROM jobs WHERE type = 'override' ORDER BY id DESC LIMIT 1").first<{ payload_json: string }>();
    expect(ovJob).not.toBeNull();
    const ovPayload = JSON.parse(ovJob!.payload_json) as { override_file_id?: string; override_kind?: string };
    expect(ovPayload.override_kind).toBe("tg_file");
    expect(ovPayload.override_file_id).toBe("TG_AUDIO_HOTSWAP_1");
  });

  it("executes Cloud Soft Rebuild with final topic name, mood color, saved custom icon, pinned Syncing header transition, and zero editForumTopic renames", async () => {
    const now = Math.floor(Date.now() / 1000);
    await env.DB.batch([
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('frontend_chat_id', '-100111', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('backend_chat_id', '-100222', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('topic_ops_logs', '12', ?)").bind(now),
      env.DB.prepare(
        "INSERT INTO playlists (id, slug, display_name, frontend_thread_id, icon_custom_emoji_id, status, track_count, total_size_bytes) VALUES (1, 'liminal.csv', 'Liminal', 404, '5309832892262654231', 'active', 2, 8000000)"
      ),
      env.DB.prepare(
        "INSERT INTO tracks (spotify_uri, title, artists, duration_ms, backend_file_id, backend_msg_id, file_size_bytes, match_source, updated_at) VALUES ('spotify:track:lim1', 'Dreamcatcher', 'Bahramji', 240000, 'BF_LIM1', 101, 4000000, 'isrc', ?)"
      ).bind(now),
      env.DB.prepare(
        "INSERT INTO tracks (spotify_uri, title, artists, duration_ms, backend_file_id, backend_msg_id, file_size_bytes, match_source, updated_at) VALUES ('spotify:track:lim2', 'Positive', 'Jamback', 210000, 'BF_LIM2', 102, 4000000, 'isrc', ?)"
      ).bind(now),
      env.DB.prepare(
        "INSERT INTO playlist_tracks (playlist_slug, position, spotify_uri, frontend_msg_id, bundle_index, posted_at) VALUES ('liminal.csv', 0, 'spotify:track:lim1', 501, 0, ?)"
      ).bind(now - 200_000),
      env.DB.prepare(
        "INSERT INTO playlist_tracks (playlist_slug, position, spotify_uri, frontend_msg_id, bundle_index, posted_at) VALUES ('liminal.csv', 1, 'spotify:track:lim2', 502, 0, ?)"
      ).bind(now - 200_000),
      env.DB.prepare(
        "INSERT INTO jobs (id, type, status, payload_json, created_at, updated_at) VALUES (77, 'soft_rebuild', 'queued', '{}', ?, ?)"
      ).bind(now, now),
    ]);

    const wfCalls: { url: string; body: string }[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const body = typeof init?.body === "string" ? init.body : "";
      wfCalls.push({ url, body });
      if (url.endsWith("/createForumTopic")) {
        return new Response(
          JSON.stringify({ ok: true, result: { message_thread_id: 999, name: "Liminal" } }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      if (url.endsWith("/sendMediaGroup")) {
        return new Response(
          JSON.stringify({ ok: true, result: [{ message_id: 8001 }, { message_id: 8002 }] }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      if (url.endsWith("/sendMessage")) {
        return new Response(
          JSON.stringify({ ok: true, result: { message_id: 7777 } }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      return new Response(JSON.stringify({ ok: true, result: true }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });

    const executedSteps: string[] = [];
    const fakeStep = {
      async do<T>(name: string, a: unknown, b?: unknown): Promise<T> {
        executedSteps.push(name);
        const fn = (typeof a === "function" ? a : b) as () => Promise<T>;
        return fn();
      },
      async sleep(_name: string, _duration: string | number): Promise<void> {
        return;
      },
    };

    const res = await runSoftRebuildWorkflow(
      env,
      { jobId: 77, playlistSlug: "liminal.csv", displayName: "Liminal", ingestMsgId: 888 },
      fakeStep
    );
    expect(res).toEqual({ status: "done", synced: 2, threadId: 999 });
    expect(executedSteps).toContain("delete-old-topic");

    const createCall = wfCalls.find((c) => c.url.endsWith("/createForumTopic"));
    expect(createCall).toBeDefined();
    const createPayload = JSON.parse(createCall!.body) as {
      name: string;
      icon_color: number;
      icon_custom_emoji_id?: string;
    };
    expect(createPayload.name).toBe("Liminal");
    expect(createPayload.name).not.toContain("(Syncing)");
    expect(createPayload.icon_color).toBe(TOPIC_COLORS.BLUE);
    expect(createPayload.icon_custom_emoji_id).toBe("5309832892262654231");

    const cardEdits = wfCalls.filter(
      (c) => c.url.endsWith("/editMessageText") && c.body.includes('"message_id":888')
    );
    expect(cardEdits.some((c) => c.body.includes("New Topic Creation"))).toBe(true);
    expect(cardEdits.some((c) => c.body.includes("Topic Rotation"))).toBe(true);
    expect(cardEdits.some((c) => c.body.includes("Old Topic Deletion"))).toBe(true);
    expect(cardEdits.every((c) => !c.body.includes("10-track bundles"))).toBe(true);

    const headerSend = wfCalls.find(
      (c) => c.url.endsWith("/sendMessage") && c.body.includes('"message_thread_id":999')
    );
    expect(headerSend).toBeDefined();
    expect(headerSend!.body).toContain("<b>Status</b> · <code>Syncing...</code>");
    expect(headerSend!.body).not.toContain("Last Synced");

    expect(
      wfCalls.some(
        (c) => c.url.endsWith("/deleteForumTopic") && c.body.includes('"message_thread_id":404')
      )
    ).toBe(true);
    expect(wfCalls.some((c) => c.url.endsWith("/editForumTopic"))).toBe(false);

    const headerFinalize = wfCalls.find(
      (c) => c.url.endsWith("/editMessageText") && c.body.includes('"message_id":7777')
    );
    expect(headerFinalize).toBeDefined();
    expect(headerFinalize!.body).toContain("<b>Last Synced</b> · <tg-time");
    expect(headerFinalize!.body).not.toContain("Syncing...");

    const plRow = await env.DB.prepare(
      "SELECT frontend_thread_id, header_msg_id, status FROM playlists WHERE slug = 'liminal.csv'"
    ).first<{ frontend_thread_id: number; header_msg_id: number; status: string }>();
    expect(plRow).toEqual({ frontend_thread_id: 999, header_msg_id: 7777, status: "active" });
  });

  it("rebuilds playlists under 47h old in place inside the same topic without rotating", async () => {
    const now = Math.floor(Date.now() / 1000);
    await env.DB.batch([
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('frontend_chat_id', '-100111', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('backend_chat_id', '-100222', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('topic_ops_logs', '12', ?)").bind(now),
      env.DB.prepare(
        "INSERT INTO playlists (id, slug, display_name, frontend_thread_id, header_msg_id, status, track_count, total_size_bytes) VALUES (2, 'undertow.csv', 'Undertow', 303, 606, 'active', 2, 8000000)"
      ),
      env.DB.prepare(
        "INSERT INTO tracks (spotify_uri, title, artists, duration_ms, backend_file_id, backend_msg_id, file_size_bytes, match_source, updated_at) VALUES ('spotify:track:u1', 'Track 1', 'Artist 1', 200000, 'BF_U1', 201, 4000000, 'isrc', ?)"
      ).bind(now),
      env.DB.prepare(
        "INSERT INTO tracks (spotify_uri, title, artists, duration_ms, backend_file_id, backend_msg_id, file_size_bytes, match_source, updated_at) VALUES ('spotify:track:u2', 'Track 2', 'Artist 2', 200000, 'BF_U2', 202, 4000000, 'isrc', ?)"
      ).bind(now),
      env.DB.prepare(
        "INSERT INTO playlist_tracks (playlist_slug, position, spotify_uri, frontend_msg_id, bundle_index, posted_at) VALUES ('undertow.csv', 0, 'spotify:track:u1', 501, 0, ?)"
      ).bind(now - 3600),
      env.DB.prepare(
        "INSERT INTO playlist_tracks (playlist_slug, position, spotify_uri, frontend_msg_id, bundle_index, posted_at) VALUES ('undertow.csv', 1, 'spotify:track:u2', 502, 0, ?)"
      ).bind(now - 3600),
      env.DB.prepare(
        "INSERT INTO jobs (id, type, status, payload_json, created_at, updated_at) VALUES (78, 'soft_rebuild', 'queued', '{}', ?, ?)"
      ).bind(now, now),
    ]);

    const wfCalls: { url: string; body: string }[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const body = typeof init?.body === "string" ? init.body : "";
      wfCalls.push({ url, body });
      if (url.endsWith("/sendMediaGroup")) {
        return new Response(
          JSON.stringify({ ok: true, result: [{ message_id: 9001 }, { message_id: 9002 }] }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      return new Response(JSON.stringify({ ok: true, result: true }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });

    const fakeStep = {
      async do<T>(_name: string, a: unknown, b?: unknown): Promise<T> {
        const fn = (typeof a === "function" ? a : b) as () => Promise<T>;
        return fn();
      },
      async sleep(_name: string, _duration: string | number): Promise<void> {
        return;
      },
    };

    const res = await runSoftRebuildWorkflow(
      env,
      { jobId: 78, playlistSlug: "undertow.csv", displayName: "Undertow", ingestMsgId: null },
      fakeStep
    );
    expect(res).toEqual({ status: "done", synced: 2, threadId: 303 });
    expect(wfCalls.some((c) => c.url.endsWith("/createForumTopic"))).toBe(false);
    expect(wfCalls.some((c) => c.url.endsWith("/deleteForumTopic"))).toBe(false);
    const delCall = wfCalls.find((c) => c.url.endsWith("/deleteMessages"));
    expect(delCall).toBeDefined();
    expect(JSON.parse(delCall!.body).message_ids).toEqual([501, 502]);
    const headerEdits = wfCalls.filter(
      (c) => c.url.endsWith("/editMessageText") && c.body.includes('"message_id":606')
    );
    expect(headerEdits.length).toBe(2);
    expect(headerEdits[0]!.body).toContain("<b>Status</b> · <code>Syncing...</code>");
    expect(headerEdits[1]!.body).toContain("<b>Last Synced</b> · <tg-time");
  });

  it("auto-captures forum_topic_edited custom icons and supports Set Icon / Clear Icon in /playlists", async () => {
    const now = Math.floor(Date.now() / 1000);
    await env.DB.batch([
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('frontend_chat_id', '-100111', ?)").bind(now),
      env.DB.prepare(
        "INSERT INTO playlists (id, slug, display_name, frontend_thread_id, status, track_count, total_size_bytes) VALUES (1, 'undertow.csv', 'Undertow', 303, 'active', 5, 1000000)"
      ),
    ]);

    const calls: { url: string; body: string }[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const body = typeof init?.body === "string" ? init.body : "";
      calls.push({ url, body });
      if (url.endsWith("/getForumTopicIconStickers")) {
        return new Response(
          JSON.stringify({
            ok: true,
            result: [{ file_id: "s1", file_unique_id: "u1", type: "custom_emoji", width: 512, height: 512, is_animated: false, is_video: false, emoji: "👀", custom_emoji_id: "5311111" }],
          }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      return new Response(JSON.stringify({ ok: true, result: { message_id: 7001 } }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });

    // 1. Auto-capture from forum_topic_edited in Frontend supergroup
    const editRes = await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 301,
        message: {
          message_id: 4001,
          message_thread_id: 303,
          date: now,
          chat: { id: -100111, type: "supergroup", title: "FE" },
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          forum_topic_edited: { icon_custom_emoji_id: "5309999" },
        },
      }),
    });
    expect(editRes.status).toBe(200);
    let row = await env.DB.prepare("SELECT icon_custom_emoji_id FROM playlists WHERE id = 1").first<{ icon_custom_emoji_id: string | null }>();
    expect(row?.icon_custom_emoji_id).toBe("5309999");

    // 2. Open Set Icon prompt via pl:ico:1:1 and send 👀
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 302,
        callback_query: {
          id: "cb_ico",
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          message: { message_id: 5001, date: now, chat: { id: Number(env.OWNER_ID), type: "private" } },
          data: "pl:ico:1:1",
        },
      }),
    });
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 303,
        message: {
          message_id: 5002,
          date: now,
          chat: { id: Number(env.OWNER_ID), type: "private" },
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          text: "👀",
        },
      }),
    });
    row = await env.DB.prepare("SELECT icon_custom_emoji_id FROM playlists WHERE id = 1").first<{ icon_custom_emoji_id: string | null }>();
    expect(row?.icon_custom_emoji_id).toBe("5311111");
    expect(
      calls.some(
        (c) => c.url.endsWith("/editForumTopic") && c.body.includes('"icon_custom_emoji_id":"5311111"')
      )
    ).toBe(true);

    // 3. Clear Icon via pl:icoc:1:1
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 304,
        callback_query: {
          id: "cb_icoc",
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          message: { message_id: 5003, date: now, chat: { id: Number(env.OWNER_ID), type: "private" } },
          data: "pl:icoc:1:1",
        },
      }),
    });
    row = await env.DB.prepare("SELECT icon_custom_emoji_id FROM playlists WHERE id = 1").first<{ icon_custom_emoji_id: string | null }>();
    expect(row?.icon_custom_emoji_id).toBeNull();
  });

  it("self-heals missing v2.2+ D1 columns, tables, and indexes on cold start, caches warm calls, and recovers from transient errors", async () => {
    const tg = mockTelegramFetch();
    const now = Math.floor(Date.now() / 1000);

    // Simulate a remote D1 database deployed via GitHub auto-deploy before migrations 0008–0011 ran
    await env.DB.batch([
      env.DB.prepare("DROP INDEX IF EXISTS idx_pt_fe_msg"),
      env.DB.prepare("DROP TABLE IF EXISTS track_reactions"),
      env.DB.prepare("DROP TABLE IF EXISTS d1_usage_daily"),
      env.DB.prepare("ALTER TABLE playlists DROP COLUMN icon_custom_emoji_id"),
      env.DB.prepare("ALTER TABLE playlists DROP COLUMN description"),
      env.DB.prepare("ALTER TABLE playlists DROP COLUMN header_msg_id"),
    ]);

    const beforeCols = new Set(
      ((await env.DB.prepare("PRAGMA table_info(playlists)").all<{ name: string }>()).results ?? []).map(
        (r) => r.name
      )
    );
    expect(beforeCols.has("icon_custom_emoji_id")).toBe(false);
    expect(beforeCols.has("description")).toBe(false);
    expect(beforeCols.has("header_msg_id")).toBe(false);

    // Cold-start authenticated webhook triggers self-healing transparently before running /status
    resetSchemaGuardForTests();
    const statusRes = await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 401,
        message: {
          message_id: 6001,
          date: now,
          chat: { id: Number(env.OWNER_ID), type: "private" },
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          text: "/status",
          entities: [{ offset: 0, length: 7, type: "bot_command" }],
        },
      }),
    });
    expect(statusRes.status).toBe(200);
    expect(tg.calls.some((c) => c.url.endsWith("/sendMessage") && c.body.includes("Melora Dashboard"))).toBe(true);

    // Verify all guarded columns, tables, and indexes were restored
    const afterCols = new Set(
      ((await env.DB.prepare("PRAGMA table_info(playlists)").all<{ name: string }>()).results ?? []).map(
        (r) => r.name
      )
    );
    expect(afterCols.has("header_msg_id")).toBe(true);
    expect(afterCols.has("description")).toBe(true);
    expect(afterCols.has("icon_custom_emoji_id")).toBe(true);

    const objects = (
      await env.DB.prepare(
        "SELECT type, name FROM sqlite_master WHERE name IN ('d1_usage_daily', 'track_reactions', 'idx_pt_fe_msg')"
      ).all<{ type: string; name: string }>()
    ).results;
    expect(objects.map((o) => o.name).sort()).toEqual([
      "d1_usage_daily",
      "idx_pt_fe_msg",
      "track_reactions",
    ]);

    // Warm isolate requests incur 0 D1 reads and 0 D1 writes
    const batchSpy = vi.spyOn(env.DB, "batch");
    await ensureSchemaReady(env.DB);
    expect(batchSpy).not.toHaveBeenCalled();

    // Transient D1 error resets cache so the subsequent call succeeds cleanly
    resetSchemaGuardForTests();
    batchSpy.mockRejectedValueOnce(new Error("transient D1 timeout"));
    await expect(ensureSchemaReady(env.DB)).rejects.toThrow("transient D1 timeout");
    await expect(ensureSchemaReady(env.DB)).resolves.toBeUndefined();
  });

  it("renders paginated 4x4 topic emoji picker, captures anonymous admin icon edits, and renders Hard Rebuild stage checklist", async () => {
    const { keyId, pubB64, privateKey } = await createEd25519Identity();
    const now = Math.floor(Date.now() / 1000);
    await env.DB.batch([
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('frontend_chat_id', '-100111', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('backend_chat_id', '-100222', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('topic_ingest', '11', ?)").bind(now),
      env.DB.prepare("INSERT INTO node_keys (key_id, public_key_b64, label, created_at) VALUES (?, ?, 'hrnode', ?)").bind(keyId, pubB64, now),
      env.DB.prepare("INSERT INTO node_sessions (session_id, key_id, hostname, ip_address, mode, status, expires_at, created_at) VALUES ('ses_hr', ?, 'hrnode', '1.1.1.1', 'drain', 'approved', ?, ?)").bind(keyId, now + 3600, now),
      env.DB.prepare(
        "INSERT INTO playlists (id, slug, display_name, frontend_thread_id, status, track_count, total_size_bytes) VALUES (1, 'night.csv', 'Night Drive', 303, 'active', 12, 50000000)"
      ),
      env.DB.prepare(
        "INSERT INTO jobs (id, type, status, ingest_msg_id, payload_json, created_at, updated_at) VALUES (91, 'hard_rebuild', 'running', 910, '{\"playlist_slug\":\"night.csv\",\"rotation_mode\":\"rotate\"}', ?, ?)"
      ).bind(now, now),
    ]);

    const stickerList = Array.from({ length: 18 }, (_, i) => ({
      file_id: `s${i}`,
      file_unique_id: `u${i}`,
      type: "custom_emoji",
      width: 512,
      height: 512,
      is_animated: false,
      is_video: false,
      emoji: String.fromCodePoint(0x1f3b5 + (i % 8)),
      custom_emoji_id: `539000${i}`,
    }));

    const calls: { url: string; body: string }[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const body = typeof init?.body === "string" ? init.body : "";
      calls.push({ url, body });
      if (url.endsWith("/getForumTopicIconStickers")) {
        return new Response(JSON.stringify({ ok: true, result: stickerList }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      return new Response(JSON.stringify({ ok: true, result: { message_id: 7100 } }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });

    // 1. Anonymous admin forum_topic_edited in Frontend group is captured (from.id === 1087968824, sender_chat.id === -100111)
    const anonRes = await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 501,
        message: {
          message_id: 4100,
          message_thread_id: 303,
          date: now,
          chat: { id: -100111, type: "supergroup", title: "FE" },
          from: { id: 1087968824, is_bot: true, first_name: "Group" },
          sender_chat: { id: -100111, type: "supergroup", title: "FE" },
          forum_topic_edited: { icon_custom_emoji_id: "5390001" },
        },
      }),
    });
    expect(anonRes.status).toBe(200);
    let plRow = await env.DB.prepare("SELECT icon_custom_emoji_id FROM playlists WHERE id = 1").first<{ icon_custom_emoji_id: string | null }>();
    expect(plRow?.icon_custom_emoji_id).toBe("5390001");

    // 2. Open 4x4 topic emoji picker (pl:ico:1:1) -> verify 4 rows of 4 buttons + Next page button
    calls.length = 0;
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 502,
        callback_query: {
          id: "cb_ico_grid",
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          message: { message_id: 5100, date: now, chat: { id: Number(env.OWNER_ID), type: "private" } },
          data: "pl:ico:1:1",
        },
      }),
    });
    const gridEdit = calls.find((c) => c.url.endsWith("/editMessageText"));
    expect(gridEdit).toBeDefined();
    const gridPayload = JSON.parse(gridEdit!.body) as {
      reply_markup: { inline_keyboard: { text: string; callback_data: string }[][] };
    };
    const emojiRows = gridPayload.reply_markup.inline_keyboard.slice(0, 4);
    expect(emojiRows).toHaveLength(4);
    expect(emojiRows.every((r) => r.length === 4)).toBe(true);
    expect(gridEdit!.body).toContain("pl:icp:1:2:1");

    // 3. Tap emoji button #16 on page 2 (pl:ics:1:16:1) -> saves icon & calls editForumTopic
    calls.length = 0;
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 503,
        callback_query: {
          id: "cb_ics_pick",
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          message: { message_id: 5100, date: now, chat: { id: Number(env.OWNER_ID), type: "private" } },
          data: "pl:ics:1:16:1",
        },
      }),
    });
    plRow = await env.DB.prepare("SELECT icon_custom_emoji_id FROM playlists WHERE id = 1").first<{ icon_custom_emoji_id: string | null }>();
    expect(plRow?.icon_custom_emoji_id).toBe("53900016");
    expect(
      calls.some((c) => c.url.endsWith("/editForumTopic") && c.body.includes('"icon_custom_emoji_id":"53900016"'))
    ).toBe(true);

    // 4. Hard Rebuild heartbeat renders dedicated checklist with Downloading/Converting/Uploading + Stage + Track
    const pollH = await signHeaders(keyId, privateKey, "GET", "/api/node/session/poll?session_id=ses_hr");
    const { session_jwt } = (await (
      await exports.default.fetch("https://example.com/api/node/session/poll?session_id=ses_hr", { headers: pollH })
    ).json()) as { session_jwt: string };

    calls.length = 0;
    const hbBody = JSON.stringify({
      job_id: 91,
      progress: {
        playlist: "Night Drive",
        playlist_idx: 1,
        playlist_total: 1,
        queued_playlists: 0,
        phase: "converting",
        stage: "Converting",
        track: "Midnight City — M83",
        eta_label: "~3m 10s",
        done: 4,
        total: 12,
        cached: 0,
        uploaded: 4,
        removed: 0,
        failed: 0,
        paused: false,
      },
    });
    const hbH = await signHeaders(keyId, privateKey, "POST", "/api/node/heartbeat", hbBody);
    const hbRes = await exports.default.fetch("https://example.com/api/node/heartbeat", {
      method: "POST",
      headers: { ...hbH, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
      body: hbBody,
    });
    expect(hbRes.status).toBe(200);
    await vi.waitFor(() => {
      expect(calls.some((c) => c.url.endsWith("/editMessageText") && c.body.includes("Hard Rebuild"))).toBe(true);
    });
    const hrEdit = calls.find((c) => c.url.endsWith("/editMessageText") && c.body.includes("Hard Rebuild"));
    expect(hrEdit).toBeDefined();
    expect(hrEdit!.body).toContain("<code>[x]</code> Downloading");
    expect(hrEdit!.body).toContain("<code>[&gt;]</code> <b>Converting</b>");
    expect(hrEdit!.body).toContain("<code>[ ]</code> Uploading");
    expect(hrEdit!.body).toContain("<code>[ ]</code> New Topic Creation");
    expect(hrEdit!.body).toContain("<code>[ ]</code> Topic Rotation");
    expect(hrEdit!.body).toContain("<code>[ ]</code> Old Topic Deletion");
    expect(hrEdit!.body).toContain("<b>Stage</b> · <code>Converting</code>");
    expect(hrEdit!.body).toContain("<b>Track</b> · <code>Midnight City — M83</code>");
    expect(hrEdit!.body).not.toContain("10-track bundles");
  });

  it("renders enriched /playlists overview & detail metrics, redesigned Soft Rebuild prompt, clean /server process labels, and structured #ops-logs", async () => {
    const now = Math.floor(Date.now() / 1000);
    await env.DB.batch([
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('frontend_chat_id', '-100111', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('backend_chat_id', '-100222', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('topic_ops_logs', '12', ?)").bind(now),
      env.DB.prepare(
        "INSERT INTO playlists (id, slug, display_name, frontend_thread_id, header_msg_id, status, track_count, total_size_bytes) VALUES (10, 'liminal.csv', 'Liminal', 404, 707, 'active', 2, 24000000)"
      ),
      env.DB.prepare(
        "INSERT INTO tracks (spotify_uri, title, artists, duration_ms, backend_file_id, backend_msg_id, file_size_bytes, match_source, updated_at) VALUES ('spotify:track:alac1', 'Dreamcatcher', 'Bahramji', 240000, 'BF_A1', 101, 20000000, 'lossless', ?)"
      ).bind(now),
      env.DB.prepare(
        "INSERT INTO tracks (spotify_uri, title, artists, duration_ms, backend_file_id, backend_msg_id, file_size_bytes, match_source, updated_at) VALUES ('spotify:track:aac1', 'Solaris', 'Rival Consoles', 240000, 'BF_A2', 102, 4000000, 'isrc', ?)"
      ).bind(now),
      env.DB.prepare(
        "INSERT INTO playlist_tracks (playlist_slug, position, spotify_uri, frontend_msg_id, bundle_index, posted_at) VALUES ('liminal.csv', 0, 'spotify:track:alac1', 501, 0, ?)"
      ).bind(now - 200_000),
      env.DB.prepare(
        "INSERT INTO playlist_tracks (playlist_slug, position, spotify_uri, frontend_msg_id, bundle_index, posted_at) VALUES ('liminal.csv', 1, 'spotify:track:aac1', 502, 0, ?)"
      ).bind(now - 200_000),
      env.DB.prepare(
        "INSERT INTO jobs (id, type, status, payload_json, created_at, updated_at) VALUES (88, 'soft_rebuild', 'queued', '{\"playlist_slug\":\"liminal.csv\"}', ?, ?)"
      ).bind(now, now),
    ]);

    const calls: { url: string; body: string }[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const body = typeof init?.body === "string" ? init.body : "";
      calls.push({ url, body });
      if (url.endsWith("/createForumTopic")) {
        return new Response(
          JSON.stringify({ ok: true, result: { message_thread_id: 999, name: "Liminal" } }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      if (url.endsWith("/sendMediaGroup")) {
        return new Response(
          JSON.stringify({ ok: true, result: [{ message_id: 8001 }, { message_id: 8002 }] }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      return new Response(JSON.stringify({ ok: true, result: { message_id: 7777 } }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });

    // 1. /playlists overview shows total playlists, tracks, runtime, total size, avg size, and audio quality
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 601,
        message: {
          message_id: 7001,
          date: now,
          chat: { id: Number(env.OWNER_ID), type: "private" },
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          text: "/playlists",
          entities: [{ offset: 0, length: 10, type: "bot_command" }],
        },
      }),
    });
    const listCall = calls.find((c) => c.url.endsWith("/sendMessage") && c.body.includes("Melora Playlists"));
    expect(listCall).toBeDefined();
    expect(listCall!.body).toContain("1 playlist");
    expect(listCall!.body).toContain("2 tracks");
    expect(listCall!.body).toContain("8m");
    expect(listCall!.body).toContain("avg");
    expect(listCall!.body).toContain("50% ALAC");
    expect(listCall!.body).toContain("50% AAC");

    // 2. Detail view shows Runtime, Audio, Storage breakdown
    calls.length = 0;
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 602,
        callback_query: {
          id: "cb_pl_view",
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          message: { message_id: 7002, date: now, chat: { id: Number(env.OWNER_ID), type: "private" } },
          data: "pl:v:10:1",
        },
      }),
    });
    const detailCall = calls.find((c) => c.url.endsWith("/editMessageText"));
    expect(detailCall).toBeDefined();
    expect(detailCall!.body).toContain("<b>Runtime</b>");
    expect(detailCall!.body).toContain("<b>Audio</b>");
    expect(detailCall!.body).toContain("<b>Storage</b>");

    // 3. Soft Rebuild menu hides internal jargon (Cloudflare Workflows, file_ids, Job #)
    calls.length = 0;
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 603,
        callback_query: {
          id: "cb_pl_sr",
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          message: { message_id: 7002, date: now, chat: { id: Number(env.OWNER_ID), type: "private" } },
          data: "pl:sr:10:1",
        },
      }),
    });
    const srCall = calls.find((c) => c.url.endsWith("/editMessageText"));
    expect(srCall).toBeDefined();
    expect(srCall!.body).toContain("Start Soft Rebuild");
    expect(srCall!.body).not.toContain("Cloudflare Workflows");
    expect(srCall!.body).not.toContain("file_ids");
    expect(srCall!.body).not.toContain("Job #");

    // 4. /server uses clean Process labels without Job #
    calls.length = 0;
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 604,
        message: {
          message_id: 7003,
          date: now,
          chat: { id: Number(env.OWNER_ID), type: "private" },
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          text: "/server",
          entities: [{ offset: 0, length: 7, type: "bot_command" }],
        },
      }),
    });
    const srvCall = calls.find((c) => c.url.endsWith("/sendMessage") && c.body.includes("Melora Server"));
    expect(srvCall).toBeDefined();
    expect(srvCall!.body).not.toContain("Job #");
    expect(srvCall!.body).not.toContain("#88");
    expect(srvCall!.body).toContain("1 process waiting");

    calls.length = 0;
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 605,
        callback_query: {
          id: "cb_srv_jobs",
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          message: { message_id: 7004, date: now, chat: { id: Number(env.OWNER_ID), type: "private" } },
          data: "srv:jobs",
        },
      }),
    });
    const jobsCall = calls.find((c) => c.url.endsWith("/editMessageText"));
    expect(jobsCall).toBeDefined();
    expect(jobsCall!.body).toContain("Soft Rebuild");
    expect(jobsCall!.body).not.toContain("Job #");
    expect(jobsCall!.body).not.toContain("#88");

    // 5. Cloud Soft Rebuild emits structured #ops-logs report with Time Taken and zero Job #
    calls.length = 0;
    const fakeStep = {
      async do<T>(_name: string, a: unknown, b?: unknown): Promise<T> {
        const fn = (typeof a === "function" ? a : b) as () => Promise<T>;
        return fn();
      },
      async sleep(): Promise<void> {
        return;
      },
    };
    await runSoftRebuildWorkflow(
      env,
      { jobId: 88, playlistSlug: "liminal.csv", displayName: "Liminal", ingestMsgId: 888 },
      fakeStep
    );
    const opsLogCall = calls.find(
      (c) => c.url.endsWith("/sendMessage") && c.body.includes('"message_thread_id":12')
    );
    expect(opsLogCall).toBeDefined();
    expect(opsLogCall!.body).toContain("Melora › Ops Log · Cloud Soft Rebuild");
    expect(opsLogCall!.body).toContain("Time Taken");
    expect(opsLogCall!.body).toContain("<b>Playlist</b>");
    expect(opsLogCall!.body).toContain("<b>Mode</b>");
    expect(opsLogCall!.body).toContain("<b>Tracks</b>");
    expect(opsLogCall!.body).toContain("<b>Topic</b>");
    expect(opsLogCall!.body).toContain("<b>Icon</b>");
    expect(opsLogCall!.body).toContain("<b>Header</b>");
    expect(opsLogCall!.body).not.toContain("Job #");
  });

  it("captures co-admin & forum_topic_created icons, normalizes pack emojis, offers Set Icon on uncaptured rotation, and retries transient icon errors", async () => {
    const now = Math.floor(Date.now() / 1000);
    await env.DB.batch([
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('frontend_chat_id', '-100111', ?)").bind(now),
      env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('backend_chat_id', '-100222', ?)").bind(now),
      env.DB.prepare(
        "INSERT INTO playlists (id, slug, display_name, frontend_thread_id, status, track_count, total_size_bytes) VALUES (20, 'drift.csv', 'Drift', 505, 'active', 1, 5000000)"
      ),
      env.DB.prepare(
        "INSERT INTO tracks (spotify_uri, title, artists, duration_ms, backend_file_id, backend_msg_id, file_size_bytes, match_source, updated_at) VALUES ('spotify:track:d1', 'Drift', 'A', 180000, 'BF_D1', 201, 5000000, 'isrc', ?)"
      ).bind(now),
      env.DB.prepare(
        "INSERT INTO playlist_tracks (playlist_slug, position, spotify_uri, frontend_msg_id, bundle_index, posted_at) VALUES ('drift.csv', 0, 'spotify:track:d1', 601, 0, ?)"
      ).bind(now - 200_000),
      env.DB.prepare(
        "INSERT INTO jobs (id, type, status, payload_json, created_at, updated_at) VALUES (99, 'soft_rebuild', 'running', '{\"playlist_slug\":\"drift.csv\"}', ?, ?)"
      ).bind(now, now),
    ]);

    const calls: { url: string; body: string }[] = [];
    let failTransientOnce = true;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const body = typeof init?.body === "string" ? init.body : "";
      calls.push({ url, body });
      if (url.endsWith("/getForumTopicIconStickers")) {
        return new Response(
          JSON.stringify({
            ok: true,
            result: [
              {
                file_id: "s_headphone",
                file_unique_id: "u_headphone",
                type: "custom_emoji",
                width: 512,
                height: 512,
                is_animated: false,
                is_video: false,
                emoji: "🎧",
                custom_emoji_id: "5399001",
              },
            ],
          }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      if (url.endsWith("/getCustomEmojiStickers")) {
        return new Response(
          JSON.stringify({
            ok: true,
            result: [
              {
                file_id: "pack_hp",
                file_unique_id: "u_pack_hp",
                type: "custom_emoji",
                width: 512,
                height: 512,
                is_animated: false,
                is_video: false,
                emoji: "🎧",
                custom_emoji_id: "999888777",
              },
            ],
          }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      if (url.endsWith("/createForumTopic") && failTransientOnce) {
        failTransientOnce = false;
        return new Response(
          JSON.stringify({ ok: false, error_code: 429, description: "Too Many Requests: retry after 1" }),
          { status: 429, headers: { "content-type": "application/json" } }
        );
      }
      if (url.endsWith("/createForumTopic")) {
        return new Response(
          JSON.stringify({ ok: true, result: { message_thread_id: 950, name: "Drift" } }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      return new Response(JSON.stringify({ ok: true, result: { message_id: 7777 } }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });

    // 1. Before any icon is captured, Soft Rebuild prompt highlights missing icon & offers 1-tap Set Icon
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 701,
        callback_query: {
          id: "cb_sr_no_icon",
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          message: { message_id: 8001, date: now, chat: { id: Number(env.OWNER_ID), type: "private" } },
          data: "pl:sr:20:1",
        },
      }),
    });
    const srNoIcon = calls.find((c) => c.url.endsWith("/editMessageText"));
    expect(srNoIcon?.body).toContain("no emoji captured");
    expect(srNoIcon?.body).toContain("pl:ico:20:1");

    // 2. Co-admin (not OWNER_ID) edits topic with a pack emoji whose base glyph matches 🎧 -> normalized to official 5399001
    calls.length = 0;
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 702,
        message: {
          message_id: 4200,
          message_thread_id: 505,
          date: now,
          chat: { id: -100111, type: "supergroup", title: "FE" },
          from: { id: 424242, is_bot: false, first_name: "CoAdmin" },
          forum_topic_edited: { icon_custom_emoji_id: "999888777" },
        },
      }),
    });
    let driftRow = await env.DB.prepare("SELECT icon_custom_emoji_id FROM playlists WHERE id = 20").first<{ icon_custom_emoji_id: string | null }>();
    expect(driftRow?.icon_custom_emoji_id).toBe("5399001");

    // 3. /playlists detail and Soft Rebuild confirmation now display actual 🎧 glyph
    calls.length = 0;
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 703,
        callback_query: {
          id: "cb_pl_detail_glyph",
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          message: { message_id: 8002, date: now, chat: { id: Number(env.OWNER_ID), type: "private" } },
          data: "pl:v:20:1",
        },
      }),
    });
    const detailGlyph = calls.find((c) => c.url.endsWith("/editMessageText"));
    expect(detailGlyph?.body).toContain("🎧 Saved");

    // 4. Transient 429 on createForumTopic is rethrown for workflow retry instead of dropping icon_custom_emoji_id
    const fakeStep = {
      async do<T>(_name: string, a: unknown, b?: unknown): Promise<T> {
        const fn = (typeof a === "function" ? a : b) as () => Promise<T>;
        return fn();
      },
      async sleep(): Promise<void> {
        return;
      },
    };
    await expect(
      runSoftRebuildWorkflow(
        env,
        { jobId: 99, playlistSlug: "drift.csv", displayName: "Drift", ingestMsgId: null },
        fakeStep
      )
    ).rejects.toThrow();

    // Next attempt succeeds and preserves icon_custom_emoji_id 5399001
    calls.length = 0;
    const res = await runSoftRebuildWorkflow(
      env,
      { jobId: 99, playlistSlug: "drift.csv", displayName: "Drift", ingestMsgId: null },
      fakeStep
    );
    expect(res.status).toBe("done");
    expect(
      calls.some((c) => c.url.endsWith("/createForumTopic") && c.body.includes('"icon_custom_emoji_id":"5399001"'))
    ).toBe(true);
    driftRow = await env.DB.prepare("SELECT icon_custom_emoji_id FROM playlists WHERE id = 20").first<{ icon_custom_emoji_id: string | null }>();
    expect(driftRow?.icon_custom_emoji_id).toBe("5399001");
  });

  it("offers In-Place vs Rotate Topic on <47h playlists, enforces opt-in rotate, and supports #backend rotation", async () => {
    await ensureSchemaReady(env.DB);
    const now = Math.floor(Date.now() / 1000);
    await env.DB.batch([
      env.DB.prepare("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('frontend_chat_id', '-100111', ?)").bind(now),
      env.DB.prepare("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('backend_chat_id', '-100222', ?)").bind(now),
      env.DB.prepare("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('topic_backend', '701', ?)").bind(now),
      env.DB.prepare("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('topic_ingest', '702', ?)").bind(now),
      env.DB.prepare("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('topic_ops_logs', '703', ?)").bind(now),
      env.DB.prepare("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('topic_dead_letter', '704', ?)").bind(now),
      env.DB.prepare(
        "INSERT INTO playlists (id, slug, display_name, icon_custom_emoji_id, frontend_thread_id, header_msg_id, status, track_count, total_size_bytes, last_synced_at) VALUES (30, 'fresh.csv', 'Fresh Mix', '5399001', 610, 611, 'active', 2, 2000, ?)"
      ).bind(now - 600),
      env.DB.prepare(
        "INSERT INTO tracks (spotify_uri, title, artists, duration_ms, backend_file_id, backend_msg_id, file_size_bytes, match_source, updated_at) VALUES ('spotify:track:f1', 'Track One', 'Artist A', 180000, 'file_f1', 9001, 1000, 'ytm', ?)"
      ).bind(now - 600),
      env.DB.prepare(
        "INSERT INTO tracks (spotify_uri, title, artists, duration_ms, backend_file_id, backend_msg_id, file_size_bytes, match_source, updated_at) VALUES ('spotify:track:f2', 'Track Two', 'Artist B', 190000, 'file_f2', 9002, 1000, 'ytm', ?)"
      ).bind(now - 600),
      env.DB.prepare(
        "INSERT INTO playlist_tracks (playlist_slug, position, spotify_uri, frontend_msg_id, bundle_index, posted_at) VALUES ('fresh.csv', 0, 'spotify:track:f1', 620, 0, ?)"
      ).bind(now - 3600),
      env.DB.prepare(
        "INSERT INTO playlist_tracks (playlist_slug, position, spotify_uri, frontend_msg_id, bundle_index, posted_at) VALUES ('fresh.csv', 1, 'spotify:track:f2', 621, 0, ?)"
      ).bind(now - 1800),
      env.DB.prepare(
        "INSERT INTO jobs (id, type, status, ingest_msg_id, payload_json, created_at, updated_at) VALUES (120, 'soft_rebuild', 'running', NULL, ?, ?, ?)"
      ).bind(JSON.stringify({ playlist_slug: "fresh.csv", rotation_mode: "rotate" }), now, now),
    ]);

    const calls: { url: string; body: string }[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const body = typeof init?.body === "string" ? init.body : "";
      calls.push({ url, body });
      if (url.endsWith("/getForumTopicIconStickers")) {
        return new Response(
          JSON.stringify({
            ok: true,
            result: [{ file_id: "s1", file_unique_id: "u1", type: "custom_emoji", width: 512, height: 512, is_animated: false, is_video: false, emoji: "🎧", custom_emoji_id: "5399001" }],
          }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      if (url.endsWith("/createForumTopic")) {
        return new Response(
          JSON.stringify({ ok: true, result: { message_thread_id: 960, name: "Fresh Mix" } }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      if (url.endsWith("/sendMediaGroup")) {
        return new Response(
          JSON.stringify({ ok: true, result: [{ message_id: 810 }, { message_id: 811 }] }),
          { status: 200, headers: { "content-type": "application/json" } }
        );
      }
      return new Response(JSON.stringify({ ok: true, result: { message_id: 7788 } }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    });

    // 1. Soft Rebuild & Hard Rebuild prompts show two buttons (In-Place vs Rotate to New Topic) when <47h
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 801,
        callback_query: {
          id: "cb_sr_two_btns",
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          message: { message_id: 8101, date: now, chat: { id: Number(env.OWNER_ID), type: "private" } },
          data: "pl:sr:30:1",
        },
      }),
    });
    const srPrompt = calls.find((c) => c.url.endsWith("/editMessageText"));
    const srRows = (JSON.parse(srPrompt!.body) as { reply_markup: { inline_keyboard: { text: string; callback_data: string }[][] } }).reply_markup.inline_keyboard;
    expect(srRows[0]).toEqual([{ text: "Soft Rebuild In-Place", callback_data: "pl:src:30:1:ip" }]);
    expect(srRows[1]).toEqual([{ text: "Rotate to New Topic", callback_data: "pl:src:30:1:rot" }]);

    calls.length = 0;
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 802,
        callback_query: {
          id: "cb_hr_two_btns",
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          message: { message_id: 8102, date: now, chat: { id: Number(env.OWNER_ID), type: "private" } },
          data: "pl:hr:30:1",
        },
      }),
    });
    const hrPrompt = calls.find((c) => c.url.endsWith("/editMessageText"));
    const hrRows = (JSON.parse(hrPrompt!.body) as { reply_markup: { inline_keyboard: { text: string; callback_data: string }[][] } }).reply_markup.inline_keyboard;
    expect(hrRows[0]).toEqual([{ text: "Hard Rebuild In-Place", callback_data: "pl:hrc:30:1:ip" }]);
    expect(hrRows[1]).toEqual([{ text: "Rotate to New Topic", callback_data: "pl:hrc:30:1:rot" }]);

    // 2. SoftRebuildWorkflow with mode: "rotate" on <47h tracks bypasses deleteMessages and rotates topics
    calls.length = 0;
    const fakeStep = {
      async do<T>(_name: string, a: unknown, b?: unknown): Promise<T> {
        const fn = (typeof a === "function" ? a : b) as () => Promise<T>;
        return fn();
      },
      async sleep(): Promise<void> {
        return;
      },
    };
    const wfRes = await runSoftRebuildWorkflow(
      env,
      { jobId: 120, playlistSlug: "fresh.csv", displayName: "Fresh Mix", ingestMsgId: null, mode: "rotate" },
      fakeStep
    );
    expect(wfRes.status).toBe("done");
    expect(calls.some((c) => c.url.endsWith("/deleteMessages"))).toBe(false);
    expect(
      calls.some((c) => c.url.endsWith("/createForumTopic") && c.body.includes('"icon_custom_emoji_id":"5399001"'))
    ).toBe(true);
    expect(calls.some((c) => c.url.endsWith("/deleteForumTopic") && c.body.includes('"message_thread_id":610'))).toBe(true);

    // 3. Confirming In-Place Hard Rebuild queues job with rotation_mode: "inplace"
    calls.length = 0;
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 803,
        callback_query: {
          id: "cb_hr_inplace_confirm",
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          message: { message_id: 8103, date: now, chat: { id: Number(env.OWNER_ID), type: "private" } },
          data: "pl:hrc:30:1:ip",
        },
      }),
    });
    const queuedHr = await env.DB.prepare(
      "SELECT id, payload_json FROM jobs WHERE type = 'hard_rebuild' ORDER BY id DESC LIMIT 1"
    ).first<{ id: number; payload_json: string }>();
    expect(queuedHr).toBeTruthy();
    expect(JSON.parse(queuedHr!.payload_json).rotation_mode).toBe("inplace");

    // 4. Signed node API: job/complete with stale_backend_48h_count + updating_header phase renders In-Place checklist & Rotate #backend button
    const { keyId, pubB64, privateKey } = await createEd25519Identity();
    await env.DB.batch([
      env.DB.prepare("INSERT INTO node_keys (key_id, public_key_b64, label, created_at) VALUES (?, ?, 'rot', ?)").bind(
        keyId,
        pubB64,
        now
      ),
      env.DB.prepare(
        "INSERT INTO node_sessions (session_id, key_id, hostname, ip_address, mode, status, expires_at, created_at) VALUES ('ses_rot', ?, 'rot', '1.2.3.4', 'drain', 'approved', ?, ?)"
      ).bind(keyId, now + 3600, now),
    ]);
    const pollH = await signHeaders(keyId, privateKey, "GET", "/api/node/session/poll?session_id=ses_rot");
    const pollRes = await exports.default.fetch("https://example.com/api/node/session/poll?session_id=ses_rot", {
      headers: pollH,
    });
    const { session_jwt } = (await pollRes.json()) as { session_jwt: string };

    await env.DB.prepare(
      "UPDATE jobs SET status = 'running', ingest_msg_id = 8801, progress_json = ? WHERE id = ?"
    )
      .bind(JSON.stringify({ phase: "updating_header", stage: "Updating header" }), queuedHr!.id)
      .run();

    calls.length = 0;
    const compBody = JSON.stringify({
      job_id: queuedHr!.id,
      status: "done",
      elapsed_label: "12s",
      summary: { cached: 0, uploaded: 2, removed: 2, failed: 0 },
      stale_backend_48h_count: 3,
    });
    const compH = await signHeaders(keyId, privateKey, "POST", "/api/node/job/complete", compBody);
    const compRes = await exports.default.fetch("https://example.com/api/node/job/complete", {
      method: "POST",
      headers: { ...compH, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
      body: compBody,
    });
    expect(compRes.status).toBe(200);
    const compCard = calls.find((c) => c.url.endsWith("/editMessageText") && c.body.includes("Hard Rebuild"));
    expect(compCard?.body).toContain("Clearing Existing Messages");
    expect(compCard?.body).toContain("3 superseded files");
    expect(compCard?.body).toContain("cfg:rbe:card");

    // 5. cfg:rbec:cfg queues rotate_backend and /api/node/backend/tracks + /api/node/backend/topic work
    calls.length = 0;
    await exports.default.fetch("https://example.com/telegram/webhook", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Telegram-Bot-Api-Secret-Token": env.TG_WEBHOOK_SECRET,
      },
      body: JSON.stringify({
        update_id: 804,
        callback_query: {
          id: "cb_rbe_queue",
          from: { id: Number(env.OWNER_ID), is_bot: false, first_name: "Owner" },
          message: { message_id: 8104, date: now, chat: { id: Number(env.OWNER_ID), type: "private" } },
          data: "cfg:rbec:cfg",
        },
      }),
    });
    const rotJob = await env.DB.prepare(
      "SELECT id, type, payload_json FROM jobs WHERE type = 'rotate_backend' ORDER BY id DESC LIMIT 1"
    ).first<{ id: number; type: string; payload_json: string }>();
    expect(rotJob?.type).toBe("rotate_backend");
    expect(JSON.parse(rotJob!.payload_json).old_topic_backend).toBe(701);

    const p1Body = JSON.stringify({ limit: 1 });
    const p1H = await signHeaders(keyId, privateKey, "POST", "/api/node/backend/tracks", p1Body);
    const p1Res = await exports.default.fetch("https://example.com/api/node/backend/tracks", {
      method: "POST",
      headers: { ...p1H, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
      body: p1Body,
    });
    expect(p1Res.status).toBe(200);
    const p1Json = (await p1Res.json()) as {
      tracks: { spotify_uri: string; playlist_name: string | null }[];
      total?: number;
      has_more: boolean;
      next_cursor: string | null;
    };
    expect(p1Json.total).toBe(2);
    expect(p1Json.tracks.length).toBe(1);
    expect(p1Json.has_more).toBe(true);
    expect(p1Json.tracks[0]?.playlist_name).toBe("Fresh Mix");

    const p2Body = JSON.stringify({ cursor_uri: p1Json.next_cursor, limit: 10 });
    const p2H = await signHeaders(keyId, privateKey, "POST", "/api/node/backend/tracks", p2Body);
    const p2Res = await exports.default.fetch("https://example.com/api/node/backend/tracks", {
      method: "POST",
      headers: { ...p2H, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
      body: p2Body,
    });
    const p2Json = (await p2Res.json()) as { tracks: { spotify_uri: string }[]; has_more: boolean };
    expect(p2Json.tracks.length).toBe(1);
    expect(p2Json.has_more).toBe(false);

    const topicBody = JSON.stringify({ topic_backend: 799 });
    const topicH = await signHeaders(keyId, privateKey, "POST", "/api/node/backend/topic", topicBody);
    const topicRes = await exports.default.fetch("https://example.com/api/node/backend/topic", {
      method: "POST",
      headers: { ...topicH, Authorization: `Bearer ${session_jwt}`, "Content-Type": "application/json" },
      body: topicBody,
    });
    expect(topicRes.status).toBe(200);
    const updatedTopic = await env.DB.prepare("SELECT value FROM settings WHERE key = 'topic_backend'").first<{
      value: string;
    }>();
    expect(updatedTopic?.value).toBe("799");
  });
});



