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

test("scrolling up while streaming pauses follow until the user returns to bottom", { timeout: 60000 }, async () => {
  const { launchPage, evaluate, sleep } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof renderHistory === 'function' && typeof source !== 'undefined' && source !== null",
      extraArgs: ["--window-size=1100,760"],
    });
    await page.cdp.send("Emulation.setDeviceMetricsOverride", {
      width: 1100,
      height: 760,
      deviceScaleFactor: 1,
      mobile: false,
    });
    const setup = await evaluate(
      page.cdp,
      `(() => {
        localStorage.removeItem("tao.thinking");
        resetChat();
        const rows = [];
        for (let n = 0; n < 8; n += 1) {
          rows.push({ role: "user", text: "问题 " + n, timestamp: n * 2 });
          rows.push({
            role: "assistant",
            text: ("回答 " + n + " 段落内容测试滚动。\\n\\n").repeat(12),
            timestamp: n * 2 + 1,
          });
        }
        renderHistory(rows);
        threadScroll.scrollTop = threadScroll.scrollHeight;
        threadScroll.dispatchEvent(new Event("scroll"));
        const send = (name, data) => source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
        send("agent_start", {});
        send("message_start", { role: "assistant" });
        window.__stream = setInterval(() => {
          send("message_update", { delta: "流式输出文字内容持续增长，看看滚动是否被抢。" });
        }, 25);
        return { rect: threadScroll.getBoundingClientRect().toJSON() };
      })()`,
    );
    await sleep(200);
    const before = await evaluate(
      page.cdp,
      `(async () => {
        const end = Date.now() + 1000;
        while (Date.now() < end) {
          const max = threadScroll.scrollHeight - threadScroll.clientHeight;
          if (max - threadScroll.scrollTop < 2) break;
          await new Promise(done => setTimeout(done, 10));
        }
        return { top: threadScroll.scrollTop, max: threadScroll.scrollHeight - threadScroll.clientHeight };
      })()`,
    );
    const x = Math.round(setup.rect.x + setup.rect.width / 2);
    const y = Math.round(setup.rect.y + setup.rect.height / 2);
    await page.cdp.send("Input.dispatchMouseEvent", {
      type: "mouseWheel",
      x,
      y,
      deltaX: 0,
      deltaY: -120,
    });
    await sleep(300);
    const paused = await evaluate(
      page.cdp,
      `({
        top: threadScroll.scrollTop,
        max: threadScroll.scrollHeight - threadScroll.clientHeight,
        buttonHidden: scrollBottom.classList.contains("hidden"),
      })`,
    );
    const resumed = await evaluate(
      page.cdp,
      `(async () => {
        threadScroll.scrollTop = threadScroll.scrollHeight;
        threadScroll.dispatchEvent(new Event("scroll"));
        const end = Date.now() + 1500;
        while (Date.now() < end) {
          const max = threadScroll.scrollHeight - threadScroll.clientHeight;
          if (max - threadScroll.scrollTop < 2) break;
          await new Promise(done => setTimeout(done, 10));
        }
        return {
          top: threadScroll.scrollTop,
          max: threadScroll.scrollHeight - threadScroll.clientHeight,
          buttonHidden: scrollBottom.classList.contains("hidden"),
        };
      })()`,
    );
    const anchor = await evaluate(
      page.cdp,
      `(() => {
        threadScroll.dispatchEvent(new WheelEvent("wheel", { deltaY: -120, bubbles: true }));
        return { top: threadScroll.scrollTop };
      })()`,
    );
    await sleep(300);
    const early = await evaluate(
      page.cdp,
      `({
        top: threadScroll.scrollTop,
        max: threadScroll.scrollHeight - threadScroll.clientHeight,
      })`,
    );
    await evaluate(page.cdp, `clearInterval(window.__stream)`);
    assert.ok(before.max - before.top < 2, "streaming started at the bottom");
    assert.ok(
      paused.max - paused.top >= 60,
      `streaming deltas do not snap the viewport back to bottom (top=${paused.top}, max=${paused.max})`,
    );
    assert.ok(
      resumed.max - resumed.top < 2,
      `streaming tracks the bottom after returning (top=${resumed.top}, max=${resumed.max})`,
    );
    assert.equal(resumed.buttonHidden, true, "scroll-bottom button hides at bottom");
    assert.equal(early.top, anchor.top, "the next delta does not move a viewport paused by the wheel event");
    assert.ok(
      early.max - early.top >= 100,
      `streaming keeps growing below a wheel-paused viewport (top=${early.top}, max=${early.max})`,
    );
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  }
});
