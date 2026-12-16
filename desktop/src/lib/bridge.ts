import type {
  BootstrapPayload,
  HandshakeInfo,
  LibraryPayload,
  LiveSnapshot,
  MirrorStatusRow,
  NodeConfig,
  NodeLifecycleState,
  RunEvent,
  SessionSummary,
  SourcesPayload,
  TidalDeviceAuthStart,
  UpdateCheckResult,
  UpdateInstallResult,
  VaultTrackRow,
} from "../types/node";

export type BridgeEventMap = {
  state: { state: NodeLifecycleState; detail?: string };
  handshake: HandshakeInfo | { cancelled?: boolean; approved?: boolean };
  snapshot: LiveSnapshot;
  event: RunEvent;
  summary: SessionSummary;
  error: { message: string };
};

type EventListener = <K extends keyof BridgeEventMap>(
  type: K,
  payload: BridgeEventMap[K]
) => void;

interface SidecarConn {
  url: string;
  token: string;
  platform?: "desktop" | "android" | "ios";
}

const REMOTE_NODE_STORAGE_KEY = "melora_v3_remote_node";

function isTauriRuntime(): boolean {
  return typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;
}

function nowTimeLabel(): string {
  const d = new Date();
  return d.toTimeString().slice(0, 8);
}

// ── Interactive Browser Preview Engine (used when running Vite preview outside Tauri) ──

const PREVIEW_STORAGE_KEY = "melora_v3_preview_state";

const SAMPLE_MIRRORS: MirrorStatusRow[] = [
  {
    id: "hifi-tidal-1",
    name: "Hi-Fi Tidal Relay A",
    provider: "tidal",
    host: "triton.squid.wtf",
    status: "ready",
    latency_ms: 48,
    cooldown_sec: 0,
    last_checked_at: Math.floor(Date.now() / 1000) - 90,
    last_error: "",
  },
  {
    id: "hifi-tidal-2",
    name: "Hi-Fi Tidal Relay B",
    provider: "tidal",
    host: "wolf.qqdl.site",
    status: "ready",
    latency_ms: 72,
    cooldown_sec: 0,
    last_checked_at: Math.floor(Date.now() / 1000) - 90,
    last_error: "",
  },
  {
    id: "hifi-tidal-3",
    name: "Hi-Fi Tidal Relay C",
    provider: "tidal",
    host: "tidal-api.binimum.org",
    status: "ready",
    latency_ms: 94,
    cooldown_sec: 0,
    last_checked_at: Math.floor(Date.now() / 1000) - 90,
    last_error: "",
  },
  {
    id: "dab-qobuz-1",
    name: "Qobuz Lossless Relay A",
    provider: "qobuz",
    host: "dab.yeet.su",
    status: "ready",
    latency_ms: 61,
    cooldown_sec: 0,
    last_checked_at: Math.floor(Date.now() / 1000) - 90,
    last_error: "",
  },
  {
    id: "qobuz-relay-2",
    name: "Qobuz Lossless Relay B",
    provider: "qobuz",
    host: "eu.qobuz.squid.wtf",
    status: "cooldown",
    latency_ms: 215,
    cooldown_sec: 120,
    last_checked_at: Math.floor(Date.now() / 1000) - 30,
    last_error: "HTTP 429 rate limited",
  },
];

const SAMPLE_TRACKS: VaultTrackRow[] = [
  {
    spotify_uri: "spotify:track:4cOdK2wGLETKBW3PvgPWqT",
    title: "Nude",
    artist: "Radiohead",
    album: "In Rainbows",
    isrc: "GBBKS0700014",
    file_path: "In Rainbows/Radiohead - Nude.flac",
    format: "flac",
    codec: "FLAC",
    bits_per_sample: 16,
    sample_rate: 44100,
    file_size: 26_480_120,
    source_provider: "Hi-Fi Tidal Relay A",
    playlist_name: "Late Night Listening",
    updated_at: Math.floor(Date.now() / 1000) - 3600,
  },
  {
    spotify_uri: "spotify:track:2tpWsVSb9UEmDRxAl1zhX1",
    title: "Weird Fishes / Arpeggi",
    artist: "Radiohead",
    album: "In Rainbows",
    isrc: "GBBKS0700015",
    file_path: "In Rainbows/Radiohead - Weird Fishes.flac",
    format: "flac",
    codec: "FLAC",
    bits_per_sample: 16,
    sample_rate: 44100,
    file_size: 34_190_440,
    source_provider: "Hi-Fi Tidal Relay A",
    playlist_name: "Late Night Listening",
    updated_at: Math.floor(Date.now() / 1000) - 3500,
  },
  {
    spotify_uri: "spotify:track:5CQ30WqJwcep0pYcV4AMNc",
    title: "Midnight City",
    artist: "M83",
    album: "Hurry Up, We're Dreaming",
    isrc: "FR9W11103667",
    file_path: "Midnight Synth/M83 - Midnight City.flac",
    format: "flac",
    codec: "FLAC",
    bits_per_sample: 24,
    sample_rate: 48000,
    file_size: 48_920_310,
    source_provider: "Qobuz Lossless Relay A",
    playlist_name: "Midnight Synth",
    updated_at: Math.floor(Date.now() / 1000) - 7200,
  },
  {
    spotify_uri: "spotify:track:3n3Ppam7vgaVa1iaRUc9Lp",
    title: "Teardrop",
    artist: "Massive Attack",
    album: "Mezzanine",
    isrc: "GBAAA9800044",
    file_path: "Late Night Listening/Massive Attack - Teardrop.flac",
    format: "flac",
    codec: "FLAC",
    bits_per_sample: 16,
    sample_rate: 44100,
    file_size: 32_810_600,
    source_provider: "Hi-Fi Tidal Relay B",
    playlist_name: "Late Night Listening",
    updated_at: Math.floor(Date.now() / 1000) - 9600,
  },
  {
    spotify_uri: "spotify:track:0VjIjW4GlUZAMYd2vXMi3b",
    title: "Breathe (In the Air)",
    artist: "Pink Floyd",
    album: "The Dark Side of the Moon",
    isrc: "GBN9Y1100077",
    file_path: "Reference Masters/Pink Floyd - Breathe.flac",
    format: "flac",
    codec: "FLAC",
    bits_per_sample: 24,
    sample_rate: 96000,
    file_size: 61_400_900,
    source_provider: "Qobuz Lossless Relay A",
    playlist_name: "Reference Masters",
    updated_at: Math.floor(Date.now() / 1000) - 18200,
  },
  {
    spotify_uri: "spotify:track:7ytR5pFWmSjzHJIeQkgog4",
    title: "Everything In Its Right Place",
    artist: "Radiohead",
    album: "Kid A",
    isrc: "GBAYE0000908",
    file_path: "Late Night Listening/Radiohead - Everything In Its Right Place.flac",
    format: "flac",
    codec: "FLAC",
    bits_per_sample: 16,
    sample_rate: 44100,
    file_size: 28_950_200,
    source_provider: "Hi-Fi Tidal Relay A",
    playlist_name: "Late Night Listening",
    updated_at: Math.floor(Date.now() / 1000) - 21000,
  },
  {
    spotify_uri: "spotify:track:6habFhsOp2NvshLv26DqMb",
    title: "Solaris (Live Session)",
    artist: "Rival Consoles",
    album: "Overflow Sessions",
    isrc: "GBE8S2100192",
    file_path: "Electronic Archive/Rival Consoles - Solaris.m4a",
    format: "m4a",
    codec: "AAC",
    bits_per_sample: 16,
    sample_rate: 44100,
    file_size: 9_180_420,
    source_provider: "YouTube Music",
    playlist_name: "Electronic Archive",
    updated_at: Math.floor(Date.now() / 1000) - 34000,
  },
];

const DEMO_QUEUE_TRACKS = [
  {
    label: "Daft Punk — Touch (feat. Paul Williams)",
    provider: "Hi-Fi Tidal Relay A",
    spec: "FLAC 16-bit · 44.1 kHz -> ALAC 16-bit",
    size: "41.8 MB",
    bytes: 43_830_000,
    lossless: true,
  },
  {
    label: "Bonobo — Kiara",
    provider: "Qobuz Lossless Relay A",
    spec: "FLAC 24-bit · 48 kHz -> ALAC 16-bit",
    size: "29.4 MB",
    bytes: 30_828_000,
    lossless: true,
  },
  {
    label: "Four Tet — Two Thousand and Seventeen",
    provider: "Hi-Fi Tidal Relay B",
    spec: "FLAC 16-bit · 44.1 kHz -> ALAC 16-bit",
    size: "24.6 MB",
    bytes: 25_794_000,
    lossless: true,
  },
  {
    label: "Rival Consoles — Recovery (Live Cut)",
    provider: "YouTube Music",
    spec: "AAC 256k · 44.1 kHz",
    size: "8.9 MB",
    bytes: 9_332_000,
    lossless: false,
  },
];

function createDefaultPreviewConfig(): NodeConfig {
  return {
    schema_version: 3,
    worker_url: "https://melora-worker.example.workers.dev",
    key_id: "ed25519_a4c8f10e",
    device_name: "studio-workstation",
    vault_dir: "~/.melora/v3/vault",
    mirror_playlists: true,
    write_m3u8: false,
    lossless_enabled: true,
    mirror_manifest_url: "",
    source_priority: ["accounts", "mirrors", "ytm"],
    auto_upgrade_lossless: true,
    prefetch_depth: 2,
    enable_musicbrainz: false,
    cookies_browser: null,
    cookies_file: null,
    theme: "system",
    minimize_to_tray: true,
    github_repo: "Naachhoooooo/melora",
    auto_check_updates: true,
  };
}

function createEmptySnapshot(): LiveSnapshot {
  return {
    frontend_title: "Melora Library",
    backend_title: "Melora Index",
    job_id: null,
    job_type: "",
    playlist_name: "",
    playlist_idx: 0,
    playlist_total: 0,
    queued_playlists: 0,
    stage: "Idle",
    track_label: "",
    track_size_label: "",
    track_cover_url: "",
    source_provider: "",
    audio_spec: "",
    file_phase: "-",
    file_done_bytes: 0,
    file_total_bytes: 0,
    file_speed_label: "-",
    file_eta_label: "-",
    eta_label: "-",
    done: 0,
    total: 0,
    cached: 12,
    uploaded: 0,
    lossless_count: 0,
    fallback_count: 0,
    removed: 0,
    failed: 0,
    frontend_rpm: 0,
    backend_rpm: 0,
    last_hb_age: 0,
    paused: false,
    pause_reason: "",
    watch_mode: true,
    completed_jobs: [],
  };
}

class LocalPreviewDriver {
  paired = true;
  config: NodeConfig | null = createDefaultPreviewConfig();
  publicKey = "m9K4pL2xR7vN8qW1zT5yB3cH6jF0dE2aS4uG8wP1nQ0=";
  state: NodeLifecycleState = "idle";
  handshake: HandshakeInfo | null = null;
  snapshot: LiveSnapshot = createEmptySnapshot();
  events: RunEvent[] = [
    {
      timestamp: nowTimeLabel(),
      kind: "INFO",
      message: "Local FLAC vault indexed (7 tracks · 6 FLAC · 1 M4A)",
    },
    {
      timestamp: nowTimeLabel(),
      kind: "OK",
      message: "Hybrid Lossless Engine ready · 4 of 5 relays healthy",
    },
  ];
  lastSummary: SessionSummary | null = null;
  mirrors: MirrorStatusRow[] = SAMPLE_MIRRORS.map((m) => ({ ...m }));
  tracks: VaultTrackRow[] = SAMPLE_TRACKS.map((t) => ({ ...t }));
  accounts = {
    tidal: { connected: false, label: "", quality: "", connected_at: 0 },
    qobuz: { connected: false, label: "", quality: "", connected_at: 0 },
    deezer: { connected: false, label: "", quality: "", connected_at: 0 },
  };
  private listeners = new Set<EventListener>();
  private timers: number[] = [];
  private tidalPollCount = 0;

  constructor() {
    try {
      const saved = sessionStorage.getItem(PREVIEW_STORAGE_KEY);
      if (saved) {
        const parsed = JSON.parse(saved);
        if (typeof parsed.paired === "boolean") this.paired = parsed.paired;
        if (parsed.config) this.config = parsed.config;
        if (parsed.accounts) this.accounts = parsed.accounts;
      }
    } catch {
      // Ignore storage errors
    }
  }

  private persist() {
    try {
      sessionStorage.setItem(
        PREVIEW_STORAGE_KEY,
        JSON.stringify({
          paired: this.paired,
          config: this.config,
          accounts: this.accounts,
        })
      );
    } catch {
      // Ignore storage errors
    }
  }

  private emit<K extends keyof BridgeEventMap>(type: K, payload: BridgeEventMap[K]) {
    for (const fn of this.listeners) {
      fn(type, payload);
    }
  }

  private pushEvent(kind: RunEvent["kind"], message: string) {
    const ev: RunEvent = { timestamp: nowTimeLabel(), kind, message };
    this.events = [...this.events.slice(-249), ev];
    this.emit("event", ev);
  }

  private clearTimers() {
    for (const id of this.timers) {
      window.clearTimeout(id);
      window.clearInterval(id);
    }
    this.timers = [];
  }

  subscribe(fn: EventListener): () => void {
    this.listeners.add(fn);
    return () => {
      this.listeners.delete(fn);
    };
  }

  vaultStats() {
    let flac = 0;
    let m4a = 0;
    let bytes = 0;
    for (const t of this.tracks) {
      if (t.format === "flac") flac += 1;
      else m4a += 1;
      bytes += t.file_size;
    }
    return {
      total_tracks: this.tracks.length,
      flac_tracks: flac,
      m4a_tracks: m4a,
      total_bytes: bytes,
    };
  }

  sourcesPayload(): SourcesPayload {
    return {
      lossless_enabled: this.config?.lossless_enabled ?? true,
      source_priority: this.config?.source_priority ?? ["accounts", "mirrors", "ytm"],
      mirror_manifest_url: this.config?.mirror_manifest_url ?? "",
      mirrors: this.mirrors.map((m) => ({ ...m })),
      accounts: {
        tidal: { ...this.accounts.tidal },
        qobuz: { ...this.accounts.qobuz },
        deezer: { ...this.accounts.deezer },
      },
    };
  }

  bootstrap(): BootstrapPayload {
    return {
      version: "3.0.0",
      paired: this.paired,
      config: this.config ? { ...this.config } : null,
      public_key: this.publicKey,
      registration_string: this.config
        ? `${this.config.key_id} ${this.publicKey} ${this.config.device_name}`
        : "",
      state: this.state,
      handshake: this.handshake ? { ...this.handshake } : null,
      snapshot: { ...this.snapshot },
      events: [...this.events],
      last_summary: this.lastSummary,
      vault_stats: this.vaultStats(),
      sources: this.sourcesPayload(),
      runtime: {
        hostname: "studio-workstation",
        js_runtimes: ["node"],
      },
    };
  }

  async pairHealth(workerUrl: string): Promise<{ ok: boolean; message: string }> {
    await new Promise((r) => window.setTimeout(r, 260));
    try {
      const parsed = new URL(workerUrl.trim());
      if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
        return { ok: false, message: "Worker URL must start with https:// or http://" };
      }
      return { ok: true, message: `Healthy (melora-worker · ${parsed.host})` };
    } catch {
      return { ok: false, message: "Enter a valid Cloudflare Worker URL" };
    }
  }

  async pairInit(workerUrl: string, deviceName: string) {
    await new Promise((r) => window.setTimeout(r, 280));
    const cleanUrl = workerUrl.trim().replace(/\/+$/, "");
    const cleanName = deviceName.trim() || "studio-workstation";
    const hex = Array.from(crypto.getRandomValues(new Uint8Array(4)))
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("");
    const keyId = `ed25519_${hex}`;
    this.config = {
      ...createDefaultPreviewConfig(),
      worker_url: cleanUrl,
      key_id: keyId,
      device_name: cleanName,
    };
    this.paired = true;
    this.persist();
    return {
      key_id: keyId,
      public_key: this.publicKey,
      registration_string: `${keyId} ${this.publicKey} ${cleanName}`,
      config: { ...this.config },
    };
  }

  async resetPairing() {
    await this.disconnect();
    this.paired = false;
    this.config = null;
    this.persist();
    return { paired: false };
  }

  async connect(watchMode: boolean) {
    if (this.state !== "idle") return { state: this.state };
    this.clearTimers();
    this.lastSummary = null;
    this.state = "handshake";
    const sid = `sess_${Math.random().toString(16).slice(2, 10)}`;
    this.handshake = {
      session_id: sid,
      remaining_sec: 300,
      expires_at: Math.floor(Date.now() / 1000) + 300,
    };
    this.snapshot = {
      ...createEmptySnapshot(),
      watch_mode: watchMode,
      stage: "Awaiting Telegram DM approval",
    };
    this.emit("state", { state: "handshake" });
    this.emit("handshake", this.handshake);
    this.emit("snapshot", { ...this.snapshot });
    this.pushEvent("INFO", `Session ${sid} requested · tap Approve in Telegram DM`);

    // Countdown tick while handshake is open
    const cd = window.setInterval(() => {
      if (!this.handshake || this.state !== "handshake") return;
      this.handshake = {
        ...this.handshake,
        remaining_sec: Math.max(0, this.handshake.remaining_sec - 1),
      };
      this.emit("handshake", this.handshake);
    }, 1000);
    this.timers.push(cd);

    // Approve automatically after 2.2s in preview so users can see the live Sync pipeline
    const approveTimer = window.setTimeout(() => {
      if (this.state !== "handshake") return;
      this.clearTimers();
      this.handshake = null;
      this.state = "connected";
      this.emit("handshake", { approved: true });
      this.emit("state", { state: "connected" });
      this.pushEvent("OK", "Session approved · RAM vault unlocked");
      this.startSyncSimulation();
    }, 2200);
    this.timers.push(approveTimer);

    return { state: this.state };
  }

  private startSyncSimulation() {
    let idx = 0;
    let progress = 0;
    const totalTracks = DEMO_QUEUE_TRACKS.length;

    this.snapshot = {
      ...this.snapshot,
      job_id: 42,
      job_type: "sync",
      playlist_name: "Late Night Listening",
      playlist_idx: 1,
      playlist_total: 2,
      queued_playlists: 1,
      total: totalTracks,
      done: 0,
      cached: 12,
      uploaded: 0,
      lossless_count: 0,
      fallback_count: 0,
      failed: 0,
      frontend_rpm: 4,
      backend_rpm: 6,
      last_hb_age: 2,
    };

    const tick = window.setInterval(() => {
      if (this.state !== "connected") {
        this.clearTimers();
        return;
      }
      if (this.snapshot.paused) {
        this.snapshot = {
          ...this.snapshot,
          stage: "Paused",
          last_hb_age: (this.snapshot.last_hb_age + 1) % 20,
        };
        this.emit("snapshot", { ...this.snapshot });
        return;
      }

      if (idx >= totalTracks) {
        this.clearTimers();
        const completedLine = `Sync           12 cached · ${this.snapshot.uploaded} uploaded · 0 removed · 0 failed`;
        this.snapshot = {
          ...this.snapshot,
          job_id: null,
          stage: this.snapshot.watch_mode ? "Watching for jobs" : "Idle",
          track_label: "",
          source_provider: "",
          audio_spec: "",
          file_phase: "-",
          file_done_bytes: 0,
          file_total_bytes: 0,
          file_speed_label: "-",
          file_eta_label: "-",
          completed_jobs: [...this.snapshot.completed_jobs, completedLine],
        };
        this.emit("snapshot", { ...this.snapshot });
        this.pushEvent(
          "OK",
          `Sync complete · ${this.snapshot.lossless_count} FLAC masters archived · ${this.snapshot.uploaded} tracks synced to Telegram`
        );
        if (!this.snapshot.watch_mode) {
          void this.disconnect();
        }
        return;
      }

      const current = DEMO_QUEUE_TRACKS[idx];
      progress += 22;

      if (progress <= 65) {
        this.snapshot = {
          ...this.snapshot,
          stage: current.lossless
            ? "Downloading verified FLAC master"
            : "Downloading fallback audio",
          track_label: current.label,
          track_size_label: current.size,
          source_provider: current.provider,
          audio_spec: current.spec,
          file_phase: "DL",
          file_done_bytes: Math.min(
            current.bytes,
            Math.round((current.bytes * progress) / 65)
          ),
          file_total_bytes: current.bytes,
          file_speed_label: current.lossless ? "7.4 MB/s" : "3.1 MB/s",
          file_eta_label: progress < 40 ? "00:03" : "00:01",
          last_hb_age: (this.snapshot.last_hb_age + 1) % 20,
        };
      } else if (progress <= 88) {
        this.snapshot = {
          ...this.snapshot,
          stage: current.lossless
            ? "Archiving FLAC & encoding 16-bit ALAC"
            : "Tagging M4A & uploading to Telegram",
          file_phase: "PREP",
          file_done_bytes: Math.round(current.bytes * 0.85),
          file_total_bytes: current.bytes,
          file_speed_label: "-",
          file_eta_label: "00:01",
        };
      } else {
        this.snapshot = {
          ...this.snapshot,
          stage: "Uploading 16-bit ALAC to Telegram #backend",
          file_phase: "UP",
          file_done_bytes: current.bytes,
          file_total_bytes: current.bytes,
          file_speed_label: "5.2 MB/s",
          file_eta_label: "00:00",
          done: idx + 1,
          uploaded: this.snapshot.uploaded + 1,
          lossless_count: this.snapshot.lossless_count + (current.lossless ? 1 : 0),
          fallback_count: this.snapshot.fallback_count + (current.lossless ? 0 : 1),
          frontend_rpm: Math.min(18, this.snapshot.frontend_rpm + 2),
          backend_rpm: Math.min(17, this.snapshot.backend_rpm + 2),
        };
        this.pushEvent(
          "OK",
          current.lossless
            ? `Lossless FLAC -> ALAC · ${current.label} (${current.provider})`
            : `Fallback AAC · ${current.label} (YouTube Music)`
        );
        idx += 1;
        progress = 0;
      }

      this.emit("snapshot", { ...this.snapshot });
    }, 650);

    this.timers.push(tick);
  }

  async disconnect() {
    this.clearTimers();
    this.handshake = null;
    this.state = "idle";
    this.snapshot = {
      ...this.snapshot,
      job_id: null,
      stage: "Idle",
      paused: false,
      file_phase: "-",
    };
    this.lastSummary = {
      completed_jobs: [...this.snapshot.completed_jobs],
      elapsed_sec: 14,
      freed_bytes: 0,
      ended_at: Math.floor(Date.now() / 1000),
    };
    this.emit("summary", this.lastSummary);
    this.emit("state", { state: "idle" });
    this.emit("snapshot", { ...this.snapshot });
    this.pushEvent("INFO", "Session closed · RAM secrets zeroed · Staging purged");
    return { state: "idle" as const };
  }

  togglePause() {
    this.snapshot = { ...this.snapshot, paused: !this.snapshot.paused };
    this.emit("snapshot", { ...this.snapshot });
    this.pushEvent("INFO", this.snapshot.paused ? "Queue paused" : "Queue resumed");
    return { paused: this.snapshot.paused };
  }

  abortJob() {
    this.clearTimers();
    this.snapshot = {
      ...this.snapshot,
      job_id: null,
      stage: this.snapshot.watch_mode ? "Watching for jobs" : "Idle",
      file_phase: "-",
    };
    this.emit("snapshot", { ...this.snapshot });
    this.pushEvent("WARN", "Active job aborted cleanly");
    return { aborted: true };
  }

  toggleWatch() {
    this.snapshot = { ...this.snapshot, watch_mode: !this.snapshot.watch_mode };
    this.emit("snapshot", { ...this.snapshot });
    return { watch_mode: this.snapshot.watch_mode };
  }

  async probeMirrors() {
    await new Promise((r) => window.setTimeout(r, 420));
    const now = Math.floor(Date.now() / 1000);
    this.mirrors = this.mirrors.map((m, i) => ({
      ...m,
      status: i === 4 ? "cooldown" : "ready",
      latency_ms: i === 4 ? 198 : 38 + Math.floor(Math.random() * 65),
      cooldown_sec: i === 4 ? 90 : 0,
      last_checked_at: now,
      last_error: i === 4 ? "HTTP 429 rate limited" : "",
    }));
    return { mirrors: this.mirrors.map((m) => ({ ...m })) };
  }

  async startTidalAuth(): Promise<TidalDeviceAuthStart> {
    this.tidalPollCount = 0;
    return {
      device_code: `dev_${Math.random().toString(16).slice(2, 12)}`,
      user_code: "MELORA-7K4X",
      verification_uri: "https://link.tidal.com/MELORA-7K4X",
      expires_in: 300,
      interval: 2,
    };
  }

  async pollTidalAuth() {
    this.tidalPollCount += 1;
    if (this.tidalPollCount < 2) {
      return { status: "pending", accounts: this.sourcesPayload().accounts };
    }
    this.accounts.tidal = {
      connected: true,
      label: "Tidal HiFi Plus",
      quality: "FLAC 24-bit / 16-bit",
      connected_at: Math.floor(Date.now() / 1000),
    };
    this.persist();
    return {
      status: "connected",
      account_label: "Tidal HiFi Plus",
      accounts: this.sourcesPayload().accounts,
    };
  }

  connectQobuz(authToken: string, appId: string, label: string) {
    if (!authToken.trim() || !appId.trim()) {
      throw new Error("Both Qobuz user auth token and app ID are required.");
    }
    this.accounts.qobuz = {
      connected: true,
      label: label.trim() || "Qobuz Studio",
      quality: "FLAC 24-bit / 16-bit",
      connected_at: Math.floor(Date.now() / 1000),
    };
    this.persist();
    return { status: "connected", accounts: this.sourcesPayload().accounts };
  }

  connectDeezer(arl: string, label: string) {
    if (arl.trim().length < 32) {
      throw new Error("Deezer ARL token must be at least 32 characters.");
    }
    this.accounts.deezer = {
      connected: true,
      label: label.trim() || "Deezer HiFi",
      quality: "FLAC 16-bit / 44.1 kHz",
      connected_at: Math.floor(Date.now() / 1000),
    };
    this.persist();
    return { status: "connected", accounts: this.sourcesPayload().accounts };
  }

  disconnectAccount(provider: "tidal" | "qobuz" | "deezer") {
    this.accounts[provider] = {
      connected: false,
      label: "",
      quality: "",
      connected_at: 0,
    };
    this.persist();
    return { accounts: this.sourcesPayload().accounts };
  }

  getLibrary(search: string, fmt: string): LibraryPayload {
    const q = search.trim().toLowerCase();
    const filtered = this.tracks.filter((t) => {
      if (fmt !== "all" && t.format !== fmt) return false;
      if (!q) return true;
      return (
        t.title.toLowerCase().includes(q) ||
        t.artist.toLowerCase().includes(q) ||
        t.album.toLowerCase().includes(q) ||
        t.isrc.toLowerCase().includes(q)
      );
    });
    return {
      vault_dir: this.config?.vault_dir ?? "~/.melora/v3/vault",
      stats: this.vaultStats(),
      tracks: filtered,
    };
  }

  async rescanLibrary() {
    await new Promise((r) => window.setTimeout(r, 340));
    return {
      scanned: this.tracks.length,
      ...this.getLibrary("", "all"),
    };
  }

  updateSettings(patch: Partial<NodeConfig>) {
    if (!this.config) throw new Error("Node is not paired yet.");
    this.config = { ...this.config, ...patch };
    this.persist();
    return {
      config: { ...this.config },
      sources: this.sourcesPayload(),
    };
  }

  async checkForUpdates(_force = false, repo?: string): Promise<UpdateCheckResult> {
    await new Promise((r) => window.setTimeout(r, 240));
    const targetRepo = (repo || this.config?.github_repo || "Naachhoooooo/melora").trim();
    return {
      ok: true,
      repo: targetRepo,
      current_version: "3.0.0",
      latest_version: "3.0.0",
      tag_name: "v3.0.0",
      update_available: false,
      release_name: "Melora Node v3.0.0",
      release_url: `https://github.com/${targetRepo}/releases/latest`,
      release_notes: "",
      published_at: "",
      checked_at: Math.floor(Date.now() / 1000),
      assets: {
        windows_exe: "",
        linux_appimage: "",
        linux_deb: "",
        android_apk: "",
        sha256_sums: "",
      },
      error: "",
    };
  }
}

// ── Unified NodeBridge (Tauri Native Sidecar OR Interactive Browser Preview) ──

export class NodeBridge {
  private conn: SidecarConn | null = null;
  private preview: LocalPreviewDriver | null = null;
  private sseAbort: AbortController | null = null;
  private listeners = new Set<EventListener>();
  public mode: "sidecar" | "remote" | "preview" | "disconnected" = "preview";
  public platform: "desktop" | "android" | "ios" | "browser" = "browser";

  get remoteUrl(): string {
    return this.conn?.url ?? "";
  }

  getSavedRemoteConn(): SidecarConn | null {
    try {
      const raw = localStorage.getItem(REMOTE_NODE_STORAGE_KEY);
      if (!raw) return null;
      const parsed = JSON.parse(raw) as Partial<SidecarConn>;
      if (typeof parsed.url === "string" && typeof parsed.token === "string" && parsed.url && parsed.token) {
        return { url: parsed.url, token: parsed.token };
      }
      return null;
    } catch {
      return null;
    }
  }

  private saveRemoteConn(conn: SidecarConn | null) {
    try {
      if (!conn) {
        localStorage.removeItem(REMOTE_NODE_STORAGE_KEY);
      } else {
        localStorage.setItem(
          REMOTE_NODE_STORAGE_KEY,
          JSON.stringify({ url: conn.url, token: conn.token })
        );
      }
    } catch {
      // Ignore storage errors
    }
  }

  async init(): Promise<BootstrapPayload | null> {
    if (isTauriRuntime()) {
      try {
        const { invoke } = await import("@tauri-apps/api/core");
        const conn = await invoke<SidecarConn>("get_sidecar_connection");
        this.platform = conn?.platform ?? "desktop";
        if (conn && conn.url && conn.token) {
          this.conn = conn;
          this.mode = "sidecar";
          this.startAuthenticatedSse();
          return this.request<BootstrapPayload>("GET", "/api/bootstrap");
        }
      } catch (err) {
        console.warn("Tauri sidecar IPC unavailable:", err);
      }

      // On Android (or desktop when local sidecar isn't running), attempt saved remote node
      const saved = this.getSavedRemoteConn();
      if (saved) {
        try {
          return await this.connectRemoteNode(saved.url, saved.token);
        } catch {
          // Fall through to manual RemoteConnectView
        }
      }

      this.conn = null;
      this.mode = "disconnected";
      return null;
    }

    this.platform = "browser";
    this.mode = "preview";
    this.preview = new LocalPreviewDriver();
    this.preview.subscribe((type, payload) => {
      for (const fn of this.listeners) fn(type, payload);
    });
    return this.preview.bootstrap();
  }

  async connectRemoteNode(rawUrl: string, rawToken: string): Promise<BootstrapPayload> {
    const cleanUrl = rawUrl.trim().replace(/\/+$/, "");
    const cleanToken = rawToken.trim();

    let parsed: URL;
    try {
      parsed = new URL(cleanUrl);
    } catch {
      throw new Error("Enter a valid Node URL (e.g. http://192.168.1.25:8765)");
    }
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      throw new Error("Node URL must start with http:// or https://");
    }
    if (cleanToken.length < 16) {
      throw new Error("Bearer token must be at least 16 characters.");
    }

    let healthResp: Response;
    try {
      healthResp = await fetch(`${cleanUrl}/api/health`, {
        method: "GET",
        headers: {
          Authorization: `Bearer ${cleanToken}`,
        },
      });
    } catch {
      throw new Error(`Could not reach Melora Node at ${cleanUrl}. Check that the sidecar is running.`);
    }

    if (healthResp.status === 401) {
      throw new Error("Invalid Bearer token. Copy the exact token printed by melora-node sidecar.");
    }
    if (healthResp.status === 403) {
      throw new Error("Node rejected this app origin. Upgrade the remote melora-node to v3.0+.");
    }
    if (!healthResp.ok) {
      throw new Error(`Node health check failed with HTTP ${healthResp.status}.`);
    }

    this.conn = { url: cleanUrl, token: cleanToken, platform: this.platform === "browser" ? undefined : this.platform };
    this.preview = null;
    this.mode = "remote";
    this.saveRemoteConn(this.conn);
    this.startAuthenticatedSse();
    return this.request<BootstrapPayload>("GET", "/api/bootstrap");
  }

  disconnectRemoteNode() {
    if (this.sseAbort) {
      this.sseAbort.abort();
      this.sseAbort = null;
    }
    this.conn = null;
    this.mode = "disconnected";
    this.saveRemoteConn(null);
  }

  subscribe(fn: EventListener): () => void {
    this.listeners.add(fn);
    return () => {
      this.listeners.delete(fn);
    };
  }

  destroy() {
    if (this.sseAbort) {
      this.sseAbort.abort();
      this.sseAbort = null;
    }
    this.listeners.clear();
  }

  private async request<T>(method: string, path: string, body?: unknown): Promise<T> {
    if (!this.conn) throw new Error("Sidecar connection not initialized");
    const headers: Record<string, string> = {
      Authorization: `Bearer ${this.conn.token}`,
    };
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(`${this.conn.url}${path}`, {
      method,
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(typeof data?.error === "string" ? data.error : `HTTP ${resp.status}`);
    }
    return data as T;
  }

  private startAuthenticatedSse() {
    if (!this.conn) return;
    if (this.sseAbort) this.sseAbort.abort();
    const abort = new AbortController();
    this.sseAbort = abort;
    const { url, token } = this.conn;

    const pump = async () => {
      while (!abort.signal.aborted) {
        try {
          const resp = await fetch(`${url}/api/events`, {
            headers: {
              Authorization: `Bearer ${token}`,
              Accept: "text/event-stream",
            },
            signal: abort.signal,
          });
          if (!resp.ok || !resp.body) {
            await new Promise((r) => window.setTimeout(r, 2000));
            continue;
          }
          const reader = resp.body.getReader();
          const decoder = new TextDecoder();
          let buffer = "";
          let currentEvent = "";

          while (!abort.signal.aborted) {
            const { done, value } = await reader.read();
            if (done) break;
            buffer += decoder.decode(value, { stream: true });
            const lines = buffer.split("\n");
            buffer = lines.pop() ?? "";
            for (const rawLine of lines) {
              const line = rawLine.trimEnd();
              if (!line || line.startsWith(":")) continue;
              if (line.startsWith("event:")) {
                currentEvent = line.slice(6).trim();
              } else if (line.startsWith("data:") && currentEvent) {
                try {
                  const parsed = JSON.parse(line.slice(5).trim());
                  for (const fn of this.listeners) {
                    fn(currentEvent as keyof BridgeEventMap, parsed);
                  }
                } catch {
                  // Skip malformed SSE frame
                }
              }
            }
          }
        } catch {
          if (abort.signal.aborted) break;
          await new Promise((r) => window.setTimeout(r, 2000));
        }
      }
    };

    void pump();
  }

  // ── API Methods ────────────────────────────────────────────────────────

  async checkHealth(workerUrl: string): Promise<{ ok: boolean; message: string }> {
    if (this.preview) return this.preview.pairHealth(workerUrl);
    return this.request("POST", "/api/pair/health", { worker_url: workerUrl });
  }

  async pairInit(workerUrl: string, deviceName: string) {
    if (this.preview) return this.preview.pairInit(workerUrl, deviceName);
    return this.request<{
      key_id: string;
      public_key: string;
      registration_string: string;
      config: NodeConfig;
    }>("POST", "/api/pair/init", { worker_url: workerUrl, device_name: deviceName });
  }

  async resetPairing() {
    if (this.preview) return this.preview.resetPairing();
    return this.request<{ paired: boolean }>("POST", "/api/pair/reset", {});
  }

  async connectSession(watchMode: boolean) {
    if (this.preview) return this.preview.connect(watchMode);
    return this.request<{ state: NodeLifecycleState }>("POST", "/api/session/connect", {
      watch_mode: watchMode,
    });
  }

  async disconnectSession() {
    if (this.preview) return this.preview.disconnect();
    return this.request<{ state: NodeLifecycleState }>("POST", "/api/session/disconnect", {});
  }

  async togglePause() {
    if (this.preview) return this.preview.togglePause();
    return this.request<{ paused: boolean }>("POST", "/api/session/pause", {});
  }

  async abortJob() {
    if (this.preview) return this.preview.abortJob();
    return this.request<{ aborted: boolean }>("POST", "/api/session/abort", {});
  }

  async toggleWatch() {
    if (this.preview) return this.preview.toggleWatch();
    return this.request<{ watch_mode: boolean }>("POST", "/api/session/watch", {});
  }

  async probeMirrors(): Promise<{ mirrors: MirrorStatusRow[] }> {
    if (this.preview) return this.preview.probeMirrors();
    return this.request("POST", "/api/sources/probe", {});
  }

  async startTidalAuth(): Promise<TidalDeviceAuthStart> {
    if (this.preview) return this.preview.startTidalAuth();
    return this.request("POST", "/api/sources/accounts/tidal/start", {});
  }

  async pollTidalAuth(deviceCode: string): Promise<{
    status: "pending" | "connected" | "failed";
    account_label?: string;
    error?: string;
    accounts: SourcesPayload["accounts"];
  }> {
    if (this.preview) {
      return (await this.preview.pollTidalAuth()) as {
        status: "pending" | "connected" | "failed";
        account_label?: string;
        error?: string;
        accounts: SourcesPayload["accounts"];
      };
    }
    return this.request("POST", "/api/sources/accounts/tidal/poll", { device_code: deviceCode });
  }

  async connectQobuz(authToken: string, appId: string, label: string) {
    if (this.preview) return this.preview.connectQobuz(authToken, appId, label);
    return this.request<{ accounts: SourcesPayload["accounts"] }>(
      "POST",
      "/api/sources/accounts/qobuz",
      { auth_token: authToken, app_id: appId, label }
    );
  }

  async connectDeezer(arl: string, label: string) {
    if (this.preview) return this.preview.connectDeezer(arl, label);
    return this.request<{ accounts: SourcesPayload["accounts"] }>(
      "POST",
      "/api/sources/accounts/deezer",
      { arl, label }
    );
  }

  async disconnectAccount(provider: "tidal" | "qobuz" | "deezer") {
    if (this.preview) return this.preview.disconnectAccount(provider);
    return this.request<{ accounts: SourcesPayload["accounts"] }>(
      "DELETE",
      `/api/sources/accounts/${provider}`
    );
  }

  async getLibrary(search: string, fmt: string): Promise<LibraryPayload> {
    if (this.preview) return this.preview.getLibrary(search, fmt);
    const params = new URLSearchParams({ q: search, format: fmt });
    return this.request("GET", `/api/library?${params.toString()}`);
  }

  async rescanLibrary(): Promise<LibraryPayload & { scanned: number }> {
    if (this.preview) return this.preview.rescanLibrary();
    return this.request("POST", "/api/library/rescan", {});
  }

  async updateSettings(
    patch: Partial<NodeConfig>
  ): Promise<{ config: NodeConfig; sources: SourcesPayload }> {
    if (this.preview) return this.preview.updateSettings(patch);
    return this.request("PUT", "/api/settings", patch);
  }

  async checkForUpdates(force = false, repo?: string): Promise<UpdateCheckResult> {
    if (this.preview) return this.preview.checkForUpdates(force, repo);
    const params = new URLSearchParams();
    if (force) params.set("force", "1");
    if (repo && repo.trim()) params.set("repo", repo.trim());
    const qs = params.toString();
    return this.request("GET", `/api/updates/check${qs ? `?${qs}` : ""}`);
  }

  async installUpdate(info: UpdateCheckResult): Promise<UpdateInstallResult> {
    if (this.platform === "android" || this.platform === "ios") {
      const targetUrl = info.assets.android_apk || info.release_url;
      await this.openExternalUrl(targetUrl);
      return {
        ok: true,
        launched: true,
        sha256_verified: false,
        file_path: "",
        fallback_url: targetUrl,
        message: "Opened APK download link",
      };
    }

    if (this.mode === "sidecar") {
      const res = await this.request<UpdateInstallResult>("POST", "/api/updates/install", {
        repo: info.repo,
      });
      if (!res.ok && res.fallback_url) {
        await this.openExternalUrl(res.fallback_url);
      }
      return res;
    }

    await this.openExternalUrl(info.release_url);
    return {
      ok: true,
      launched: false,
      sha256_verified: false,
      file_path: "",
      fallback_url: info.release_url,
      message: "Opened GitHub Releases page",
    };
  }

  // ── Native OS Helpers ──────────────────────────────────────────────────

  async pickDirectory(): Promise<string | null> {
    if (!isTauriRuntime()) return null;
    try {
      const { open } = await import("@tauri-apps/plugin-dialog");
      const selected = await open({ directory: true, multiple: false });
      return typeof selected === "string" ? selected : null;
    } catch {
      return null;
    }
  }

  async openPath(targetPath: string): Promise<boolean> {
    if (!isTauriRuntime()) return false;
    try {
      const { openPath } = await import("@tauri-apps/plugin-opener");
      await openPath(targetPath);
      return true;
    } catch {
      return false;
    }
  }

  async openExternalUrl(url: string): Promise<void> {
    if (isTauriRuntime()) {
      try {
        const { openUrl } = await import("@tauri-apps/plugin-opener");
        await openUrl(url);
        return;
      } catch {
        // Fallback below
      }
    }
    try {
      await navigator.clipboard.writeText(url);
    } catch {
      // Ignore clipboard failure
    }
  }
}
