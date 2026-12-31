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
  assert.match(css, /\.msg__live\s*\{[^}]*min-width:\s*0/);
  assert.match(css, /\.msg__live\s*\{[^}]*overflow:\s*hidden/);
  assert.match(css, /\.msg__live\s*\{[^}]*text-overflow:\s*ellipsis/);
  assert.match(css, /\.msg__live\s*\{[^}]*white-space:\s*nowrap/);
  assert.match(css, /data-streaming="true"[^\{]*turn__body[^\{]*thinking__reasoning/);
  assert.match(app, /className = "msg__live"/);
  assert.match(app, /refreshLiveStatus/);
});

test("overview pauses while hidden and polls once per active interval after resume", async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({ url: listen(server), readyExpression: "typeof source !== 'undefined' && source && !activityBusy" });
    const counts = await evaluate(page.cdp, `(async () => {
      let hidden = false;
      Object.defineProperty(document, 'hidden', { get: () => hidden });
      const visibility = value => {
        hidden = value;
        document.dispatchEvent(new Event('visibilitychange'));
      };
      let calls = 0;
      let now = Date.now();
      Date.now = () => now;
      let nextId = 10000;
      const timers = new Map();
      window.setTimeout = (fn, delay) => {
        const id = ++nextId;
        timers.set(id, { fn, due: now + delay });
        return id;
      };
      const clear = window.clearTimeout;
      window.clearTimeout = id => { if (!timers.delete(id)) clear(id); };
      const tick = async ms => {
        const end = now + ms;
        for (;;) {
          await Promise.resolve();
          const next = [...timers].sort((a,b) => a[1].due - b[1].due)[0];
          if (!next || next[1].due > end) break;
          timers.delete(next[0]);
          now = next[1].due;
          next[1].fn();
        }
        now = end;
        return calls;
      };
      let question = null;
      getJson = async () => { calls++; return { pending_interaction: question }; };
      setBusy(true);
      openActivity({focus:false});
      await tick(0);
      calls = 0;
      scheduleActivityRefresh();
      visibility(true);
      scheduleActivityRefresh();
      const paused = await tick(5000);
      visibility(false);
      const resumed = await tick(0);
      const active = await tick(3000);
      setBusy(false);
      closeActivity(true);
      question = {kind:'question', question:'继续吗', request_id:'q', options:[]};
      renderInteraction(question, 'session');
      const waiting = await tick(3000);
      const old = source;
      old.dispatchEvent(new MessageEvent('heartbeat', { lastEventId: '17' }));
      visibility(true);
      const stopped = await tick(31000);
      visibility(false);
      return [paused, resumed, active, waiting, stopped, old !== source, streamCursor];
    })()`);
    assert.deepEqual(counts, [0, 1, 3, 5, 5, true, 17]);
  } finally {
    await page?.dispose();
    server.close();
  }
});

test("task events refresh the board during history load, between requests and after reconnect", async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({ url: listen(server), readyExpression: "typeof source !== 'undefined' && source && !activityBusy" });
    const result = await evaluate(page.cdp, `(async () => {
      source.close();
      const tick = () => new Promise(resolve => window.setTimeout(resolve, 0));
      const snapshot = (revision, status) => ({
        session_id: "s", task_revision: revision,
        tasks: [{ id: "leaf", subject: "上线", status, revision }],
        task_history: [{ id: "leaf", subject: "上线", op: status === "completed" ? "complete" : "plan", revision }]
      });
      const send = revision => source.dispatchEvent(new MessageEvent("tasks_changed", {
        data: JSON.stringify({ session_id: "s", revision }), lastEventId: String(revision)
      }));
      let next = snapshot(1, "pending");
      const calls = [];
      getJson = async url => {
        calls.push(url);
        return url.includes("tasks=0") ? {session_id:"s"} : next;
      };
      selectActivityTab("tasks");
      openActivity({focus:false});
      await tick();
      const progress = () => activityPanes.tasks.querySelector(".task-tree-bar__note")?.textContent;
      const before = progress();
      let release;
      next = new Promise(resolve => { release = resolve; });
      const pending = refreshActivity();
      loadingEvents = [];
      historyCutoff = 4;
      send(2); send(3); send(4);
      await tick();
      loadingEvents = null;
      next = snapshot(4, "completed");
      release(snapshot(1, "pending"));
      await pending;
      await tick();
      const pushed = [progress(), byId("plan-progress").textContent, activityPanes.timeline.textContent];
      const total = calls.length;
      next = snapshot(2, "pending");
      await refreshActivity();
      const afterLateResponse = progress();
      let poll;
      const timeout = window.setTimeout;
      window.setTimeout = (fn, delay) => {
        if (delay === 1500 || delay === 12000) { poll = fn; return 99; }
        return timeout(fn, delay);
      };
      source.dispatchEvent(new Event("open"));
      next = snapshot(5, "pending");
      await tick();
      const afterReconnect = progress();
      const idlePoll = Boolean(poll);
      setBusy(true);
      poll();
      await tick();
      const afterPoll = [calls.at(-1), progress()];
      setBusy(false);
      let expire;
      const now = Date.now();
      window.setTimeout = (fn, delay) => {
        if (delay === 3000) { expire = fn; return 98; }
        return timeout(fn, delay);
      };
      next = snapshot(6, "pending");
      next.updated_at = new Date(now).toISOString();
      next.tasks[0].cooldown_until = now + 3000;
      await refreshActivity();
      const limited = byId("plan-goal").textContent;
      next = snapshot(6, "pending");
      expire();
      await tick();
      const ready = byId("plan-goal").textContent;
      next = {...snapshot(1, "completed"), session_id:"another"};
      await refreshActivity();
      return {before, pushed, total, afterLateResponse, afterReconnect, idlePoll, afterPoll,
        limited, ready, switched:progress()};
    })()`);
    assert.equal(result.before, "0% · 已完成 0 / 1 步");
    assert.deepEqual(result.pushed.slice(0, 2), ["100% · 已完成 1 / 1 步", "计划 100%"]);
    assert.match(result.pushed[2], /完成 · 上线/);
    assert.equal(result.total, 3);
    assert.equal(result.afterLateResponse, result.pushed[0]);
    assert.equal(result.afterReconnect, result.before);
    assert.equal(result.idlePoll, false);
    assert.deepEqual(result.afterPoll, ["/api/overview?tasks=0", result.before]);
    assert.match(result.limited, /限流/);
    assert.equal(result.ready, "上线");
    assert.equal(result.switched, result.pushed[0]);
  } finally {
    await page?.dispose();
    server.close();
  }
});

test("streamed plain paragraph can turn into rich text without losing or duplicating a prefix", async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({ url: listen(server), readyExpression: "typeof source !== 'undefined' && source" });
    const result = await evaluate(page.cdp, `(() => {
      const turn = ensureTurn();
      const prefix = '流式文字'.repeat(200);
      const parts = [prefix, 'ab', 'c', '**重点', '**', ' <tag> & ', '[站点](https://example.org)'];
      const seen = [];
      for (const delta of parts) {
        appendDelta({delta});
        while (turn.stream.queue.length) {
          cancelAnimationFrame(turn.stream.frame);
          pumpStream(turn);
        }
        seen.push(turn.text.textContent.slice(prefix.length));
      }
      finishStream(turn);
      return [seen, turn.text.textContent.startsWith(prefix), turn.text.querySelector('strong').textContent,
        turn.text.querySelector('a').getAttribute('href'), !turn.text.querySelector('tag')];
    })()`);
    assert.deepEqual(result, [["", "ab", "abc", "abc**重点", "abc重点", "abc重点 <tag> & ",
      "abc重点 <tag> & 站点"], true, "重点", "https://example.org", true]);
  } finally {
    await page?.dispose();
    server.close();
  }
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

test("process bar restores retries, clears on progress and keeps one failure after agent_end", async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({ url: listen(server), readyExpression: "typeof source !== 'undefined' && source && !activityBusy" });
    await page.cdp.send("Emulation.setDeviceMetricsOverride", { width: 360, height: 740, deviceScaleFactor: 1, mobile: true });
    const result = await evaluate(page.cdp, `(async () => {
      const send = (type, data = {}) => source.dispatchEvent(new MessageEvent(type, { data: JSON.stringify(data) }));
      const phase = () => chatEl.querySelector('.turn:last-child .msg__phase');
      const retry = {phase:'retrying', code:'rate_limit', message:'请求过多', description:'请求过多，2 秒后重试（1/3）',
        attempt:1, max_retries:3, delay_ms:2000, status:429};
      const failed = {...retry, phase:'failed', description:'请求过多，请稍后再试 <b>提示</b>' + 'x'.repeat(300)};
      const overview = issue => new Response(JSON.stringify({issue}));
      window.fetch = async () => new Response(JSON.stringify({running:true, messages:[], draft:{text:'已收到'},
        issue:{...retry, description:'历史重试'}}));
      await loadHistory('', historySeq);
      const resumed = phase().textContent;
      window.fetch = async () => overview(retry);
      await refreshActivity();
      const restored = phase().textContent;
      window.fetch = async () => overview(null);
      await refreshActivity();
      const cleared = phase().textContent;
      send('run_issue', retry);
      send('message_update', {delta:''});
      const waiting = phase().textContent;
      let release;
      window.fetch = () => new Promise(resolve => { release = resolve; });
      const pending = refreshActivity();
      send('message_update', {delta:'部分回答'});
      release(overview(retry));
      await pending;
      const recovered = phase().textContent;
      window.fetch = async () => overview(null);
      toastsEl.replaceChildren();
      send('run_issue', failed);
      send('message_end', {role:'assistant', message:{stop_reason:'error'}});
      send('turn_end', {stop_reason:'error'});
      send('agent_end');
      send('run_error', {issue:failed, message:'兼容错误'});
      const final = phase();
      const head = final.parentElement;
      const fits = final.checkVisibility() && final.scrollWidth <= final.clientWidth &&
        head.scrollHeight <= head.clientHeight && head.scrollWidth <= head.clientWidth;
      const live = [chatEl.querySelectorAll('.turn').length, final.textContent === '请求失败 · ' + failed.description,
        fits, final.children.length, toastsEl.childElementCount, chatEl.querySelector('.text').textContent.trim()];
      send('agent_start'); send('run_issue', retry);
      send('turn_end', {stop_reason:'aborted'}); send('agent_end');
      send('run_error', {cancelled:true, message:'旧错误'});
      const stopped = [phase().textContent, toastsEl.childElementCount];
      resetChat();
      renderHistory([{role:'assistant',issue:failed,error:'旧提示'}, {role:'user',text:'再试'},
        {role:'assistant',failed:true,error:'旧提示'}, {role:'user',text:'停止'},
        {role:'assistant',stopped:true,error:'不能显示'}]);
      const history = [...chatEl.querySelectorAll('.msg__phase')].map(el => el.textContent);
      return {resumed, restored, cleared, waiting, recovered, live, stopped, history};
    })()`);
    assert.equal(result.resumed, "正在重试 · 历史重试");
    assert.equal(result.restored, "正在重试 · 请求过多，2 秒后重试（1/3）");
    assert.match(result.cleared, /^接收回答/);
    assert.equal(result.waiting, result.restored);
    assert.match(result.recovered, /^接收回答/);
    assert.deepEqual(result.live, [1, true, true, 0, 0, "已收到部分回答"]);
    assert.deepEqual(result.stopped, ["已停止", 0]);
    assert.deepEqual(result.history, ["请求失败 · 请求过多，请稍后再试 <b>提示</b>" + "x".repeat(300), "请求失败 · 旧提示", "已停止"]);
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

    const layout = await evaluate(page.cdp, `(() => {
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      send("tool_end", { id: "read-1", name: "read", status: "ok", text: "FILE", duration_ms: 12 });
      send("message_start", { role: "assistant" });
      send("message_update", { thinking: "再核对设置" });
      const head = chatEl.querySelector(".msg__head");
      const height = head.offsetHeight;
      send("message_update", { thinking: "继续检查分页示例的显示状态".repeat(20) });
      const slot = head.querySelector(".msg__live");
      const button = head.querySelector(".thinking__head");
      return {
        height, longHeight: head.offsetHeight,
        truncated: slot.clientWidth > 0 && slot.scrollWidth > slot.clientWidth,
        statsVisible: button.checkVisibility() && button.getBoundingClientRect().right <= head.getBoundingClientRect().right,
      };
    })()`);
    assert.equal(layout.longHeight, layout.height, "long thinking must not wrap the message head");
    assert.equal(layout.truncated, true);
    assert.equal(layout.statsVisible, true);

    const expanded = await evaluate(page.cdp, `(() => {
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

test("scheduled activity shows the latest skip and previous deliveries", async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({ url: listen(server), readyExpression: "typeof renderSchedule === 'function'" });
    const result = await evaluate(page.cdp, `(() => {
      renderSchedule({ schedule: [{
        id: "sch-1", status: "active", title: "巡检",
        timing: {kind:"cron", expression:"@weekdays", timezone:"Asia/Shanghai"},
        history: [
          {status:"delivered", recorded_at:"2026-01-02T01:00:00Z"},
          {status:"skipped_precheck", recorded_at:"2026-01-05T01:00:00Z", reason:"前置检查退出码 1"},
        ],
      }] });
      const pane = document.querySelector("#activity-pane-schedule");
      const summary = pane.querySelector("summary");
      summary.click();
      return [pane.textContent, summary.textContent, pane.querySelector("details").open];
    })()`);
    assert.match(result[0], /@weekdays Asia\/Shanghai/);
    assert.match(result[0], /已投递/);
    assert.match(result[1], /跳过（前置检查未通过）.*退出码 1/);
    assert.equal(result[2], true);
  } finally {
    await page?.dispose();
    server.close();
  }
});
