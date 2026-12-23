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

test("message head live slot is a single-line middle status", () => {
  const css = fs.readFileSync(path.join(ROOT, "style.css"), "utf8");
  const app = fs.readFileSync(path.join(ROOT, "app.js"), "utf8");
  assert.match(css, /\.msg__live\s*\{[^}]*flex:\s*1 1 auto/);
  assert.match(css, /\.msg__live\s*\{[^}]*min-width:\s*0/);
  assert.match(css, /\.msg__live\s*\{[^}]*overflow:\s*hidden/);
  assert.match(css, /\.msg__live\s*\{[^}]*text-overflow:\s*ellipsis/);
  assert.match(css, /\.msg__live\s*\{[^}]*white-space:\s*nowrap/);
  assert.match(css, /data-streaming="true"[^\{]*turn__body[^\{]*thinking__reasoning/);
  assert.match(app, /className = "msg__live"/);
  assert.match(app, /refreshLiveStatus/);
});

test("collapsed running turns show live activity in the message head", { timeout: 60000 }, async () => {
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

    const thinking = await evaluate(page.cdp, `(() => {
      resetChat();
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      send("agent_start", {});
      send("message_start", { role: "assistant" });
      send("message_update", { thinking: "继续检查流光" });
      const turn = chatEl.querySelector(".turn");
      const head = turn.querySelector(".msg__head");
      const slot = head.querySelector(".msg__live");
      const preview = turn.querySelector(".turn__body > .thinking__reasoning");
      const brand = head.querySelector(".msg__brand").getBoundingClientRect();
      const live = slot.getBoundingClientRect();
      const toggle = head.querySelector(".thinking__head");
      return {
        text: slot.textContent.trim(),
        active: slot.dataset.active,
        previewHidden: preview ? !preview.checkVisibility() : true,
        between: live.left >= brand.right - 1 && (!toggle.hidden ? live.right <= toggle.getBoundingClientRect().left + 1 : true),
        ellipsis: getComputedStyle(slot).textOverflow,
        nowrap: getComputedStyle(slot).whiteSpace,
      };
    })()`);
    assert.equal(thinking.text, "继续检查流光");
    assert.equal(thinking.active, "true");
    assert.equal(thinking.previewHidden, true);
    assert.equal(thinking.between, true);
    assert.equal(thinking.ellipsis, "ellipsis");
    assert.equal(thinking.nowrap, "nowrap");

    const tool = await evaluate(page.cdp, `(() => {
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      send("message_end", { role: "assistant", message: { stop_reason: "toolUse" } });
      send("tool_start", { id: "read-1", name: "read", args: { path: "src/app/settings.py" } });
      const turn = chatEl.querySelector(".turn");
      const slot = turn.querySelector(".msg__live");
      const preview = turn.querySelector(".turn__body > .tool");
      return {
        text: slot.textContent.trim(),
        active: slot.dataset.active,
        previewHidden: preview ? !preview.checkVisibility() : true,
      };
    })()`);
    assert.equal(tool.text, "读取 src/app/settings.py");
    assert.equal(tool.active, "true");
    assert.equal(tool.previewHidden, true);

    const expanded = await evaluate(page.cdp, `(() => {
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      send("tool_end", { id: "read-1", name: "read", status: "ok", text: "FILE", duration_ms: 12 });
      send("message_start", { role: "assistant" });
      send("message_update", { thinking: "再核对设置" });
      const turn = chatEl.querySelector(".turn");
      turn.querySelector(".thinking__head").click();
      const slot = turn.querySelector(".msg__live");
      const preview = turn.querySelector(".turn__body > .thinking__reasoning");
      return {
        open: turn.querySelector(".thinking").dataset.open,
        active: slot.dataset.active,
        previewVisible: preview ? preview.checkVisibility() : false,
        dots: turn.querySelectorAll(".process-group__step").length,
        guide: getComputedStyle(turn.querySelector(".thinking__wrap"), "::before").width,
      };
    })()`);
    assert.equal(expanded.open, "true");
    assert.equal(expanded.active, "false");
    assert.equal(expanded.previewVisible, true);
    assert.equal(expanded.dots > 0, true);
    assert.equal(expanded.guide, "1px");

    const idle = await evaluate(page.cdp, `(() => {
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      const turn = chatEl.querySelector(".turn");
      turn.querySelector(".thinking__head").click();
      send("message_end", { role: "assistant", message: { stop_reason: "endTurn" } });
      send("agent_end", {});
      const slot = turn.querySelector(".msg__live");
      return {
        streaming: turn.dataset.streaming,
        active: slot.dataset.active,
        open: turn.querySelector(".thinking").dataset.open,
        bodyCot: Boolean(turn.querySelector(".turn__body > .thinking__reasoning, .turn__body > .tool")),
        foldedCot: Boolean(turn.querySelector(".thinking .thinking__reasoning")),
      };
    })()`);
    assert.equal(idle.streaming, "false");
    assert.equal(idle.active, "false");
    assert.equal(idle.open, "false");
    assert.equal(idle.bodyCot, false);
    assert.equal(idle.foldedCot, true);

    await evaluate(page.cdp, "new Promise((resolve) => setTimeout(resolve, 220))");
    const cleared = await evaluate(page.cdp, `chatEl.querySelector(".msg__live").textContent.trim()`);
    assert.equal(cleared, "");
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});
