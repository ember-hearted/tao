"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");

test("workspace leader owns a live board, retains chat and relinquishes its role", { timeout: 45000 }, async () => {
  const { launchPage, evaluate, waitUntil } = await import("../../scripts/lib/browser.mjs");
  const calls = [];
  const state = { leader_id: null, leader_path: null, tasks: [], events: [], revision: 0, paused: false };
  const rows = [
    { path: "/b.jsonl", id: "b", name: "b.jsonl", title: "测试", bytes: 123 },
    { path: "/a.jsonl", id: "a", name: "a.jsonl", title: "项目统筹", bytes: 40 },
  ];
  let stream;
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, "http://127.0.0.1");
    const json = data => res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify(data));
    if (url.pathname === "/api/history") return json({ path: rows[1].path, messages: [] });
    if (url.pathname === "/api/sessions") return json({
      current: rows[1].path,
      sessions: rows.map(row => ({ ...row, leader: row.path === state.leader_path })),
    });
    if (url.pathname === "/api/lead") {
      if (req.method === "POST") {
        let body = "";
        for await (const chunk of req) body += chunk;
        const cmd = JSON.parse(body);
        calls.push(cmd);
        if (cmd.action === "promote") Object.assign(state, { leader_id: "a", leader_path: cmd.path });
        if (cmd.action === "demote") Object.assign(state, { leader_id: null, leader_path: null });
        if (cmd.action === "pause" || cmd.action === "resume") state.paused = cmd.action === "pause";
        if (cmd.action === "assign") state.tasks.push({
          id: cmd.task_id, title: cmd.title, session_path: cmd.target, status: "running", deps: cmd.deps || [], attempts: 1,
        });
        state.revision++;
      }
      return json(state);
    }
    if (url.pathname === "/api/events") {
      stream = res.writeHead(200, { "content-type": "text/event-stream" });
      return stream.write(": connected\n\n");
    }
    const file = url.pathname === "/" ? "index.html" : url.pathname.slice(1);
    const type = { ".html": "text/html", ".css": "text/css", ".js": "text/javascript", ".svg": "image/svg+xml" }[path.extname(file)];
    if (!type || path.basename(file) !== file) return res.writeHead(404).end("{}");
    const data = fs.readFileSync(path.join(__dirname, "../../src/app/static", file));
    res.writeHead(200, { "content-type": type + "; charset=utf-8" }).end(data);
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  let page;
  try {
    page = await launchPage({ url: "http://127.0.0.1:" + server.address().port + "/" });
    await page.cdp.send("Emulation.setDeviceMetricsOverride", { width: 1366, height: 800, deviceScaleFactor: 1, mobile: false });
    const run = expr => evaluate(page.cdp, expr);
    const wait = expr => waitUntil(page.cdp, expr, 5000, expr);
    const click = selector => run('document.querySelector(' + JSON.stringify(selector) + ').click()');
    const lead = '[data-path="/a.jsonl"] ';
    await wait('connected && sessions.length === 2');
    await click(lead + '[data-act="more"]');
    await click(lead + '[aria-label="升格为领队"]');
    await click('#lead-dialog .btn--primary');
    await wait('!byId("lead-board").hidden && !byId("lead-add").disabled');
    assert.equal(await run('sessionList.querySelector(".conv").dataset.path'), "/a.jsonl");
    assert.equal(await run('!!sessionList.querySelector(".conv [aria-label=归档会话]")'), true);
    assert.equal(await run('!!sessionList.querySelector(".conv:first-child [aria-label=升格为领队]")'), false);
    assert.equal(await run('!!sessionList.querySelector(\'[data-path="/a.jsonl"] [aria-label=归档会话]\')'), false);
    assert.equal(await run('byId("input").checkVisibility()'), true);
    await run('byId("input").value = "保留领队草稿"');
    await click('#lead-add');
    await click('#lead-dialog input[value="/b.jsonl"]');
    await run('byId("lead-goal").value = "验证 <b>恢复</b>"');
    await click('#lead-dialog .btn--primary');
    await wait('byId("lead-tasks").innerText.includes("验证 <b>恢复</b>")');
    assert.equal(calls[1].target, "/b.jsonl");
    assert.equal(calls[1].path, "/a.jsonl");
    assert.ok(calls[1].task_id);
    await click('#lead-pause');
    await wait('byId("lead-pause").textContent.includes("恢复")');
    state.tasks[0].status = "completed";
    state.events.push({ seq: ++state.revision, at: Date.now() / 1000, kind: "completed", text: "恢复通过", task_id: calls[1].task_id });
    stream.write("event: lead\ndata: {}\n\n");
    await wait('byId("lead-events").innerText.includes("恢复通过")');
    await click('#lead-list');
    assert.ok(await run('byId("lead-tasks").innerText.includes("已完成")'));
    assert.equal(await run('byId("input").value'), "保留领队草稿");
    await page.cdp.send("Emulation.setDeviceMetricsOverride", { width: 360, height: 720, deviceScaleFactor: 1, mobile: true });
    await click('#chat-tab');
    assert.equal(await run('byId("input").checkVisibility()'), true);
    await click('#lead-tab');
    assert.equal(await run('byId("lead-board").checkVisibility()'), true);
    assert.equal(await run('document.documentElement.scrollWidth <= innerWidth'), true);
    await click(lead + '[data-act="more"]');
    await click(lead + '[aria-label="降格为普通会话"]');
    await click('#lead-dialog .btn--primary');
    await wait('byId("lead-tab").hidden && byId("lead-board").hidden');
    await wait('sessionList.querySelectorAll("[aria-label=归档会话]").length === 2');
    assert.deepEqual(calls.map(c => c.action), ["promote", "assign", "pause", "demote"]);
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
});
