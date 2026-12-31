"use strict";

function createLeadBoard({
  getJson, postJson, showToast, sessions, sessionTitleText, current, switchSession, loadSessions, roleChanged, taskMarkdown, scrollToEnd, createPicker,
}) {
  const $ = id => document.getElementById(id);
  const main = $("main");
  const board = $("lead-board");
  const chatToggle = $("lead-chat-toggle");
  const tasks = $("lead-tasks");
  const note = $("lead-note");
  const dialog = $("lead-dialog");
  const fields = $("lead-fields");
  const actions = dialog.querySelector(".lead-actions");
  const form = dialog.querySelector("form");
  const pause = $("lead-pause");
  const groupButton = $("lead-group");
  const add = $("lead-add");
  const labels = { mail: "消息", waiting: "等待决定", queued: "排队中", running: "执行中", completed: "已完成", failed: "失败", cancelled: "已取消" };
  let snapshot = null;
  let activePath = "";
  let chatCollapsed = false;
  let list = false;
  let filter = "all";
  let request = 0;
  let posting = false;
  let panelTask = null;
  const drafts = new Map();
  const draftKey = (path, id) => JSON.stringify([path, id]);

  function saveDraft() {
    if (!panelTask?.goal) return;
    const { key, goal } = panelTask;
    if (goal.value) drafts.set(key, goal.value);
    else drafts.delete(key);
  }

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

  function narrow() {
    return main.clientWidth <= 1000;
  }

  function updateChat() {
    const folded = !board.hidden && (chatCollapsed || narrow());
    main.classList.toggle("lead-chat-folded", folded);
    chatToggle.hidden = board.hidden;
    chatToggle.setAttribute("aria-expanded", String(!folded));
    chatToggle.dataset.tip = folded ? "展开会话" : "收起会话";
    chatToggle.setAttribute("aria-label", chatToggle.dataset.tip);
  }

  function toggle(open) {
    if (!open) stopDrag();
    board.hidden = !open;
    main.classList.toggle("leading", open);
    updateChat();
    $("lead-tab").setAttribute("aria-pressed", String(open));
    $("chat-tab").setAttribute("aria-pressed", String(!open));
    if (open) render();
  }

  function sync() {
    const next = sessions().find(row => row.leader && row.path === current())?.path || "";
    if (activePath === next) return;
    activePath = next;
    note.hidden = true;
    note.textContent = "";
    feed = null;
    events.scrollTop = 0;
    viewport = null;
    if (dialog.open) dialog.close();
    main.classList.toggle("is-leader", !!next);
    roleChanged();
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
    if (snapshot && snapshot.group_completed !== data.group_completed && viewport?.mode === "manual") {
      viewport = null;
    }
    snapshot = data;
    if (updateReportVisibility()) scrollToEnd();
    $("lead-error").hidden = true;
    if (availabilityChanged || (leader?.path || null) !== data.leader_path) loadSessions();
    if (!board.hidden) render();
    if (dialog.open && panelTask) {
      const previous = panelTask.task;
      const next = data.tasks.find(t => t.id === previous.id);
      if (!next || data.leader_path !== activePath) dialog.close();
      else if (next.gate_id !== previous.gate_id || next.status !== previous.status || next.attempts !== previous.attempts ||
               next.report_id !== previous.report_id || next.result !== previous.result) {
        const goal = panelTask.goal;
        const typing = goal && document.activeElement === goal;
        detail(next);
        if (typing && panelTask.goal) {
          panelTask.goal.focus();
          panelTask.goal.setSelectionRange(goal.selectionStart, goal.selectionEnd);
        }
      } else {
        const usage = fields.querySelector(".lead-member-usage");
        if (usage) usage.textContent = usageText(next.usage);
      }
    }
  }

  async function refresh(change) {
    if (change?.archive_changed) feed = null;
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
    pause.disabled = add.disabled = groupButton.disabled = disabled;
    for (const control of actions.children) control.disabled = posting;
  }

  async function command(body) {
    if (posting) return;
    posting = true;
    updateControls();
    const submitted = form.onsubmit;
    const error = $("lead-dialog-error");
    error.hidden = true;
    try {
      const data = await postJson("/api/lead", body);
      if (body.action === "message" || body.action === "decide") {
        const key = draftKey(body.path, body.task_id);
        if (panelTask?.key === key && panelTask.goal?.value.trim() === body.text) panelTask.goal.value = "";
        if (drafts.get(key)?.trim() === body.text) drafts.delete(key);
      }
      if (dialog.open && submitted === form.onsubmit) dialog.close();
      apply(data);
      if (body.action === "promote" || body.action === "demote") {
        if (data.pending_path === body.path) showToast("本轮结束后切换会话身份");
        else if (body.action === "demote") showToast("已恢复普通会话");
      } else if (body.action === "assign") {
        loadSessions();
      } else if (body.action === "message") showToast("已提交补充消息");
    } catch (cause) {
      if (dialog.open && submitted === form.onsubmit) {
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
    saveDraft();
    panelTask = null;
    dialog.classList.remove("lead-panel");
    dialog.scrollTop = 0;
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
    else dialog.querySelector(".icon-btn").focus();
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
      return { path, action: "assign", task_id: id, title: goal.value.trim(), label: label.value.trim(), deps: data.getAll("deps"),
        ...(target ? { target } : {}) };
    });
    const label = element("input");
    label.maxLength = 25;
    label.placeholder = "任务简述（选填，最多 25 字）";
    label.setAttribute("aria-label", "任务简述");
    fields.append(label);
    const goal = goalInput("交付目标", "要做什么，如何验收？");
    const reserved = new Set(snapshot.tasks.map(t => t.session_id));
    const existing = sessions().filter(row => !row.leader && !row.empty && !reserved.has(row.id) && !row.name?.startsWith("im-"))
      .map(row => [row.path, sessionTitleText(row) + (row.running ? " · 等待空闲" : "")]);
    choices("目标会话", "target", false, [["", "新建独立会话"], ...existing]);
    const deps = snapshot.tasks.filter(t => ["running", "queued"].includes(t.status));
    if (deps.length) choices("等待以下任务完成（可选）", "deps", true, deps.map(t => [t.id, short(t)]));
    if (snapshot.paused) fields.append(element("p", "派工已暂停，恢复后再执行。"));
    goal.focus();
  }

  const collapsed = new Set(["completed", "cancelled"]);
  const marks = { mail: "✉", waiting: "?", completed: "✓", failed: "!", cancelled: "−", running: "●", queued: "○", assign: "→" };
  const short = t => t.label || Array.from(t.title || t.id).slice(0, 25).join("");
  const taskStatus = t => t.verification ? "待核验" : labels[t.status];
  const member = t => {
    if (t.kind === "mail") return t.label || "团队消息";
    const row = sessions().find(s => (t.session_id && s.id === t.session_id) || (t.session_path && s.path === t.session_path));
    return row && !row.name?.startsWith("lead-") ? sessionTitleText(row) : "成员 " + (t.task_id || t.id);
  };

  function disclosure(title, build) {
    const box = element("details");
    box.append(element("summary", title));
    box.ontoggle = () => {
      if (!box.open) box.querySelector("section")?.remove();
      else if (!box.querySelector("section")) {
        const content = element("section");
        box.append(content);
        build(content);
      }
    };
    fields.append(box);
  }

  function loadText(title, query) {
    const path = activePath;
    disclosure(title, content => {
      let offset = 0;
      let body = "";
      const load = button("读取中…", nextPage, "btn");
      content.append(load);
      async function nextPage() {
        load.disabled = true;
        load.textContent = "读取中…";
        try {
          const page = await postJson("/api/lead", { ...query, path, offset });
          if (!content.isConnected || activePath !== path) return;
          body += page.text;
          offset = page.next_offset;
          content.replaceChildren(taskMarkdown(body || "无文字回报"));
          if (offset != null) {
            load.textContent = "继续读取";
            content.append(load);
          }
        } catch (error) {
          load.textContent = "读取失败，点击重试 · " + error.message;
        } finally {
          load.disabled = false;
        }
      }
      nextPage();
    });
  }

  function original(record) {
    loadText(record.legacy ? "历史回报，可能已截断" : "原始回报",
      { action: "read_report", report_id: record.report_id });
  }

  function openWorker(t) {
    if (sessions().some(row => row.path === t.session_path)) actions.prepend(button("打开会话", () => {
      dialog.close();
      switchSession(t.session_path);
    }, "btn"));
  }

  function eventDetail(event) {
    const t = snapshot?.tasks.find(row => row.id === event.task_id);
    openForm(event.report_id ? "成员回报" : "消息详情", "");
    dialog.classList.add("lead-panel");
    fields.append(element("strong", event.label || (t && short(t)) || event.task_id),
      element("p", [labels[event.kind] || "事件", event.attempt && "第 " + event.attempt + " 次", event.task_id].filter(Boolean).join(" · ")),
      element("div", event.text, "lead-summary"));
    if (event.report_id && activePath) original(event);
    else if (event.report_id) fields.append(element("p", "当前会话已不是领队，无法读取回报。"));
    else if (event.legacy || ["completed", "failed"].includes(event.kind)) fields.append(element("p", "历史回报，可能已截断"));
    if (t && activePath) {
      openWorker(t);
      actions.append(button("当前任务", () => detail(snapshot.tasks.find(row => row.id === t.id) || t), "btn"));
    }
  }

  function mailCard(mail) {
    const card = element("details", null, "lead-mail");
    if (mail[0].turn_id) card.dataset.turnId = mail[0].turn_id;
    const head = element("summary");
    const failures = mail.filter(m => m.kind === "failed");
    card.classList.toggle("has-error", !!failures.length);
    const first = failures[0] || mail[0];
    const names = [...new Set(mail.map(member))];
    const avatars = element("span", null, "lead-avatars");
    avatars.setAttribute("aria-hidden", "true");
    for (const name of names.slice(0, 5)) avatars.append(element("i", Array.from(name.replace(/^成员 /, ""))[0]));
    if (names.length > 5) avatars.append(element("i", "+" + (names.length - 5)));
    head.append(avatars, element("b", mail.length + (first.kind === "mail" ? " 条团队消息" : " 条成员回报") + (failures.length ? " · " + failures.length + " 失败" : "")),
      element("span", [first.label, first.text].filter(Boolean).join(" · "), "lead-preview"));
    card.append(head);
    card.ontoggle = () => {
      if (!card.open) card.querySelector("section")?.remove();
      else if (!card.querySelector("section")) {
        const rows = element("section");
        for (const m of mail) {
          const row = button("", () => eventDetail(m));
          row.dataset.state = m.kind;
          row.append(element("span", marks[m.kind] + " " + labels[m.kind]),
            element("small", member(m)), element("b", m.label || m.text), element("span", "›"));
          rows.append(row);
        }
        card.append(rows);
      }
    };
    return card;
  }

  const mode = $("lead-mode");
  const modeKey = "tao.leadNotifications";
  const modes = [
    { value: "quiet", label: "安静" },
    { value: "standard", label: "标准" },
    { value: "verbose", label: "详细" },
  ];
  let initialMode = "standard";
  try {
    const saved = localStorage.getItem(modeKey);
    if (modes.some(option => option.value === saved)) initialMode = saved;
  } catch {}
  createPicker(mode)(modes, initialMode);
  mode.onchange = () => {
    try { localStorage.setItem(modeKey, mode.value); } catch {}
    if (updateReportVisibility()) scrollToEnd();
  };

  function workButton() {
    const toggle = button("", () => {
      toggle.setAttribute("aria-expanded", String(toggle.getAttribute("aria-expanded") !== "true"));
      updateReportVisibility();
    }, "lead-work");
    toggle.setAttribute("aria-expanded", "false");
    return toggle;
  }

  function updateReportVisibility() {
    const verbose = mode.value === "verbose" || (snapshot && snapshot.leader_path !== current());
    let group = null;
    let last = null;
    let revealed = false;
    for (const card of $("chat").querySelectorAll(":scope > .lead-mail[data-turn-id]")) {
      const notice = snapshot?.notices?.[card.dataset.turnId];
      const next = card.nextElementSibling;
      const turn = next?.classList.contains("turn") ? next : null;
      const visible = verbose || turn?.dataset.interrupted ||
        (notice?.show && (mode.value !== "quiet" || notice.kind !== "progress"));
      const previous = card.previousElementSibling;
      const toggle = previous?.classList.contains("lead-work") ? previous : null;
      if (verbose) {
        toggle?.remove();
        card.hidden = false;
      } else {
        if (!group || (toggle || card).previousElementSibling !== last) {
          group = { button: toggle || workButton(), count: 0, failures: 0 };
          if (!toggle) card.before(group.button);
        } else {
          toggle?.remove();
        }
        group.count++;
        if (card.classList.contains("has-error")) group.failures++;
        const running = turn?.dataset.streaming === "true";
        group.button.textContent = (running ? "领队处理中" : "工作过程") + " · " + group.count + " 轮" +
          (group.failures ? " · " + group.failures + " 轮有失败" : "");
        group.button.classList.toggle("has-error", !!group.failures);
        card.hidden = group.button.getAttribute("aria-expanded") !== "true";
      }
      if (turn) {
        if (visible && turn.hidden) revealed = true;
        turn.hidden = !visible && card.hidden;
        turn.dataset.notice = notice?.kind || "";
      }
      last = turn || card;
      if (visible) group = null;
    }
    return revealed;
  }

  const number = value => value == null ? "—" : value.toLocaleString("zh-CN");
  const usageText = usage => usage
    ? number(usage.total) + " Token · " + number(usage.turns) + " 轮 · " + number(usage.steps) + " 步"
    : "用量暂不可用";

  function renderUsage(showBreakdown = dialog.open && !!fields.querySelector(".lead-breakdown")) {
    const rows = [snapshot.leader_usage, ...snapshot.tasks.map(t => t.usage)];
    const total = { total: 0, turns: 0, steps: 0 };
    for (const row of rows) {
      if (!row) continue;
      for (const key of Object.keys(total)) total[key] += row[key];
    }
    const partial = rows.some(row => !row);
    const summary = $("lead-usage");
    summary.hidden = false;
    const label = partial ? "已统计" : "合计";
    const tokens = element("span", label + " ");
    tokens.append(element("strong", compactTokens(total.total)), " Token");
    summary.replaceChildren(tokens, element("span", number(total.turns) + " 轮"),
      element("span", number(total.steps) + " 步"), element("span", "用量明细"));
    summary.dataset.tip = label + " " + usageText(total);
    summary.setAttribute("aria-label", "用量明细，" + summary.dataset.tip);
    if (!showBreakdown) return;
    const table = element("table", null, "lead-breakdown");
    const heading = table.createTHead().insertRow();
    for (const title of ["成员 / 任务", "Token", "轮数", "步数"]) heading.append(element("th", title));
    const body = table.createTBody();
    function addRow(label, usage, task) {
      const tr = body.insertRow();
      const name = tr.insertCell();
      name.textContent = label;
      if (task) name.append(element("small", short(task)));
      if (usage && usage !== total && total.total > 0) {
        const percent = 100 * usage.total / total.total;
        const text = percent > 0 && percent < 0.1 ? "<0.1" :
          percent < 100 && percent > 99.9 ? ">99.9" : Number(percent.toFixed(1));
        const share = element("small", text + "%", "lead-share");
        share.style.setProperty("--share", percent + "%");
        name.append(share);
      }
      for (const key of ["total", "turns", "steps"]) tr.insertCell().textContent = number(usage?.[key]);
    }
    addRow(label, total);
    addRow("领队", snapshot.leader_usage);
    for (const task of snapshot.tasks) addRow(member(task), task.usage, task);
    fields.replaceChildren(element("p", "领队从本次升格起统计，成员累计各次执行。每轮可包含多次模型调用，每次调用计一步。" +
      (partial ? " 缺失的记录显示为 —，未计入合计。" : "")), table);
  }

  $("lead-usage").onclick = () => {
    openForm("用量明细", "");
    renderUsage(true);
  };

  function detail(t) {
    const target = { path: activePath, task_id: t.id, expected_status: t.status, expected_attempts: t.attempts };
    const key = draftKey(activePath, t.id);
    const active = ["queued", "running", "waiting"].includes(t.status);
    const canSend = (active && (t.status !== "waiting" || !!t.gate_id)) || t.status === "completed";
    const submit = t.verification ? "让成员继续" : t.gate_id ? "答复成员" : canSend ? "发送补充" : "";
    openForm("任务详情", submit, canSend ? () => ({ ...target, action: t.gate_id ? "decide" : "message", gate_id: t.gate_id, text: goal.value.trim() }) : null);
    dialog.classList.add("lead-panel");
    fields.append(element("strong", short(t)), element("p", taskStatus(t) + " · 尝试 " + t.attempts + " 次 · " + t.id));
    if (t.parent_id) fields.append(element("p", "父任务 · " + t.parent_id));
    if (t.question) fields.append(element("p", t.verification ? t.question : "待决定 · " + t.question));
    if (t.session_id) fields.append(element("p", member(t)), element("p", usageText(t.usage), "lead-member-usage"));
    if (t.result && !active && !t.legacy) fields.append(element("div", t.result, "lead-summary"));
    loadText("完整任务描述", { action: "read_task", task_id: t.id });
    if (t.deps.length) disclosure("前置依赖", body => {
      for (const id of t.deps) {
        const dep = snapshot.tasks.find(row => row.id === id);
        if (dep) body.append(button(short(dep), () => detail(dep), "btn"));
      }
    });
    if (t.report_id) original(t);
    else if (t.result && !active) disclosure("历史结果（可能已截断）", body => body.append(taskMarkdown(t.result)));
    const history = snapshot.events.filter(e => e.task_id === t.id);
    if (history.length) disclosure("近期执行历史", body => {
      for (const event of history) body.append(eventRow(event, t));
    });
    const goal = canSend ? goalInput("补充消息", "发送到本任务的执行会话") : null;
    if (goal) goal.value = drafts.get(key) || "";
    panelTask = { task: t, key, goal };
    openWorker(t);
    if (t.verification) actions.prepend(button("核验完成", () => {
      openForm("确认任务已完成", "确认完成", () => ({
        ...target, action: "decide", gate_id: t.gate_id, verified: true, text: evidence.value.trim(),
      }));
      panelTask = { task: t, key };
      fields.append(element("strong", short(t)), element("p", "将核验结果作为任务回报，后续依赖任务可以开始。执行会话不会重跑。"));
      const evidence = goalInput("核验结果", "写下已核对的结果和依据");
      actions.prepend(button("返回", () => detail(t), "btn"));
      evidence.focus();
    }, "btn"));
    if (active || t.status === "failed") actions.prepend(button("取消任务", () => {
      openForm("取消任务", "确认取消", () => ({ ...target, action: "cancel" }));
      panelTask = { task: t, key };
      fields.append(element("strong", short(t)), element("p", t.status === "failed"
        ? "任务将移到「已取消」，保留失败回报和执行历史。未结束的子任务也会取消，依赖本任务的后续任务不会自动启动。"
        : "停止后不会撤销已经完成的操作。"));
      actions.prepend(button("返回", () => detail(t), "btn"));
    }, "btn btn--ghost"));
    if (["failed", "cancelled"].includes(t.status)) {
      actions.append(button("重试原任务", () => command({ ...target, action: "retry" }), "btn btn--primary"));
    }
  }

  function taskNode(t, compact = false) {
    const node = button("", () => detail(t), "lead-task");
    node.dataset.state = t.status;
    const label = short(t);
    if (compact) {
      node.dataset.tip = label;
      node.setAttribute("aria-label", taskStatus(t) + " · " + label);
      node.append(element("span", marks[t.status]), element("b", label));
      return node;
    }
    node.append(element("span", marks[t.status] + " " + taskStatus(t)), element("b", label),
      element("small", t.attempts ? member(t) + " · 第 " + t.attempts + " 次" : "待接单"));
    if (t.usage) {
      const stats = element("small", null, "lead-task-usage");
      stats.append(element("span", compactTokens(t.usage.total) + " Token"),
        element("span", number(t.usage.turns) + "轮 · " + number(t.usage.steps) + "步"));
      node.append(stats);
    }
    return node;
  }

  function sortCompleted(rows) {
    rows.reverse().sort((a, b) => (b.report_seq ?? 0) - (a.report_seq ?? 0));
  }

  function taskList(rows) {
    for (const state of ["failed", "waiting", "running", "queued", "completed", "cancelled"]) {
      const group = rows.filter(t => t.status === state);
      if (!group.length) continue;
      if (state === "completed") sortCompleted(group);
      const section = element("details");
      section.open = !collapsed.has(state);
      section.append(element("summary", labels[state] + " · " + group.length));
      const fill = () => {
        if (section.open && section.childElementCount === 1) section.append(...group.map(t => taskNode(t)));
        if (!section.open) section.querySelectorAll("button").forEach(node => node.remove());
      };
      section.ontoggle = () => {
        if (!section.isConnected) return;
        if (section.open) collapsed.delete(state);
        else collapsed.add(state);
        fill();
      };
      fill();
      tasks.append(section);
    }
  }

  function eventRow(event, t) {
    const line = t ? button("", () => eventDetail(event)) : element("div");
    line.className = "lead-event";
    line.dataset.state = event.kind;
    const time = new Date(event.at * 1000).toLocaleTimeString("zh-CN", { hour12: false });
    const label = event.kind === "assign" ? "领队分派任务" : event.text;
    line.append(element("time", time), element("span", (marks[event.kind] || "·") + " " + label),
      element("small", t ? short(t) : ""));
    return line;
  }

  const events = $("lead-events");
  let feed = null;

  function matchesFilter(event) {
    return filter === "all" || (filter === "errors"
      ? ["failed", "report_error"].includes(event.kind) : !!event.report_id);
  }

  function appendEvents(rows) {
    const byId = new Map(snapshot.tasks.map(t => [t.id, t]));
    for (const event of rows) {
      const row = eventRow(event, byId.get(event.task_id));
      row.dataset.seq = event.seq;
      events.append(row);
    }
    if (feed.before != null) {
      const more = button("加载更早消息", loadMore, "lead-more");
      events.append(more);
      observer.observe(more);
    } else if (!events.childElementCount) {
      events.append(element("p", filter === "all" ? "等待任务交接与执行回报" : "暂无匹配消息", "lead-empty"));
    }
  }

  async function loadMore() {
    const page = feed;
    const more = events.querySelector(".lead-more");
    if (!more || more.disabled || page?.before == null) return;
    observer.unobserve(more);
    more.disabled = true;
    more.textContent = "正在加载…";
    try {
      const data = await getJson("/api/lead/events?before=" + page.before + "&filter=" + filter);
      if (feed !== page) return;
      page.paged = true;
      page.before = data.next_before;
      page.rows.push(...data.events);
      more.remove();
      appendEvents(data.events);
    } catch {
      more.disabled = false;
      more.textContent = "加载失败，点击重试";
    }
  }

  const observer = new IntersectionObserver(entries => {
    if (entries.some(entry => entry.isIntersecting && entry.target.isConnected)) loadMore();
  }, { root: events, rootMargin: "0px 0px 80px" });

  function renderEvents() {
    const top = events.scrollTop;
    if (feed?.revision === snapshot.revision) return;
    const rows = snapshot.events.filter(matchesFilter);
    let before = snapshot.next_before;
    const keepHistory = feed && (feed.paged || top > 0) && before != null && feed.revision >= before;
    // 新快照覆盖最近一页，保留已加载的连续历史。断线跨页时从新游标续读。
    if (keepHistory) {
      rows.push(...feed.rows.filter(event => event.seq < before));
      before = feed.before;
    }
    const anchor = top > 0 && [...events.children].find(row => row.offsetTop >= top);
    const offset = anchor && anchor.offsetTop - top;
    feed = { rows, before, revision: snapshot.revision, paged: keepHistory && feed.paged };
    observer.disconnect();
    events.replaceChildren();
    appendEvents(rows);
    const same = anchor && [...events.children].find(row => row.dataset.seq === anchor.dataset.seq);
    events.scrollTop = same ? same.offsetTop - offset : top;
  }

  const canvas = $("lead-canvas");
  const space = canvas.parentElement;
  const zoomBar = $("lead-zoom");
  let viewport = null;
  let drag = null;

  function paintFlow() {
    const { x, y, scale, mode } = viewport;
    tasks.style.transform = `translate(${x}px,${y}px) scale(${scale})`;
    $("lead-scale").textContent = scale < .01 ? "<1%" : Math.round(scale * 100) + "%";
    $("lead-fit").setAttribute("aria-pressed", String(mode === "fit"));
    $("lead-out").disabled = scale <= 0.05;
    $("lead-in").disabled = scale >= 3;
  }

  function graphHeight() {
    return Math.max(1, zoomBar.offsetTop - 4);
  }

  function resetFlow(mode) {
    const width = tasks.offsetWidth, height = tasks.offsetHeight;
    const available = graphHeight();
    const scale = mode === "fit" ? Math.min(1, canvas.clientWidth / width, available / height) : 1;
    const x = Math.max(0, (canvas.clientWidth - width * scale) / 2);
    const y = Math.max(0, (available - height * scale) / 2);
    viewport = { x, y, scale, mode };
    paintFlow();
  }

  function sizeFlow() {
    if (board.hidden) return;
    const flow = !!tasks.querySelector("svg");
    zoomBar.hidden = !flow;
    space.classList.toggle("is-flow", flow);
    if (!flow) {
      stopDrag();
      tasks.style.transform = "";
    } else if (viewport?.mode === "manual") paintFlow();
    else resetFlow(viewport?.mode ?? "original");
  }

  function zoom(factor, anchorX = canvas.clientWidth / 2, anchorY = graphHeight() / 2) {
    const floor = Math.min(.05, viewport.scale);
    const scale = Math.min(3, Math.max(floor, viewport.scale * factor));
    if (scale === viewport.scale) return;
    const ratio = scale / viewport.scale;
    const x = anchorX - (anchorX - viewport.x) * ratio;
    const y = anchorY - (anchorY - viewport.y) * ratio;
    viewport = { x, y, scale, mode: "manual" };
    paintFlow();
  }

  $("lead-out").onclick = () => zoom(1 / 1.25);
  $("lead-in").onclick = () => zoom(1.25);
  $("lead-scale").onclick = () => resetFlow("original");
  $("lead-fit").onclick = () => resetFlow("fit");

  canvas.addEventListener("wheel", event => {
    if (zoomBar.hidden || !event.deltaY) return;
    const items = event.target.closest(".lead-completed-items");
    if (items && items.scrollHeight > items.clientHeight) return;
    event.preventDefault();
    const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? canvas.clientHeight : 1;
    const delta = Math.max(-240, Math.min(240, event.deltaY * unit));
    const frame = canvas.getBoundingClientRect();
    zoom(Math.exp(-delta * .002), event.clientX - frame.left, event.clientY - frame.top);
  }, { passive: false });

  canvas.addEventListener("contextmenu", event => {
    if (!zoomBar.hidden) event.preventDefault();
  });

  canvas.addEventListener("pointerdown", event => {
    if (zoomBar.hidden || drag || !event.isPrimary || event.button > 2) return;
    if (event.button === 0 && event.target.closest(".lead-completed-items")) return;
    const onButton = event.button === 0 && event.target.closest("button");
    if (onButton && event.pointerType !== "touch") return;
    drag = { id: event.pointerId, x: event.clientX, y: event.clientY };
    if (!onButton) {
      event.preventDefault();
      canvas.setPointerCapture(event.pointerId);
    }
  });

  function pan(dx, dy) {
    viewport.x += dx;
    viewport.y += dy;
    viewport.mode = "manual";
    paintFlow();
  }

  canvas.addEventListener("focusin", event => {
    if (zoomBar.hidden || !event.target.matches("button:focus-visible")) return;
    const frame = canvas.getBoundingClientRect();
    const node = event.target.getBoundingClientRect();
    const height = graphHeight();
    if (node.left < frame.left || node.right > frame.right || node.top < frame.top || node.bottom > frame.top + height) {
      pan(frame.left + (frame.width - node.width) / 2 - node.left,
          frame.top + (height - node.height) / 2 - node.top);
    }
  });

  canvas.addEventListener("pointermove", event => {
    if (drag?.id !== event.pointerId) return;
    const dx = event.clientX - drag.x, dy = event.clientY - drag.y;
    if (!canvas.hasPointerCapture(drag.id)) {
      if (Math.hypot(dx, dy) < 5) return;
      canvas.setPointerCapture(drag.id);
    }
    canvas.classList.add("is-dragging");
    drag.x = event.clientX;
    drag.y = event.clientY;
    pan(dx, dy);
  });

  function stopDrag() {
    if (!drag) return;
    if (canvas.hasPointerCapture(drag.id)) canvas.releasePointerCapture(drag.id);
    canvas.classList.remove("is-dragging");
    drag = null;
  }

  for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
    canvas.addEventListener(type, event => {
      if (type === "lostpointercapture" && event.target !== canvas) return;
      if (event.pointerId === drag?.id) stopDrag();
    });
  }
  window.addEventListener("blur", stopDrag);

  function render() {
    updateControls();
    $("lead-flow").setAttribute("aria-pressed", String(!list));
    $("lead-list").setAttribute("aria-pressed", String(list));
    const grouped = snapshot?.group_completed !== false;
    groupButton.hidden = list;
    groupButton.setAttribute("aria-pressed", String(grouped));
    const summary = snapshot?.leader_path === activePath ? snapshot.note : null;
    note.textContent = [summary?.status, summary?.text].filter(Boolean).join(" · ");
    note.hidden = !note.textContent;
    if (!snapshot || snapshot.leader_path !== activePath) {
      $("lead-progress").textContent = "正在加载工作区…";
      tasks.replaceChildren();
      $("lead-usage").hidden = true;
      sizeFlow();
      feed = null;
      observer.disconnect();
      events.replaceChildren();
      return;
    }
    const rows = snapshot.tasks;
    const count = status => rows.filter(t => t.status === status).length;
    pause.textContent = snapshot.paused ? "恢复派工" : "暂停派工";
    $("lead-progress").textContent = [
      snapshot.paused ? "派工已暂停" : count("running") + " 执行中",
      count("queued") + " 排队",
      ...(count("waiting") ? [count("waiting") + " 待决定"] : []),
      count("failed") + " 失败",
      count("completed") + " / " + rows.length + " 完成",
    ].join(" · ");
    renderUsage();
    const { scrollTop, scrollLeft } = space;
    const completed = tasks.querySelector(".lead-completed-items");
    const anchor = completed?.scrollTop && [...completed.children].find(item =>
      item.offsetTop + item.offsetHeight > completed.scrollTop);
    const position = anchor && { id: anchor.dataset.id, offset: anchor.offsetTop - completed.scrollTop };
    tasks.replaceChildren();
    tasks.classList.toggle("is-list", list);
    if (!rows.length) {
      tasks.append(element("p", "还没有团队任务。向领队描述目标，或直接分派给指定会话。", "lead-empty"));
    } else if (list) {
      taskList(rows);
    } else {
      drawFlow(tasks, rows, grouped, position);
    }
    sizeFlow();
    space.scrollTo(scrollLeft, scrollTop);
    renderEvents();
  }

  for (const choice of $("lead-filter").children) {
    choice.onclick = () => {
      filter = choice.dataset.filter;
      for (const item of $("lead-filter").children) item.setAttribute("aria-pressed", String(item === choice));
      feed = null;
      events.scrollTop = 0;
      if (snapshot?.leader_path === activePath) renderEvents();
    };
  }

  function flowLane(column, nodes, inputs, ranks) {
    const lane = element("div", "", "lead-lane");
    const states = ["waiting", "running", "queued", "failed", "completed", "cancelled"];
    const groups = new Map();
    for (const t of column) {
      const sources = inputs.get(t);
      const order = sources.length ? sources.reduce((sum, node) => sum + ranks.get(node), 0) / sources.length : .5;
      if (!groups.has(t.status)) groups.set(t.status, { state: t.status, items: [], total: 0 });
      const group = groups.get(t.status);
      group.items.push({ task: t, order });
      group.total += order;
    }
    const ordered = [...groups.values()].sort((a, b) =>
      a.total / a.items.length - b.total / b.items.length || states.indexOf(a.state) - states.indexOf(b.state));
    let index = 0;
    for (const { state, items } of ordered) {
      let block = lane;
      if (items.length > 1) {
        const title = labels[state] + " · " + items.length;
        block = element("div", "", "lead-status-group");
        block.dataset.state = state;
        block.setAttribute("role", "group");
        block.setAttribute("aria-label", title);
        block.append(element("strong", title));
        lane.append(block);
      }
      for (const { task } of items.sort((a, b) => a.order - b.order)) {
        const node = nodes.get(task.id);
        if (items.length > 1 && !task.verification) node.firstElementChild.classList.add("visually-hidden");
        ranks.set(node, (index++ + .5) / column.length);
        block.append(node);
      }
    }
    return lane;
  }

  function bindFlowHover(graph, node, group) {
    const seeds = group.map(t => {
      const entry = graph.get(t.id);
      entry.node = node;
      return entry;
    });
    const related = new Set();
    node.addEventListener("pointerenter", event => {
      if (event.pointerType === "touch") return;
      for (const direction of ["up", "down"]) {
        const tasks = new Set(seeds);
        for (const task of tasks) {
          if (task.node) related.add(task.node);
          for (const { next, path } of task[direction]) {
            tasks.add(next);
            if (path) related.add(path);
          }
        }
      }
      for (const item of related) item.classList.add("is-related");
    });
    node.addEventListener("pointerleave", () => {
      for (const item of related) item.classList.remove("is-related");
      related.clear();
    });
  }

  function completedFlow(start, rows, nodes, graph, position) {
    sortCompleted(rows);
    const section = element("section", "", "lead-completed");
    const items = element("div", "", "lead-completed-items");
    section.append(element("strong", "已完成 · " + rows.length), items);
    start.append(section);
    for (const t of rows) nodes.set(t.id, section);

    const page = 24;
    function append(count) {
      const first = items.childElementCount;
      const cards = rows.slice(first, first + count).map(t => {
        const item = taskNode(t, true);
        item.dataset.id = t.id;
        bindFlowHover(graph, item, [t]);
        return item;
      });
      items.append(...cards);
      const heights = cards.map(card => card.offsetHeight);
      cards.forEach((card, i) => { card.style.gridRowEnd = "span " + (heights[i] + 3); });
    }
    const index = position ? rows.findIndex(t => t.id === position.id) : -1;
    append(Math.max(0, index) + page);
    if (index >= 0) items.scrollTop = items.children[index].offsetTop - position.offset;
    items.onscroll = () => {
      if (items.childElementCount < rows.length && items.scrollHeight - items.scrollTop < 2 * items.clientHeight) {
        append(page);
      }
    };
  }

  // 各列按前置任务深度排列。连线始终用节点的实际位置，兼容多行标题和侧栏收放。
  function drawFlow(container, rows, grouped, position) {
    const root = element("div", "领队", "lead-root");
    const completed = [], failed = [], remaining = [];
    const graph = new Map();
    for (const t of rows) {
      if (grouped && t.status === "cancelled") continue;
      graph.set(t.id, { node: null, up: [], down: [] });
      if (grouped && t.status === "completed") completed.push(t);
      else if (grouped && t.status === "failed") failed.push(t);
      else remaining.push(t);
    }
    const nodes = new Map(remaining.map(t => [t.id, taskNode(t)]));
    const depths = new Map();
    const columns = [];
    for (let pending = remaining; pending.length;) {
      const wait = [];
      for (const t of pending) {
        const deps = t.deps.filter(id => nodes.has(id));
        if (deps.some(id => !depths.has(id))) {
          wait.push(t);
          continue;
        }
        const depth = deps.reduce((n, id) => Math.max(n, depths.get(id) + 1), 0);
        depths.set(t.id, depth);
        columns[depth] ??= [];
        columns[depth].push(t);
      }
      if (wait.length === pending.length) {
        taskList(rows);
        container.classList.add("is-list");
        return;
      }
      pending = wait;
    }
    const wires = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    wires.setAttribute("aria-hidden", "true");
    for (const t of remaining) bindFlowHover(graph, nodes.get(t.id), [t]);
    const start = element("div", "", "lead-sources");
    if (failed.length) {
      const summary = button("失败 · " + failed.length, () => {
        collapsed.delete("failed");
        changeView(true);
        tasks.querySelector(".lead-task[data-state=failed]").focus();
      }, "lead-failures");
      summary.dataset.tip = "在任务列表查看失败任务";
      start.append(summary);
      bindFlowHover(graph, summary, failed);
      for (const t of failed) nodes.set(t.id, summary);
    }
    start.append(root);
    container.append(wires, start);
    if (completed.length) completedFlow(start, completed, nodes, graph, position);
    const inputs = new Map(remaining.map(t => [
      t, t.deps.length ? [...new Set(t.deps.map(id => nodes.get(id)).filter(Boolean))] : [root],
    ]));
    const ranks = new Map([...start.children].map((node, i) => [node, (i + .5) / start.childElementCount]));
    const lanes = columns.map(column => flowLane(column, nodes, inputs, ranks));
    if (grouped && lanes.length) {
      const workspace = element("section", "", "lead-workspace");
      workspace.append(element("strong", "工作区 · " + remaining.length), ...lanes);
      container.append(workspace);
    } else {
      container.append(...lanes);
    }
    const style = getComputedStyle(container);
    const gap = parseFloat(style.columnGap);
    const inset = parseFloat(style.paddingTop) / 2;
    const height = container.offsetHeight;
    const curve = (a, b, c, d) => `C${(a + c) / 2} ${b} ${(a + c) / 2} ${d} ${c} ${d}`;
    const leader = { node: root, up: [] };
    for (const t of rows) {
      const target = nodes.get(t.id);
      const paths = new Map();
      for (const source of inputs.get(t) || []) {
        const path = document.createElementNS(wires.namespaceURI, "path");
        const x = source.offsetLeft + source.offsetWidth, y = source.offsetTop + source.offsetHeight / 2;
        const u = target.offsetLeft, v = target.offsetTop + target.offsetHeight / 2;
        let line = curve(x, y, u, v);
        if (u - x > gap + 1) {
          const track = y + v <= height ? inset : height - inset;
          line = `${curve(x, y, x + gap, track)} H${u - gap} ${curve(u - gap, track, u, v)}`;
        }
        path.setAttribute("d", `M${x} ${y} ${line}`);
        if (t.status === "running") path.classList.add("is-running");
        wires.append(path);
        paths.set(source, path);
      }
      const task = graph.get(t.id);
      if (!task) continue;
      if (paths.has(root)) task.up.push({ next: leader, path: paths.get(root) });
      for (const id of t.deps) {
        const dep = graph.get(id);
        if (!dep) continue;
        const path = paths.get(nodes.get(id));
        task.up.push({ next: dep, path });
        dep.down.push({ next: task, path });
      }
    }
  }

  new ResizeObserver(sizeFlow).observe(space);
  new ResizeObserver(updateChat).observe(main);
  // 窄屏切换会改变节点宽度和列间距，需要重算连线。
  window.matchMedia("(max-width:1000px)").addEventListener("change", () => {
    if (!board.hidden && !list) render();
  });

  $("lead-tab").onclick = () => toggle(true);
  $("chat-tab").addEventListener("click", () => { if (activePath) toggle(false); });
  chatToggle.onclick = () => {
    if (narrow()) {
      toggle(false);
      $("chat-tab").focus({ preventScroll: true });
      return;
    }
    chatCollapsed = !chatCollapsed;
    updateChat();
  };
  function changeView(showList) {
    if (list === showList) return;
    list = showList;
    space.scrollTo(0, 0);
    render();
  }
  $("lead-flow").onclick = () => changeView(false);
  $("lead-list").onclick = () => changeView(true);
  $("lead-refresh").onclick = refresh;
  dialog.querySelector(".icon-btn").onclick = () => dialog.close();
  dialog.onclose = () => {
    if (dialog.open) return;
    saveDraft();
    panelTask = null;
    fields.replaceChildren();
    actions.replaceChildren();
    form.onsubmit = null;
  };
  pause.onclick = () => command({ action: snapshot.paused ? "resume" : "pause", path: activePath });
  groupButton.onclick = () => command({ action: snapshot.group_completed === false ? "group" : "ungroup", path: activePath });
  add.onclick = assign;
  return { sync, refresh, changeRole, mailCard, updateReportVisibility,
    get active() { return !!activePath; },
    get available() { return snapshot?.available !== false; }
  };
}
