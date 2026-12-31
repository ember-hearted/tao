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

test("composer attachments sit above the textarea and stay compact", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof addAttachments === 'function' && typeof source !== 'undefined' && source !== null",
    });
    const result = await evaluate(page.cdp, `(async () => {
      const canvas = document.createElement("canvas");
      const blob = await new Promise(resolve => canvas.toBlob(resolve));
      await addAttachments([
        new File([blob], "sample.png", { type: "image/png" }),
        new File(["hello"], "notes.txt", { type: "text/plain" }),
      ]);
      const box = document.querySelector(".composer__box");
      const attachments = document.getElementById("attachments");
      const input = document.getElementById("input");
      const image = attachments.querySelector(".attachment:not(.attachment--file)");
      const file = attachments.querySelector(".attachment--file");
      const mirror = document.getElementById("skill-mirror");
      const attachmentsBox = attachments.getBoundingClientRect();
      const inputBox = input.getBoundingClientRect();
      return {
        order: [...box.children].indexOf(attachments) < [...box.children].indexOf(input),
        above: attachmentsBox.bottom <= inputBox.top + 1,
        imageSize: [Math.round(image.getBoundingClientRect().width), Math.round(image.getBoundingClientRect().height)],
        fileHeight: Math.round(file.getBoundingClientRect().height),
        uploads: attachments.querySelectorAll(".attachment").length,
        mirrorAligned: Math.abs(mirror.getBoundingClientRect().top - inputBox.top) <= 1,
      };
    })()`);
    assert.deepEqual(result, {
      order: true,
      above: true,
      imageSize: [44, 44],
      fileHeight: 28,
      uploads: 2,
      mirrorAligned: true,
    });
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  }
});

test("narrow composer keeps shortcuts on one line beside the context meter", async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      extraArgs: ["--window-size=1400,900"],
      readyExpression: "typeof source !== 'undefined' && source !== null",
    });
    const result = await evaluate(page.cdp, `(() => {
      syncApproval({ approval: "bypass", session_approval: "inherit", workspace_approval: "bypass" });
      renderStats({ steps: 1, context_tokens: 18, context_window: 100 });
      const composer = document.querySelector(".composer__inner");
      composer.style.width = "556px";
      const lineHeight = parseFloat(getComputedStyle(composerHint).lineHeight);
      return {
        lines: Math.round(composerHint.offsetHeight / lineHeight),
        meterVisible: byId("context-meter").offsetWidth > 0,
        sendFits: sendEl.getBoundingClientRect().right <= composer.getBoundingClientRect().right,
      };
    })()`);
    assert.deepEqual(result, { lines: 1, meterVisible: true, sendFits: true });
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  }
});
