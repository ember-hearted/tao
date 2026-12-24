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

const PROMPT = "The user approved the reviewed changeset for scope base=worktree. Publish this approved change as a pull request.";

test("button sends render the label while the model gets the full prompt", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof source !== 'undefined' && source && !activityBusy",
    });
    const result = await evaluate(page.cdp, `(async () => {
      const wait = async (check, label) => {
        const end = Date.now() + 3000;
        while (!check()) {
          if (Date.now() > end) throw new Error("等待超时: " + label);
          await new Promise(done => setTimeout(done, 10));
        }
      };
      const prompt = ${JSON.stringify(PROMPT)};
      const calls = [];
      let legacySend = false;
      const reply = body => ({ ok: true, status: 200, json: async () => body });
      window.fetch = async (url, options = {}) => {
        const path = new URL(String(url), location.href).pathname;
        const method = options.method || "GET";
        const body = options.body ? JSON.parse(options.body) : null;
        calls.push([path, method, body]);
        if (method === "POST") {
          if (path === "/api/changeset/run") {
            return reply({ ok: true, send: [{ text: prompt, display: "通过评审并提 PR" }] });
          }
          if (path === "/api/quick-actions") {
            return reply({ ok: true, send: legacySend ? [prompt] : [{ text: prompt, display: "发送" }] });
          }
          return reply({ ok: true });
        }
        if (path === "/api/changeset") {
          return reply({
            path: "",
            version: { key: "v1", branch: "main", base: "main" },
            requirement: { text: "给列表加分页", source: "e1" },
            changeset: { title: "分页", outcomes: [], impact: [], evidence: [] },
            review: { verdict: "accept", reason: "没问题", findings: [] },
          });
        }
        if (path === "/api/review") return reply({ path: "", files: [] });
        return reply({});
      };
      const bubbles = () => [...chatEl.querySelectorAll(".msg--user .msg__body")].map(node => node.textContent);
      const chats = () => calls.filter(([path, method]) => path === "/api/chat" && method === "POST").map(([, , body]) => body);
      document.getElementById("review-tab").click();
      await wait(() => [...document.querySelectorAll("#review-content button")]
        .some(node => node.innerText.includes("通过评审并提 PR")), "评审台");
      [...document.querySelectorAll("#review-content button")]
        .find(node => node.innerText.includes("通过评审并提 PR")).click();
      await wait(() => bubbles().length === 1, "按钮会话气泡");
      setBusy(false);
      const review = { bubbles: bubbles(), chat: chats() };
      resetChat();
      await runQuickAction("send", null);
      await wait(() => bubbles().length === 1, "快捷动作气泡");
      setBusy(false);
      const quick = { bubbles: bubbles(), chat: chats().slice(-1) };
      resetChat();
      document.getElementById("review-tab").click();
      await wait(() => [...document.querySelectorAll("#review-content button")]
        .some(node => node.innerText.includes("要求修改")), "评审台要求修改");
      [...document.querySelectorAll("#review-content button")]
        .find(node => node.innerText.includes("要求修改")).click();
      await wait(() => document.getElementById("review-dialog").open, "修改对话框");
      document.getElementById("review-confirm").click();
      await wait(() => inputEl.value.includes("评审修改请求"), "修改草稿");
      const draftText = inputEl.value;
      await sendCurrent();
      await wait(() => bubbles().length === 1, "修改请求气泡");
      setBusy(false);
      const revision = {
        bubbles: bubbles(),
        chat: chats().slice(-1),
        draftShown: draftText.includes("评审修改请求"),
      };
      resetChat();
      legacySend = true;
      const chatsBefore = chats().length;
      await runQuickAction("send", null);
      await new Promise(done => setTimeout(done, 40));
      const legacy = {
        bubbles: bubbles(),
        chat: chats().length - chatsBefore,
        toast: [...document.querySelectorAll("#toasts .toast__text")].map(node => node.textContent),
      };
      return { review, quick, revision, legacy, parsed: [
        parseSends([{ text: prompt, display: "通过评审并提 PR" }]),
        parseSends([prompt]),
        parseSends([{ text: prompt, display: "两行\\n标签" }]),
        parseSends([{ text: prompt }]),
      ] };
    })()`);
    assert.deepEqual(result.review.bubbles, ["通过评审并提 PR"]);
    assert.equal(result.review.bubbles[0].includes("approved"), false);
    assert.equal(result.review.chat.length, 1);
    assert.equal(result.review.chat[0].text, PROMPT);
    assert.equal(result.review.chat[0].display, "通过评审并提 PR");
    assert.deepEqual(result.quick.bubbles, ["发送"]);
    assert.equal(result.quick.chat.length, 1);
    assert.equal(result.quick.chat[0].text, PROMPT);
    assert.equal(result.quick.chat[0].display, "发送");
    assert.equal(result.revision.draftShown, true);
    assert.deepEqual(result.revision.bubbles, ["要求修改评审意见"]);
    assert.equal(result.revision.chat.length, 1);
    assert.equal(result.revision.chat[0].display, "要求修改评审意见");
    assert.ok(result.revision.chat[0].text.includes("评审修改请求"));
    assert.deepEqual(result.legacy.bubbles, []);
    assert.equal(result.legacy.chat, 0);
    assert.ok(result.legacy.toast.some(text => text.includes("按钮消息缺少显示文字")));
    assert.deepEqual(result.parsed, [[{ text: PROMPT, display: "通过评审并提 PR" }], [], [], []]);
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});
