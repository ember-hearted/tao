"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");

test("workspace leader owns a live board, retains chat and relinquishes its role", { timeout: 45000 }, async () => {
  const { launchPage, evaluate, waitUntil } = await import("../../scripts/lib/browser.mjs");
  const calls = [];
  const reads = [];
  let rejectMessage = false;
  const state = { leader_id: null, leader_path: null, tasks: [], events: [], revision: 0, paused: false, group_completed: true };
  const rows = [
    { path: "/b.jsonl", id: "b", name: "b.jsonl", title: "测试", bytes: 123 },
    { path: "/a.jsonl", id: "a", name: "a.jsonl", title: "项目统筹", bytes: 40 },
  ];
  const older = [];
  let stream;
  let schedule = [];
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, "http://127.0.0.1");
    const json = data => res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify(data));
    if (url.pathname === "/api/overview") return json({ session_id: "a", schedule });
    if (url.pathname === "/api/history") return json({ path: rows[1].path, messages: [] });
    if (url.pathname === "/api/sessions") return json({
      current: rows[1].path,
      sessions: rows.map(row => ({ ...row, leader: row.path === state.leader_path })),
    });
    if (url.pathname === "/api/lead/events") {
      const filter = url.searchParams.get("filter");
      const before = Number(url.searchParams.get("before"));
      const rest = older.filter(e => e.seq < before && (filter === "all" || (filter === "reports" ? e.report_id : e.kind === "failed")));
      return json({ events: rest.slice(0, 30), next_before: rest.length > 30 ? rest[29].seq : null });
    }
    if (url.pathname === "/api/lead") {
      if (req.method === "POST") {
        let body = "";
        for await (const chunk of req) body += chunk;
        const cmd = JSON.parse(body);
        if (cmd.action === "read_task") return json({ text: state.tasks.find(t => t.id === cmd.task_id).title });
        if (cmd.action === "read_report") {
          reads.push(cmd.report_id);
          return json({ text: cmd.report_id === "old" ? "**原始失败信息**" : "完整结果", next_offset: null });
        }
        if (cmd.action === "message" && rejectMessage) {
          res.writeHead(409, { "Content-Type": "application/json" });
          return res.end(JSON.stringify({ error: "任务已更新" }));
        }
        calls.push(cmd);
        if (cmd.action === "promote") Object.assign(state, { leader_id: "a", leader_path: cmd.path });
        if (cmd.action === "demote") Object.assign(state, { leader_id: null, leader_path: null });
        if (cmd.action === "pause" || cmd.action === "resume") state.paused = cmd.action === "pause";
        if (cmd.action === "group" || cmd.action === "ungroup") state.group_completed = cmd.action === "group";
        if (cmd.action === "cancel" || cmd.action === "retry") {
          state.tasks.find(t => t.id === cmd.task_id).status = cmd.action === "cancel" ? "cancelled" : "queued";
        }
        if (cmd.action === "assign") {
          state.tasks.push({
            id: cmd.task_id, title: cmd.title, session_path: cmd.target, status: "running", deps: cmd.deps || [], attempts: 1,
          });
          rows[0].lead_parent_id = "a";
          rows.push(
            { path: "/c.jsonl", id: "c", title: "复查", bytes: 42, lead_parent_id: "b" },
            { path: "/d.jsonl", id: "d", title: "周报", bytes: 10 },
          );
        }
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
    const mouse = (type, point, options) => page.cdp.send("Input.dispatchMouseEvent", { type, ...point, ...options });
    const wheel = (point, deltaY) => mouse("mouseWheel", point, { deltaX: 0, deltaY });
    const bounds = selector => run('document.querySelector(' + JSON.stringify(selector) + ').getBoundingClientRect().toJSON()');
    const resize = width => page.cdp.send("Emulation.setDeviceMetricsOverride", {
      width, height: 800, deviceScaleFactor: 1, mobile: false,
    });
    const toggleChat = async () => {
      const rect = await bounds("#lead-chat-toggle");
      const point = { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
      await mouse("mousePressed", point, { button: "left", buttons: 1, clickCount: 1 });
      await mouse("mouseReleased", point, { button: "left", clickCount: 1 });
    };
    const chatExpanded = 'byId("lead-chat-toggle").ariaExpanded === "true" && ' +
      'byId("lead-board").checkVisibility() && byId("input").checkVisibility()';
    const folded = 'byId("lead-chat-toggle").ariaExpanded === "false" && byId("lead-chat-toggle").checkVisibility() && ' +
      '!byId("input").checkVisibility() && !byId("thread-scroll").checkVisibility()';
    const action = text => run('[...document.querySelectorAll(".lead-actions button")].find(b => b.textContent === ' + JSON.stringify(text) + ').click()');
    const lead = '[data-path="/a.jsonl"] ';
    await wait('connected && sessions.length === 2');
    await click(lead + '[data-act="more"]');
    await click(lead + '[aria-label="升格为领队"]');
    await click('#lead-dialog .btn--primary');
    await wait('!byId("lead-board").hidden && !byId("lead-add").disabled');
    assert.equal(await run('byId("lead-note").checkVisibility()'), false);
    const scheduled = 'byId("lead-schedule").checkVisibility()';
    assert.equal(await run(scheduled), false);
    schedule = [
      { title: "每日汇总", status: "active", scheduled_at: "2031-03-04T10:30:00", targets_current: true },
      { title: "同步文档", status: "paused" },
      { title: "每周巡检", status: "paused" },
      { title: "昨日回顾", status: "ended" },
    ];
    await click("#lead-refresh");
    await wait(scheduled);
    assert.match(await run('byId("lead-schedule").innerText'), /定时任务 · 3.*每日汇总.*下次 .*03-04 10:30.*同步文档.*已暂停/s);
    assert.equal(await run('byId("lead-schedule").innerText.includes("昨日回顾")'), false);
    assert.ok(await run('byId("lead-tasks").innerText.includes("还没有团队任务")'));
    await click("#lead-list");
    assert.equal(await run(scheduled), false);
    await click("#lead-flow");
    await click("#lead-schedule button");
    await wait('byId("activity-pane-schedule").checkVisibility()');
    assert.ok(await run('byId("activity-pane-schedule").innerText.includes("昨日回顾")'));
    await click("#activity-close");
    await wait('!activityBusy');
    schedule = schedule.slice(1);
    await run('refreshActivity({poll: true})');
    await wait('byId("lead-schedule").innerText.includes("定时任务 · 2")');
    assert.equal(await run('byId("lead-schedule").innerText.includes("下次")'), false);
    schedule = schedule.slice(2);
    await run('refreshActivity({poll: true})');
    await wait('!' + scheduled);
    state.note = { status: "待评审", text: "已验证 <b>登录</b>，等待确认" };
    stream.write('event: tool_end\ndata: {"name":"workspace_note_update","status":"ok"}\n\n');
    await wait('byId("lead-note").checkVisibility()');
    assert.equal(await run('byId("lead-note").innerText'), "待评审 · 已验证 <b>登录</b>，等待确认");
    assert.equal(await run('byId("lead-note").isContentEditable'), false);
    assert.equal(await run('sessionList.querySelector(".conv").dataset.path'), "/a.jsonl");
    assert.equal(await run('!!sessionList.querySelector(".conv [aria-label=归档会话]")'), true);
    assert.equal(await run('!!sessionList.querySelector(".conv:first-child [aria-label=升格为领队]")'), false);
    assert.equal(await run('!!sessionList.querySelector(\'[data-path="/a.jsonl"] [aria-label=归档会话]\')'), false);
    assert.equal(await run('byId("input").checkVisibility()'), true);
    assert.equal(await run('shell.classList.contains("is-collapsed") && sidebar.inert'), true);
    await click("#sidebar-toggle");
    assert.equal(await run('document.querySelector(".session-others").open'), false);
    await click(".session-others summary");
    await wait('otherSessionsOpen');
    await run("loadSessions()");
    assert.equal(await run('document.querySelector(".session-others").open'), true);
    await run('sessionSearch.value = "测试"; renderSessions()');
    assert.equal(await run('sessionList.querySelector(".conv").dataset.path'), "/b.jsonl");
    await run('sessionSearch.value = ""; renderSessions()');
    await click("#sidebar-collapse");
    await run('byId("input").value = "保留领队草稿"');
    await resize(1200);
    await wait('byId("main").clientWidth === 1200 && ' + chatExpanded);
    const splitWidth = (await bounds("#lead-board")).width;
    await toggleChat();
    await wait(folded);
    assert.ok((await bounds("#lead-board")).width > splitWidth + 300);
    assert.ok((await bounds("#lead-chat-toggle")).right >= 1170);
    await resize(800);
    await wait('byId("main").clientWidth === 800 && ' + folded);
    await resize(1200);
    await run("leadBoard.refresh()");
    await wait('byId("main").clientWidth === 1200 && ' + folded);
    await toggleChat();
    await wait(chatExpanded);
    await click("#sidebar-toggle");
    await wait(folded);
    await click("#sidebar-collapse");
    await wait(chatExpanded);
    await resize(1366);
    assert.equal(await run('byId("input").value'), "保留领队草稿");
    await click('#lead-add');
    await click('#lead-dialog input[value="/b.jsonl"]');
    await run('byId("lead-goal").value = "验证 <b>恢复</b>"');
    await click('#lead-dialog .btn--primary');
    await wait('byId("lead-tasks").innerText.includes("验证 <b>恢复</b>")');
    assert.equal(calls[1].target, "/b.jsonl");
    assert.equal(calls[1].path, "/a.jsonl");
    assert.ok(calls[1].task_id);
    await wait('!!sessionList.querySelector(".session-children .session-children .conv")');
    await click("#sidebar-toggle");
    await click(".session-others summary");
    await wait('!otherSessionsOpen');
    assert.equal(await run('sessionList.querySelector(".session-others summary").textContent'), "其他会话 · 1");
    assert.deepEqual(await run('[...sessionList.querySelectorAll(".conv")].filter(el => el.checkVisibility()).map(el => el.dataset.path)'),
      ["/a.jsonl", "/b.jsonl", "/c.jsonl"]);
    await run('sessionSearch.value = "复查"; renderSessions()');
    assert.equal(await run('sessionList.querySelector(".session-group > .conv").dataset.path'), "/c.jsonl");
    await run('sessionSearch.value = ""; renderSessions()');
    await click("#sidebar-collapse");
    assert.equal(await run('getComputedStyle(document.querySelector("#lead-tasks path.is-running")).animationName'), "lead-dash");
    await page.cdp.send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-reduced-motion", value: "reduce" }] });
    assert.equal(await run('getComputedStyle(document.querySelector("#lead-tasks path.is-running")).animationName'), "none");
    await click('#lead-pause');
    await wait('byId("lead-pause").textContent.includes("恢复")');
    state.tasks[0].status = "completed";
    state.events.push({ seq: ++state.revision, at: Date.now() / 1000, kind: "completed", text: "恢复通过", task_id: calls[1].task_id });
    stream.write("event: lead\ndata: {}\n\n");
    await wait('byId("lead-events").innerText.includes("恢复通过")');
    assert.ok(await run('document.querySelector(".lead-completed .lead-task").innerText.includes("验证 <b>恢复</b>")'));
    assert.equal(await run('byId("lead-tasks").innerText.includes("工作区 ·")'), false);
    const savedTask = state.tasks.pop();
    const savedEvent = state.events.pop();
    stream.write('event: lead\ndata: {"archive_changed":true}\n\n');
    await wait('byId("lead-tasks").innerText.includes("还没有团队任务")');
    assert.equal(await run('byId("lead-events").innerText.includes("恢复通过")'), false);
    state.tasks.push(savedTask);
    state.events.push(savedEvent);
    stream.write('event: lead\ndata: {"archive_changed":true}\n\n');
    await wait('byId("lead-events").innerText.includes("恢复通过")');
    state.leader_usage = { total: 1200, turns: 2, steps: 4 };
    state.tasks[0].usage = { total: 540, turns: 1, steps: 3 };
    await run("leadBoard.refresh()");
    assert.equal(await run('byId("lead-usage").dataset.tip'), "合计 1,740 Token · 3 轮 · 7 步");
    assert.equal(await run('byId("lead-usage").querySelector("strong").textContent'), "1.7K");
    await click("#lead-usage");
    assert.equal(await run('document.querySelector(".lead-breakdown tbody tr:last-child").cells[1].textContent'), "540");
    await click("#lead-dialog .icon-btn");
    state.leader_usage = { total: 3058455, turns: 8, steps: 90 };
    state.tasks[0].usage = { total: 27526092, turns: 32, steps: 400 };
    await run("leadBoard.refresh()");
    assert.deepEqual(await run('[...byId("lead-usage").children].map(el => el.textContent)'),
      ["合计 30.6M Token", "40 轮", "490 步", "用量明细"]);
    await click("#lead-usage");
    assert.equal(await run('document.querySelector(".lead-breakdown tbody td:nth-child(2)").textContent'), "30,584,547");
    assert.deepEqual(await run('[...document.querySelectorAll(".lead-share")].map(el => el.textContent)'), ["10%", "90%"]);
    await click("#lead-dialog .icon-btn");
    const frame = await bounds(".lead-space");
    const controls = await bounds("#lead-zoom");
    assert.ok(controls.right < frame.right && controls.right > frame.right - 20);
    assert.ok(controls.bottom < frame.bottom && controls.bottom > frame.bottom - 20);
    assert.ok((await bounds("#lead-refresh")).bottom <= frame.top);
    const first = await bounds(".lead-task");
    const cursor = { x: Math.round(first.left + first.width * .75), y: Math.round(first.top + first.height * .3) };
    await wheel(cursor, -120);
    await wait('parseInt(byId("lead-scale").textContent) > 100');
    const enlarged = await bounds(".lead-task");
    assert.ok(enlarged.width > first.width);
    assert.ok(Math.abs(enlarged.left + enlarged.width * .75 - cursor.x) < 1);
    assert.ok(Math.abs(enlarged.top + enlarged.height * .3 - cursor.y) < 1);

    const end = { x: cursor.x - 85, y: cursor.y + 40 };
    await mouse("mousePressed", cursor, { button: "right", buttons: 2, clickCount: 1 });
    await mouse("mouseMoved", end, { button: "right", buttons: 2 });
    await mouse("mouseReleased", end, { button: "right", clickCount: 1 });
    await mouse("mouseMoved", cursor);
    await run("leadBoard.refresh()");
    const moved = await bounds(".lead-task");
    assert.deepEqual(await bounds("#lead-zoom"), controls);
    assert.ok(Math.abs(moved.left - enlarged.left + 85) < 1);
    assert.ok(Math.abs(moved.top - enlarged.top - 40) < 1);
    assert.equal(await run('byId("lead-dialog").open'), false);
    await mouse("mousePressed", end, { button: "left", buttons: 1, clickCount: 1 });
    await mouse("mouseReleased", end, { button: "left", clickCount: 1 });
    await wait('byId("lead-dialog").open');
    await click("#lead-dialog .icon-btn");
    await wheel(end, 120);
    await wait('document.querySelector(".lead-task").getBoundingClientRect().width < ' + enlarged.width);
    await click("#lead-fit");
    assert.ok(Math.abs((await bounds(".lead-task")).left - first.left) < 1);
    await click('#lead-list');
    assert.equal(await run('byId("lead-group").checkVisibility()'), false);
    assert.equal(await run('byId("lead-zoom").checkVisibility()'), false);
    assert.ok(await run('byId("lead-tasks").innerText.includes("已完成")'));
    assert.equal(await run('byId("input").value'), "保留领队草稿");
    assert.equal(await run('document.querySelector(".width-handle").checkVisibility()'), false);
    assert.equal(await run('byId("mode-rail-sep").checkVisibility()'), false);
    assert.equal(await run('document.querySelector(".is-list details").open'), false);
    const task = state.tasks[0];
    const failure = { task_id: task.id, kind: "failed", text: "第一轮缺少配置", report_id: "old", attempt: 1, legacy: true };
    const success = { task_id: task.id, kind: "completed", text: "修复已通过", report_id: "new", attempt: 2 };
    Object.assign(task, { attempts: 2, report_id: "new", label: "核验配置", title: "详细的验收目标".repeat(150), result: success.text });
    state.events = [success, failure].map((event, i) => ({ ...event, at: Date.now() / 1000, seq: 10 - i }));
    state.revision = 10;
    stream.write("event: lead\ndata: {}\n\n");
    await wait('byId("lead-events").innerText.includes("第一轮缺少配置")');
    await click('.is-list summary');
    await wait('document.querySelector(".is-list .lead-task")?.innerText.includes("核验配置")');
    assert.equal(await run('byId("lead-tasks").textContent.includes("详细的验收目标")'), false);
    assert.equal(await run('document.querySelector(".is-list .lead-task-usage span").textContent'), "27.5M Token");
    await click('.is-list .lead-task');
    assert.equal(await run('byId("lead-fields").textContent.includes("修复已通过")'), true);
    assert.equal(await run('byId("lead-fields").textContent.includes("详细的验收目标")'), false);
    await click('#lead-fields summary');
    await wait('byId("lead-fields").textContent.includes("详细的验收目标")');
    await click('#lead-dialog .icon-btn');
    await click('.is-list .lead-task');
    await run('byId("lead-goal").value = "未发送的补充内容"');
    await run('[...byId("lead-fields").querySelectorAll("summary")].find(s => s.textContent.includes("历史")).click()');
    await wait('!!document.querySelector("#lead-fields .lead-event[data-state=failed]")');
    await click('#lead-fields .lead-event[data-state=failed]');
    const updateTask = async changes => {
      Object.assign(task, changes);
      state.revision++;
      await run('leadBoard.refresh()');
    };
    await updateTask({ status: "running", attempts: 3, result: "", report_id: null });
    assert.equal(await run('byId("lead-fields").innerText.includes("第一轮缺少配置")'), true);
    assert.equal(await run('byId("lead-fields").innerText.includes("历史回报，可能已截断")'), true);
    await action("当前任务");
    assert.equal(await run('byId("lead-goal").value'), "未发送的补充内容");
    await action("取消任务");
    await action("返回");
    assert.equal(await run('byId("lead-goal").value'), "未发送的补充内容");
    await action("取消任务");
    await updateTask({ status: "failed", result: "新一轮失败", report_id: "third" });
    assert.equal(await run('byId("lead-fields").innerText.includes("新一轮失败")'), true);
    assert.equal(await run('!!byId("lead-goal")'), false);
    assert.equal(await run('byId("lead-dialog").innerText.includes("确认取消")'), false);
    await updateTask({ status: "running", attempts: 4, result: "", report_id: null });
    assert.equal(await run('byId("lead-goal").value'), "未发送的补充内容");
    await run('byId("lead-goal").focus(); byId("lead-goal").setSelectionRange(1, 3)');
    await updateTask({ status: "completed", result: "最终结果", report_id: "fourth" });
    assert.equal(await run('byId("lead-fields").innerText.includes("最终结果")'), true);
    assert.equal(await run('document.activeElement === byId("lead-goal") && document.activeElement.selectionStart === 1'), true);
    rejectMessage = true;
    await action("发送补充");
    await wait('byId("lead-dialog-error").innerText.includes("任务已更新")');
    assert.equal(await run('byId("lead-goal").value'), "未发送的补充内容");
    rejectMessage = false;
    await action("发送补充");
    await wait('!byId("lead-dialog").open');
    assert.deepEqual(calls.at(-1), { path: "/a.jsonl", task_id: task.id, action: "message",
      text: "未发送的补充内容", expected_status: "completed", expected_attempts: 4 });
    await click('.is-list .lead-task');
    assert.equal(await run('byId("lead-goal").value'), "");
    await click('#lead-dialog .icon-btn');
    await updateTask({ status: "waiting", gate_id: "ask1", question: "选择格式" });
    await click('.is-list .lead-task[data-state=waiting]');
    assert.equal(await run('byId("lead-fields").textContent.includes("选择格式")'), true);
    await run('byId("lead-goal").value = "JSON"');
    await action("答复成员");
    await wait('!byId("lead-dialog").open');
    assert.deepEqual(calls.at(-1), { path: "/a.jsonl", task_id: task.id, action: "decide",
      text: "JSON", gate_id: "ask1", expected_status: "waiting", expected_attempts: 4 });
    await updateTask({ status: "waiting", gate_id: "check1", verification: true, question: "工具执行后断流" });
    await click('.is-list .lead-task[data-state=waiting]');
    assert.match(await run('byId("lead-fields").innerText'), /待核验/);
    await action("核验完成");
    await run('byId("lead-goal").value = "版本已发布"');
    await action("确认完成");
    await wait('!byId("lead-dialog").open');
    assert.deepEqual(calls.at(-1), { path: "/a.jsonl", task_id: task.id, action: "decide",
      text: "版本已发布", gate_id: "check1", verified: true, expected_status: "waiting", expected_attempts: 4 });
    await updateTask({ status: "completed", gate_id: null, verification: false, question: null });
    await click('#lead-filter [data-filter="errors"]');
    assert.equal(await run('byId("lead-events").children.length'), 1);
    await click('.lead-event[data-state=failed]');
    assert.equal(await run('byId("lead-fields").textContent.includes("修复已通过")'), false);
    assert.equal(reads.length, 0);
    await click('#lead-fields summary');
    await wait('!!byId("lead-fields").querySelector(".text strong")');
    assert.deepEqual(reads, ["old"]);
    await click('#lead-dialog .icon-btn');
    stream.write("event: user_entry\ndata: " + JSON.stringify({ lead_mail: [failure, success] }) + "\n\n");
    await wait('document.querySelector(".lead-mail.has-error")?.innerText.includes("2 条成员回报")');
    assert.equal(await run('document.querySelectorAll(".lead-mail button").length'), 0);
    await click('.lead-mail summary');
    await wait('document.querySelectorAll(".lead-mail button").length === 2');
    await click('.lead-mail button[data-state=completed]');
    await click('#lead-fields summary');
    await wait('byId("lead-fields").innerText.includes("完整结果")');
    assert.deepEqual(reads, ["old", "new"]);
    await click('#lead-dialog .icon-btn');
    await click('.lead-mail summary');
    await wait('document.querySelectorAll(".lead-mail button").length === 0');
    await click("#lead-flow");
    const review = { id: "review", label: "复核", status: "completed", report_seq: 22, attempts: 1, deps: [task.id] };
    const release = { id: "release", label: "发布", status: "running", attempts: 1, deps: [task.id, review.id] };
    state.tasks.push(review, release);
    await updateTask({ report_seq: 21 });
    assert.equal(await run('document.querySelectorAll(".lead-completed .lead-task").length'), 2);
    const doneLabels = '[...document.querySelectorAll(".lead-completed .lead-task b")].map(b => b.textContent)';
    assert.deepEqual(await run(doneLabels), ["复核", "核验配置"]);
    assert.equal(await run('document.querySelectorAll(".lead-completed [data-state=running]").length'), 0);
    assert.equal(await run('document.querySelectorAll("#lead-tasks path.is-running").length'), 1);
    await click(".lead-completed .lead-task:last-child");
    assert.ok(await run('byId("lead-fields").innerText.includes("最终结果") && !!byId("lead-goal")'));
    await click("#lead-dialog .icon-btn");
    const failed = { id: "build", label: "构建", status: "failed", attempts: 1, deps: [], result: "构建失败" };
    state.tasks.push(failed, { ...failed, id: "check", label: "检查" });
    await updateTask({});
    await run("leadBoard.refresh()");
    assert.equal(await run('document.querySelectorAll("#lead-tasks .lead-task[data-state=failed]").length'), 0);
    assert.equal(await run('document.querySelector(".lead-failures").innerText'), "失败 · 2");
    state.tasks.push(
      { id: "blocked", label: "核对", status: "queued", deps: [failed.id] },
      { id: "confirm", label: "确认", status: "waiting", deps: [] },
      { id: "sync", label: "同步", status: "running", deps: [task.id] },
      { id: "notify", label: "通知", status: "queued", deps: [release.id] },
      { id: "verify", label: "验证", status: "queued", deps: ["blocked"] },
      { id: "end", label: "收尾", status: "queued", deps: ["notify", release.id] },
    );
    await updateTask({});
    const layout = await run(`(() => {
      const cards = [...document.querySelectorAll("#lead-tasks .lead-task:not(.lead-completed .lead-task)")];
      const top = title => cards.find(c => c.querySelector("b").textContent === title).offsetTop;
      const paths = [...document.querySelectorAll("#lead-tasks path")];
      const hitsCard = paths.some(path => {
        const length = path.getTotalLength();
        for (let i = 1; i < length; i += 4) {
          const { x, y } = path.getPointAtLength(i);
          if (cards.some(c => x > c.offsetLeft + 1 && x < c.offsetLeft + c.offsetWidth - 1 &&
            y > c.offsetTop + 1 && y < c.offsetTop + c.offsetHeight - 1)) return true;
        }
        return false;
      });
      return {
        aligned: top("核对") < top("发布") && top("验证") < top("通知"),
        grouped: cards.filter(c => c.dataset.state === "running").every(c => c.parentElement ===
          document.querySelector('[role="group"][aria-label="执行中 · 2"]')),
        edges: paths.length, hitsCard,
      };
    })()`);
    assert.deepEqual(layout, { aligned: true, grouped: true, edges: 8, hitsCard: false });
    await click("#lead-fit");
    const failedZone = await bounds(".lead-failures");
    const doneZone = await bounds(".lead-completed");
    const leader = await bounds(".lead-root");
    const work = await run(`[...document.querySelectorAll("#lead-tasks .lead-task:not(.lead-completed .lead-task)")]
      .map(node => node.getBoundingClientRect().toJSON())`);
    assert.ok(failedZone.bottom < leader.top && leader.bottom < doneZone.top);
    assert.equal(failedZone.left, doneZone.left);
    assert.ok(work.every(rect => rect.left > Math.max(failedZone.right, doneZone.right, leader.right) &&
      rect.top >= failedZone.top && rect.bottom <= doneZone.bottom));
    assert.ok(await run('byId("lead-tasks").innerText.includes("工作区 · 7")'));
    await mouse("mouseMoved", { x: 1, y: 1 });
    const wireOpacity = '[...document.querySelectorAll("#lead-tasks path")].map(p => Number(getComputedStyle(p).opacity))';
    const idle = await run(wireOpacity);
    assert.ok(idle.every(value => value > 0 && value < 1));
    const card = await run(`[...document.querySelectorAll(".lead-task")]
      .find(node => node.querySelector("b").textContent === "发布").getBoundingClientRect().toJSON()`);
    const hover = { x: card.left + card.width / 2, y: card.top + card.height / 2 };
    await mouse("mouseMoved", hover);
    const highlighted = `[...document.querySelectorAll(".lead-task")]
      .filter(node => Number(getComputedStyle(node).opacity) === 1)
      .map(node => node.querySelector("b").textContent).sort()`;
    await wait(`(${wireOpacity}).filter(value => value === 1).length === 4`);
    assert.deepEqual(await run(highlighted), ["核验配置", "复核", "发布", "通知", "收尾"].sort());
    await mouse("mousePressed", hover, { button: "left", buttons: 1, clickCount: 1 });
    await mouse("mouseReleased", hover, { button: "left", clickCount: 1 });
    await wait('byId("lead-dialog").open && byId("lead-fields").innerText.includes("发布")');
    await mouse("mouseMoved", { x: 1, y: 1 });
    await click("#lead-dialog .icon-btn");
    assert.deepEqual(await run(wireOpacity), idle);
    assert.equal((await run(highlighted)).length, 9);
    await click("#lead-scale");
    state.tasks.splice(-6);
    await updateTask({});
    const failures = await bounds(".lead-failures");
    const point = { x: failures.left + failures.width / 2, y: failures.top + failures.height / 2 };
    await mouse("mousePressed", point, { button: "left", buttons: 1, clickCount: 1 });
    await mouse("mouseReleased", point, { button: "left", clickCount: 1 });
    await wait('byId("lead-list").ariaPressed === "true"');
    assert.equal(await run('document.querySelectorAll(".is-list .lead-task[data-state=failed]").length'), 2);
    await click(".is-list .lead-task[data-state=failed]");
    assert.ok(await run('byId("lead-fields").innerText.includes("构建失败") && byId("lead-dialog").innerText.includes("重试原任务")'));
    await action("取消任务");
    await action("确认取消");
    await wait('!byId("lead-dialog").open');
    assert.deepEqual(calls.at(-1), { action: "cancel", task_id: "build", path: "/a.jsonl",
      expected_status: "failed", expected_attempts: 1 });
    await click("#lead-flow");
    assert.equal(await run('document.querySelector(".lead-failures").innerText'), "失败 · 1");
    assert.equal(await run('document.querySelectorAll("#lead-tasks [data-state=cancelled]").length'), 0);
    await click("#lead-group");
    await wait('byId("lead-group").ariaPressed === "false" && !document.querySelector(".lead-completed")');
    assert.equal(await run('byId("lead-tasks").innerText.includes("工作区 ·")'), false);
    assert.equal(await run('document.querySelectorAll("#lead-tasks .lead-task[data-state=failed]").length'), 1);
    assert.equal(await run('document.querySelectorAll("#lead-tasks .lead-task[data-state=cancelled]").length'), 1);
    assert.equal(await run('document.querySelectorAll("#lead-tasks path.is-running").length'), 2);
    await click("#lead-group");
    await wait('byId("lead-group").ariaPressed === "true" && !!document.querySelector(".lead-completed")');
    await click(".lead-failures");
    await click(".is-list .lead-task[data-state=failed]");
    await action("重试原任务");
    await wait('!byId("lead-dialog").open');
    await click("#lead-flow");
    assert.equal(await run('document.querySelector(".lead-failures")'), null);
    assert.ok(await run('document.querySelector("#lead-tasks [data-state=queued]").innerText.includes("检查")'));
    state.tasks.splice(-2);
    review.status = "queued";
    await updateTask({});
    assert.equal(await run('document.querySelectorAll(".lead-completed .lead-task").length'), 1);
    assert.ok(await run('document.querySelector("#lead-tasks [data-state=queued]").innerText.includes("复核")'));
    for (let i = 0; i < 60; i++) {
      state.tasks.push({ ...review, id: "done" + i, status: "completed", label: "检查 " + i, report_seq: 30 + i });
    }
    const latest = state.tasks.find(t => t.id === "done0");
    latest.label = "复核本周供应商库存和采购计划";
    latest.report_seq = 90;
    await updateTask({});
    const initial = await run(doneLabels);
    assert.deepEqual(initial.slice(0, 3), [latest.label, "检查 59", "检查 58"]);
    assert.ok(initial.length < 61);
    const waterfall = await run(`[...document.querySelectorAll(".lead-completed .lead-task")].slice(0, 3)
      .map(node => node.getBoundingClientRect().toJSON())`);
    assert.ok(waterfall[0].left < waterfall[1].left && waterfall[1].left === waterfall[2].left);
    assert.ok(waterfall[2].top >= waterfall[1].bottom && waterfall[2].top < waterfall[0].bottom);
    const items = await bounds(".lead-completed-items");
    await wheel({ x: items.left + 24, y: items.top + 40 }, 120);
    await wait('document.querySelector(".lead-completed-items").scrollTop > 0');
    const scrollEnd = 'document.querySelector(".lead-completed-items").scrollTo(0, 100000)';
    await run(scrollEnd);
    await wait(`(${doneLabels}).length > ${initial.length}`);
    const visibleDone = `(() => {
      const list = document.querySelector(".lead-completed-items");
      return [...list.children].filter(card => card.offsetTop + card.offsetHeight > list.scrollTop)
        .map(card => [card.querySelector("b").textContent, card.offsetTop - list.scrollTop]);
    })()`;
    const anchor = (await run(visibleDone))[0];
    Object.assign(review, { status: "completed", report_seq: 91 });
    await updateTask({});
    assert.ok((await run(visibleDone)).some(([label, top]) => label === anchor[0] && top === anchor[1]));
    const expected = ["复核", latest.label, ...Array.from({ length: 59 }, (_, i) => "检查 " + (59 - i)), "核验配置"];
    let loaded = await run(doneLabels);
    while (loaded.length < expected.length) {
      await run(scrollEnd);
      await wait(`(${doneLabels}).length > ${loaded.length}`);
      loaded = await run(doneLabels);
    }
    assert.deepEqual(loaded, expected);
    await click(".lead-completed .lead-task:last-child");
    assert.ok(await run('byId("lead-fields").innerText.includes("最终结果")'));
    await click("#lead-dialog .icon-btn");
    await click("#lead-list");
    assert.deepEqual(await run('[...document.querySelectorAll(".is-list [data-state=completed] b")].map(b => b.textContent)'), expected);
    state.tasks.splice(1);
    const mail = turn_id => ({ role: "user", lead_mail: [{ ...success, turn_id }] });
    const reply = text => ({ role: "assistant", text });
    const changeMode = async value => {
      await click("#lead-mode");
      await wait('byId("lead-mode-options").checkVisibility()');
      await click(`#lead-mode-options [data-value="${value}"]`);
      assert.equal(await run('byId("lead-mode").ariaExpanded'), "false");
      assert.equal(await run('byId("lead-mode-options").querySelector("[aria-selected=true]").dataset.value'), value);
    };
    const visible = () => run(`[...chatEl.querySelectorAll(".turn:not([hidden]) .text--answer")].map(node => node.textContent.trim())`);
    state.notices = {
      a: { kind: "silent", show: false },
      b: { kind: "progress", show: false },
      c: { kind: "progress", show: true },
      d: { kind: "decision", show: true },
      e: { kind: "blocked", show: true },
    };
    await run("leadBoard.refresh()");
    await run(`chatEl.replaceChildren(); renderHistory(${JSON.stringify([
      mail("a"), reply("内部过程"), mail("b"), reply("重复进度"), mail("c"), reply("阶段完成"),
      { role: "user", text: "目前如何？" }, reply("直接答复"), mail("d"), reply("请决定"),
      mail("e"), reply("无法继续"), mail("f"), { ...reply("处理失败"), failed: true },
    ])})`);
    assert.equal(await run('byId("lead-mode").value'), "standard");
    assert.ok(await run('chatEl.querySelector(".lead-work").innerText.includes("3 轮")'));
    assert.deepEqual(await visible(), ["阶段完成", "直接答复", "请决定", "无法继续", "处理失败"]);
    await click(".lead-work");
    assert.equal(await run('chatEl.innerText.includes("内部过程")'), true);
    await click(".lead-work");
    await changeMode("verbose");
    assert.deepEqual(await visible(), ["内部过程", "重复进度", "阶段完成", "直接答复", "请决定", "无法继续", "处理失败"]);
    await changeMode("quiet");
    assert.equal(await run('localStorage.getItem("tao.leadNotifications")'), "quiet");
    assert.deepEqual(await visible(), ["直接答复", "请决定", "无法继续", "处理失败"]);
    assert.equal(await run('getComputedStyle(chatEl.querySelector("[data-notice=decision] .msg__brand"), "::after").content'), '"需要你决定"');
    assert.equal(await run('getComputedStyle(chatEl.querySelector("[data-notice=blocked] .msg__brand"), "::after").content'), '"遇到阻塞"');
    const send = (event, data) => stream.write("event: " + event + "\ndata: " + JSON.stringify(data) + "\n\n");
    send("agent_start", {});
    send("user_entry", mail("g"));
    send("message_start", { role: "assistant" });
    send("message_update", { delta: "完整交付" });
    send("message_end", { role: "assistant", message: { stop_reason: "endTurn", content: [{ type: "text", text: "完整交付" }] } });
    send("agent_end", {});
    await wait('chatEl.textContent.includes("完整交付") && !current');
    assert.equal(await run('chatEl.innerText.includes("完整交付")'), false);
    state.notices.g = { kind: "final", show: true };
    state.revision++;
    send("lead", {});
    await wait('chatEl.innerText.includes("完整交付")');
    assert.equal(await run('chatEl.innerText.includes("重复进度")'), false);
    await run('leadBoard.refresh()');
    await wait('document.querySelector(".is-list details").open');
    for (let i = 1; i < 50; i++) {
      state.tasks.push({ id: String(i), label: "长任务标题".repeat(5), status: "running", attempts: 1, deps: [] });
    }
    await updateTask({});
    assert.equal(await run('document.querySelectorAll(".is-list .lead-task").length'), 50);
    await click('.is-list .lead-task');
    await run('byId("lead-goal").value = "只属于第一项"');
    await click('#lead-dialog .icon-btn');
    await run('document.querySelectorAll(".is-list .lead-task")[1].click()');
    assert.equal(await run('byId("lead-goal").value'), "");
    await click('#lead-dialog .icon-btn');
    await click('.is-list .lead-task');
    assert.equal(await run('byId("lead-goal").value'), "只属于第一项");
    await click('#lead-dialog .icon-btn');
    assert.ok(await run('document.querySelector(".lead-space").scrollHeight > document.querySelector(".lead-space").clientHeight'));
    const listArea = await bounds(".lead-space");
    await wheel({ x: listArea.left + 40, y: listArea.top + 40 }, 120);
    await wait('document.querySelector(".lead-space").scrollTop > 0');
    await click("#lead-flow");
    assert.ok(Math.abs((await bounds(".lead-space")).height - listArea.height) < 1);
    await click("#lead-scale");
    await click("#lead-out");
    assert.equal(await run('byId("lead-scale").innerText'), "80%");
    await click("#lead-fit");
    const fits = `(() => {
      const frame = document.querySelector(".lead-space").getBoundingClientRect();
      const bar = byId("lead-zoom").getBoundingClientRect();
      if (bar.bottom > frame.bottom || bar.top < frame.top || bar.right > frame.right) return false;
      return [...document.querySelectorAll(".lead-root, .lead-task")].every(node => {
        const r = node.getBoundingClientRect();
        return r.top >= frame.top && r.bottom <= bar.top && r.left >= frame.left && r.right <= frame.right;
      });
    })()`;
    await wait(fits);
    assert.ok((await bounds(".lead-task")).width < first.width / 4);
    await click("#lead-scale");
    await click("#lead-in");
    assert.equal(await run('byId("lead-scale").innerText'), "125%");
    const message = seq => ({ seq, at: Date.now() / 1000, kind: "start", text: "消息 " + seq, task_id: task.id });
    state.events = Array.from({ length: 30 }, (_, i) => message(150 - i));
    state.next_before = 121;
    state.revision = 150;
    older.push(...Array.from({ length: 120 }, (_, i) => message(120 - i)));
    Object.assign(older[105], failure);
    await run("leadBoard.refresh()");
    await click('#lead-filter [data-filter="all"]');
    const heights = '[document.querySelector(".lead-space").clientHeight, byId("lead-events").clientHeight]';
    const split = await run(heights);
    assert.equal(await run('byId("lead-events").querySelectorAll(".lead-event").length'), 30);
    const feedArea = await bounds("#lead-events");
    await wheel({ x: feedArea.left + 40, y: feedArea.top + 40 }, 120);
    await wait('byId("lead-events").scrollTop > 0');
    await run('byId("lead-events").scrollTop = 99999');
    await wait('byId("lead-events").querySelectorAll(".lead-event").length === 60');
    const top = await run('byId("lead-events").scrollTop');
    older.unshift(state.events.pop());
    state.next_before++;
    state.events.unshift(message(++state.revision));
    await run("leadBoard.refresh()");
    assert.equal(await run('byId("lead-events").querySelectorAll(".lead-event").length'), 61);
    assert.ok(await run('byId("lead-events").scrollTop') > top);
    await click('#lead-filter [data-filter="reports"]');
    await wait('byId("lead-events").innerText.includes("第一轮缺少配置")');
    assert.equal(await run('byId("lead-events").children.length'), 1);
    assert.deepEqual(await run(heights), split);
    assert.equal(await run('byId("lead-scale").innerText'), "125%");
    for (let i = 1; i < 5; i++) state.tasks[i].deps = [state.tasks[i - 1].id];
    await updateTask({});
    await click("#lead-fit");
    await page.cdp.send("Emulation.setDeviceMetricsOverride", { width: 360, height: 720, deviceScaleFactor: 1, mobile: true });
    state.note = { status: "", text: "验收".repeat(300) };
    await run('leadBoard.refresh()');
    await wait(fits);
    await click("#lead-list");
    await wait(folded);
    await toggleChat();
    await wait('byId("input").checkVisibility() && !byId("lead-chat-toggle").checkVisibility()');
    await click('#lead-tab');
    await wait(folded);
    await click('#chat-tab');
    assert.equal(await run('byId("input").checkVisibility()'), true);
    await click('#lead-tab');
    assert.equal(await run('byId("lead-board").checkVisibility()'), true);
    assert.equal(await run('document.documentElement.scrollWidth <= innerWidth'), true);
    assert.equal(await run('document.querySelector(".lead-space").scrollWidth <= document.querySelector(".lead-space").clientWidth'), true);
    assert.equal(await run('byId("lead-usage").scrollWidth <= byId("lead-usage").clientWidth'), true);
    assert.match(await run('byId("lead-usage").dataset.tip'), /^已统计 30,584,547 Token/);
    await click("#lead-usage");
    assert.equal(await run('byId("lead-dialog").scrollWidth <= byId("lead-dialog").clientWidth'), true);
    await click("#lead-dialog .icon-btn");
    await click('.lead-event[data-state=failed]');
    assert.equal(await run('byId("lead-dialog").offsetWidth === innerWidth'), true);
    await click('#lead-dialog .icon-btn');
    await click(lead + '[data-act="more"]');
    assert.equal(await run('byId("lead-note").innerText'), state.note.text);
    await click(lead + '[aria-label="降格为普通会话"]');
    await click('#lead-dialog .btn--primary');
    await wait('byId("lead-tab").hidden && byId("lead-board").hidden');
    assert.equal(await run('byId("lead-chat-toggle").checkVisibility()'), false);
    assert.equal(await run('byId("input").checkVisibility()'), true);
    await wait('chatEl.innerText.includes("内部过程")');
    assert.equal(await run('!!chatEl.querySelector(".lead-work")'), false);
    assert.equal(await run('byId("lead-note").textContent'), "");
    await wait('sessionList.querySelectorAll("[aria-label=归档会话]").length === 4');
    assert.equal(await run('collapsed || !!document.querySelector(".session-others, .session-children")'), false);
    assert.equal(await run('sessionList.querySelectorAll(".session-group > .conv").length'), 4);
    assert.deepEqual(calls.map(c => c.action), ["promote", "assign", "pause", "message", "decide", "decide",
      "cancel", "ungroup", "group", "retry", "demote"]);
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
});
