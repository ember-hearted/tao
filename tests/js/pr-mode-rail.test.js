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

test("PR mode starts the mode rail before the prompt group separator", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: `http://127.0.0.1:${server.address().port}/`,
      readyExpression: "typeof syncMode === 'function' && typeof source !== 'undefined' && source !== null",
    });
    const result = await evaluate(page.cdp, `(async () => {
      const rail = document.querySelector(".mode-rail");
      const order = [...rail.children].map((node) => node.id || node.className);
      const sep = byId("mode-rail-sep");
      const pr = byId("pr-mode");
      const align = byId("align-mode");
      syncMode({
        pr: true, pr_available: true,
        brief: false, brief_available: true,
        align: false, align_available: true,
        quick_actions: [],
      });
      const ready = [pr.disabled, pr.ariaChecked, pr.dataset.tip, order, sep.hidden];
      syncMode({
        pr: false, pr_available: false,
        brief: false, brief_available: true,
        align: false, align_available: true,
        quick_actions: [],
      });
      const blocked = [pr.disabled, pr.dataset.tip];
      syncMode({
        pr: false, pr_available: true,
        brief: false, brief_available: true,
        align: false, align_available: true,
        quick_actions: [],
      });
      const calls = [];
      postJson = async (url, body) => {
        calls.push([url, body]);
        return {
          pr: true, pr_available: true,
          brief: false, brief_available: true,
          align: body.align === true, align_available: true,
          quick_actions: [],
        };
      };
      pr.click();
      await new Promise((resolve) => setTimeout(resolve, 20));
      setBusy(true);
      align.click();
      await Promise.resolve();
      const enabled = [align.ariaChecked, align.disabled, byId("brief-mode").ariaChecked];
      align.click();
      await Promise.resolve();
      setBusy(false);
      return { ready, blocked, calls, after: [pr.ariaChecked, pr.disabled], enabled,
        disabled: [align.ariaChecked, align.disabled] };
    })()`);
    assert.ok(result.ready[0] === false);
    assert.equal(result.ready[1], "true");
    assert.match(result.ready[2], /主分支/);
    assert.deepEqual(result.ready[3], [
      "pr-mode",
      "mode-rail-sep",
      "brief-mode",
      "align-mode",
      "mode-more-wrap",
      "worktree-mode",
    ]);
    assert.equal(result.ready[4], false);
    assert.deepEqual(result.blocked, [true, "PR 模式需要在主分支且非只读会话中使用"]);
    assert.deepEqual(result.calls, [
      ["/api/settings", { pr: true }],
      ["/api/settings", { align: true }],
      ["/api/settings", { align: false }],
    ]);
    assert.deepEqual(result.enabled, ["true", false, "false"]);
    assert.deepEqual(result.disabled, ["false", false]);
    assert.deepEqual(result.after, ["true", false]);
    await page.cdp.send("Emulation.setDeviceMetricsOverride", {
      width: 320, height: 720, deviceScaleFactor: 1, mobile: true,
    });
    const overflow = await evaluate(page.cdp, `(() => {
      worktreeSwitch.hidden = false;
      layoutModeRail();
      const menu = byId("mode-more-menu");
      return {
        rail: [...document.querySelector(".mode-rail").children]
          .filter((node) => !node.hidden)
          .map((node) => node.id),
        menu: [...menu.children].map((node) => node.id || node.dataset.quickId),
      };
    })()`);
    assert.deepEqual(overflow.rail, ["pr-mode", "mode-more-wrap", "worktree-mode"]);
    assert.deepEqual(overflow.menu, ["brief-mode", "align-mode"]);
    const leader = await evaluate(page.cdp, `(() => {
      byId("main").classList.add("is-leader");
      layoutModeRail();
      const align = byId("align-mode");
      return [align.innerText.trim(), align.checkVisibility(), align.disabled, align.dataset.tip];
    })()`);
    assert.deepEqual(leader.slice(0, 3), ["智能对齐", true, false]);
    assert.match(leader[3], /简单请求直接处理/);
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});
