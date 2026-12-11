import path from "node:path";
import { defineConfig } from "vitest/config";
import { cloudflareTest, readD1Migrations } from "@cloudflare/vitest-plugin";

export default defineConfig(async () => {
  const migrationsPath = path.join(import.meta.dirname, "migrations");
  const migrations = await readD1Migrations(migrationsPath);

  return {
    plugins: [
      cloudflareTest({
        wrangler: { configPath: "./wrangler.jsonc" },
        miniflare: {
          bindings: {
            TEST_MIGRATIONS: migrations,
            BOT_TOKEN: "123456:test_bot_token",
            OWNER_ID: "999000111",
            TG_WEBHOOK_SECRET: "test_webhook_secret_32_chars_0001",
            JWT_SECRET: "test_jwt_secret_64_chars_0123456789abcdef0123456789abcdef0123",
            BOT_INFO: JSON.stringify({
              id: 123456,
              is_bot: true,
              first_name: "MeloraTest",
              username: "MeloraTestBot",
              can_join_groups: true,
              can_read_all_group_messages: false,
              supports_inline_queries: false,
              can_connect_to_business: false,
              has_main_web_app: false,
            }),
          },
        },
      }),
    ],
    test: {
      setupFiles: ["./test/apply-migrations.ts"],
    },
  };
});
