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

test("history pages prepend on scroll without moving the viewport or the live turn", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof loadHistory === 'function' && typeof prependHistory === 'function' && chatEl !== null",
    });
    const result = await evaluate(page.cdp, `(async () => {
      const wait = async (check, label) => {
        const end = Date.now() + 3000;
        while (!check()) {
          if (Date.now() > end) throw new Error("等待超时: " + label);
          await new Promise(done => setTimeout(done, 10));
        }
      };
      const turn = n => [
        { role: "user", text: "问题" + n, timestamp: n },
        {
          role: "assistant",
          text: ("回答" + n + " 内容\\n\\n").repeat(50),
          tool_calls: [{ id: "call-" + n, name: "read", arguments: { path: "a.txt" } }],
          timestamp: n,
        },
        { role: "tool", tool_call_id: "call-" + n, name: "read", text: "内容" + n, is_error: false, timestamp: n },
      ];
      const pages = {
        "": { path: "/s.jsonl", messages: [...turn(5), ...turn(6)], has_more: true, cursor: "entry-5", last_event_id: 10, tool_labels: {} },
        "entry-5": { path: "/s.jsonl", messages: [...turn(3), ...turn(4)], has_more: true, cursor: "entry-3", last_event_id: 10, tool_labels: {} },
        "entry-3": { path: "/s.jsonl", messages: [...turn(1), ...turn(2)], has_more: false, cursor: null, last_event_id: 10, tool_labels: {} },
      };
      const requests = [];
      window.fetch = async (url) => {
        requests.push(String(url));
        const before = new URL(String(url), location.href).searchParams.get("before") || "";
        return { ok: true, status: 200, json: async () => pages[before] || pages[""] };
      };
      resetChat();
      const seq = ++historySeq;
      await loadHistory("", seq);
      const initialUsers = [...chatEl.querySelectorAll(".msg--user .msg__body")].map(node => node.textContent);
      const initialHasMore = historyHasMore;
      const initialCursor = historyCursor;
      appendDelta({ delta: "进行中" });
      const live = current;
      const liveBox = live && live.box;
      const heightBefore = threadScroll.scrollHeight;
      threadScroll.scrollTop = 0;
      threadScroll.dispatchEvent(new Event("scroll"));
      await wait(() => chatEl.querySelectorAll(".msg--user").length === 4, "较早一页");
      const firstScroll = {
        users: [...chatEl.querySelectorAll(".msg--user .msg__body")].map(node => node.textContent),
        top: threadScroll.scrollTop,
        delta: threadScroll.scrollHeight - heightBefore,
        cursor: historyCursor,
        hasMore: historyHasMore,
        loading: historyLoadingMore,
        sameLive: current === live && current.box === liveBox,
        toolStates: [...chatEl.querySelectorAll(".tool")].map(node => node.dataset.status),
      };
      appendDelta({ delta: "继续" });
      await wait(() => liveBox.textContent.includes("继续"), "流式内容");
      const liveText = liveBox.textContent;
      threadScroll.scrollTop = 0;
      threadScroll.dispatchEvent(new Event("scroll"));
      await wait(() => chatEl.querySelectorAll(".msg--user").length === 6, "最早一页");
      return {
        initialUsers,
        initialHasMore,
        initialCursor,
        firstScroll,
        liveText,
        finalUsers: [...chatEl.querySelectorAll(".msg--user .msg__body")].map(node => node.textContent),
        finalCursor: historyCursor,
        finalHasMore: historyHasMore,
        requests,
      };
    })()`);
    assert.deepEqual(result.initialUsers, ["问题5", "问题6"]);
    assert.equal(result.initialHasMore, true);
    assert.equal(result.initialCursor, "entry-5");
    assert.deepEqual(result.firstScroll.users, ["问题3", "问题4", "问题5", "问题6"]);
    assert.equal(result.firstScroll.cursor, "entry-3");
    assert.equal(result.firstScroll.hasMore, true);
    assert.equal(result.firstScroll.loading, false);
    assert.equal(result.firstScroll.sameLive, true);
    assert.ok(result.firstScroll.top > 0);
    assert.ok(Math.abs(result.firstScroll.top - result.firstScroll.delta) < 2);
    assert.deepEqual(result.firstScroll.toolStates, ["ok", "ok", "ok", "ok"]);
    assert.equal(result.liveText.includes("进行中"), true);
    assert.equal(result.liveText.includes("继续"), true);
    assert.deepEqual(result.finalUsers, ["问题1", "问题2", "问题3", "问题4", "问题5", "问题6"]);
    assert.equal(result.finalCursor, null);
    assert.equal(result.finalHasMore, false);
    assert.equal(result.requests[0].includes("limit=40"), true);
    assert.equal(result.requests.some(url => url.includes("before=entry-5") && url.includes("limit=40")), true);
    assert.equal(result.requests.some(url => url.includes("before=entry-3") && url.includes("limit=40")), true);
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});
