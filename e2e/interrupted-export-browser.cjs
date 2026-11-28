// Cancel an in-progress native download after bytes arrive, then retry its original URL.
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const { createHash } = require("node:crypto");
const { chromium } = require("playwright-core");

(async () => {
  const [origin, jobPath, out, temporary] = process.argv.slice(2);
  assert.equal(new URL(origin).hostname, "127.0.0.1");
  const job = JSON.parse(await fs.readFile(jobPath, "utf8"));
  const url = origin + "/api/export/jobs/" + job.jobId + "/download";
  await fs.mkdir(temporary, {recursive:true});
  await fs.mkdir(out, {recursive:true});
  const browser = await chromium.launch({executablePath: process.env.MONITOR_CHROME_PATH, downloadsPath: temporary});
  try {
    const context = await browser.newContext({acceptDownloads:true});
    await context.addCookies([{name:"demo_monitor_session", value:"local-admin", url:origin, httpOnly:true}]);
    const page = await context.newPage();
    await page.goto(origin + "/openapi.json");
    const browserProtocol = await browser.newBrowserCDPSession();
    const tabProtocol = await context.newCDPSession(page);
    const {targetInfo} = await tabProtocol.send("Target.getTargetInfo");
    await browserProtocol.send("Browser.setDownloadBehavior", {behavior:"allowAndName", browserContextId:targetInfo.browserContextId,
                                                              downloadPath:temporary, eventsEnabled:true});
    await page.evaluate(href => {
      const link = document.createElement("a");
      link.id = "saved-download"; link.href = href; link.textContent = "CSVを取得"; document.body.prepend(link);
    }, url);
    const opened = () => Promise.all([page.waitForEvent("download"),page.locator("#saved-download").evaluate(link => link.click())]).then(([download])=>download);
    let guid;
    browserProtocol.on("Browser.downloadWillBegin", e=>{if (e.url === url) guid=e.guid;});
    const partial = new Promise((resolve,reject)=>{
      const timer=setTimeout(()=>reject(Error("no partial native download observed")),60000);
      browserProtocol.on("Browser.downloadProgress",e=>{
        if(e.guid===guid && e.state==="inProgress" && e.receivedBytes>0 && e.receivedBytes<job.bytes) {
          clearTimeout(timer); resolve(e.receivedBytes);
        }
      });
    });
    const [file, receivedBytes] = await Promise.all([opened(),partial]);
    await file.cancel();
    assert.equal(await file.failure(), "canceled");
    const retry = await opened();
    assert.equal(await retry.failure(), null);
    assert.equal(retry.suggestedFilename(), job.filename);
    const dest = path.join(out,"retried-summary.csv");
    await retry.saveAs(dest);
    const bytes = await fs.readFile(dest);
    assert.equal(bytes.length,job.bytes);
    const digest=createHash("sha256").update(bytes).digest("hex");
    assert.equal(digest,job.sha256);
    await fs.writeFile(path.join(out,"interrupted-export.json"),JSON.stringify({
      chromium:browser.version(), nativeInterrupted:true, receivedBytesBeforeCancel:receivedBytes, failedDownload:await file.failure(),
      originalUrl:url, retryUrl:retry.url(), bytes:bytes.length, sha256:digest, filename:retry.suggestedFilename(), rows:job.rows,
    },null,2)+"\n");
    assert.equal(retry.url(),url);
  } finally { await browser.close(); }
})().catch(e=>{console.error(e);process.exitCode=1;});
