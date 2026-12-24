"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const http = require("node:http");
const fs = require("node:fs");
const path = require("node:path");

test("file settings load on demand, isolate drafts and save picker-only associations", async () => {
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
    await page.cdp.send("Emulation.setDeviceMetricsOverride", {
      width: 320, height: 700, deviceScaleFactor: 1, mobile: false,
    });
    const result = await evaluate(page.cdp, `(async () => {
      const general = { formats: ['ag-ui'], format: 'ag-ui', provider: 'local', model: 'a' };
      const calls = [];
      const app = '/Applications/' + 'LongName'.repeat(10) + '.app';
      let picked = null, fail = true;
      postJson = async (url, payload) => {
        if (url === '/api/settings') return general;
        calls.push([url, structuredClone(payload)]);
        if (url === '/api/files/pick') return { path: picked };
        if (payload.settings && fail) throw new Error('save failed');
        return payload.settings || { default: 'preview', fallback: 'ask', rules: { code: 'system', '.txt': app } };
      };
      getJson = async () => ({ providers: [{ id: 'local', models: [{ id: 'a' }] }] });
      await openSettings();
      const lazy = calls.length === 0;
      await window.openFileSettings();
      const rule = key => byId('file-rule-' + key);
      const choose = async (key, value) => {
        const button = rule(key);
        button.click();
        const list = byId(button.getAttribute('aria-controls'));
        if (list.hidden) throw Error('picker not visible');
        [...list.children].find(row => row.dataset.value === value).click();
        await Promise.resolve();
      };
      const focused = document.activeElement.id;
      const labels = [...byId('settings-pane-files').querySelectorAll('.picker')].map(el => el.labels.length);
      const overflow = settingsBody.scrollWidth - settingsBody.clientWidth;
      await choose('.txt', 'pick');
      const cancelled = rule('.txt').value === app;
      byId('file-extensions').querySelector('button.btn').click();
      await choose('code', '');
      await choose('default', 'system');
      await choose('fallback', 'pick');
      picked = '/bin/editor';
      await choose('fallback', 'pick');
      const add = text => {
        const input = byId('file-extension');
        input.value = text;
        input.dispatchEvent(new Event('input'));
        input.form.requestSubmit();
      };
      add('/bad/path');
      const invalid = !byId('file-extension').validity.valid;
      add(' PDF ');
      await choose('.pdf', 'preview');
      add('.pdf');
      const count = byId('file-extensions').querySelectorAll('.picker').length;
      byId('settings-tab-general').click();
      await saveSettings();
      const retained = settingsPanel.open && !settingsPanes.files.hidden && rule('.pdf').value === 'preview';
      fail = false;
      await saveSettings();
      const closed = !settingsPanel.open;
      await openFileSettings();
      const reset = rule('default').value === 'preview' && !rule('.pdf');
      await saveSettings();
      return { lazy, focused, overflow, labels, cancelled, invalid, count, retained, closed, reset, calls };
    })()`);
    assert.equal(result.lazy, true);
    assert.equal(result.focused, 'settings-tab-files');
    assert.ok(result.overflow <= 1);
    assert.deepEqual(result.labels, Array(10).fill(1));
    assert.equal(result.cancelled, true);
    assert.equal(result.invalid, true);
    assert.equal(result.count, 1);
    assert.equal(result.retained, true);
    assert.equal(result.closed, true);
    assert.equal(result.reset, true);
    const load = ['/api/files/settings', {}];
    const pick = ['/api/files/pick', {}];
    const save = ['/api/files/settings', { settings: {
      default: 'system', fallback: '/bin/editor', rules: { '.pdf': 'preview' },
    } }];
    assert.deepEqual(result.calls, [load, pick, pick, pick, save, save, load]);
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
});
