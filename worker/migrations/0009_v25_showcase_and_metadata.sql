-- Melora v2.2 Migration 0009: Optional playlist descriptions for Frontend showcase cards

ALTER TABLE playlists ADD COLUMN description TEXT;
