import { defineConfig, devices } from "@playwright/test";

const apiPort = 8020;
const webPort = 5173;
const apiUrl = `http://127.0.0.1:${apiPort}`;

export default defineConfig({
  testDir: "./e2e",
  fullyParallel: false,
  workers: 1,
  timeout: 45_000,
  expect: { timeout: 12_000 },
  reporter: [["list"]],
  use: {
    ...devices["Desktop Chrome"],
    baseURL: `http://127.0.0.1:${webPort}`,
    channel: process.env.CI ? undefined : "chrome",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  webServer: [
    {
      command: `uv run uvicorn repopilot.main:app --host 127.0.0.1 --port ${apiPort}`,
      cwd: "../backend",
      env: {
        MODEL_PROVIDER: "demo",
        REPOPILOT_DATA_DIR: `/tmp/repopilot-e2e-${process.pid}`,
        UV_CACHE_DIR: "../.cache/uv",
      },
      url: `${apiUrl}/api/health`,
      reuseExistingServer: false,
      timeout: 120_000,
    },
    {
      command: `npm run dev -- --host 127.0.0.1 --port ${webPort}`,
      env: { VITE_API_BASE_URL: apiUrl },
      url: `http://127.0.0.1:${webPort}`,
      reuseExistingServer: false,
      timeout: 120_000,
    },
  ],
});
