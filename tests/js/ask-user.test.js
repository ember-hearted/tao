"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");

const ROOT = path.join(__dirname, "..", "..", "src", "app", "static");
const TYPES = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".svg": "image/svg+xml",
};

function startServer() {
  const server = http.createServer((req, res) => {
    const url = new URL(req.url || "/", "http://127.0.0.1");
    if (url.pathname.startsWith("/api/")) {
      res.writeHead(404, { "content-type": "application/json" });
      res.end("{}");
      return;
    }
    const relative = decodeURIComponent(url.pathname === "/" ? "/index.html" : url.pathname);
    const file = path.normalize(path.join(ROOT, relative));
    if (!file.startsWith(ROOT)) {
      res.writeHead(403);
      res.end();
      return;
    }
    fs.readFile(file, (error, data) => {
      if (error) {
        res.writeHead(404);
        res.end();
        return;
      }
      res.writeHead(200, { "content-type": TYPES[path.extname(file)] || "application/octet-stream" });
      res.end(data);
    });
  });
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => resolve(server));
  });
}

function listen(server) {
  const address = server.address();
  return `http://127.0.0.1:${address.port}/`;
}

test("question card shows options plus a fixed custom answer", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof renderInteraction === 'function' && typeof postJson === 'function'",
    });
    const result = await evaluate(page.cdp, `(async () => {
      const calls = [];
      postJson = async (url, payload) => {
        calls.push({ url, payload });
        return { ok: true };
      };
      const question = (options) => ({
        request_id: 'q' + calls.length,
        kind: 'question',
        question: '格式?',
        options,
        recommended: options[0] || null,
      });
      renderInteraction(question(['JSON', 'CSV']), 's', '/repo');
      const labels = [...interactionFields.querySelectorAll('label')].map(label => ({
        text: [...label.childNodes].filter(node => node.nodeType === 3)
          .map(node => node.textContent).join('').trim(),
        badge: label.querySelector('.interaction__badge')?.textContent || '',
      }));
      const customInput = interactionFields.querySelector('textarea[name="custom"]');
      await respondToInteraction(false);
      const missing = interactionStatus.textContent;
      interactionFields.querySelector('input[value="CSV"]').checked = true;
      await respondToInteraction(false);
      const optionCall = calls.at(-1);
      renderInteraction(question(['同事', '客户']), 's', '/repo');
      const customRadio = interactionFields.querySelector('input[data-custom]');
      const custom = interactionFields.querySelector('textarea[name="custom"]');
      custom.value = '自己看';
      custom.dispatchEvent(new Event('input', { bubbles: true }));
      const customChecked = customRadio.checked;
      await respondToInteraction(false);
      const customCall = calls.at(-1);
      renderInteraction(question([]), 's', '/repo');
      const free = interactionFields.querySelector('textarea[name="answer"]');
      free.value = '自由回答';
      await respondToInteraction(false);
      const freeCall = calls.at(-1);
      return {
        labels,
        hasCustomInput: Boolean(customInput),
        missing,
        optionCall,
        customChecked,
        customCall,
        freeCall,
      };
    })()`);
    assert.deepEqual(result.labels, [
      { text: "JSON", badge: "推荐" },
      { text: "CSV", badge: "" },
      { text: "其他（自定义输入）", badge: "" },
    ]);
    assert.equal(result.hasCustomInput, true);
    assert.equal(result.missing, "请选择选项或填写自定义回答");
    assert.equal(result.optionCall.url, "/api/interactions/respond");
    assert.equal(result.optionCall.payload.action, "answer");
    assert.equal(result.optionCall.payload.answer, "CSV");
    assert.equal(result.customChecked, true);
    assert.equal(result.customCall.payload.answer, "自己看");
    assert.equal(result.freeCall.payload.answer, "自由回答");
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  }
});
