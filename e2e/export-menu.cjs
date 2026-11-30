function reportOption(page, kind) {
  return page.locator(`#exportMenuDialog [data-export-kind="${kind}"]`);
}

async function chooseReport(page, kind) {
  await page.locator("#exportMenuButton").click();
  await reportOption(page, kind).click();
}

module.exports = { reportOption, chooseReport };
