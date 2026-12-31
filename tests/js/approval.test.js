"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const http = require("node:http");
const fs = require("node:fs");
const path = require("node:path");

test("approval pickers inherit scoped defaults, preserve legacy values and accept model changes", async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = http.createServer((req, res) => {
    const file = req.url === "/" ? "index.html" : path.basename(req.url);
    const type = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css" }[path.extname(file)];
    if (!type) return res.writeHead(404).end();
    res.setHeader("Content-Type", type + "; charset=utf-8");
    fs.createReadStream(path.join(__dirname, "../../src/app/static", file)).pipe(res);
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  let page;
  try {
    page = await launchPage({
      url: `http://127.0.0.1:${server.address().port}/`,
      readyExpression: "typeof source !== 'undefined' && source !== null",
    });
    const result = await evaluate(page.cdp, `(async () => {
      const settings = { approval: 'ask', default_approval: 'allow', approval_locked: false,
        auto_review: true,
        formats: ['ag-ui'], format: 'ag-ui', provider: 'local', model: 'a', thinking: 'low' };
      const changes = [];
      postJson = async (url, payload) => {
        if (Object.keys(payload).length) changes.push([url, payload]);
        return Object.assign(settings, payload);
      };
      getJson = async () => ({ providers: [{ id: 'local', models: [{ id: 'a' }, { id: 'b' }] }] });
      setBusy(true);
      await openSettings();
      const values = id => [...document.querySelectorAll('#' + id + '-options [role=option]')].map(row => row.dataset.value);
      const session = values('approval');
      const defaults = values('default-approval');
      const labels = [...document.querySelectorAll('#approval-options [role=option], #default-approval-options [role=option]')].map(row => row.textContent.trim());
      const current = [approvalPicker.value, defaultApproval.value];
      const tips = [...document.querySelectorAll('#default-approval-options [role=option]')].map(row => row.dataset.tip);
      const notes = settingsPanel.querySelectorAll('.field__note').length;
      const paragraphs = [...settingsPanel.querySelectorAll('p')].map(row => row.className);
      const eyebrow = settingsPanel.querySelector('.settings__eyebrow');
      const eyebrowInSide = Boolean(eyebrow && eyebrow.closest('.settings__side'));
      const mainEyebrows = settingsPanel.querySelectorAll('.settings__main .settings__eyebrow').length;
      const autoReviewChecked = settingsPanel.querySelector('[data-setting="auto_review"]').checked;
      settingsPanel.close();
      await openModelMenu();
      modelMenuModels.querySelector('[aria-pressed=false]').click();
      await Promise.resolve();
      modelMenuThinking.querySelector('[data-thinking=high]').click();
      await Promise.resolve();
      syncApproval({ approval: 'ask', approval_locked: false, auto_review: false });
      const hidden = values('approval');
      fileSession = 'session-a';
      document.querySelector('#approval-options [data-value="workspace-write"]').click();
      await Promise.resolve();
      syncApproval({ approval: 'auto-review', approval_locked: false, auto_review: false });
      const currentHidden = values('approval');
      syncApproval({ approval: 'full-access', approval_locked: true, auto_review: true });
      return { session, defaults, labels, current, tips, notes, paragraphs, eyebrowInSide, mainEyebrows,
        autoReviewChecked, hidden, currentHidden, changes, locked: approvalPicker.disabled,
        selected: approvalPicker.value, modes: values('approval') };
    })()`);
    const modes = ["read-only", "workspace-write", "bypass", "auto-review"];
    assert.deepEqual(result.session, [...modes, "ask"]);
    assert.deepEqual(result.defaults, [...modes, "allow"]);
    assert.deepEqual(result.current, ["ask", "allow"]);
    assert.ok(result.labels.includes("自动审批"));
    assert.ok(result.labels.includes("工作区放行"));
    assert.ok(result.labels.includes("完全放开"));
    assert.doesNotMatch(result.labels.join(" "), /兼容|实验|完全访问|自动审查|工作区写入/);
    assert.ok(result.tips.some(tip => /高危/.test(tip) && /额度/.test(tip)));
    assert.equal(result.notes, 0);
    assert.ok(result.paragraphs.every(cls =>
      cls === "settings__eyebrow" || cls === "settings__section-title" || cls === "settings__error"));
    assert.equal(result.eyebrowInSide, true);
    assert.equal(result.mainEyebrows, 0);
    assert.deepEqual(result.changes, [
      ["/api/settings", { provider: "local", model: "b" }],
      ["/api/settings", { thinking: "high" }],
      ["/api/settings", { approval: "workspace-write", session_id: "session-a" }],
    ]);
    assert.equal(result.locked, true);
    assert.equal(result.selected, "bypass");
    assert.deepEqual(result.modes, modes);
    assert.equal(result.autoReviewChecked, true);
    assert.deepEqual(result.hidden, ["read-only", "workspace-write", "bypass", "ask"]);
    assert.deepEqual(result.currentHidden, [...modes]);
    const inheritance = await evaluate(page.cdp, `(async () => {
      const state = {
        default_approval: "workspace-write", workspace_approval: "inherit", session_approval: "inherit",
        approval: "workspace-write", approval_locked: false, auto_review: false,
        provider: "local", model: "a", format: "ag-ui", formats: ["ag-ui"],
      };
      const updates = [];
      postJson = async (url, payload) => {
        if (Object.keys(payload).length) updates.push(payload);
        if (payload.default_approval) state.default_approval = payload.default_approval;
        if (payload.workspace_approval) state.workspace_approval = payload.workspace_approval;
        if (payload.approval) state.session_approval = payload.approval;
        state.approval = [state.session_approval, state.workspace_approval, state.default_approval]
          .find(value => value !== "inherit");
        return { ...state };
      };
      const pick = (id, value) => {
        byId(id).click();
        byId(id + "-options").querySelector('[data-value="' + value + '"]').click();
      };
      const controls = [byId("default-approval"), byId("workspace-approval"), byId("approval")];
      await openSettings();
      const values = controls.map(button => button.value);
      const captions = controls.map(button => button.textContent.trim());
      const offered = controls.map(button =>
        [...byId(button.id + "-options").children].map(row => row.dataset.value));
      byId("auto-review").click();
      const enabled = controls.slice(0, 2).map(button =>
        !!byId(button.id + "-options").querySelector('[data-value="auto-review"]'));
      byId("auto-review").click();
      pick("default-approval", "read-only");
      const preview = controls[1].textContent.trim();
      pick("workspace-approval", "bypass");
      await saveSettings();
      const inherited = [controls[2].value, controls[2].textContent.trim(), controls[2].dataset.mode];
      pick("approval", "bypass");
      await Promise.resolve();
      await openSettings();
      pick("workspace-approval", "inherit");
      await saveSettings();
      const pinned = controls[2].value;
      pick("approval", "inherit");
      await Promise.resolve();
      const reset = [controls[2].value, controls[2].textContent.trim(), controls[2].dataset.mode];
      state.approval_locked = true;
      await openSettings();
      const locked = controls.map(button => button.disabled);
      settingsPanel.close();
      return { values, captions, offered, enabled, preview, inherited, pinned, reset, locked, updates };
    })()`);
    const normal = ["read-only", "workspace-write", "bypass"];
    assert.deepEqual(inheritance.offered, [normal, ["inherit", ...normal], ["inherit", ...normal]]);
    assert.deepEqual(inheritance.enabled, [true, true]);
    assert.deepEqual(inheritance.values, ["workspace-write", "inherit", "inherit"]);
    assert.deepEqual(inheritance.captions, ["工作区放行", "继承 · 工作区放行", "继承 · 工作区放行"]);
    assert.equal(inheritance.preview, "继承 · 只读");
    assert.deepEqual(inheritance.inherited, ["inherit", "继承 · 完全放开", "bypass"]);
    assert.equal(inheritance.pinned, "bypass");
    assert.deepEqual(inheritance.reset, ["inherit", "继承 · 只读", "read-only"]);
    assert.deepEqual(inheritance.locked, [true, true, true]);
    const [both, pin, workspace, reset] = inheritance.updates;
    assert.equal(both.default_approval, "read-only");
    assert.equal(both.workspace_approval, "bypass");
    assert.deepEqual(pin, { approval: "bypass", session_id: "session-a" });
    assert.equal(workspace.workspace_approval, "inherit");
    assert.ok(!("default_approval" in workspace));
    assert.deepEqual(reset, { approval: "inherit", session_id: "session-a" });
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
});
