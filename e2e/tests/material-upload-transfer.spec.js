const { test, expect } = require("@playwright/test");

// Inject the upload events so a multi-minute connection can be tested on the browser clock.
async function startTransfer(page) {
  await page.route("**/material-transfer-clock", route => route.fulfill({contentType:"text/html", body:"<!doctype html>"}));
  await page.clock.install({time:new Date("2026-11-01T00:00:00Z")});
  await page.goto("/material-transfer-clock");
  await page.clock.pauseAt(new Date("2026-11-01T01:00:00Z"));
  await page.evaluate(async () => {
    const {MaterialUploads} = await import("/dashboard-assets/pages/materialUploads.js");
    const controller = new AbortController();
    const state = window.transferTest = {outcome:"pending", aborts:0, progress:[]};
    const uploads = new MaterialUploads(controller.signal, {
      onTransfer: (id, loaded) => state.progress.push(loaded),
    });
    const v = {signal: controller.signal, controller, library:{id:"test",bu:"lcs"}, activeFile:"file-1"};
    uploads.view = v;
    window.XMLHttpRequest = class {
      constructor() { this.upload = {}; this.timeout = 0; }
      open() {}
      setRequestHeader() {}
      send() {
        state.totalTimeout = this.timeout;
        state.sendProgress = bytes => this.upload.onprogress(new ProgressEvent("progress", {lengthComputable:true,loaded:bytes,total:10}));
        state.sentBody = () => this.upload.onload?.();
        state.acknowledge = () => { this.status = 200; this.response = {stored:true}; this.onload(); };
      }
      abort() { state.aborts++; this.onabort(); }
    };
    state.leaveLibrary = () => uploads.close();
    uploads.transfer(v, "/batch/files/file-1", {fileId:"file-1"}, new Blob(["0123456789"]))
      .then(result => state.outcome = result.stored ? "stored" : "unexpected", error => state.outcome = error.message);
  });
}

test("an upload can keep progressing past two minutes and then receive its storage receipt", async ({page}) => {
  await startTransfer(page);
  for (const loaded of [2, 5, 10]) {
    await page.clock.fastForward(90_000);
    await page.evaluate(n => window.transferTest.sendProgress(n), loaded);
  }
  await page.evaluate(() => window.transferTest.sentBody());
  await page.clock.fastForward(115_000);
  await page.evaluate(() => window.transferTest.acknowledge());
  await page.clock.fastForward(125_000);
  expect(await page.evaluate(() => {
    const {outcome, totalTimeout, aborts, progress} = window.transferTest;
    return {outcome, totalTimeout, aborts, progress};
  })).toEqual({outcome:"stored",totalTimeout:0,aborts:0,progress:[2,5,10]});
});

for (const scenario of ["stalled", "awaiting receipt", "leaving library"]) {
  test(`upload cleanup when ${scenario}`, async ({page}) => {
    await startTransfer(page);
    await page.evaluate(() => window.transferTest.sendProgress(4));
    await page.clock.fastForward(80_000);
    if (scenario === "stalled") await page.evaluate(() => window.transferTest.sendProgress(4));
    if (scenario === "awaiting receipt") await page.evaluate(() => {
      window.transferTest.sendProgress(10); window.transferTest.sentBody();
    });
    if (scenario === "leaving library") await page.evaluate(() => window.transferTest.leaveLibrary());
    await page.clock.fastForward(41_000);
    expect(await page.evaluate(() => window.transferTest.aborts)).toBe(scenario === "awaiting receipt" ? 0 : 1);
    await page.clock.fastForward(125_000);
    expect(await page.evaluate(() => window.transferTest.aborts)).toBe(1);
    expect(await page.evaluate(() => window.transferTest.outcome)).toContain("通信が途切れました");
  });
}
