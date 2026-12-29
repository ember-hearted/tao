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

test("message nav lists all history and clicking an older entry loads its page", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof loadHistory === 'function' && chatEl !== null",
    });
    const result = await evaluate(page.cdp, `(async () => {
      const wait = async (check, label) => {
        const end = Date.now() + 3000;
        while (!check()) {
          if (Date.now() > end) throw new Error("等待超时: " + label);
          await new Promise(done => setTimeout(done, 10));
        }
      };
      const list = document.querySelector("#message-nav .message-nav__list");
      const turn = n => [
        { role: "user", entry_id: "u" + n, text: "问题" + n, timestamp: n },
        {
          role: "assistant",
          entry_id: "a" + n,
          text: ("回答" + n + " 内容\\n\\n").repeat(50),
          timestamp: n,
        },
      ];
      const nav = [1, 2, 3, 4, 5, 6].map(n => ({ entry_id: "u" + n, text: "问题" + n }));
      const page = (messages, has_more, cursor) => ({
        path: "/s.jsonl", messages, has_more, cursor, last_event_id: 10, tool_labels: {}, nav: [],
      });
      const pages = {
        "": { ...page([...turn(5), ...turn(6)], true, "u5"), nav },
        u5: page([...turn(3), ...turn(4)], true, "u3"),
        u3: page([...turn(1), ...turn(2)], false, null),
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
      await wait(() => list.children.length === 6, "全量导航");
      const initial = {
        navCount: list.children.length,
        labels: [...list.children].map(button => button.getAttribute("aria-label")),
        users: [...chatEl.querySelectorAll(".msg--user .msg__body")].map(node => node.textContent),
      };
      list.children[1].click();
      await wait(
        () => chatEl.querySelectorAll(".msg--user").length === 6 &&
          list.children[1].getAttribute("aria-current") === "location",
        "跳到问题2",
      );
      const target = chatEl.querySelectorAll(".msg--user")[1];
      return {
        initial,
        after: {
          navCount: list.children.length,
          activeIndex: [...list.children].findIndex(
            button => button.getAttribute("aria-current") === "location",
          ),
          scrollTop: threadScroll.scrollTop,
          targetTop: target.offsetTop,
          users: [...chatEl.querySelectorAll(".msg--user .msg__body")].map(node => node.textContent),
          requests,
        },
      };
    })()`);
    assert.equal(result.initial.navCount, 6);
    assert.deepEqual(result.initial.labels, [
      "第 1 条：问题1",
      "第 2 条：问题2",
      "第 3 条：问题3",
      "第 4 条：问题4",
      "第 5 条：问题5",
      "第 6 条：问题6",
    ]);
    assert.deepEqual(result.initial.users, ["问题5", "问题6"]);
    assert.equal(result.after.navCount, 6);
    assert.equal(result.after.activeIndex, 1);
    assert.deepEqual(result.after.users, ["问题1", "问题2", "问题3", "问题4", "问题5", "问题6"]);
    assert.ok(result.after.scrollTop > 0);
    assert.ok(Math.abs(result.after.scrollTop - (result.after.targetTop - 20)) < 3);
    const queries = result.after.requests.map(url => new URL(url, "http://localhost").searchParams);
    assert.deepEqual(queries.filter(q => q.has("before")).map(q => [q.get("before"), q.get("nav")]), [
      ["u5", "0"], ["u3", "0"],
    ]);
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});

test("历史里的注入说明带 entry_id 时仍能渲染, 也不进消息导航", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression:
        "typeof renderHistory === 'function' && typeof rebuildMessageNav === 'function'",
    });
    const result = await evaluate(page.cdp, `(async () => {
      resetChat();
      const injection =
        '<system-reminder kind="project-context" hash="abc">正文</system-reminder>';
      historyNav = [
        { entry_id: "ctx1", text: injection },
        { entry_id: "u1", text: "问题" },
      ];
      let error = "";
      try {
        renderHistory([
          { role: "user", entry_id: "ctx1", text: injection },
          { role: "user", entry_id: "u1", text: "问题" },
          { role: "assistant", entry_id: "a1", text: "回答" },
        ]);
      } catch (caught) {
        error = caught.message;
      }
      rebuildMessageNav();
      const list = document.querySelector("#message-nav .message-nav__list");
      return {
        error,
        users: [...chatEl.querySelectorAll(":scope > .msg--user")].map(
          (box) => box.dataset.entryId || "",
        ),
        injections: [...chatEl.querySelectorAll(".inject__sum")].map((node) => node.textContent),
        navLabels: [...list.children].map((button) => button.getAttribute("aria-label")),
      };
    })()`);
    assert.equal(result.error, "");
    assert.deepEqual(result.users, ["u1"]);
    assert.equal(result.injections.length, 1);
    assert.equal(result.injections[0].includes("project-context"), true);
    assert.deepEqual(result.navLabels, ["第 1 条：问题"]);
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});

test("失效的历史游标会重拉当前页而不是报错", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof loadHistory === 'function' && typeof loadOlderHistory === 'function'",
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
        { role: "user", entry_id: "u" + n, text: "问题" + n, timestamp: n },
        {
          role: "assistant",
          entry_id: "a" + n,
          text: ("回答" + n + " 内容\\n\\n").repeat(50),
          timestamp: n,
        },
      ];
      const requests = [];
      let latest = {
        path: "/s.jsonl",
        messages: [...turn(5), ...turn(6)],
        has_more: true,
        cursor: "u5",
        last_event_id: 10,
        tool_labels: {},
        nav: [],
      };
      window.fetch = async (url) => {
        requests.push(String(url));
        const before = new URL(String(url), location.href).searchParams.get("before") || "";
        if (before) {
          return {
            ok: false,
            status: 400,
            json: async () => ({
              error: "没有这条历史游标: " + before,
              code: "history_cursor_gone",
            }),
          };
        }
        return { ok: true, status: 200, json: async () => latest };
      };
      resetChat();
      const seq = ++historySeq;
      await loadHistory("", seq);
      // 回退删掉了旧页游标指向的消息: 服务端说游标失效, 页面应重拉当前页。
      historyCursor = "gone";
      latest = {
        path: "/s.jsonl",
        messages: [...turn(1), ...turn(2)],
        has_more: false,
        cursor: null,
        last_event_id: 10,
        tool_labels: {},
        nav: [],
      };
      const before = historySeq;
      await loadOlderHistory();
      await wait(
        () => historySeq !== before && chatEl.querySelectorAll(".msg--user").length === 2,
        "重拉当前页",
      );
      return {
        requests,
        users: [...chatEl.querySelectorAll(".msg--user .msg__body")].map(node => node.textContent),
        cursor: historyCursor,
        hasMore: historyHasMore,
        toasts: [...document.querySelectorAll("#toasts .toast__text")].map(node => node.textContent),
      };
    })()`);
    assert.deepEqual(result.users, ["问题1", "问题2"]);
    assert.equal(result.cursor, null);
    assert.equal(result.hasMore, false);
    const historyRequests = result.requests.filter(url => url.includes("/api/history"));
    assert.equal(historyRequests.some(url => url.includes("before=gone")), true);
    const reloaded = historyRequests.filter(url => !url.includes("before="));
    assert.equal(reloaded.length, 2);
    assert.equal(reloaded[reloaded.length - 1].includes("limit=40"), true);
    assert.equal(result.toasts.some(text => text.includes("读取更早历史失败")), false);
    assert.equal(result.toasts.some(text => text.includes("重新加载")), true);
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});
