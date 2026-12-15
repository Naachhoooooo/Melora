import { Hono } from "hono";
import { webhookCallback } from "grammy";
import { Env } from "./types";
import { timingSafeEqualStr } from "./auth/ed25519";
import { cleanupExpiredState } from "./db/queries";
import { isD1QuotaError, secondsUntilUtcMidnight } from "./db/quota";
import { ensureSchemaReady } from "./db/schema_guard";
import { logError, logInfo } from "./utils/log";
import { createBot, registerBotMetadata } from "./bot/bot";
import { nodeApi } from "./api/node";
export { SoftRebuildWorkflow } from "./workflows/soft_rebuild";

const app = new Hono<{ Bindings: Env }>();

// Baseline HTTP hardening headers across every route and error response
app.use("*", async (c, next) => {
  await next();
  c.res.headers.set("X-Content-Type-Options", "nosniff");
  c.res.headers.set("Cache-Control", "no-store");
  c.res.headers.set("X-Robots-Tag", "noindex, nofollow");
  c.res.headers.set("Referrer-Policy", "no-referrer");
  c.res.headers.set("X-Frame-Options", "DENY");
});

app.onError((err, c) => {
  if (isD1QuotaError(err)) {
    const resetsInSec = secondsUntilUtcMidnight();
    logError("d1_free_tier_quota_exceeded", err, {
      method: c.req.method,
      path: new URL(c.req.url).pathname,
      resetsInSec,
    });
    c.header("Retry-After", String(resetsInSec));
    return c.json(
      {
        error: "D1 free-tier daily quota exceeded — resets at 00:00 UTC",
        quota_exceeded: true,
        resets_in_sec: resetsInSec,
      },
      503
    );
  }
  logError("unhandled_http_error", err, {
    method: c.req.method,
    path: new URL(c.req.url).pathname,
  });
  return c.json({ error: "Internal server error" }, 500);
});

app.notFound((c) => c.json({ error: "Not found" }, 404));

app.get("/", (c) => c.json({ ok: true, service: "melora-worker" }));

app.get("/health", (c) => c.json({ ok: true }));

// One-time owner-authenticated setup endpoint (disabled unless dedicated SETUP_SECRET is configured)
app.post("/setup", async (c) => {
  const token = c.req.header("X-Setup-Secret") ?? "";
  const expected = c.env.SETUP_SECRET ?? "";
  const authorized = await timingSafeEqualStr(token, expected);
  if (!authorized) {
    return c.json({ error: "Unauthorized" }, 401);
  }
  const origin = new URL(c.req.url).origin;
  await registerBotMetadata(c.env, `${origin}/telegram/webhook`);
  logInfo("setup_registered", { webhook: `${origin}/telegram/webhook` });
  return c.json({ ok: true, webhook: `${origin}/telegram/webhook` });
});

// Telegram Webhook (constant-time secret verification before touching D1)
app.post("/telegram/webhook", async (c) => {
  const headerSecret = c.req.header("X-Telegram-Bot-Api-Secret-Token") ?? "";
  const authorized = await timingSafeEqualStr(headerSecret, c.env.TG_WEBHOOK_SECRET);
  if (!authorized) {
    return c.json({ error: "Unauthorized" }, 401);
  }
  await ensureSchemaReady(c.env.DB);
  const bot = createBot(c.env);
  const handler = webhookCallback(bot, "hono", {
    secretToken: c.env.TG_WEBHOOK_SECRET,
    timeoutMilliseconds: 25_000,
    onTimeout: "return",
  });
  return handler(c);
});

// Zero-trust signed local node API
app.route("/api/node", nodeApi);

export default {
  fetch: app.fetch,
  async scheduled(_controller, env, _ctx) {
    await ensureSchemaReady(env.DB);
    const res = await cleanupExpiredState(env.DB);
    logInfo("cron_cleanup_complete", res);
  },
} satisfies ExportedHandler<Env>;
