-- Melora v2.0 Cloudflare D1 Schema
-- Strictly indexed for D1 Free Tier daily row read/write enforcement.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS settings (
  key        TEXT PRIMARY KEY,
  value      TEXT NOT NULL,
  updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS ignore_filters (
  pattern    TEXT PRIMARY KEY,
  is_builtin INTEGER NOT NULL DEFAULT 0,
  enabled    INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS playlists (
  id                 INTEGER PRIMARY KEY AUTOINCREMENT,
  slug               TEXT NOT NULL UNIQUE,
  display_name       TEXT NOT NULL,
  frontend_thread_id INTEGER UNIQUE,
  status             TEXT NOT NULL DEFAULT 'active', -- active | archived
  last_csv_sha256    TEXT,
  track_count        INTEGER NOT NULL DEFAULT 0,
  total_size_bytes   INTEGER NOT NULL DEFAULT 0,
  last_synced_at     INTEGER
);
CREATE INDEX IF NOT EXISTS idx_playlists_status ON playlists(status, display_name);

CREATE TABLE IF NOT EXISTS tracks (
  spotify_uri      TEXT PRIMARY KEY,
  isrc             TEXT,
  title            TEXT NOT NULL,
  artists          TEXT NOT NULL,
  album            TEXT,
  duration_ms      INTEGER NOT NULL,
  yt_video_id      TEXT,
  backend_file_id  TEXT NOT NULL,
  backend_msg_id   INTEGER NOT NULL,
  file_size_bytes  INTEGER NOT NULL DEFAULT 0,
  match_source     TEXT NOT NULL, -- isrc | fuzzy | override
  updated_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tracks_isrc    ON tracks(isrc);
CREATE INDEX IF NOT EXISTS idx_tracks_title   ON tracks(title COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS idx_tracks_artists ON tracks(artists COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS playlist_tracks (
  playlist_slug   TEXT NOT NULL REFERENCES playlists(slug) ON DELETE CASCADE,
  position        INTEGER NOT NULL, -- 0-based CSV row index
  spotify_uri     TEXT NOT NULL REFERENCES tracks(spotify_uri),
  frontend_msg_id INTEGER NOT NULL,
  bundle_index    INTEGER NOT NULL, -- floor(position / 10)
  posted_at       INTEGER NOT NULL, -- unix seconds for Telegram 48h deletion window
  PRIMARY KEY (playlist_slug, position)
);
CREATE INDEX IF NOT EXISTS idx_pt_uri ON playlist_tracks(spotify_uri);

CREATE TABLE IF NOT EXISTS jobs (
  id              INTEGER PRIMARY KEY AUTOINCREMENT,
  type            TEXT NOT NULL, -- sync | soft_rebuild | hard_rebuild | override
  status          TEXT NOT NULL, -- selecting | queued | leased | running | paused | waiting_confirm | done | aborted | failed | cancelled
  ingest_file_id  TEXT,
  ingest_msg_id   INTEGER,
  payload_json    TEXT NOT NULL,
  progress_json   TEXT,
  lease_expires   INTEGER,
  created_at      INTEGER NOT NULL,
  updated_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, created_at);

CREATE TABLE IF NOT EXISTS dead_letter (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  playlist_slug TEXT NOT NULL,
  spotify_uri   TEXT NOT NULL,
  title         TEXT NOT NULL,
  artists       TEXT NOT NULL,
  isrc          TEXT,
  duration_ms   INTEGER NOT NULL,
  reason        TEXT NOT NULL,
  dl_msg_id     INTEGER UNIQUE,
  status        TEXT NOT NULL DEFAULT 'open', -- open | queued | resolved | ignored
  override_url  TEXT,
  created_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dl_status ON dead_letter(status, created_at);

CREATE TABLE IF NOT EXISTS node_keys (
  key_id         TEXT PRIMARY KEY,
  public_key_b64 TEXT NOT NULL,
  label          TEXT NOT NULL DEFAULT 'default',
  created_at     INTEGER NOT NULL,
  revoked_at     INTEGER
);

CREATE TABLE IF NOT EXISTS node_sessions (
  session_id      TEXT PRIMARY KEY,
  key_id          TEXT NOT NULL REFERENCES node_keys(key_id),
  hostname        TEXT NOT NULL,
  ip_address      TEXT NOT NULL,
  mode            TEXT NOT NULL, -- drain | watch
  status          TEXT NOT NULL, -- pending | approved | denied | revoked
  pending_cmd     TEXT,          -- PAUSE | RESUME | ABORT_JOB | SHUTDOWN
  approval_msg_id INTEGER,
  last_heartbeat  INTEGER,
  expires_at      INTEGER NOT NULL,
  created_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_status ON node_sessions(status, expires_at);

CREATE TABLE IF NOT EXISTS auth_nonces (
  nonce      TEXT PRIMARY KEY,
  purpose    TEXT NOT NULL, -- node_sig | group_bind
  expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_nonces_exp ON auth_nonces(expires_at);

CREATE TABLE IF NOT EXISTS ui_state (
  id           TEXT PRIMARY KEY,
  kind         TEXT NOT NULL, -- picker | find | confirm | prompt
  payload_json TEXT NOT NULL,
  expires_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_uistate_exp ON ui_state(expires_at);

-- Default settings
INSERT OR IGNORE INTO settings (key, value, updated_at) VALUES
  ('removal_policy',     'archive', 0),
  ('mass_removal_fuse',  '50',      0),
  ('changelog_output',   'backend', 0),
  ('rename_check',       '1',       0),
  ('reorder_guard',      '50',      0),
  ('builtin_filters_on', '1',       0),
  ('queue_paused',       '0',       0);

-- Minimal built-in Exportify ignore filters (6 common non-playlist files)
INSERT OR IGNORE INTO ignore_filters (pattern, is_builtin, enabled) VALUES
  ('liked_songs.csv',     1, 1),
  ('starred.csv',         1, 1),
  ('your_episodes.csv',   1, 1),
  ('discover_weekly.csv', 1, 1),
  ('release_radar.csv',   1, 1),
  ('daily_mix_*.csv',     1, 1);
