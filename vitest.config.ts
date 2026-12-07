import { cloudflareTest } from "@cloudflare/vitest-plugin";
import { defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [
    cloudflareTest({
      wrangler: { configPath: "./wrangler.jsonc" },
      miniflare: {
        // Fake values for the integration tests. Nothing here is a real credential.
        bindings: {
          JIRA_EMAIL: "tests@example.test",
          JIRA_API_TOKEN: "test-jira-token-0123456789",
          MCP_AUTH_SECRET: "test-mcp-secret-0123456789012345678901234567890",
          JIRA_BASE_URL: "https://jira.test",
          // Pinned here so the tests do not depend on the deployed value in wrangler.jsonc.
          DRY_RUN: "true",
        },
      },
    }),
  ],
  test: { include: ["test/**/*.test.ts"] },
});
