export type NavSection = "sync" | "sources" | "library" | "settings";

export type NodeLifecycleState = "idle" | "handshake" | "connected" | "stopping";

export type ThemePreference = "system" | "light" | "dark";

export type SourcePriorityKey = "accounts" | "mirrors" | "ytm";

export interface NodeConfig {
  schema_version: number;
  worker_url: string;
  key_id: string;
  device_name: string;
  vault_dir: string;
  mirror_playlists: boolean;
  write_m3u8: boolean;
  lossless_enabled: boolean;
  mirror_manifest_url: string;
  source_priority: SourcePriorityKey[];
  auto_upgrade_lossless: boolean;
  prefetch_depth: number;
  enable_musicbrainz: boolean;
  cookies_browser: string | null;
  cookies_file: string | null;
  theme: ThemePreference;
  minimize_to_tray: boolean;
  github_repo: string;
  auto_check_updates: boolean;
}

export interface LiveSnapshot {
  frontend_title: string;
  backend_title: string;
  job_id: number | null;
  job_type: string;
  playlist_name: string;
  playlist_idx: number;
  playlist_total: number;
  queued_playlists: number;
  stage: string;
  track_label: string;
  track_size_label: string;
  track_cover_url: string;
  source_provider: string;
  audio_spec: string;
  file_phase: string;
  file_done_bytes: number;
  file_total_bytes: number;
  file_speed_label: string;
  file_eta_label: string;
  eta_label: string;
  done: number;
  total: number;
  cached: number;
  uploaded: number;
  lossless_count: number;
  fallback_count: number;
  removed: number;
  failed: number;
  frontend_rpm: number;
  backend_rpm: number;
  last_hb_age: number;
  paused: boolean;
  pause_reason: string;
  watch_mode: boolean;
  completed_jobs: string[];
}

export interface RunEvent {
  timestamp: string;
  kind: "INFO" | "OK" | "WARN" | "ERROR" | string;
  message: string;
}

export interface HandshakeInfo {
  session_id: string;
  remaining_sec: number;
  expires_at: number;
}

export interface SessionSummary {
  completed_jobs: string[];
  elapsed_sec: number;
  freed_bytes: number;
  ended_at: number;
}

export interface MirrorStatusRow {
  id: string;
  name: string;
  provider: "tidal" | "qobuz" | "deezer" | "amazon" | string;
  host: string;
  status: "ready" | "cooldown" | "unreachable" | string;
  latency_ms: number;
  cooldown_sec: number;
  last_checked_at: number;
  last_error: string;
}

export interface OfficialAccountStatus {
  connected: boolean;
  label: string;
  quality: string;
  connected_at: number;
}

export interface SourcesPayload {
  lossless_enabled: boolean;
  source_priority: SourcePriorityKey[];
  mirror_manifest_url: string;
  mirrors: MirrorStatusRow[];
  accounts: {
    tidal: OfficialAccountStatus;
    qobuz: OfficialAccountStatus;
    deezer: OfficialAccountStatus;
  };
}

export interface VaultTrackRow {
  spotify_uri: string;
  title: string;
  artist: string;
  album: string;
  isrc: string;
  file_path: string;
  format: string;
  codec: string;
  bits_per_sample: number;
  sample_rate: number;
  file_size: number;
  source_provider: string;
  playlist_name: string;
  updated_at: number;
}

export interface VaultStats {
  total_tracks: number;
  flac_tracks: number;
  m4a_tracks: number;
  total_bytes: number;
}

export interface LibraryPayload {
  vault_dir: string;
  stats: VaultStats;
  tracks: VaultTrackRow[];
}

export interface TidalDeviceAuthStart {
  device_code: string;
  user_code: string;
  verification_uri: string;
  expires_in: number;
  interval: number;
}

export interface BootstrapPayload {
  version: string;
  paired: boolean;
  config: NodeConfig | null;
  public_key: string;
  registration_string: string;
  state: NodeLifecycleState;
  handshake: HandshakeInfo | null;
  snapshot: LiveSnapshot;
  events: RunEvent[];
  last_summary: SessionSummary | null;
  vault_stats: VaultStats;
  sources: SourcesPayload;
  runtime: {
    hostname: string;
    js_runtimes: string[];
  };
}

export interface ReleaseAssets {
  windows_exe: string;
  linux_appimage: string;
  linux_deb: string;
  android_apk: string;
  sha256_sums: string;
}

export interface UpdateCheckResult {
  ok: boolean;
  repo: string;
  current_version: string;
  latest_version: string;
  tag_name: string;
  update_available: boolean;
  release_name: string;
  release_url: string;
  release_notes: string;
  published_at: string;
  checked_at: number;
  assets: ReleaseAssets;
  error: string;
}

export interface UpdateInstallResult {
  ok: boolean;
  launched: boolean;
  sha256_verified: boolean;
  file_path: string;
  fallback_url: string;
  message: string;
}
