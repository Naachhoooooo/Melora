-- Melora v2.2 Migration 0008: Auto-pinned playlist header cards + D1 Free Tier quota guardrails

-- Store pinned header card message_id per Frontend playlist topic
ALTER TABLE playlists ADD COLUMN header_msg_id INTEGER;

-- Lightweight daily D1 row read/write & storage telemetry (1 row per UTC day, pruned after 30d)
CREATE TABLE IF NOT EXISTS d1_usage_daily (
  date_utc      TEXT PRIMARY KEY,
  rows_read     INTEGER NOT NULL DEFAULT 0,
  rows_written  INTEGER NOT NULL DEFAULT 0,
  db_size_bytes INTEGER NOT NULL DEFAULT 0,
  alert_level   INTEGER NOT NULL DEFAULT 0, -- 0 = green, 1 = amber alerted, 2 = red alerted
  updated_at    INTEGER NOT NULL
);

-- Drop 3 dead indexes superseded by tracks_fts (Migration 0002) and primary key lookups.
-- Eliminates 3 wasted D1 index row writes on every track upsert (~30% write reduction).
DROP INDEX IF EXISTS idx_tracks_isrc;
DROP INDEX IF EXISTS idx_tracks_title;
DROP INDEX IF EXISTS idx_tracks_artists;
