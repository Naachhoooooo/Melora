-- Melora v2.0 Migration 0003: Expanded Exportify & Spotify built-in ignore filter defaults

INSERT INTO ignore_filters (pattern, is_builtin, enabled) VALUES
  ('liked.csv',           1, 1),
  ('liked_songs.csv',     1, 1),
  ('saved_albums.csv',    1, 1),
  ('starred.csv',         1, 1),
  ('your_episodes.csv',   1, 1),
  ('daily_mix_*.csv',     1, 1),
  ('daylist*.csv',        1, 1),
  ('discover_weekly.csv', 1, 1),
  ('release_radar.csv',   1, 1),
  ('on_repeat.csv',       1, 1),
  ('repeat_rewind.csv',   1, 1),
  ('your_top_songs_*.csv', 1, 1)
ON CONFLICT(pattern) DO UPDATE SET
  is_builtin = 1,
  enabled = 1;
