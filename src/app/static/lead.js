"use strict";

function createLeadBoard({
  getJson, postJson, showToast, sessions, sessionTitleText, current, switchSession, loadSessions, roleChanged,
}) {
  const $ = id => document.getElementById(id);
  const board = $("lead-board");
  const tasks = $("lead-tasks");
  const dialog = $("lead-dialog");
  const fields = $("lead-fields");
  const actions = dialog.querySelector(".lead-actions");
  const form = dialog.querySelector("form");
  const pause = $("lead-pause");
  const add = $("lead-add");
  const labels = { queued: "排队中", running: "执行中", completed: "已完成", failed: "失败", cancelled: "已取消" };
  let snapshot = null;
  let activePath = "";
  let list = false;
  let request = 0;
  let posting = false;

  function element(tag, text, className) {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    if (className) el.className = className;
    return el;
  }

  function button(label, handler, style = "") {
    const el = element("button", label, style);
    el.type = "button";
    el.onclick = handler;
    return el;
  }

  function toggle(open) {
    board.hidden = !open;
    $("main").classList.toggle("leading", open);
    $("lead-tab").setAttribute("aria-pressed", String(open));
    $("chat-tab").setAttribute("aria-pressed", String(!open));
    if (open) render();
  }

  function sync() {
    const next = sessions().find(row => row.leader && row.path === current())?.path || "";
    if (activePath === next) return;
    activePath = next;
    if (dialog.open) dialog.close();
    roleChanged();
    $("main").classList.toggle("is-leader", !!next);
    $("lead-tab").hidden = !next;
    $("review-tab").hidden = !!next;
    toggle(!!next);
    if (next) refresh();
  }

  // 推送和 POST 都可能先于旧快照抵达。仅按工作区版本推进工作台。
  function apply(data) {
    if (snapshot && data.revision < snapshot.revision) return;
    const leader = sessions().find(row => row.leader);
    const availabilityChanged = (snapshot?.available !== false) !== (data.available !== false);
    snapshot = data;
    $("lead-error").hidden = true;
    if (availabilityChanged || (leader?.path || null) !== data.leader_path) loadSessions();
    if (!board.hidden) render();
  }

  async function refresh() {
    const seq = ++request;
    try {
      const data = await getJson("/api/lead");
      if (seq === request) apply(data);
    } catch (error) {
      if (seq !== request || !activePath) return;
      $("lead-error").textContent = "工作台同步失败，请刷新。" + error.message;
      $("lead-error").hidden = false;
    }
  }

  function updateControls() {
    const disabled = posting || !activePath || snapshot?.leader_path !== activePath;
    pause.disabled = add.disabled = disabled;
    for (const control of actions.children) control.disabled = posting;
  }

  async function command(body) {
    if (posting) return;
    posting = true;
    updateControls();
    const error = $("lead-dialog-error");
    error.hidden = true;
    try {
      const data = await postJson("/api/lead", body);
      if (dialog.open) dialog.close();
      apply(data);
      if (body.action === "promote" || body.action === "demote") {
        if (data.pending_path === body.path) showToast("本轮结束后切换会话身份");
        else if (body.action === "demote") showToast("已恢复普通会话");
      } else if (body.action === "assign") {
        loadSessions();
      } else if (body.action === "message") showToast("已提交补充消息");
    } catch (cause) {
      if (dialog.open) {
        error.hidden = false;
        error.textContent = cause.message;
      } else showToast(cause.message, true);
      refresh();
    } finally {
      posting = false;
      updateControls();
    }
  }

  function openForm(heading, submit, build) {
    $("lead-question").textContent = heading;
    $("lead-dialog-error").hidden = true;
    fields.replaceChildren();
    actions.replaceChildren();
    form.onsubmit = event => {
      event.preventDefault();
      if (build) command(build());
    };
    if (submit) {
      const confirm = element("button", submit, "btn btn--primary");
      confirm.type = "submit";
      actions.append(confirm);
    }
    if (!dialog.open) dialog.showModal();
    updateControls();
  }

  function changeRole(row) {
    const action = row.leader ? "demote" : "promote";
    openForm(row.leader ? "降格为普通会话" : "升格为工作区领队", row.leader ? "确认降格" : "确认升格",
      () => ({ action, path: row.path }));
    fields.append(element("strong", sessionTitleText(row)), element("p", row.leader
      ? "停止领队调度，恢复普通工具与归档功能。团队任务和会话历史会保留。"
      : "工作区只能有一个领队。此会话将负责规划、派工和传话，不能直接执行项目操作或归档。"));
    if (row.running) fields.append(element("p", "本轮结束后生效。"));
    actions.prepend(button("取消", () => dialog.close(), "btn btn--ghost"));
  }

  function goalInput(label, placeholder) {
    const input = element("textarea");
    input.id = "lead-goal";
    input.maxLength = 4000;
    input.placeholder = placeholder;
    input.required = true;
    input.oninput = () => input.setCustomValidity(input.value.trim() ? "" : "请输入内容");
    const caption = element("label", label);
    caption.htmlFor = input.id;
    fields.append(caption, input);
    return input;
  }

  function choices(heading, name, multiple, options) {
    const group = element("fieldset");
    group.append(element("legend", heading));
    const scroll = element("div");
    for (const [value, text] of options) {
      const label = element("label");
      const input = element("input");
      input.type = multiple ? "checkbox" : "radio";
      input.name = name;
      input.value = value;
      input.checked = !multiple && !value;
      label.append(input, element("span", text));
      scroll.append(label);
    }
    group.append(scroll);
    fields.append(group);
  }

  function assign() {
    const path = activePath;
    const id = "web-" + crypto.randomUUID();
    openForm("分派任务", "确认分派", () => {
      const data = new FormData(form);
      const target = data.get("target");
      return { path, action: "assign", task_id: id, title: goal.value.trim(), deps: data.getAll("deps"),
        ...(target ? { target } : {}) };
    });
    const goal = goalInput("交付目标", "要做什么，如何验收？");
    const reserved = new Set(snapshot.tasks.map(t => t.session_id));
    const existing = sessions().filter(row => !row.leader && !row.empty && !reserved.has(row.id) && !row.name?.startsWith("im-"))
      .map(row => [row.path, sessionTitleText(row) + (row.running ? " · 等待空闲" : "")]);
    choices("目标会话", "target", false, [["", "新建独立会话"], ...existing]);
    const deps = snapshot.tasks.filter(t => ["running", "queued"].includes(t.status));
    if (deps.length) choices("等待以下任务完成（可选）", "deps", true, deps.map(t => [t.id, t.title]));
    if (snapshot.paused) fields.append(element("p", "派工已暂停，恢复后再执行。"));
    goal.focus();
  }

  function detail(t) {
    const target = { path: activePath, task_id: t.id };
    const active = ["queued", "running"].includes(t.status);
    const canSend = active || t.status === "completed";
    openForm("任务详情", canSend ? "发送补充" : "", () => ({ ...target, action: "message", text: goal.value.trim() }));
    fields.append(element("strong", t.title), element("p", labels[t.status] + " · 尝试 " + t.attempts + " 次 · " + t.id));
    if (t.session_id) fields.append(element("p", "执行会话 · " + t.session_id));
    if (t.deps.length) {
      const titles = new Map(snapshot.tasks.map(task => [task.id, task.title]));
      fields.append(element("p", "前置任务 · " + t.deps.map(id => titles.get(id) || id).join("、")));
    }
    if (t.result) fields.append(element("div", t.result, "lead-result"));
    const goal = canSend ? goalInput("补充消息", "发送到本任务的执行会话") : null;
    if (sessions().some(row => row.path === t.session_path)) actions.prepend(button("打开会话", () => {
      dialog.close();
      switchSession(t.session_path);
    }, "btn"));
    if (active) actions.prepend(button("取消任务", () => {
      openForm("取消任务", "确认取消", () => ({ ...target, action: "cancel" }));
      fields.append(element("strong", t.title), element("p", "停止后不会撤销已经完成的操作。"));
      actions.prepend(button("返回", () => detail(t), "btn"));
    }, "btn btn--ghost"));
    if (["failed", "cancelled"].includes(t.status)) {
      actions.append(button("重试原任务", () => command({ ...target, action: "retry" }), "btn btn--primary"));
    }
  }

  function taskNode(t) {
    const node = button("", () => detail(t), "lead-task");
    node.dataset.state = t.status;
    node.dataset.tip = t.title;
    node.append(element("span", labels[t.status]), element("b", t.title));
    const session = sessions().find(row => row.id === t.session_id || row.path === t.session_path);
    node.append(element("small", session && !session.name.startsWith("lead-") ? sessionTitleText(session) : t.attempts ? "独立会话 · 第 " + t.attempts + " 次" : "待接单"));
    return node;
  }

  function render() {
    updateControls();
    $("lead-flow").setAttribute("aria-pressed", String(!list));
    $("lead-list").setAttribute("aria-pressed", String(list));
    if (!snapshot || snapshot.leader_path !== activePath) {
      $("lead-progress").textContent = "正在加载工作区…";
      tasks.replaceChildren();
      $("lead-events").replaceChildren();
      return;
    }
    const rows = snapshot.tasks;
    const count = status => rows.filter(t => t.status === status).length;
    pause.textContent = snapshot.paused ? "恢复派工" : "暂停派工";
    $("lead-progress").textContent = [
      snapshot.paused ? "派工已暂停" : count("running") + " 执行中",
      count("queued") + " 排队",
      count("completed") + " / " + rows.length + " 完成",
    ].join(" · ");
    tasks.replaceChildren();
    tasks.classList.toggle("is-list", list);
    if (!rows.length) {
      tasks.append(element("p", "还没有团队任务。向领队描述目标，或直接分派给指定会话。", "lead-empty"));
    } else if (list) {
      tasks.append(...rows.map(taskNode));
    } else {
      drawFlow(tasks, rows, taskNode);
    }
    const events = $("lead-events");
    events.replaceChildren();
    if (!snapshot.events.length) events.append(element("p", "等待任务交接与执行回报", "lead-empty"));
    const byId = new Map(rows.map(t => [t.id, t]));
    for (const event of snapshot.events.slice().sort((a, b) => b.seq - a.seq)) {
      const t = byId.get(event.task_id);
      const line = t ? button("", () => detail(t)) : element("div");
      const time = new Date(event.at * 1000).toLocaleTimeString("zh-CN", { hour12: false });
      line.append(element("time", time), element("span", event.kind === "assign" && t ? "领队分派任务" : event.text));
      if (t) line.append(element("small", t.title));
      events.append(line);
    }
  }

  // 各列按前置任务深度排列。连线始终用节点的实际位置，兼容多行标题和侧栏收放。
  function drawFlow(container, rows, makeNode) {
    const root = element("div", "领队", "lead-root");
    const nodes = new Map(rows.map(t => [t.id, makeNode(t)]));
    const depths = new Map();
    const columns = [];
    for (let pending = rows; pending.length;) {
      const wait = [];
      for (const t of pending) {
        const deps = t.deps.filter(id => nodes.has(id));
        if (deps.some(id => !depths.has(id))) {
          wait.push(t);
          continue;
        }
        const depth = deps.reduce((n, id) => Math.max(n, depths.get(id) + 1), 0);
        depths.set(t.id, depth);
        columns[depth] ??= element("div", "", "lead-lane");
        columns[depth].append(nodes.get(t.id));
      }
      if (wait.length === pending.length) {
        container.append(...rows.map(t => nodes.get(t.id)));
        container.classList.add("is-list");
        return;
      }
      pending = wait;
    }
    const wires = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    wires.setAttribute("aria-hidden", "true");
    container.append(wires, root, ...columns);
    for (const t of rows) {
      const target = nodes.get(t.id);
      const sources = t.deps.map(id => nodes.get(id)).filter(Boolean);
      if (!sources.length) sources.push(root);
      for (const source of sources) {
        const path = document.createElementNS(wires.namespaceURI, "path");
        const x = source.offsetLeft + source.offsetWidth, y = source.offsetTop + source.offsetHeight / 2;
        const u = target.offsetLeft, v = target.offsetTop + target.offsetHeight / 2;
        const mid = (x + u) / 2;
        path.setAttribute("d", "M" + x + " " + y + " C" + mid + " " + y + " " + mid + " " + v + " " + u + " " + v);
        if (t.status === "running") path.classList.add("is-running");
        wires.append(path);
      }
    }
  }

  new ResizeObserver(() => {
    if (!board.hidden && !list) render();
  }).observe(board.querySelector(".lead-space"));

  $("lead-tab").onclick = () => toggle(true);
  $("chat-tab").addEventListener("click", () => { if (activePath) toggle(false); });
  $("lead-flow").onclick = () => { list = false; render(); };
  $("lead-list").onclick = () => { list = true; render(); };
  $("lead-refresh").onclick = refresh;
  dialog.querySelector(".icon-btn").onclick = () => dialog.close();
  pause.onclick = () => command({ action: snapshot.paused ? "resume" : "pause", path: activePath });
  add.onclick = assign;
  return { sync, refresh, changeRole,
    get active() { return !!activePath; },
    get available() { return snapshot?.available !== false; }
  };
}
