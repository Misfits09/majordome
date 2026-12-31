import { defineConfig, devices } from "@playwright/test";
import { API_PORT, MCP_RUNNER_PORT, MCP_RUNNER_URL, SERVICES_PORT, SERVICES_URL, WEB_PORT, WEB_URL } from "./e2e/support/env";

// The development server compiles a page when it is first opened. On a CI machine that outlasted
// what a test waits for, each time on another test: there, the suite runs on the production build,
// served as the image serves it. `E2E_PRODUCTION=1` does the same locally.
const PRODUCTION = Boolean(process.env.CI || process.env.E2E_PRODUCTION);
const SERVE_PRODUCTION = [
  "pnpm build",
  "mkdir -p .next/standalone/apps/web/.next/static .next/standalone/apps/web/public",
  "cp -R .next/static/. .next/standalone/apps/web/.next/static/",
  "cp -R public/. .next/standalone/apps/web/public/",
  `PORT=${WEB_PORT} HOSTNAME=0.0.0.0 node .next/standalone/apps/web/server.js`,
].join(" && ");

export default defineConfig({
  testDir: "./e2e",
  fullyParallel: false,
  forbidOnly: !!process.env.CI,
  // Zero retries: the suite is deterministic (stubbed model, fake sandbox, no
  // time-based waits), so a failure must always be a real regression.
  retries: 0,
  workers: 1,
  reporter: process.env.CI ? "github" : "list",
  // Next.js compiles routes on first request. The default 5s assertion budget is
  // routinely exceeded by that first cold compile, so give interactions and
  // whole tests a budget that reflects compilation rather than UI latency.
  timeout: 60_000,
  expect: { timeout: 15_000 },
  globalSetup: "./e2e/global-setup.ts",
  use: {
    baseURL: WEB_URL,
    actionTimeout: 15_000,
    navigationTimeout: 45_000,
    // There are no retries: what a failure on CI did on the network is only in its trace.
    trace: process.env.CI ? "retain-on-failure" : "off",
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
  ],
  webServer: process.env.PLAYWRIGHT_TEST_BASE_URL
    ? undefined
    : [
        {
          command: `uv run python apps/web/e2e/support/fake_services.py ${SERVICES_PORT}`,
          url: `${SERVICES_URL}/health`,
          reuseExistingServer: false,
          timeout: 60000,
          cwd: "../..",
        },
        {
          command: `PYTHONPATH=apps/api/src uv run uvicorn api.main:app --port ${API_PORT}`,
          url: `http://127.0.0.1:${API_PORT}/v1/models`,
          // Always start our own server locally: a stale dev server would run with
          // different env, so reusing one would silently change test behaviour.
          reuseExistingServer: false,
          timeout: 60000,
          cwd: "../..",
          env: {
            // Deterministic model + sandbox: no provider calls, no Docker.
            MAJORDOME_MODEL_STUB: "deterministic",
            DEFAULT_SANDBOX_DRIVER: "fake",
            // In-memory session store by default: the suite needs no database and cannot
            // be affected by a developer's exported DATABASE_URL. Set E2E_DATABASE_URL (the
            // row-level-security application role) and E2E_ADMIN_DATABASE_URL to run the very
            // same suite against a migrated PostgreSQL - the production-like configuration.
            DATABASE_URL: process.env.E2E_DATABASE_URL ?? "",
            ADMIN_DATABASE_URL: process.env.E2E_ADMIN_DATABASE_URL ?? "",
            TEST_DATABASE_URL: "",
            DEV_AUTH_BYPASS: "true",
            // Specs act as other members through identity headers; on PostgreSQL their user
            // rows must exist (sessions reference users), so unknown identities are created.
            MAJORDOME_AUTO_PROVISION_TENANTS: "true",
            // Password accounts are kept in PostgreSQL only.
            LOCAL_AUTH_ENABLED: process.env.E2E_DATABASE_URL ? "true" : "",
            // The MCP runner started below: command (stdio) servers are exercised for real.
            MCP_RUNNER_URL,
            MCP_RUNNER_TOKEN: "e2e-runner-token-0123456789",
            // The forges and chat platforms, faked by the server above.
            GITLAB_URL: SERVICES_URL,
            GITLAB_WEBHOOK_SECRET: "e2e-gitlab-secret",
            BITBUCKET_API_URL: `${SERVICES_URL}/2.0`,
            BITBUCKET_WEBHOOK_SECRET: "e2e-bitbucket-secret",
            MATTERMOST_URL: `${SERVICES_URL}/mattermost`,
            MATTERMOST_BOT_TOKEN: "e2e-chat-token",
            DISCORD_API_URL: `${SERVICES_URL}/discord`,
            DISCORD_BOT_TOKEN: "e2e-chat-token",
          },
        },
        {
          command: "uv run python -m mcp_runner",
          url: `${MCP_RUNNER_URL}/health`,
          reuseExistingServer: false,
          timeout: 60000,
          cwd: "../..",
          env: {
            MCP_RUNNER_TOKEN: "e2e-runner-token-0123456789",
            MCP_RUNNER_LISTEN_PORT: String(MCP_RUNNER_PORT),
            MCP_RUNNER_CACHE_DIR: `/tmp/majordome-e2e-mcp-volume-${MCP_RUNNER_PORT}`,
            MCP_RUNNER_WORK_DIR: `/tmp/majordome-e2e-mcp-work-${MCP_RUNNER_PORT}`,
          },
        },
        {
          command: PRODUCTION ? SERVE_PRODUCTION : `pnpm exec next dev -p ${WEB_PORT}`,
          url: `http://localhost:${WEB_PORT}`,
          // Also always fresh: the app must run with PLAYWRIGHT_TEST=true, so a
          // pre-existing dev server without it would redirect every test to /login.
          reuseExistingServer: false,
          timeout: PRODUCTION ? 300_000 : 60_000,
          env: {
            PLAYWRIGHT_TEST: "true",
            NEXTAUTH_URL: `http://localhost:${WEB_PORT}`,
            // The app proxies to, and its browser socket dials, the API this run started.
            BACKEND_INTERNAL_URL: `http://127.0.0.1:${API_PORT}`,
            NEXT_PUBLIC_WS_URL: `ws://localhost:${API_PORT}`,
            NEXTAUTH_SECRET: "test-secret-at-least-thirty-two-chars-long",
          },
        },
      ],
});
