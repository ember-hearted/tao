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

test("process clock counts actual model activity, survives tool failure and resets on switch", async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({ url: listen(server), readyExpression: "typeof source !== 'undefined' && source !== null" });
    const states = await evaluate(page.cdp, `(async () => {
      let now = 100000;
      Date.now = () => now;
      const timers = new Set();
      window.setInterval = fn => { timers.add(fn); return fn; };
      window.clearInterval = fn => timers.delete(fn);
      const send = (type, data = {}, target = source) =>
        target.dispatchEvent(new MessageEvent(type, { data: JSON.stringify(data) }));
      const results = [];
      const tick = seconds => {
        now += seconds * 1000;
        timers.forEach(fn => fn());
        results.push(chatEl.querySelector('.turn:last-child .msg__phase')?.textContent);
      };
      const model = () => send('message_start', {role:'assistant'});
      send('agent_start'); model(); tick(31);
      send('message_update', {thinking:'x'}); tick(5);
      send('message_update', {delta:'first'}); tick(9);
      send('heartbeat'); send('message_update', {delta:''}); send('sessions_updated'); tick(22);
      send('tool_args_progress', {index:0, name:'edit', bytes:2});
      send('tool_args_progress', {index:1, name:'', bytes:1}); tick(1);
      send('tool_args_progress', {index:0, name:'edit', bytes:9}); tick(2);
      send('message_end', {role:'assistant', message:{stop_reason:'toolUse'}});
      send('tool_start', {id:'a',name:'job_output',args:{wait:true}}); tick(40);
      renderInteraction({request_id:'a',kind:'approval',tool:'job_output'}, 's', '.'); tick(38);
      renderInteraction(null);
      send('tool_end', {id:'a',status:'ok'});
      send('tool_start', {id:'b',name:'grep'}); tick(8);
      send('tool_update', {id:'b',text:'已读取 40 个文本文件'});
      results.push(chatEl.querySelector('.msg__live').textContent);
      send('tool_end', {id:'b',status:'error'}); model(); tick(2);
      send('message_update', {delta:'recovered'}); send('agent_end'); tick(4);
      send('agent_start'); send('turn_end', {stop_reason:'aborted'}); send('agent_end'); tick(0);
      send('agent_start'); send('run_error', {message:'failed'}); tick(0);
      results.push(timers.size);
      send('agent_start'); model();
      const previous = source;
      previous.close(); connectEvents(0);
      send('message_update', {thinking:'stale'}, previous); tick(6);
      resetChat(); results.push(timers.size);
      window.fetch = async () => new Response(JSON.stringify({running:true, messages:[],
        model_activity:{kind:'args', elapsed_ms:21000, idle_ms:8000, calls:[{index:1,name:'edit',bytes:15}]}}));
      await loadHistory('resumed', historySeq); tick(1);
      resetChat(); results.push(timers.size);
      return results;
    })()`);
    assert.deepEqual(states, [
      "等待模型 31 秒 · 尚未收到模型数据", "接收思考 5 秒 · 最近数据 5 秒前",
      "接收回答 9 秒 · 最近数据 9 秒前", "接收回答 31 秒 · 已 31 秒未收到模型数据",
      "正在生成工具参数 1 秒 · 最近数据 1 秒前 · #1 edit 2 B · #2 工具 1 B",
      "正在生成工具参数 3 秒 · 最近数据 2 秒前 · #1 edit 9 B · #2 工具 1 B",
      "等待后台任务 40 秒", "等待审批 38 秒", "执行工具 8 秒", "已读取 40 个文本文件", "等待模型 2 秒",
      "已完成", "已停止", "请求失败", 0, "等待模型 6 秒", 0,
      "正在生成工具参数 22 秒 · 最近数据 9 秒前 · #2 edit 15 B", 0,
    ]);
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
});

test("collapsed running turns show live activity in the message head", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof renderHistory === 'function' && typeof source !== 'undefined' && source !== null",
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
