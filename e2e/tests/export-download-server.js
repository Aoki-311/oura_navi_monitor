// Chromium may send a native attachment GET outside Playwright's page route.
// Serve the real dashboard assets and the prepared test attachment at one origin.
const { test } = require("@playwright/test");
const { createServer } = require("node:http");
const { mkdir, readFile } = require("node:fs/promises");
const path = require("node:path");

const assets = path.resolve(__dirname, "../../frontend");
const mime = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css",
  ".svg": "image/svg+xml", ".json": "application/json", ".png": "image/png" };

const nativeExportTest = test.extend({
  attachmentServer: async ({}, use) => {
    const fixture = { sentAttachments: new Map() };
    const server = createServer(async (request, response) => {
      const url = new URL(request.url, "http://localhost");
      const pathname = url.pathname;
      try {
        if (request.method === "GET" && /^\/api\/export\/jobs\/[\w-]+\/download$/.test(pathname)) {
          const job = fixture.download?.(pathname);
          const token = url.searchParams.get("transfer");
          if (token && !job?.omitReceipt) response.setHeader("Set-Cookie", `monitor_csv_${token}=${job?.status || (job ? 200 : 404)}; Path=/dashboard; SameSite=Strict`);
          if (job?.html) {
            response.writeHead(job.status || 200, {"Content-Type": "text/html; charset=utf-8"}).end(job.html);
            return;
          }
          if (!job || job.status) { response.writeHead(job?.status || 404, {"Content-Type": "text/plain"}).end("Download unavailable"); return; }
          response.writeHead(200, { "Content-Type": "text/csv; charset=utf-8",
            "Content-Disposition": `attachment; filename="${job.filename}"`, "Cache-Control": "no-store" });
          fixture.sentAttachments.set(job.filename, job.csv);
          response.end(job.csv);
          return;
        }
        const file = pathname === "/dashboard" ? path.join(assets, "index.html")
          : pathname.startsWith("/dashboard-assets/") ? path.resolve(assets, "." + pathname.slice("/dashboard-assets".length)) : "";
        if (!file || !file.startsWith(assets + path.sep)) { response.writeHead(404).end(); return; }
        const bytes = await readFile(file);
        response.writeHead(200, { "Content-Type": mime[path.extname(file)] || "application/octet-stream" });
        response.end(bytes);
      } catch { response.writeHead(404).end(); }
    });
    await new Promise((resolve, reject) => server.once("error", reject).listen(0, "127.0.0.1", resolve));
    fixture.url = `http://127.0.0.1:${server.address().port}`;
    try { await use(fixture); }
    finally {
      server.closeAllConnections();
      await new Promise((resolve) => server.close(resolve));
    }
  },
  // Native attachments can outlive their initiating frame. Observe the actual
  // named file in an isolated Chromium profile's download directory.
  nativeDownloadDir: async ({ browser, page }, use, testInfo) => {
    const dir = testInfo.outputPath("native-downloads");
    await mkdir(dir, { recursive: true });
    const tab = await page.context().newCDPSession(page);
    const session = await browser.newBrowserCDPSession();
    try {
      const { targetInfo } = await tab.send("Target.getTargetInfo");
      await session.send("Browser.setDownloadBehavior", {
        behavior: "allow", browserContextId: targetInfo.browserContextId, downloadPath: dir,
      });
      await use(dir);
    } finally {
      await Promise.all([session.detach(), tab.detach()]);
    }
  },
  context: async ({ browser, attachmentServer, viewport, extraHTTPHeaders }, use) => {
    const context = await browser.newContext({ baseURL: attachmentServer.url, viewport, extraHTTPHeaders, acceptDownloads: true });
    try { await use(context); }
    finally { await context.close(); }
  },
  page: async ({ page, attachmentServer }, use) => {
    page.attachmentServer = attachmentServer;
    await use(page);
  },
});
module.exports = { nativeExportTest };
