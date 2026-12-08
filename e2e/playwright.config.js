const { defineConfig } = require("@playwright/test");

const workers = Math.max(1, Number.parseInt(process.env.MONITOR_E2E_WORKERS || "1", 10) || 1);
const retries = Math.max(0, Number.parseInt(process.env.MONITOR_E2E_RETRIES || "0", 10) || 0);

module.exports = defineConfig({
  testDir: "./tests",
  timeout: 180000,
  expect: { timeout: 15000 },
  fullyParallel: false,
  workers,
  retries,
  reporter: [["list"]],
  use: {
    baseURL: process.env.MONITOR_E2E_BASE_URL || "http://127.0.0.1:8099",
    extraHTTPHeaders: {
      "x-monitor-admin-email": process.env.MONITOR_E2E_ADMIN_EMAIL || "2401145@tc.terumo.co.jp",
    },
    headless: true,
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
    video: process.env.MONITOR_E2E_VIDEO || "retain-on-failure",
    viewport: { width: 1440, height: 960 },
    ...(process.env.MONITOR_E2E_CHROME_CHANNEL ? { channel: process.env.MONITOR_E2E_CHROME_CHANNEL } : {}),
    ...(process.env.MONITOR_E2E_EXECUTABLE ? { launchOptions: { executablePath: process.env.MONITOR_E2E_EXECUTABLE } } : {}),
  },
});
