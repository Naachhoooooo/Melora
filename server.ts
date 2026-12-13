/**
 * Local Node.js dev server for Melora v2.0 Control Plane (port 3000).
 *
 * Bridges the production Cloudflare Worker (`worker/src/index.ts`) to Node.js 22
 * using `@hono/node-server` and Node's built-in `node:sqlite` engine (with all
 * `worker/migrations/*.sql` schemas and FTS5 triggers applied at boot), while
 * keeping `worker/` and `node/` completely untouched for Cloudflare Workers Builds.
 */

import { timingSafeEqual as nodeTimingSafeEqual, randomBytes } from "node:crypto";
import { readdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { DatabaseSync } from "node:sqlite";
import { fileURLToPath } from "node:url";
import { serve } from "@hono/node-server";
import worker from "./worker/src/index";
import { getIgnoreFilters, getLibraryTotals, getSyncSettings } from "./worker/src/db/queries";
import type { Env } from "./worker/src/types";

// Polyfill Cloudflare Workers' `crypto.subtle.timingSafeEqual` on Node.js 22
function installTimingSafeEqualPolyfill(): void {
  const subtle = crypto?.subtle as
    | (SubtleCrypto & {
        timingSafeEqual?: (a: ArrayBuffer | ArrayBufferView, b: ArrayBuffer | ArrayBufferView) => boolean;
      })
    | undefined;
  if (!subtle || typeof subtle.timingSafeEqual === "function") return;

  const toBuffer = (input: ArrayBuffer | ArrayBufferView): Buffer => {
    if (ArrayBuffer.isView(input)) {
      return Buffer.from(input.buffer, input.byteOffset, input.byteLength);
    }
    return Buffer.from(input);
  };

  subtle.timingSafeEqual = (a, b) => {
    const bufA = toBuffer(a);
    const bufB = toBuffer(b);
    if (bufA.byteLength !== bufB.byteLength) return false;
    return nodeTimingSafeEqual(bufA, bufB);
  };
}

installTimingSafeEqualPolyfill();

type SqliteParam = string | number | bigint | Uint8Array | null;

interface LocalPreparedStatement {
  readonly sql: string;
  readonly params: SqliteParam[];
  bind(...values: unknown[]): LocalPreparedStatement;
  first<T = Record<string, unknown>>(colName?: string): Promise<T | null>;
  all<T = Record<string, unknown>>(): Promise<D1Result<T>>;
  run<T = Record<string, unknown>>(): Promise<D1Result<T>>;
  raw<T = unknown[]>(): Promise<T[]>;
}

function normalizeParam(value: unknown): SqliteParam {
  if (value === undefined || value === null) return null;
  if (typeof value === "boolean") return value ? 1 : 0;
  if (
    typeof value === "string" ||
    typeof value === "number" ||
    typeof value === "bigint" ||
    value instanceof Uint8Array
  ) {
    return value;
  }
  return String(value);
}

function returnsRows(sql: string): boolean {
  const trimmed = sql.trimStart().toUpperCase();
  if (trimmed.startsWith("SELECT") || trimmed.startsWith("PRAGMA") || trimmed.startsWith("WITH")) {
    return true;
  }
  return /\bRETURNING\b/i.test(sql);
}

function createSqliteD1Adapter(migrationsDir: string): {
  db: D1Database;
  appliedMigrations: string[];
} {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec("PRAGMA foreign_keys = ON;");

  const migrationFiles = readdirSync(migrationsDir)
    .filter((name) => name.endsWith(".sql"))
    .sort((a, b) => a.localeCompare(b));

  for (const file of migrationFiles) {
    const sql = readFileSync(path.join(migrationsDir, file), "utf-8");
    sqlite.exec(sql);
  }

  const executeStatement = <T>(
    sql: string,
    params: SqliteParam[]
  ): D1Result<T> => {
    const stmt = sqlite.prepare(sql);
    if (returnsRows(sql)) {
      const rows = stmt.all(...params) as T[];
      return {
        results: rows,
        success: true,
        meta: {
          duration: 0,
          size_after: 0,
          rows_read: rows.length,
          rows_written: 0,
          last_row_id: 0,
          changed_db: false,
          changes: 0,
        },
      };
    }

    const res = stmt.run(...params);
    const changes = Number(res.changes ?? 0);
    const lastRowId = Number(res.lastInsertRowid ?? 0);
    return {
      results: [] as T[],
      success: true,
      meta: {
        duration: 0,
        size_after: 0,
        rows_read: 0,
        rows_written: changes,
        last_row_id: lastRowId,
        changed_db: changes > 0,
        changes,
      },
    };
  };

  const makeStatement = (sql: string, params: SqliteParam[] = []): LocalPreparedStatement => ({
    sql,
    params,
    bind(...values: unknown[]) {
      return makeStatement(sql, values.map(normalizeParam));
    },
    async first<T = Record<string, unknown>>(colName?: string): Promise<T | null> {
      const res = executeStatement<Record<string, unknown>>(sql, params);
      const row = res.results[0];
      if (!row) return null;
      if (colName !== undefined) {
        return ((row[colName] ?? null) as unknown) as T | null;
      }
      return row as T;
    },
    async all<T = Record<string, unknown>>(): Promise<D1Result<T>> {
      return executeStatement<T>(sql, params);
    },
    async run<T = Record<string, unknown>>(): Promise<D1Result<T>> {
      return executeStatement<T>(sql, params);
    },
    async raw<T = unknown[]>(): Promise<T[]> {
      const res = executeStatement<Record<string, unknown>>(sql, params);
      return res.results.map((r) => Object.values(r) as unknown as T);
    },
  });

  const db = {
    prepare(query: string) {
      return makeStatement(query);
    },
    async batch<T = unknown>(statements: D1PreparedStatement[]): Promise<D1Result<T>[]> {
      sqlite.exec("BEGIN");
      try {
        const out: D1Result<T>[] = [];
        for (const stmt of statements) {
          const local = stmt as unknown as LocalPreparedStatement;
          out.push(executeStatement<T>(local.sql, local.params));
        }
        sqlite.exec("COMMIT");
        return out;
      } catch (err) {
        try {
          sqlite.exec("ROLLBACK");
        } catch {
          // ignore rollback failure
        }
        throw err;
      }
    },
    async exec(query: string): Promise<D1ExecResult> {
      sqlite.exec(query);
      return { count: 1, duration: 0 };
    },
    withSession() {
      return db as unknown as D1DatabaseSession;
    },
    async dump(): Promise<ArrayBuffer> {
      return new ArrayBuffer(0);
    },
  } as unknown as D1Database;

  return { db, appliedMigrations: migrationFiles };
}

function escapeHtml(value: string): string {
  return value
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

const rootDir = path.dirname(fileURLToPath(import.meta.url));
const migrationsDir = path.join(rootDir, "worker", "migrations");
const { db, appliedMigrations } = createSqliteD1Adapter(migrationsDir);

const ephemeralJwtSecret = randomBytes(32).toString("hex");

const env: Env = {
  DB: db,
  BOT_TOKEN: process.env.BOT_TOKEN ?? "",
  OWNER_ID: process.env.OWNER_ID ?? "",
  TG_WEBHOOK_SECRET: process.env.TG_WEBHOOK_SECRET ?? "",
  JWT_SECRET: process.env.JWT_SECRET || ephemeralJwtSecret,
  SETUP_SECRET: process.env.SETUP_SECRET || undefined,
  BOT_INFO: process.env.BOT_INFO ?? "",
  TZ_OFFSET_MINUTES: process.env.TZ_OFFSET_MINUTES || undefined,
};

const executionCtx = {
  waitUntil(promise: Promise<unknown>) {
    void promise.catch((err: unknown) => {
      console.error(JSON.stringify({ level: "error", event: "waitUntil_failed", error: String(err) }));
    });
  },
  passThroughOnException() {
    // no-op in Node dev host
  },
  props: {},
} as unknown as ExecutionContext;

async function renderStatusPage(): Promise<Response> {
  const [totals, settings, filters] = await Promise.all([
    getLibraryTotals(db),
    getSyncSettings(db),
    getIgnoreFilters(db),
  ]);

  const envChecks: Array<{ name: string; set: boolean; note: string }> = [
    { name: "BOT_TOKEN", set: Boolean(process.env.BOT_TOKEN), note: "Telegram Bot API token" },
    { name: "OWNER_ID", set: Boolean(process.env.OWNER_ID), note: "Authorized Telegram user ID" },
    { name: "TG_WEBHOOK_SECRET", set: Boolean(process.env.TG_WEBHOOK_SECRET), note: "Webhook header secret" },
    { name: "JWT_SECRET", set: Boolean(process.env.JWT_SECRET), note: "Node session HMAC key (ephemeral fallback active)" },
    { name: "SETUP_SECRET", set: Boolean(process.env.SETUP_SECRET), note: "Optional one-time /setup guard" },
  ];

  const envRows = envChecks
    .map(
      (item) => `
      <tr>
        <td><code>${escapeHtml(item.name)}</code></td>
        <td>${escapeHtml(item.note)}</td>
        <td class="${item.set ? "ok" : "muted"}">${item.set ? "Configured" : "Not set"}</td>
      </tr>`
    )
    .join("");

  const html = `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Melora v2.0 — Control Plane</title>
  <style>
    :root {
      color-scheme: light;
      --bg: #f8fafc;
      --surface: #ffffff;
      --border: #e2e8f0;
      --text: #0f172a;
      --muted: #64748b;
      --ok: #15803d;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }
    main {
      max-width: 880px;
      margin: 0 auto;
      padding: 40px 24px 64px;
    }
    header {
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      gap: 16px;
      padding-bottom: 20px;
      border-bottom: 1px solid var(--border);
      margin-bottom: 28px;
    }
    h1 { font-size: 22px; font-weight: 600; margin: 0; letter-spacing: -0.02em; }
    .meta { font-size: 13px; color: var(--muted); }
    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
      gap: 12px;
      margin-bottom: 28px;
    }
    .stat {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 16px;
    }
    .stat-label { font-size: 12px; color: var(--muted); }
    .stat-value {
      font-size: 24px;
      font-weight: 600;
      font-variant-numeric: tabular-nums;
      margin-top: 4px;
    }
    section {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 20px;
      margin-bottom: 20px;
    }
    h2 { font-size: 15px; font-weight: 600; margin: 0 0 12px; }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 10px 8px; border-top: 1px solid var(--border); }
    th { color: var(--muted); font-weight: 500; border-top: none; }
    code {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 12px;
      background: #f1f5f9;
      padding: 2px 6px;
      border-radius: 4px;
    }
    .ok { color: var(--ok); font-weight: 500; }
    .muted { color: var(--muted); }
    a { color: var(--text); text-decoration: underline; text-underline-offset: 3px; }
  </style>
</head>
<body>
  <main>
    <header>
      <div>
        <h1>Melora v2.0 Control Plane</h1>
        <div class="meta">Local Node.js runtime · ${appliedMigrations.length} D1 migrations loaded · SQLite FTS5 active</div>
      </div>
      <div class="meta"><a href="/health">/health</a></div>
    </header>

    <div class="grid">
      <div class="stat">
        <div class="stat-label">Playlists</div>
        <div class="stat-value">${totals.playlistCount}</div>
      </div>
      <div class="stat">
        <div class="stat-label">Indexed Tracks</div>
        <div class="stat-value">${totals.trackCount}</div>
      </div>
      <div class="stat">
        <div class="stat-label">Pending Jobs</div>
        <div class="stat-value">${totals.pendingJobs}</div>
      </div>
      <div class="stat">
        <div class="stat-label">Ignore Filters</div>
        <div class="stat-value">${filters.length}</div>
      </div>
    </div>

    <section>
      <h2>Active Control Plane Endpoints</h2>
      <table>
        <thead>
          <tr><th>Method</th><th>Route</th><th>Purpose</th></tr>
        </thead>
        <tbody>
          <tr><td><code>GET</code></td><td><code><a href="/health">/health</a></code></td><td>Control plane health check</td></tr>
          <tr><td><code>POST</code></td><td><code>/setup</code></td><td>One-time Telegram webhook &amp; command registration</td></tr>
          <tr><td><code>POST</code></td><td><code>/telegram/webhook</code></td><td>Owner-gated grammY bot webhook handler</td></tr>
          <tr><td><code>*</code></td><td><code>/api/node/*</code></td><td>Ed25519-signed Local Media Node RPC endpoints</td></tr>
        </tbody>
      </table>
    </section>

    <section>
      <h2>Default Sync Policy (SQLite State)</h2>
      <div class="meta">
        Removal policy: <code>${escapeHtml(settings.removalPolicy)}</code> ·
        Safety fuse: <code>${settings.massRemovalFuse}%</code> ·
        Changelog: <code>${escapeHtml(settings.changelogOutput)}</code> ·
        Reorder guard: <code>${settings.reorderGuard}%</code> ·
        Built-in filters: <code>${settings.builtinFiltersOn ? "on" : "off"}</code>
      </div>
    </section>

    <section>
      <h2>Environment Secrets</h2>
      <table>
        <thead>
          <tr><th>Variable</th><th>Role</th><th>Status</th></tr>
        </thead>
        <tbody>${envRows}</tbody>
      </table>
    </section>
  </main>
</body>
</html>`;

  return new Response(html, {
    status: 200,
    headers: {
      "Content-Type": "text/html; charset=utf-8",
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
    },
  });
}

const PORT = Number(process.env.PORT || 3000);
const HOST = "0.0.0.0";

serve(
  {
    port: PORT,
    hostname: HOST,
    fetch: async (request: Request) => {
      const url = new URL(request.url);
      if (request.method === "GET" && url.pathname === "/") {
        return renderStatusPage();
      }
      return worker.fetch(request, env, executionCtx);
    },
  },
  (info) => {
    console.log(
      JSON.stringify({
        level: "info",
        event: "melora_dev_server_ready",
        url: `http://${HOST}:${info.port}`,
        migrations: appliedMigrations.length,
      })
    );
  }
);
