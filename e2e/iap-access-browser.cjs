// Run against e2e.iap_access_fixture with an isolated, loopback Firestore emulator.
const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const {chromium, expect:baseExpect} = require("playwright/test");
const expect = baseExpect.configure({timeout: 60000});

async function main() {
  const port = process.env.MONITOR_LOCAL_PORT;
  assert(/^\d+$/.test(port));
  const ledger = process.env.MONITOR_IAP_FIXTURE_LEDGER, out = process.argv[2];
  assert(ledger && out);
  const marker = ext => ledger.replace(/\.json$/,ext);
  const browser = await chromium.launch({executablePath:process.env.MONITOR_CHROMIUM_EXECUTABLE});
  const baseURL = "http://127.0.0.1:"+port;
  const ctx = await browser.newContext({baseURL, viewport:{width:1280,height:840},
      extraHTTPHeaders:{"x-monitor-admin-email":"admin@example.invalid"}});
  const policy = async () => {
    const result = await ctx.request.get("/__fixture__/policy");
    assert.equal(result.status(), 200);
    return result.json();
  };
  const page = await ctx.newPage(), errors = [], verified = {};
  page.setDefaultTimeout(90000);
  page.on("pageerror",e=>errors.push(e.message));
  const dialog = page.locator("#iapSyncDialog");
  const userForm = page.locator("#userForm");

  async function fillNewUser(email, name = "連携検証 "+email.split("@")[0]) {
    await page.locator("#newUser").click();
    await userForm.locator("[name=name]").fill(name);
    await userForm.locator("[name=email]").fill(email);
    await userForm.locator("[name=role]").selectOption("社員MR");
    await userForm.locator("[name=department]").selectOption("MR(DM)");
    await userForm.locator("[name=workplace]").fill("新潟");
    await userForm.locator("[name=workplace]").press("Tab");
    await userForm.locator("[name=mr_experience]").fill("1年");
  }
  async function submitNewUser() {
    const result = page.waitForResponse(r=>new URL(r.url()).pathname==="/api/admin/users" && r.request().method()==="POST");
    await userForm.locator("[type=submit]").click();
    return result;
  }
  async function create(email, name) {
    await fillNewUser(email, name);
    const response = await submitNewUser();
    assert(response.ok(),await response.text());
    return response.json();
  }
  async function state(expected,id) {
    await expect(dialog).toHaveAttribute("data-state",expected);
    return (await ctx.request.get("/api/admin/iap-sync/"+id)).json();
  }
  async function close() { await page.locator("#iapSyncClose").click(); await expect(dialog).toBeHidden(); }
  async function deletePrompt(email) {
    const edit = page.locator("tr").filter({has:page.getByText(email,{exact:true})}).locator("[data-edit-user]");
    if (!await userForm.isVisible()) await edit.click();
    await page.locator("#deleteUser").click();
    await expect(page.locator("#deleteUserForm")).toContainText(email);
    await expect(page.locator("#deleteUserDescription")).toContainText("lcs-rag-app");
  }

  try {
    const ordinary = await browser.newContext({baseURL,extraHTTPHeaders:{"x-monitor-admin-email":"ordinary@example.invalid"}});
    assert.equal((await ordinary.request.get("/api/admin/iap-sync")).status(),403);
    await ordinary.close();
    await page.goto("/dashboard?page=management",{waitUntil:"commit"});
    const email = "new@example.invalid";
    await fillNewUser(email);
    const accessToggle = userForm.getByRole("checkbox", { name:"このユーザーに利用を許可する" });
    const scope = userForm.locator("#scopeImpact");
    await expect(userForm.getByRole("checkbox")).toHaveCount(1);
    await expect(accessToggle).toBeChecked();
    await expect(scope).toHaveText("全体サマリーとユーザー分析に含まれます。");
    await userForm.locator("[name=role]").selectOption("本部メンバー");
    for (const department of ["DM本社", "ヘルスケア本社"]) {
      await userForm.locator("[name=department]").selectOption(department);
      await expect(scope).toHaveText("ユーザー分析に含まれ、全体サマリーには含まれません。");
      await expect(accessToggle).toBeChecked();
    }
    await userForm.locator("[name=department]").selectOption("管理者");
    await expect(scope).toHaveText("全体サマリーとユーザー分析の対象外です。");
    await expect(accessToggle).toBeChecked();
    await userForm.locator("[name=role]").selectOption("社員MR");
    await userForm.locator("[name=department]").selectOption("MR(DM)");
    await accessToggle.uncheck();
    await expect(scope).toHaveText("全体サマリーとユーザー分析の対象外です。");
    const previewRequests = [];
    const recordPreview = request => {
      if (new URL(request.url()).pathname === "/api/admin/scope-preview") previewRequests.push(request.method());
    };
    page.on("request", recordPreview);
    const enableState = await accessToggle.evaluate(input => {
      input.click();
      return { checked: input.checked, saveEnabled: !input.form.querySelector("[type=submit]").disabled };
    });
    assert.deepEqual(enableState, { checked:true, saveEnabled:true });
    await userForm.locator("[name=mr_experience]").fill("1年");
    await expect(scope).toHaveText("全体サマリーとユーザー分析に含まれます。");
    page.off("request", recordPreview);
    assert.deepEqual(previewRequests, []);
    verified.scopePreview = {activeHeadquartersSummary:false, dmAndHealthcareIndividual:true, activeAdministratorIndividual:false};
    verified.reenableReadyOnClick = enableState.saveEnabled;
    verified.preflight = {};
    for (const fault of ["job", "account", "database", "invoker"]) {
      await fs.writeFile(marker(".misconfigured"),fault);
      const blocked = await submitNewUser();
      assert.equal(blocked.status(),503);
      assert.equal((await blocked.json()).detail.code,"iap_job_unavailable");
      await expect(page.locator("#userFormError")).toContainText("今回は変更していません");
      const users = await (await ctx.request.get("/api/admin/users")).json();
      assert(!users.users.some(u=>u.email===email));
      const all = await (await ctx.request.get("/api/admin/iap-sync?open_only=false")).json();
      assert.deepEqual(all.operations,[]);
      assert.deepEqual((await policy()).events,[]);
      verified.preflight[fault] = {status:503, rosterSaved:false, queued:false};
    }
    await fs.unlink(marker(".misconfigured"));
    await fs.writeFile(marker(".no-wake"),"simulate unavailable dispatch after commit");
    const accepted = await submitNewUser();
    assert.equal(accepted.status(),201);
    const added = await accepted.json();
    assert(added.iapSync.id);
    await expect(dialog).toHaveAttribute("data-state","pending");
    await expect(page.locator("#iapSyncStatus")).toContainText("処理が始まったか確認できませんでした");
    verified.dispatchPending = await dialog.innerText();
    await fs.unlink(marker(".no-wake"));
    await page.locator("#iapSyncRetry").click();
    let outcome = await state("done",added.iapSync.id);
    assert.equal(outcome.actions[0].outcome,"granted");
    await expect(dialog.getByRole("status").locator(".iapState")).toHaveText("IAP の利用者一覧に追加しました");
    verified.newGrant = await dialog.innerText();
    await page.screenshot({path:path.join(out,"new-grant.png")});
    await close();

    await page.locator("#userStatus").selectOption("all");
    for (const enabled of [false, true]) {
      await page.locator("tr").filter({has:page.getByText(email,{exact:true})}).locator("[data-edit-user]").click();
      await accessToggle.setChecked(enabled);
      const changed = page.waitForResponse(r=>r.request().method()==="PATCH" && new URL(r.url()).pathname.startsWith("/api/admin/users/"));
      await userForm.locator("[type=submit]").click();
      const response = await changed;
      assert(response.ok(),await response.text());
      const saved = await response.json();
      assert.equal(saved.isActive,enabled);
      assert.equal(saved.managementRef,added.managementRef);
      const receipt = await state("done",saved.iapSync.id);
      assert.equal(receipt.actions[0].grant,enabled);
      assert.equal(receipt.actions[0].outcome,enabled ? "granted" : "revoked");
      const direct = (await policy()).policy.bindings.flatMap(b=>b.members);
      assert.equal(direct.includes("user:"+email),enabled);
      assert(direct.includes("group:unchanged@example.invalid"));
      await close();
    }
    verified.deactivatedAndReactivated = true;

    const before = await policy();
    const existing = await create("existing@example.invalid");
    outcome = await state("done",existing.iapSync.id);
    assert.equal(outcome.actions[0].outcome,"already_granted");
    assert.equal((await policy()).policy.etag,before.policy.etag);
    verified.alreadyGranted = await dialog.innerText();
    await page.screenshot({path:path.join(out,"already-granted.png")});
    await close();

    const duplicate = await create("EXISTING@example.invalid","元の名前は変えない");
    assert.equal(duplicate.registrationOutcome,"already_registered");
    assert.equal(duplicate.name,existing.name);
    assert.equal(duplicate.managementRef,existing.managementRef);
    outcome = await state("done",duplicate.iapSync.id);
    assert.equal(outcome.actions[0].outcome,"already_granted");
    const duplicateTitle = "このメールアドレスはすでに登録されています。";
    await expect(dialog.getByRole("heading")).toHaveText(duplicateTitle);
    await expect(page.getByText(duplicateTitle,{exact:true})).toHaveCount(1);
    const duplicateCheck = dialog.getByRole("status");
    await expect(duplicateCheck.locator(".iapAccessEmail")).toHaveText("existing@example.invalid");
    await expect(duplicateCheck.locator(".iapState")).toHaveText("利用権限を確認しました（変更なし）");
    verified.duplicateRoster = await dialog.innerText();
    assert.equal((await policy()).policy.etag,before.policy.etag);
    await close();
    await deletePrompt("new@example.invalid");
    await page.screenshot({path:path.join(out,"confirm-removal.png")});
    await page.locator("#cancelDeleteUser").click();
    assert.equal((await policy()).policy.etag,before.policy.etag);
    await deletePrompt("new@example.invalid");
    await fs.writeFile(marker(".misconfigured"),"account");
    const rejectedDelete = page.waitForResponse(r=>r.request().method()==="DELETE");
    await page.locator("#confirmDeleteUser").click();
    assert.equal((await rejectedDelete).status(),503);
    await expect(page.locator("#deleteUserError")).toContainText("今回は変更していません");
    await expect(page.locator("#confirmDeleteUser")).toBeEnabled();
    const afterRejectedDelete = await (await ctx.request.get("/api/admin/users")).json();
    assert(afterRejectedDelete.users.some(row=>row.email===email && row.isActive));
    await fs.unlink(marker(".misconfigured"));
    const removed = page.waitForResponse(r=>r.request().method()==="DELETE" && new URL(r.url()).pathname.startsWith("/api/admin/users/"));
    await page.locator("#confirmDeleteUser").click();
    const removal = await removed;
    assert(removal.ok(), await removal.text());
    outcome = await state("done",(await removal.json()).iapSync.id);
    assert.equal(outcome.actions[0].outcome,"revoked");
    await expect(dialog.getByRole("status").locator(".iapState")).toHaveText("lcs-rag-app の利用者一覧から削除しました");
    verified.revocation = await dialog.innerText();
    await close();

    const archived = await create("new@example.invalid","再登録確認");
    assert.equal(archived.registrationOutcome,"already_archived");
    assert.equal(archived.iapSync,null);
    await expect(dialog).toHaveAttribute("data-state","recorded");
    verified.alreadyArchived = await dialog.innerText();
    await close();

    await deletePrompt("employee-b@example.invalid");
    const absent = page.waitForResponse(r=>r.request().method()==="DELETE" && new URL(r.url()).pathname.startsWith("/api/admin/users/"));
    await page.locator("#confirmDeleteUser").click();
    const absentUser = await (await absent).json();
    outcome = await state("done",absentUser.iapSync.id);
    assert.equal(outcome.actions[0].outcome,"already_absent");
    verified.alreadyAbsent = await dialog.innerText();
    await close();
    await fs.writeFile(marker(".deny"),"simulate missing permission");
    const delayed = await create("retry@example.invalid");
    await state("failed",delayed.iapSync.id);
    verified.failure = await dialog.innerText();
    await page.screenshot({path:path.join(out,"retryable-failure.png")});
    await fs.unlink(marker(".deny"));
    await page.locator("#iapSyncRetry").click();
    outcome = await state("done",delayed.iapSync.id);
    assert.equal(outcome.actions[0].outcome,"granted");
    const final = await policy();
    const members = final.policy.bindings.flatMap(b=>b.members);
    assert.deepEqual(members.sort(),["group:unchanged@example.invalid","user:existing@example.invalid","user:retry@example.invalid"]);
    assert.equal(final.events.filter(v=>v==="write").length,5);
    assert.deepEqual(errors,[]);
    await fs.writeFile(path.join(out,"browser-iap-results.json"),JSON.stringify({chromium:browser.version(),
      operations:verified, providerTimeline:final.timeline, writeCount:5, unaffectedGroup:true, productionAccess:false},null,2));
  } finally {
    await browser.close();
    for (const ext of [".pause",".deny",".misconfigured",".no-wake"]) await fs.rm(marker(ext),{force:true});
  }
}
main().catch(error=>{console.error(error);process.exitCode=1;});
