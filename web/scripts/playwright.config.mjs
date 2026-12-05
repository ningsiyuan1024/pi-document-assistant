import { defineConfig } from "@playwright/test";
import { fileURLToPath } from "node:url";

const api = `http://127.0.0.1:${process.env.SMOKE_API_PORT}`;
const ui = `http://127.0.0.1:${process.env.SMOKE_WEB_PORT}`;
export default defineConfig({
  testDir: ".",
  testMatch: ["browser-smoke.mjs", "loop-page-smoke.mjs"],
  outputDir: process.env.SMOKE_OUTPUT,
  workers: 1,
  timeout: 90000,
  expect: { timeout: 15000 },
  reporter: "list",
  use: {
    baseURL: ui, channel: process.env.SMOKE_BROWSER_CHANNEL || undefined,
    viewport: { width: 1440, height: 1000 }, screenshot: "only-on-failure", trace: "retain-on-failure",
  },
  webServer: [
    {
      command: `python -m scripts.local_demo --port ${process.env.SMOKE_API_PORT}`,
      cwd: fileURLToPath(new URL("../../backend/", import.meta.url)),
      url: `${api}/readyz`, timeout: 120000, env: { PYTHONUTF8: "1" },
    },
    {
      command: `node node_modules/next/dist/bin/next dev --hostname 127.0.0.1 --port ${process.env.SMOKE_WEB_PORT}`,
      cwd: process.env.SMOKE_WEB,
      url: ui, timeout: 180000, env: { BACKEND_URL: api, NEXT_TELEMETRY_DISABLED: "1" },
    },
  ],
});
