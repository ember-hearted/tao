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
      res.writeHead(200, {
        "content-type": TYPES[path.extname(file)] || "application/octet-stream",
      });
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

test("重新编辑在原消息处重发并清掉后面的旧回复", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression:
        "typeof renderHistory === 'function' && typeof source !== 'undefined' && source !== null",
    });
    const result = await evaluate(page.cdp, `(async () => {
      resetChat();
      viewPath = "/sessions/test.jsonl";
      historyNav = [
        { entry_id: "u1", text: "旧问题" },
        { entry_id: "u2", text: "追问" },
      ];
      renderHistory([
        { role: "user", entry_id: "u1", text: "旧问题" },
        { role: "assistant", entry_id: "a1", text: "旧回答" },
        { role: "user", entry_id: "u2", text: "追问" },
        { role: "assistant", entry_id: "a2", text: "追问的回答" },
      ]);
      const requests = [];
      postJson = async (url, body) => { requests.push([url, body]); return { ok: true }; };
      const first = chatEl.querySelector(":scope > .msg--user");
      first.querySelector('button[aria-label="重新编辑"]').click();
      const field = first.querySelector(".message-edit textarea");
      field.value = "改过的问题";
      const confirm = [...first.querySelectorAll(".message-edit button")].pop();
      confirm.click();
      await new Promise((resolve) => setTimeout(resolve, 30));
      const edited = {
        requests: [...requests],
        users: [...chatEl.querySelectorAll(":scope > .msg--user")].map(
          (box) => box.querySelector(".msg__body")?.textContent.trim(),
        ),
        turns: chatEl.querySelectorAll(":scope > .turn").length,
        entry: chatEl.querySelector(":scope > .msg--user")?.dataset.entryId,
        nav: historyNav.map((item) => [item.entry_id, item.text]),
        busy,
      };
      setBusy(false);
      const resendBox = chatEl.querySelector(":scope > .msg--user");
      resendBox.querySelector('button[aria-label="重新发送"]').click();
      await new Promise((resolve) => setTimeout(resolve, 30));
      return { edited, resent: requests.at(-1) };
    })()`);
    assert.deepEqual(result.edited.requests, [
      [
        "/api/chat",
        { text: "改过的问题", interactive: true, edit_entry_id: "u1" },
      ],
    ]);
    assert.deepEqual(result.edited.users, ["改过的问题"]);
    assert.equal(result.edited.turns, 0);
    assert.equal(result.edited.entry, "u1");
    assert.deepEqual(result.edited.nav, [["u1", "改过的问题"]]);
    assert.equal(result.edited.busy, true);
    assert.deepEqual(result.resent, [
      "/api/chat",
      { text: "改过的问题", interactive: true, edit_entry_id: "u1" },
    ]);
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});

test("user_entry 事件给刚发出的气泡补上条目 id", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression:
        "typeof submitMessage === 'function' && typeof source !== 'undefined' && source !== null",
    });
    const result = await evaluate(page.cdp, `(async () => {
      resetChat();
      busy = false;
      postJson = async () => ({ ok: true });
      await submitMessage("新问题");
      const box = chatEl.querySelector(":scope > .msg--user");
      const before = box.dataset.entryId || "";
      source.dispatchEvent(new MessageEvent("user_entry", {
        data: JSON.stringify({ entry_id: "live-1" }),
        lastEventId: "999",
      }));
      const after = box.dataset.entryId || "";
      setBusy(false);
      return { before, after };
    })()`);
    assert.deepEqual(result, { before: "", after: "live-1" });
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});
