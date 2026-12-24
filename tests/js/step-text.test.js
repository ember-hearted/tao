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

test("empty step text is pruned and intermediate text stays inside the rail", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof renderHistory === 'function' && typeof source !== 'undefined' && source !== null",
    });
    const result = await evaluate(page.cdp, `(() => {
      localStorage.removeItem("tao.thinking");
      resetChat();
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      send("agent_start", {});
      send("message_start", { role: "assistant" });
      send("message_update", { thinking: "思考一" });
      send("message_update", { delta: "   " });
      send("message_end", { role: "assistant", message: { stop_reason: "toolUse" } });
      send("message_start", { role: "assistant" });
      send("message_update", { thinking: "思考二" });
      const turn = chatEl.querySelector(".turn");
      const stepGroups = () => [...turn.querySelectorAll(".thinking .process-group")];
      const firstGroupTexts = [...stepGroups()[0].querySelectorAll(":scope > .text")];
      const pruned = firstGroupTexts.length === 0
        && Boolean(stepGroups()[0].querySelector(".thinking__reasoning"));
      turn.querySelector(".thinking__head").click();
      send("message_update", { delta: "阶段正文" });
      const streamingText = turn.querySelector(".turn__body > .text");
      const streamingStyle = streamingText ? getComputedStyle(streamingText) : null;
      const streamingInRail = Boolean(streamingText)
        && !streamingText.classList.contains("text--answer")
        && parseFloat(streamingStyle.marginLeft) > 0
        && parseFloat(streamingStyle.borderLeftWidth) > 0;
      send("message_end", { role: "assistant", message: { stop_reason: "toolUse" } });
      send("message_start", { role: "assistant" });
      send("message_update", { delta: "最终回答" });
      send("message_end", {
        role: "assistant",
        message: { stop_reason: "endTurn", content: [{ type: "text", text: "最终回答" }] },
      });
      send("agent_end", {});
      const answer = turn.querySelector(".turn__body > .text");
      const answerStyle = getComputedStyle(answer);
      const groups = stepGroups();
      return {
        pruned,
        streamingInRail,
        groups: groups.length,
        secondText: groups[1]?.querySelector(":scope > .text")?.textContent.trim() || "",
        emptyTexts: turn.querySelectorAll(".text:empty").length,
        answer: answer.textContent.trim(),
        answerClass: answer.classList.contains("text--answer"),
        answerInRail: parseFloat(answerStyle.marginLeft) > 0 || parseFloat(answerStyle.borderLeftWidth) > 0,
        answerInsideFold: Boolean(turn.querySelector(".thinking .text")?.textContent.includes("最终回答")),
      };
    })()`);
    assert.deepEqual(result, {
      pruned: true,
      streamingInRail: true,
      groups: 2,
      secondText: "阶段正文",
      emptyTexts: 0,
      answer: "最终回答",
      answerClass: true,
      answerInRail: false,
      answerInsideFold: false,
    });
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  }
});
