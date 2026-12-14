import { logInfo } from "../utils/log";

interface GuardedColumn {
  name: string;
  ddl: string;
}

interface GuardedObject {
  name: string;
  ddl: string;
}

const GUARDED_PLAYLIST_COLUMNS: readonly GuardedColumn[] = [
  {
    name: "header_msg_id",
    ddl: "ALTER TABLE playlists ADD COLUMN header_msg_id INTEGER",
  },
  {
    name: "description",
    ddl: "ALTER TABLE playlists ADD COLUMN description TEXT",
  },
  {
    name: "icon_custom_emoji_id",
    ddl: "ALTER TABLE playlists ADD COLUMN icon_custom_emoji_id TEXT",
  },
];

const GUARDED_TABLES: readonly GuardedObject[] = [
  {
    name: "d1_usage_daily",
    ddl: `CREATE TABLE IF NOT EXISTS d1_usage_daily (
      date_utc      TEXT PRIMARY KEY,
      rows_read     INTEGER NOT NULL DEFAULT 0,
      rows_written  INTEGER NOT NULL DEFAULT 0,
      db_size_bytes INTEGER NOT NULL DEFAULT 0,
      alert_level   INTEGER NOT NULL DEFAULT 0,
      updated_at    INTEGER NOT NULL
    )`,
  },
  {
    name: "track_reactions",
    ddl: `CREATE TABLE IF NOT EXISTS track_reactions (
      spotify_uri TEXT NOT NULL REFERENCES tracks(spotify_uri) ON DELETE CASCADE,
      user_id     INTEGER NOT NULL,
      emoji       TEXT NOT NULL,
      is_owner    INTEGER NOT NULL DEFAULT 0,
      updated_at  INTEGER NOT NULL,
      PRIMARY KEY (spotify_uri, user_id, emoji)
    )`,
  },
];

const GUARDED_INDEXES: readonly GuardedObject[] = [
  {
    name: "idx_pt_fe_msg",
    ddl: "CREATE INDEX IF NOT EXISTS idx_pt_fe_msg ON playlist_tracks(frontend_msg_id)",
  },
];

let schemaReadyPromise: Promise<void> | null = null;

function isDuplicateColumnError(err: unknown): boolean {
  const msg = err instanceof Error ? err.message : String(err);
  return msg.toLowerCase().includes("duplicate column name");
}

async function runSchemaSelfHeal(db: D1Database): Promise<void> {
  const [colsRes, objectsRes] = await db.batch([
    db.prepare("PRAGMA table_info(playlists)"),
    db.prepare(
      "SELECT type, name FROM sqlite_master WHERE (type = 'table' AND name IN ('d1_usage_daily', 'track_reactions')) OR (type = 'index' AND name = 'idx_pt_fe_msg')"
    ),
  ]);

  const existingCols = new Set(
    ((colsRes?.results ?? []) as { name?: string }[])
      .map((r) => (typeof r.name === "string" ? r.name.toLowerCase() : ""))
      .filter(Boolean)
  );
  const existingTables = new Set<string>();
  const existingIndexes = new Set<string>();
  for (const row of (objectsRes?.results ?? []) as { type?: string; name?: string }[]) {
    if (typeof row.name !== "string") continue;
    const lowName = row.name.toLowerCase();
    if (row.type === "table") existingTables.add(lowName);
    else if (row.type === "index") existingIndexes.add(lowName);
  }

  const missingCols =
    existingCols.size > 0
      ? GUARDED_PLAYLIST_COLUMNS.filter((c) => !existingCols.has(c.name))
      : [];
  const missingTables = GUARDED_TABLES.filter((t) => !existingTables.has(t.name));
  const missingIndexes = GUARDED_INDEXES.filter((idx) => !existingIndexes.has(idx.name));

  if (missingCols.length === 0 && missingTables.length === 0 && missingIndexes.length === 0) {
    return;
  }

  const addedColumns: string[] = [];
  for (const col of missingCols) {
    try {
      await db.prepare(col.ddl).run();
      addedColumns.push(col.name);
    } catch (err) {
      if (!isDuplicateColumnError(err)) {
        throw err;
      }
    }
  }

  const ddlStmts: D1PreparedStatement[] = [];
  const createdTables: string[] = [];
  const createdIndexes: string[] = [];

  for (const tbl of missingTables) {
    ddlStmts.push(db.prepare(tbl.ddl));
    createdTables.push(tbl.name);
  }
  for (const idx of missingIndexes) {
    ddlStmts.push(db.prepare(idx.ddl));
    createdIndexes.push(idx.name);
  }

  if (ddlStmts.length > 0) {
    await db.batch(ddlStmts);
  }

  if (addedColumns.length > 0 || createdTables.length > 0 || createdIndexes.length > 0) {
    logInfo("schema_self_healed", {
      addedColumns,
      createdTables,
      createdIndexes,
    });
  }
}

/**
 * Ensures additive v2.2+ D1 columns, tables, and indexes exist before serving requests.
 * Runs a single read-only metadata batch once per Worker isolate cold start (0 writes on
 * healthy databases; 0 reads and 0 writes on warm requests). Concurrent cold-start callers
 * share a single in-flight promise, and transient failures clear the cache for retry.
 */
export function ensureSchemaReady(db: D1Database): Promise<void> {
  if (!schemaReadyPromise) {
    schemaReadyPromise = runSchemaSelfHeal(db).catch((err) => {
      schemaReadyPromise = null;
      throw err;
    });
  }
  return schemaReadyPromise;
}

/** Resets the isolate-level schema cache (intended for unit/integration tests). */
export function resetSchemaGuardForTests(): void {
  schemaReadyPromise = null;
}
