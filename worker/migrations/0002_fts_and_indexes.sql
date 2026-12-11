-- Melora v2.0 Migration 0002: FTS5 track search + composite D1 Free Tier indexes

CREATE INDEX IF NOT EXISTS idx_dl_playlist_status ON dead_letter(playlist_slug, status);
CREATE INDEX IF NOT EXISTS idx_dl_dedup ON dead_letter(playlist_slug, spotify_uri, status);
CREATE INDEX IF NOT EXISTS idx_sessions_created ON node_sessions(created_at DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS tracks_fts USING fts5(
  title,
  artists,
  album,
  isrc,
  content='tracks',
  content_rowid='rowid',
  tokenize='unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS tracks_ai AFTER INSERT ON tracks BEGIN
  INSERT INTO tracks_fts(rowid, title, artists, album, isrc)
  VALUES (new.rowid, new.title, new.artists, COALESCE(new.album, ''), COALESCE(new.isrc, ''));
END;

CREATE TRIGGER IF NOT EXISTS tracks_ad AFTER DELETE ON tracks BEGIN
  INSERT INTO tracks_fts(tracks_fts, rowid, title, artists, album, isrc)
  VALUES ('delete', old.rowid, old.title, old.artists, COALESCE(old.album, ''), COALESCE(old.isrc, ''));
END;

CREATE TRIGGER IF NOT EXISTS tracks_au AFTER UPDATE ON tracks BEGIN
  INSERT INTO tracks_fts(tracks_fts, rowid, title, artists, album, isrc)
  VALUES ('delete', old.rowid, old.title, old.artists, COALESCE(old.album, ''), COALESCE(old.isrc, ''));
  INSERT INTO tracks_fts(rowid, title, artists, album, isrc)
  VALUES (new.rowid, new.title, new.artists, COALESCE(new.album, ''), COALESCE(new.isrc, ''));
END;

INSERT INTO tracks_fts(tracks_fts) VALUES ('rebuild');
