-- Melora v2.0 Migration 0004: 7-day sliding inactivity trust TTL for registered node keys

ALTER TABLE node_keys ADD COLUMN trusted_until INTEGER;
