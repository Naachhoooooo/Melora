-- Melora v2.0 Migration 0006: Hot-path D1 Free Tier performance & security indexes

-- Eliminates O(open_dl) scans during /api/node/commit/tracks dead-letter resolution
CREATE INDEX IF NOT EXISTS idx_dl_uri_status ON dead_letter(spotify_uri, status);

-- Eliminates full-table scan on tracks during #backend reply-to-replace lookups
CREATE INDEX IF NOT EXISTS idx_tracks_backend_msg ON tracks(backend_msg_id);

-- Supports fast last-IP lookup per node key for trusted-session IP anomaly detection
CREATE INDEX IF NOT EXISTS idx_sessions_key_created ON node_sessions(key_id, created_at DESC);
