-- Melora v2.0 Migration 0005: One-time atomic credential claim on approved node sessions

ALTER TABLE node_sessions ADD COLUMN claimed_at INTEGER;
