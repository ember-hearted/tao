"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const http = require("node:http");
const fs = require("node:fs");
const path = require("node:path");

test("extension errors from settings toast once per pass and again after changes", async () => {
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
      const base = {
        provider: "local", model: "a", thinking: "low", approval: "ask",
        approval_locked: false, tool_labels: {}, quick_actions: [],
        formats: ["ag-ui"], format: "ag-ui",
      };
      const calls = [];
      const original = showToast;
      showToast = (text, isError) => {
        calls.push([text, isError]);
        original(text, isError);
      };
      const first = { path: "/opt/bad.py", error: "RuntimeError: 坏了" };
      postJson = async () => ({
        ...base,
        extension_errors: [first, { path: 3, error: "skip" }, { path: "/opt/other.py" }, "junk"],
      });
      notifiedExtensionErrors = new Set();
      await loadSettingsSummary();
      const firstPass = calls.slice();
      await loadSettingsSummary();
      const repeatPass = calls.slice();
      postJson = async () => ({ ...base, extension_errors: [{ path: first.path, error: "语法错误" }] });
      await loadSettingsSummary();
      const changedPass = calls.slice();
      postJson = async () => ({ ...base, extension_errors: "坏数据" });
      await loadSettingsSummary();
      const malformedPass = calls.slice();
      const clearedSize = notifiedExtensionErrors.size;
      postJson = async () => ({ ...base, extension_errors: [first] });
      await loadSettingsSummary();
      const reappearedPass = calls.slice();
      return { firstPass, repeatPass, changedPass, malformedPass, clearedSize, reappearedPass };
    })()`);
    const expectedFirst = ["扩展加载失败: /opt/bad.py: RuntimeError: 坏了", true];
    assert.deepEqual(result.firstPass, [expectedFirst]);
    assert.deepEqual(result.repeatPass, [expectedFirst]);
    assert.deepEqual(result.changedPass, [expectedFirst, ["扩展加载失败: /opt/bad.py: 语法错误", true]]);
    assert.deepEqual(result.malformedPass, [expectedFirst, ["扩展加载失败: /opt/bad.py: 语法错误", true]]);
    assert.equal(result.clearedSize, 0);
    assert.deepEqual(result.reappearedPass, [
      expectedFirst,
      ["扩展加载失败: /opt/bad.py: 语法错误", true],
      expectedFirst,
    ]);
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
});
