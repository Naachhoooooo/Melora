-- Melora v2.2 Migration 0010: Persistent URI-keyed reactions + /random lookup index

CREATE TABLE IF NOT EXISTS track_reactions (
  spotify_uri TEXT NOT NULL REFERENCES tracks(spotify_uri) ON DELETE CASCADE,
  user_id     INTEGER NOT NULL,
  emoji       TEXT NOT NULL,
  is_owner    INTEGER NOT NULL DEFAULT 0,
  updated_at  INTEGER NOT NULL,
  PRIMARY KEY (spotify_uri, user_id, emoji)
);

-- Fast O(1) lookup for incoming Frontend message_reaction webhooks (survives topic rotations via URI keying)
CREATE INDEX IF NOT EXISTS idx_pt_fe_msg ON playlist_tracks(frontend_msg_id);
