-- Melora v2.2.2: Persist user-chosen Telegram custom topic emoji IDs per playlist
-- so 48h+ topic rotations preserve custom topic icons automatically across Worker & Node.

ALTER TABLE playlists ADD COLUMN icon_custom_emoji_id TEXT;
