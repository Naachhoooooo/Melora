-- Melora v2.2 Migration 0007: Lease reclamation & cron maintenance indexes

-- Accelerates expired lease reclamation on /api/node/lease and daily cron
CREATE INDEX IF NOT EXISTS idx_jobs_lease ON jobs(status, lease_expires);

-- Accelerates 30-day terminal job pruning in daily cron
CREATE INDEX IF NOT EXISTS idx_jobs_status_updated ON jobs(status, updated_at);

-- Accelerates expired node_sessions pruning in daily cron
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON node_sessions(expires_at);
