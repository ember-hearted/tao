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

test("message head spotlight uses a visible follow glow", () => {
  const css = fs.readFileSync(path.join(ROOT, "style.css"), "utf8");
  const app = fs.readFileSync(path.join(ROOT, "app.js"), "utf8");
  assert.match(css, /--spot-core:\s*rgb\(217 119 87 \/ 58%\)/);
  assert.match(css, /--spot-core:\s*rgb\(217 119 87 \/ 46%\)/);
  assert.match(css, /radial-gradient\(\s*190px circle at var\(--spot-x\) var\(--spot-y\)/);
  assert.match(css, /var\(--spot-core\)/);
  assert.match(app, /pointerenter/);
  assert.match(app, /pointermove/);
  assert.match(app, /--spot-x/);
});

test("pointer movement relocates the message-head spotlight", { timeout: 60000 }, async () => {
  const browser = process.env.EDGE_PATH || "/usr/bin/google-chrome";
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      edgePath: browser,
      readyExpression: "typeof renderHistory === 'function'",
      extraArgs: ["--no-sandbox", "--disable-dev-shm-usage"],
    });

    const follow = await evaluate(page.cdp, `(() => {
      resetChat();
      renderHistory([
        { role: "user", text: "看光斑" },
        { role: "assistant", thinking: "确认消息头", text: "跟随检查" },
      ]);
      const head = chatEl.querySelector(".msg__head");
      const rect = head.getBoundingClientRect();
      const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
      const move = (x) => head.dispatchEvent(new PointerEvent("pointermove", {
        bubbles: true,
        clientX: x,
        clientY: rect.top + rect.height / 2,
        pointerType: "mouse",
      }));
      const read = () => {
        const style = getComputedStyle(head);
        return {
          x: style.getPropertyValue("--spot-x").trim(),
          y: style.getPropertyValue("--spot-y").trim(),
          bg: style.backgroundImage,
        };
      };
      const rest = read();
      move(rect.left + 18);
      const left = read();
      move(rect.right - 18);
      const right = read();
      head.dispatchEvent(new PointerEvent("pointerleave", { bubbles: true, pointerType: "mouse" }));
      const leave = read();
      return {
        reduced,
        rest,
        left,
        right,
        leave,
        width: rect.width,
        height: rect.height,
      };
    })()`);

    assert.equal(follow.height > 0, true);
    assert.match(follow.rest.bg, /radial-gradient/);
    if (follow.reduced) {
      assert.equal(follow.left.x, follow.rest.x);
      assert.equal(follow.right.x, follow.rest.x);
      return;
    }
    assert.notEqual(follow.left.x, follow.right.x);
    assert.match(follow.left.bg, /radial-gradient\([^)]*at 18px /);
    assert.match(follow.right.bg, new RegExp(`radial-gradient\\([^)]*at ${Math.round(follow.width - 18)}px `));
    assert.equal(follow.leave.x, follow.rest.x);
    assert.equal(follow.leave.y, follow.rest.y);
  } finally {
    if (page) await page.dispose();
    server.close();
  }
});
