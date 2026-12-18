/// <reference path="../worker-configuration.d.ts" />

export interface SoftRebuildWorkflowBinding {
  create(options?: {
    id?: string;
    params?: {
      jobId: number;
      playlistSlug: string;
      displayName: string;
      ingestMsgId: number | null;
      mode?: "inplace" | "rotate";
    };
  }): Promise<{ id: string }>;
}

export type Env = Omit<Cloudflare.Env, "BOT_INFO"> & {
  BOT_INFO: string;
  SETUP_SECRET?: string;
  TZ_OFFSET_MINUTES?: string;
  SOFT_REBUILD_WORKFLOW?: SoftRebuildWorkflowBinding;
};

export interface GroupConfig {
  frontendChatId: number | null;
  frontendTitle: string | null;
  frontendLobbyMsgId?: number | null;
  backendChatId: number | null;
  backendTitle: string | null;
  topicBackend: number | null;
  topicIngest: number | null;
  topicOpsLogs: number | null;
  topicDeadLetter: number | null;
  topicIcons: Record<string, string>;
}

export interface SyncSettings {
  removalPolicy: "archive" | "delete" | "keep";
  massRemovalFuse: number; // 0 = off, else 30 | 50 | 70
  changelogOutput: "backend" | "both" | "silent";
  pickerDefault: "linked" | "all";
  audioMetadata: "standard" | "rich";
  renameCheck: boolean;
  reorderGuard: number; // 0 = off, else 25 | 50 | 100
  builtinFiltersOn: boolean;
  queuePaused: boolean;
}

export interface PlaylistRow {
  id: number;
  slug: string;
  display_name: string;
  description?: string | null;
  frontend_thread_id: number | null;
  header_msg_id?: number | null;
  icon_custom_emoji_id?: string | null;
  status: "active" | "archived";
  last_csv_sha256: string | null;
  track_count: number;
  total_size_bytes: number;
  last_synced_at: number | null;
}

export interface TrackRow {
  spotify_uri: string;
  isrc: string | null;
  title: string;
  artists: string;
  album: string | null;
  duration_ms: number;
  yt_video_id: string | null;
  backend_file_id: string;
  backend_msg_id: number;
  file_size_bytes: number;
  match_source: string;
  updated_at: number;
}

export interface JobRow {
  id: number;
  type: "sync" | "soft_rebuild" | "hard_rebuild" | "override" | "rotate_backend";
  status: string;
  ingest_file_id: string | null;
  ingest_msg_id: number | null;
  payload_json: string;
  progress_json: string | null;
  lease_expires: number | null;
  created_at: number;
  updated_at: number;
}

export interface DeadLetterRow {
  id: number;
  playlist_slug: string;
  spotify_uri: string;
  title: string;
  artists: string;
  isrc: string | null;
  duration_ms: number;
  reason: string;
  dl_msg_id: number | null;
  status: "open" | "queued" | "resolved" | "ignored";
  override_url: string | null;
  created_at: number;
}

export interface NodeKeyRow {
  key_id: string;
  public_key_b64: string;
  label: string;
  created_at: number;
  revoked_at: number | null;
  trusted_until: number | null;
}

export interface NodeSessionRow {
  session_id: string;
  key_id: string;
  hostname: string;
  ip_address: string;
  mode: "drain" | "watch";
  status: "pending" | "approved" | "denied" | "revoked";
  pending_cmd: string | null;
  approval_msg_id: number | null;
  claimed_at: number | null;
  last_heartbeat: number | null;
  expires_at: number;
  created_at: number;
}

export interface PickerEntry {
  slug: string;
  title: string;
  filtered: boolean;
  linked: boolean;
  archived: boolean;
  selected: boolean;
}

export interface PickerState {
  fileId: string;
  fileName: string;
  movedFrom: string | null;
  entries: PickerEntry[];
  view: "main" | "hidden";
  page: number;
  chatId: number;
  threadId?: number;
  msgId?: number;
}
