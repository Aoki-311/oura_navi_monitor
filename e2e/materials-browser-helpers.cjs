const {expect} = require("playwright/test");

const api = "/api/admin/rag-versions";
const library = "lcs-common-knowledge_1779621304899";
const oldId = "local-annual-2025";
const manifestRoot = "gs://lcs_rag_source/manifests/";
const filename = oldId + ".pdf";

function samplePdf() {
  const objects = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] >>"];
  let text = "%PDF-1.4\n", xref = "xref\n0 4\n0000000000 65535 f \n";
  objects.forEach((obj, i) => {
    xref += String(text.length).padStart(10, "0") + " 00000 n \n";
    text += (i+1) + " 0 obj\n" + obj + "\nendobj\n";
  });
  return Buffer.from(text + xref + "trailer\n<< /Size 4 /Root 1 0 R >>\nstartxref\n" + text.length + "\n%%EOF\n");
}

function replacement(old = oldId, next = "local-annual-2026", newManifest = next) {
  return {library, old_id:old, new_id:next,
    old_manifest:manifestRoot+old+".jsonl", new_manifest:manifestRoot+newManifest+".jsonl"};
}

async function uploadForm(page, file = {name: filename, mimeType:"application/pdf", buffer:samplePdf()}) {
  await page.locator("[name=library]").selectOption(library);
  await page.locator("[name=oldDocument]").selectOption(oldId);
  await page.locator("[name=newFile]").setInputFiles(file);
  await expect(page.locator("#preview")).toBeEnabled();
}

async function command(client, route, body, key) {
  const accepted = await client.post(api+route, {data:body, headers:{"x-command-key":key}});
  expect(accepted.status(), await accepted.text()).toBe(202);
  const receipt = api+"/commands/"+(await accepted.json()).commandId;
  let result;
  await expect.poll(async () => {
    result = await (await client.get(receipt)).json();
    return result.state;
  }, {timeout:90000}).toMatch(/^(done|error)$/);
  return result;
}

module.exports = {api, library, oldId, filename, samplePdf, replacement, uploadForm, command};
