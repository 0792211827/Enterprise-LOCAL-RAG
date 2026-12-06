import { defineConfig } from "@playwright/test";

// Browser login checks against a running production stack. Started by deploy/smoke/run.sh, which sets the
// SMOKE_* variables, runs it with the frontend's Playwright and points NODE_PATH at frontend/node_modules.
export default defineConfig({
  testDir: ".",
  testMatch: /login\.spec\.ts/,
  outputDir: process.env.SMOKE_PW_OUTPUT ?? "./test-results",
  workers: 1,
  retries: 0,
  timeout: 120_000,
  expect: { timeout: 30_000 },
  reporter: [["list"]],
  use: {
    baseURL: process.env.SMOKE_URL,
    // IP installs use Caddy's internal CA, which the browser does not trust.
    ignoreHTTPSErrors: true,
    trace: "retain-on-failure",
  },
});
