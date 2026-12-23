"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const http = require("node:http");
const fs = require("node:fs");
const path = require("node:path");

test("running session shows four modes, preserves legacy values and accepts model changes", async () => {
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
      settingsPanel.close();
      await openModelMenu();
      modelMenuModels.querySelector('[aria-pressed=false]').click();
      await Promise.resolve();
      modelMenuThinking.querySelector('[data-thinking=high]').click();
      await Promise.resolve();
      syncApproval({ approval: 'full-access', approval_locked: true });
      return { session, defaults, labels, current, tips, changes, locked: approvalPicker.disabled,
        selected: approvalPicker.value, modes: values('approval') };
    })()`);
    const modes = ["read-only", "workspace-write", "bypass", "auto-review"];
    assert.deepEqual(result.session, [...modes, "ask"]);
    assert.deepEqual(result.defaults, [...modes, "allow"]);
    assert.deepEqual(result.current, ["ask", "allow"]);
    assert.ok(result.labels.includes("自动审查"));
    assert.ok(result.labels.includes("完全放开"));
    assert.doesNotMatch(result.labels.join(" "), /兼容|实验|完全访问/);
    assert.ok(result.tips.some(tip => /误放行.*不能替代沙箱/.test(tip)));
    assert.deepEqual(result.changes, [
      ["/api/settings", { provider: "local", model: "b" }],
      ["/api/settings", { thinking: "high" }],
    ]);
    assert.equal(result.locked, true);
    assert.equal(result.selected, "bypass");
    assert.deepEqual(result.modes, modes);
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
});
