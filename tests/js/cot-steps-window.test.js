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

function historySteps(count) {
  const rows = [{ role: "user", text: "开始" }];
  for (let i = 1; i <= count; i += 1) {
    rows.push({ role: "assistant", text: "步骤内容 " + i });
  }
  return rows;
}

test("CoT display collapses extra blank lines without changing stored history", { timeout: 60000 }, async () => {
  const browser = process.env.EDGE_PATH || "/usr/bin/google-chrome";
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      edgePath: browser,
      readyExpression: "typeof renderHistory === 'function' && typeof source !== 'undefined' && source !== null",
      extraArgs: ["--no-sandbox", "--disable-dev-shm-usage"],
    });

    const history = await evaluate(page.cdp, `(() => {
      localStorage.removeItem("tao.thinking");
      resetChat();
      const raw = "\\n\\n先看目录  \\n \\n\\n\\n再读文件\\n\\n";
      const messages = [
        { role: "user", text: "查一下" },
        { role: "assistant", thinking: raw, text: "结论" },
      ];
      renderHistory(messages);
      const bodyAnswer = chatEl.querySelector(".turn__body").textContent.includes("结论")
        && !chatEl.querySelector(".turn__body .thinking__reasoning");
      chatEl.querySelector(".thinking__head").click();
      const preview = chatEl.querySelector(".thinking .thinking__line");
      chatEl.querySelector(".thinking summary").click();
      const body = chatEl.querySelector(".thinking .thinking__body");
      return {
        stored: messages[1].thinking,
        preview: preview.textContent,
        shown: body.textContent,
        rawKept: messages[1].thinking === raw,
        bodyAnswer,
      };
    })()`);
    assert.equal(history.rawKept, true);
    assert.equal(history.shown, "先看目录\n\n再读文件");
    assert.equal(history.preview, "再读文件");
    assert.equal(history.stored.includes("\n\n\n"), true);
    assert.equal(history.bodyAnswer, true);

    const streamed = await evaluate(page.cdp, `(() => {
      localStorage.removeItem("tao.thinking");
      resetChat();
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      send("agent_start", {});
      send("message_start", { role: "assistant" });
      send("message_update", { thinking: "先看目录\\r\\n\\r\\n" });
      const first = chatEl.querySelector(".turn__body .thinking__body").textContent;
      send("message_update", { thinking: "\\r\\n再读文件\\n\\n\\n" });
      const body = chatEl.querySelector(".turn__body .thinking__body");
      const line = chatEl.querySelector(".turn__body .thinking__line");
      send("message_end", { role: "assistant", message: { stop_reason: "endTurn" } });
      send("message_start", { role: "assistant" });
      send("message_update", { delta: "完成" });
      send("message_end", { role: "assistant", message: { stop_reason: "endTurn" } });
      send("agent_end", {});
      chatEl.querySelector(".thinking__head").click();
      const folded = chatEl.querySelector(".thinking .thinking__body");
      return {
        first,
        streamed: body.textContent,
        preview: line.textContent,
        folded: folded.textContent,
      };
    })()`);
    assert.equal(streamed.first, "先看目录");
    assert.equal(streamed.streamed, "先看目录\n\n再读文件");
    assert.equal(streamed.preview, "再读文件");
    assert.equal(streamed.folded, "先看目录\n\n再读文件");
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});

test("expanded steps show the latest three and can reveal earlier ones", { timeout: 60000 }, async () => {
  const browser = process.env.EDGE_PATH || "/usr/bin/google-chrome";
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      edgePath: browser,
      readyExpression: "typeof renderHistory === 'function' && typeof source !== 'undefined' && source !== null",
      extraArgs: ["--no-sandbox", "--disable-dev-shm-usage"],
    });

    const three = await evaluate(page.cdp, `(() => {
      localStorage.removeItem("tao.thinking");
      resetChat();
      renderHistory(${JSON.stringify(historySteps(4))});
      chatEl.querySelector(".thinking__head").click();
      const groups = [...chatEl.querySelectorAll(".thinking__steps .process-group")];
      return {
        count: groups.length,
        visible: groups.filter((group) => !group.hidden).map((group) => group.querySelector(".process-group__step").textContent),
        hasToggle: Boolean(chatEl.querySelector(".thinking__earlier")),
      };
    })()`);
    assert.equal(three.count, 3);
    assert.deepEqual(three.visible, ["Step 1", "Step 2", "Step 3"]);
    assert.equal(three.hasToggle, false);

    const six = await evaluate(page.cdp, `(() => {
      localStorage.removeItem("tao.thinking");
      resetChat();
      renderHistory(${JSON.stringify(historySteps(7))});
      chatEl.querySelector(".thinking__head").click();
      const read = () => {
        const groups = [...chatEl.querySelectorAll(".thinking__steps .process-group")];
        const toggle = chatEl.querySelector(".thinking__earlier");
        const rail = getComputedStyle(chatEl.querySelector(".thinking__wrap"), "::before");
        return {
          visible: groups.filter((group) => !group.hidden).map((group) => group.querySelector(".process-group__step").textContent),
          hidden: groups.filter((group) => group.hidden).map((group) => group.querySelector(".process-group__step").textContent),
          toggle: toggle && !toggle.hidden ? toggle.textContent : "",
          expanded: toggle ? toggle.getAttribute("aria-expanded") : "",
          rail: rail.width,
        };
      };
      const folded = read();
      chatEl.querySelector(".thinking__earlier").click();
      const opened = read();
      chatEl.querySelector(".thinking__earlier").click();
      const closed = read();
      return { folded, opened, closed };
    })()`);
    assert.deepEqual(six.folded.visible, ["Step 4", "Step 5", "Step 6"]);
    assert.deepEqual(six.folded.hidden, ["Step 1", "Step 2", "Step 3"]);
    assert.equal(six.folded.toggle, "展开更早的 3 步");
    assert.equal(six.folded.expanded, "false");
    assert.equal(six.folded.rail, "1px");
    assert.deepEqual(six.opened.visible, ["Step 1", "Step 2", "Step 3", "Step 4", "Step 5", "Step 6"]);
    assert.equal(six.opened.toggle, "收起更早的 3 步");
    assert.equal(six.opened.expanded, "true");
    assert.deepEqual(six.closed.visible, ["Step 4", "Step 5", "Step 6"]);
    assert.equal(six.closed.toggle, "展开更早的 3 步");

    const streamed = await evaluate(page.cdp, `(() => {
      localStorage.removeItem("tao.thinking");
      resetChat();
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      const snapshot = () => {
        const groups = [...chatEl.querySelectorAll(".thinking__steps .process-group")];
        const toggle = chatEl.querySelector(".thinking__earlier");
        return {
          visible: groups.filter((group) => !group.hidden).map((group) => group.querySelector(".process-group__step").textContent),
          toggle: toggle && !toggle.hidden ? toggle.textContent : "",
        };
      };
      send("agent_start", {});
      for (let i = 1; i <= 5; i += 1) {
        send("message_start", { role: "assistant" });
        send("message_update", { delta: "步骤 " + i });
        send("message_end", { role: "assistant", message: { stop_reason: "endTurn" } });
      }
      chatEl.querySelector(".thinking__head").click();
      const before = snapshot();
      send("message_start", { role: "assistant" });
      send("message_update", { delta: "步骤 6" });
      send("message_end", { role: "assistant", message: { stop_reason: "endTurn" } });
      const afterNew = snapshot();
      chatEl.querySelector(".thinking__earlier").click();
      send("message_start", { role: "assistant" });
      send("message_update", { delta: "步骤 7" });
      send("message_end", { role: "assistant", message: { stop_reason: "endTurn" } });
      const keptOpen = snapshot();
      send("agent_end", {});
      return { before, afterNew, keptOpen };
    })()`);
    assert.deepEqual(streamed.before.visible, ["Step 2", "Step 3", "Step 4"]);
    assert.equal(streamed.before.toggle, "展开更早的 1 步");
    assert.deepEqual(streamed.afterNew.visible, ["Step 3", "Step 4", "Step 5"]);
    assert.equal(streamed.afterNew.toggle, "展开更早的 2 步");
    assert.deepEqual(streamed.keptOpen.visible, ["Step 1", "Step 2", "Step 3", "Step 4", "Step 5", "Step 6"]);
    assert.equal(streamed.keptOpen.toggle, "收起更早的 3 步");
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});
