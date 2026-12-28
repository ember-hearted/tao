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

test("message_reset drops the partial draft and keeps only the retried content", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof renderHistory === 'function' && typeof source !== 'undefined' && source !== null",
    });
    const result = await evaluate(
      page.cdp,
      `(async () => {
        resetChat();
        const send = (name, data) =>
          source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
        const frame = () => new Promise(resolve => requestAnimationFrame(() => resolve()));
        send("agent_start", {});
        send("message_start", { role: "assistant" });
        send("message_update", { thinking: "半截思考" });
        send("message_update", { delta: "半截正文" });
        for (let i = 0; i < 10; i += 1) await frame();
        const beforeReset = chatEl.querySelector(".turn__body").textContent;
        send("message_reset", {});
        send("run_issue", {
          phase: "retrying",
          code: "SERVER",
          message: "模型服务暂时不可用",
          description: "模型服务暂时不可用，0.5 秒后重试",
          attempt: 1,
          max_retries: 3,
          delay_ms: 500,
        });
        send("message_update", { thinking: "重试思考" });
        send("message_update", { delta: "重试后的正文" });
        send("message_end", {
          role: "assistant",
          message: { stop_reason: "stop", content: [{ type: "text", text: "重试后的正文" }] },
        });
        send("agent_end", {});
        const turn = chatEl.querySelector(".turn");
        return {
          beforeReset,
          answer: [...turn.querySelectorAll(".turn__body > .text")]
            .map(node => node.textContent.trim())
            .filter(Boolean),
          stepText: [...turn.querySelectorAll(".thinking__steps .process-group .text")]
            .map(node => node.textContent.trim())
            .filter(Boolean),
          stepThinking: [...turn.querySelectorAll(".thinking__steps .thinking__reasoning .thinking__body")]
            .map(node => node.textContent.trim()),
          steps: turn.querySelectorAll(".thinking__steps .process-group").length,
          hasOld: chatEl.textContent.includes("半截"),
        };
      })()`,
    );
    assert.ok(result.beforeReset.includes("半截正文"));
    assert.deepEqual(result.answer, ["重试后的正文"]);
    assert.deepEqual(result.stepText, []);
    assert.deepEqual(result.stepThinking, ["重试思考"]);
    assert.equal(result.steps, 1);
    assert.equal(result.hasOld, false);
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  }
});
