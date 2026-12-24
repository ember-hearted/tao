"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const http = require("node:http");
const fs = require("node:fs");
const path = require("node:path");

const PAGE = `<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"></head>
<body>
  <button id="chat-tab" type="button" aria-pressed="true">会话</button>
  <button id="review-tab" type="button" aria-pressed="false">评审</button>
  <main id="main">
    <section id="review-board" hidden>
      <div id="review-source" role="group">
        <button type="button" value="worktree" aria-pressed="true">工作区变更</button>
        <button type="button" value="branch" aria-pressed="false">分支提交</button>
        <button type="button" value="pr" aria-pressed="false">PR</button>
      </div>
      <button id="review-refresh" type="button">刷新</button>
      <button id="review-run" type="button">变更评审</button>
      <div id="review-status" role="status"></div>
      <div id="review-content"></div>
      <dialog id="review-dialog">
        <h2 id="review-question"></h2>
        <div id="review-choices"></div>
        <button id="review-confirm" type="button">确认</button>
      </dialog>
    </section>
  </main>
  <script src="/review.js"></script>
  <script>
    window.runs = [];
    window.board = createReviewBoard({
      getJson: async () => ({
        path: "s.jsonl",
        version: { key: "demo", branch: "feature", base: "main" },
        requirement: { text: "给列表加分页", source: "e1" },
        changeset: null,
        review: null,
      }),
      session: () => ({ path: "s.jsonl", seq: 1, busy: false }),
      prepare: () => true,
      draft: () => {},
      run: base => { window.runs.push(base); },
    });
  </script>
</body>
</html>`;

test("review board dispatches one merged action for worktree and branch only", async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = http.createServer((req, res) => {
    if (req.url === "/review.js") {
      res.setHeader("Content-Type", "text/javascript; charset=utf-8");
      fs.createReadStream(path.join(__dirname, "../../src/app/static/review.js")).pipe(res);
      return;
    }
    res.setHeader("Content-Type", "text/html; charset=utf-8");
    res.end(PAGE);
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  let page;
  try {
    page = await launchPage({
      url: `http://127.0.0.1:${server.address().port}/`,
      readyExpression: "typeof window.board !== 'undefined'",
    });
    const result = await evaluate(page.cdp, `(async () => {
      const wait = () => new Promise(resolve => setTimeout(resolve, 20));
      const run = document.getElementById("review-run");
      document.getElementById("review-tab").click();
      await wait();
      const emptyCopy = document.getElementById("review-content").textContent;
      run.click();
      window.board.reset();
      document.getElementById("review-tab").click();
      await wait();
      document.querySelector('#review-source [value="branch"]').click();
      await wait();
      run.click();
      window.board.reset();
      document.getElementById("review-tab").click();
      await wait();
      document.querySelector('#review-source [value="pr"]').click();
      await wait();
      const prHidden = run.hidden;
      run.click();
      window.board.reset();
      const resetVisible = !run.hidden;
      return {
        runs: window.runs.slice(),
        emptyCopy,
        prHidden,
        resetVisible,
        label: run.textContent.trim(),
      };
    })()`);
    assert.deepEqual(result.runs, ["worktree", "branch"]);
    assert.match(result.emptyCopy, /变更评审/);
    assert.equal(result.prHidden, true);
    assert.equal(result.resetVisible, true);
    assert.equal(result.label, "变更评审");
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  }
});
