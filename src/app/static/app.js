/*
 * tao web front-end. No build step, no dependencies.
 *
 * 左侧会话栏列出本机会话文件，右侧渲染一条 SSE 流：文本增量进助手消息，
 * thinking 进可折叠的思考块，工具事件变成紧凑的状态行。会话列表、搜索、
 * 桌面折叠与移动抽屉都在这一层；设置走原生 dialog。斜杠菜单只来自
 * /api/commands，工具不会出现。
 */
"use strict";

const SVG_NS = "http://www.w3.org/2000/svg";
const STORE_KEY = "tao.sidebar";
const THEME_KEY = "tao.theme";
const ACTIVITY_TAB_KEY = "tao.activity.tab";

const byId = (id) => document.getElementById(id);
const markdown = window.LearnMarkdown;

const shell = byId("shell");
const sidebar = byId("sidebar");
const mainEl = byId("main");
const sidebarToggle = byId("sidebar-toggle");
const sidebarClose = byId("sidebar-close");
const sidebarCollapse = byId("sidebar-collapse");
const scrim = byId("scrim");

const chatEl = byId("chat");
const toastsEl = byId("toasts");
const threadScroll = byId("thread-scroll");
const scrollBottom = byId("scroll-bottom");
const welcomeEl = byId("welcome");

const inputEl = byId("input");
const sendEl = byId("send");
const composerEl = document.querySelector(".composer");
const attachmentsEl = byId("attachments");
const attachButton = byId("attach-button");
const imageInput = byId("image-input");
const composerHint = byId("composer-hint");
const slashButton = byId("slash-button");
const menuEl = byId("slash-menu");

const statusEl = byId("status");
const statusText = byId("status-text");

const sessionList = byId("session-list");
const sessionsEmpty = byId("sessions-empty");
const sessionCount = byId("session-count");
const sessionSearch = byId("session-search");
const sessionNew = byId("session-new");
const sessionCurrent = byId("session-current");
const sessionTitle = byId("session-title");
const sessionSub = byId("session-sub");

const settingsPanel = byId("settings-panel");
const lightboxEl = byId("image-lightbox");
const lightboxImg = byId("lightbox-image");
const lightboxClose = byId("lightbox-close");
const settingsButton = byId("settings-button");
const settingsClose = byId("settings-close");
const settingsCancel = byId("settings-cancel");
const settingsSave = byId("settings-save");
const settingsError = byId("settings-error");
const modelsButton = byId("models-settings-button");
const modelsPanel = byId("models-panel");
const modelsClose = byId("models-close");
const modelsCancel = byId("models-cancel");
const modelsSave = byId("models-save");
const modelsError = byId("models-error");
const modelsProviderEl = byId("models-provider");
const modelsListEl = byId("models-list");
const modelsAdd = byId("models-add");
const modelsFileEl = byId("models-file");
const thinkingEl = byId("thinking");
const providerEl = byId("provider");
const modelEl = byId("model");
const modelName = byId("model-name");
const modelThinking = byId("model-thinking");
const themeToggle = byId("theme-toggle");
const themeMeta = document.querySelector('meta[name="theme-color"]');
const lightScheme = window.matchMedia("(prefers-color-scheme: light)");

const activityButton = byId("activity-button");
const activityDot = byId("activity-dot");
const activityPanel = byId("activity-panel");
const activityClose = byId("activity-close");
const activityWorkspace = byId("activity-workspace");
const activityWorkspacePath = byId("activity-workspace-path");
const activityProfile = byId("activity-profile");
const activityTabs = Array.from(document.querySelectorAll("[data-activity-tab]"));
const activityPanes = {
  subagents: byId("activity-pane-subagents"),
  schedule: byId("activity-pane-schedule"),
  tasks: byId("activity-pane-tasks"),
};
const activityCounts = {
  subagents: byId("activity-count-subagents"),
  schedule: byId("activity-count-schedule"),
  tasks: byId("activity-count-tasks"),
};
const activityUpdated = byId("activity-updated");
const activityRefresh = byId("activity-refresh");

const mobileQuery = window.matchMedia("(max-width: 900px)");

let busy = false;
let connected = false;
let current = null;
let follow = true;
let currentPath = "";
let viewPath = "";
let historySeq = 0;
let initialised = false;
let sessions = [];
let collapsed = readCollapsed();
let commandsPromise = null;
let menuVisible = false;
let menuIndex = 0;
let menuEntries = [];
let source = null;
let settingsProviders = [];
let modelsDraft = [];
let modelsProvider = "";
let modelsCurrent = { provider: "", model: "" };
let modelsPath = "";
// 待发送的图片: {data: base64, mime_type, name}. 顺序就是用户选择或粘贴的顺序.
let attachments = [];
let activityData = null;
let activityError = "";
let activityTab = "subagents";
let activityBusy = false;
let activityRendered = "";
let activityPoll = null;
let activityRefreshTimer = null;
let activityTaskClosing = false;

const toolLines = new Map();

// 与 read 工具的 MAX_IMAGE_BYTES 对齐; 超限在这里拦下, 不把大图发给后端.
const MAX_IMAGE_BYTES = 5 * 1024 * 1024;
const MAX_IMAGES = 4;
const IMAGE_MIMES = new Set(["image/png", "image/jpeg", "image/gif", "image/webp"]);

/* ---------- 小工具 ---------- */

function readCollapsed() {
  try {
    return window.localStorage.getItem(STORE_KEY) === "collapsed";
  } catch {
    return false;
  }
}

function saveCollapsed() {
  try {
    window.localStorage.setItem(STORE_KEY, collapsed ? "collapsed" : "open");
  } catch {
    /* 隐私模式没有 localStorage; 折叠状态只在本次生效. */
  }
}

function icon(name) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", "icon");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(SVG_NS, "use");
  use.setAttribute("href", "#i-" + name);
  svg.appendChild(use);
  return svg;
}

function setStatus(state, text) {
  statusEl.dataset.state = state;
  statusText.textContent = text;
  statusEl.title = text;
}

function storedTheme() {
  try {
    const value = window.localStorage.getItem(THEME_KEY);
    return value === "light" || value === "dark" ? value : null;
  } catch {
    return null;
  }
}

function currentTheme() {
  return document.documentElement.dataset.theme === "light" ? "light" : "dark";
}

function syncThemeUi() {
  const theme = currentTheme();
  const label = theme === "dark" ? "切换到浅色主题" : "切换到深色主题";
  themeToggle.setAttribute("aria-label", label);
  themeToggle.title = label;
  if (themeMeta) themeMeta.setAttribute("content", theme === "light" ? "#faf9f5" : "#1f1e1d");
}

function initTheme() {
  const root = document.documentElement;
  if (root.dataset.theme !== "light" && root.dataset.theme !== "dark") {
    const stored = storedTheme();
    root.dataset.theme = stored || (lightScheme.matches ? "light" : "dark");
  }
  syncThemeUi();
}

let themeTransition = null;

function applyTheme(theme, animate = true) {
  if (theme !== "light" && theme !== "dark") return;
  const set = () => {
    document.documentElement.dataset.theme = theme;
    syncThemeUi();
  };
  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (!animate || reduce || typeof document.startViewTransition !== "function" || themeTransition) {
    set();
    return;
  }
  themeTransition = document.startViewTransition(set);
  themeTransition.finished.finally(() => {
    themeTransition = null;
  });
}

function toggleTheme() {
  const next = currentTheme() === "dark" ? "light" : "dark";
  try {
    window.localStorage.setItem(THEME_KEY, next);
  } catch {
    /* 隐私模式下只在本次生效. */
  }
  applyTheme(next);
}

lightScheme.addEventListener("change", (event) => {
  if (!storedTheme()) applyTheme(event.matches ? "light" : "dark", false);
});

const modeSwitch = byId("management-mode");
const modeTeam = byId("mode-team");
const childDialog = byId("child-dialog");
let modeSaving = false;
let modeAvailable = false;
let modeDrag = null;

function syncMode(data) {
  modeAvailable = data.management_available === true;
  modeSwitch.disabled = busy || modeSaving || !modeAvailable;
  modeSwitch.setAttribute("aria-checked", String(data.management === true));
  modeTeam.hidden = !data.management;
  modeSwitch.title = modeAvailable
    ? "主代理对齐需求、拆分任务，子代理执行并回报"
    : "当前代理未启用子代理、任务板或派单权限";
}

async function changeMode(enabled) {
  if (modeSwitch.disabled || enabled === (modeSwitch.getAttribute("aria-checked") === "true")) return;
  const seq = historySeq;
  modeSaving = true;
  modeSwitch.disabled = true;
  try {
    const data = await postJson("/api/settings", { management: enabled });
    if (seq === historySeq) syncMode(data);
  } catch (error) {
    showToast(error.message, true);
  } finally {
    modeSaving = false;
    modeSwitch.disabled = busy || !modeAvailable;
    if (!modeSwitch.disabled && document.activeElement === document.body) {
      modeSwitch.focus({ preventScroll: true });
    }
  }
}

modeSwitch.addEventListener("pointerdown", (event) => {
  if (!event.isPrimary || event.button !== 0 || modeSwitch.disabled) return;
  modeSwitch.setPointerCapture(event.pointerId);
  modeDrag = { x: event.clientX, start: modeSwitch.ariaChecked === "true" ? 12 : 0 };
});
modeSwitch.addEventListener("pointermove", (event) => {
  if (!modeDrag || !event.isPrimary) return;
  const x = Math.min(12, Math.max(0, modeDrag.start + event.clientX - modeDrag.x));
  modeSwitch.style.setProperty("--knob", x + "px");
});
modeSwitch.addEventListener("pointercancel", () => {
  modeDrag = null;
  modeSwitch.style.removeProperty("--knob");
});
modeSwitch.addEventListener("click", (event) => {
  const dx = modeDrag && event.detail ? event.clientX - modeDrag.x : 0;
  modeDrag = null;
  modeSwitch.style.removeProperty("--knob");
  changeMode(Math.abs(dx) >= 6 ? dx > 0 : modeSwitch.ariaChecked !== "true");
});
modeSwitch.addEventListener("keydown", (event) => {
  if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
  event.preventDefault();
  changeMode(event.key === "ArrowRight");
});
modeTeam.addEventListener("click", () => {
  selectActivityTab("subagents");
  openActivity();
});

let childView = 0;
async function showChild(name) {
  const view = ++childView;
  const body = byId("child-messages");
  byId("child-title").textContent = name;
  body.textContent = "正在读取…";
  childDialog.showModal();
  async function refresh() {
    if (!childDialog.open || view !== childView) return;
    try {
      const data = await getJson("/api/subagents/history?name=" + encodeURIComponent(name));
      if (!childDialog.open || view !== childView) return;
      const atEnd = body.scrollHeight - body.scrollTop - body.clientHeight < 32;
      const rows = document.createDocumentFragment();
      for (const row of data.messages) {
        const label = document.createElement("strong");
        label.textContent = { user: "任务", assistant: "子代理", tool: "工具结果" }[row.role];
        const text = document.createElement("p");
        const calls = (row.tool_calls || []).map(
          (call) => call.name + " " + JSON.stringify(call.arguments),
        );
        text.textContent = [row.text, ...calls].filter(Boolean).join("\n");
        rows.append(label, text);
      }
      if (data.running) rows.append("执行中…");
      else if (!rows.childNodes.length) rows.append("暂无消息");
      body.replaceChildren(rows);
      if (atEnd) body.scrollTop = body.scrollHeight;
      if (data.running) window.setTimeout(refresh, 1500);
    } catch (error) {
      if (view === childView) body.textContent = error.message;
    }
  }
  await refresh();
}
byId("child-close").addEventListener("click", () => childDialog.close());

function setBusy(value) {
  busy = value;
  modeSwitch.disabled = value || modeSaving || !modeAvailable;
  sendEl.classList.toggle("is-stop", value);
  sendEl.setAttribute("aria-label", value ? "停止本轮" : "发送消息");
  sendEl.title = value ? "停止本轮" : "发送消息";
  composerHint.innerHTML = value
    ? "运行中 · Enter 插话 · 点停止中止本轮"
    : "Enter 发送 · Shift+Enter 换行 · <kbd>/</kbd> 命令";
  if (value) {
    setStatus("busy", "运行中");
  } else if (connected) {
    setStatus("idle", "已连接");
  } else {
    setStatus("offline", "重连中");
  }
}

function isNearBottom() {
  return threadScroll.scrollHeight - threadScroll.scrollTop - threadScroll.clientHeight < 140;
}

function syncScrollButton() {
  const near = isNearBottom();
  follow = near;
  scrollBottom.classList.toggle("hidden", near);
}

// 上滑阅读时暂停自动跟随; 只有 force 或仍在底部时才滚.
function scrollToEnd(force = false) {
  if (force || follow) threadScroll.scrollTop = threadScroll.scrollHeight;
  syncScrollButton();
}

threadScroll.addEventListener(
  "scroll",
  () => {
    syncScrollButton();
  },
  { passive: true },
);

scrollBottom.addEventListener("click", () => {
  scrollToEnd(true);
});

function showWelcome(show) {
  welcomeEl.hidden = !show;
}

/* ---------- 会话栏 ---------- */

function openDrawer() {
  if (!mobileQuery.matches) return;
  shell.classList.add("is-open");
  syncSidebarUi();
  sidebarClose.focus({ preventScroll: true });
}

function closeDrawer(restoreFocus = true) {
  if (!mobileQuery.matches) return;
  const wasOpen = shell.classList.contains("is-open");
  shell.classList.remove("is-open");
  syncSidebarUi();
  if (wasOpen && restoreFocus) sidebarToggle.focus();
}

function applyCollapse() {
  if (mobileQuery.matches) {
    shell.classList.remove("is-collapsed");
  } else {
    shell.classList.toggle("is-collapsed", collapsed);
  }
}

function syncSidebarUi() {
  const mobile = mobileQuery.matches;
  const drawerOpen = mobile && shell.classList.contains("is-open");
  const visible = mobile ? drawerOpen : !collapsed;
  sidebarToggle.setAttribute("aria-expanded", String(visible));
  sidebarToggle.setAttribute("aria-label", visible ? "收起会话栏" : "展开会话栏");
  scrim.hidden = !drawerOpen;
  sidebar.toggleAttribute("inert", !visible);
  mainEl.toggleAttribute("inert", drawerOpen);
}

function toggleSidebar() {
  if (mobileQuery.matches) {
    if (shell.classList.contains("is-open")) {
      closeDrawer();
    } else {
      openDrawer();
    }
    return;
  }
  collapsed = !collapsed;
  saveCollapsed();
  applyCollapse();
  syncSidebarUi();
  // 收起后侧栏变 inert, 焦点会掉到 body; 交给此刻可见的那个按钮.
  (collapsed ? sidebarToggle : sidebarCollapse)?.focus({ preventScroll: true });
}

mobileQuery.addEventListener("change", () => {
  shell.classList.remove("is-open");
  applyCollapse();
  syncSidebarUi();
});

/* ---------- 会话列表 ---------- */

function sessionName(path) {
  if (!path) return "";
  const parts = String(path).split(/[\\/]/);
  return parts[parts.length - 1] || String(path);
}

function parseStamp(name) {
  const match = /^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})\.jsonl$/.exec(name || "");
  if (!match) return null;
  return {
    year: Number(match[1]),
    month: Number(match[2]),
    day: Number(match[3]),
    hour: match[4],
    minute: match[5],
  };
}

function rowDate(row) {
  const parsed = new Date(row.updated_at);
  if (!Number.isNaN(parsed.getTime())) return parsed;
  const stamp = parseStamp(row.name);
  if (stamp) {
    return new Date(stamp.year, stamp.month - 1, stamp.day, Number(stamp.hour), Number(stamp.minute));
  }
  return new Date(0);
}

function timeLabel(date) {
  return String(date.getHours()).padStart(2, "0") + ":" + String(date.getMinutes()).padStart(2, "0");
}

function dateLabel(date) {
  return date.getFullYear() === new Date().getFullYear()
    ? `${date.getMonth() + 1}月${date.getDate()}日`
    : `${date.getFullYear()}年${date.getMonth() + 1}月${date.getDate()}日`;
}

function groupLabel(date) {
  const now = new Date();
  const today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const day = new Date(date.getFullYear(), date.getMonth(), date.getDate());
  const diff = Math.round((today.getTime() - day.getTime()) / 86400000);
  if (diff === 0) return "今天";
  if (diff === 1) return "昨天";
  return dateLabel(date);
}

function sizeLabel(bytes) {
  const size = typeof bytes === "number" && bytes > 0 ? bytes : 0;
  if (size === 0) return "空会话";
  if (size < 1024) return size + " B";
  if (size < 1024 * 1024) return (size / 1024).toFixed(1) + " KB";
  return (size / (1024 * 1024)).toFixed(1) + " MB";
}

function sessionTitleText(row) {
  const title = typeof row.title === "string" ? row.title.trim() : "";
  if (title) return title;
  const stamp = parseStamp(row.name);
  if (stamp) return `${stamp.hour}:${stamp.minute}`;
  const base = String(row.name || "").replace(/\.jsonl$/, "");
  return base || timeLabel(rowDate(row));
}

function sessionMetaText(row, date) {
  const size = sizeLabel(row.bytes);
  if (parseStamp(row.name)) return size;
  return `${dateLabel(date)} ${timeLabel(date)} · ${size}`;
}

function matchesSession(row, query) {
  if (!query) return true;
  const date = rowDate(row);
  const haystack = [
    row.name,
    row.path,
    sessionTitleText(row),
    sessionMetaText(row, date),
    groupLabel(date),
    sizeLabel(row.bytes),
  ]
    .join(" ")
    .toLowerCase();
  return haystack.includes(query);
}

function actionButton(name, label, handler) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "conv__act";
  button.dataset.act = name;
  button.title = label;
  button.setAttribute("aria-label", label);
  button.append(icon(name));
  button.addEventListener("click", (event) => {
    event.stopPropagation();
    handler();
  });
  return button;
}

function sessionRow(row) {
  const date = rowDate(row);
  const item = document.createElement("div");
  item.className = "conv";
  item.dataset.path = row.path;
  if (row.current || row.path === currentPath) item.setAttribute("aria-current", "true");

  const open = document.createElement("button");
  open.type = "button";
  open.className = "conv__open";
  open.title = `${sessionName(row.path)}\n${groupLabel(date)} ${timeLabel(date)} · ${sizeLabel(row.bytes)}`;
  open.setAttribute("aria-label", `打开会话 ${sessionTitleText(row)}`);
  // aria-current 落在按钮上, 读屏才会念"当前"; 外层 div 的那份留给样式.
  if (row.current || row.path === currentPath) open.setAttribute("aria-current", "true");

  const title = document.createElement("span");
  title.className = "conv__title";
  title.textContent = sessionTitleText(row);

  const meta = document.createElement("span");
  meta.className = "conv__meta";
  meta.textContent = sessionMetaText(row, date);

  open.append(title, meta);
  open.addEventListener("click", () => switchSession(row.path));

  const acts = document.createElement("div");
  acts.className = "conv__acts";
  acts.append(
    actionButton("edit", "重命名会话", () => startRename(item, row)),
    actionButton("trash", "删除会话", () => deleteSession(row)),
  );

  item.append(open, acts);
  return item;
}

function startRename(item, row) {
  if (item.classList.contains("is-renaming")) return;
  const open = item.querySelector(".conv__open");
  if (!open) return;
  item.classList.add("is-renaming");
  const input = document.createElement("input");
  input.className = "conv__rename";
  input.type = "text";
  input.autocomplete = "off";
  input.maxLength = 60;
  input.value = sessionName(row.path).replace(/\.jsonl$/, "");
  input.setAttribute("aria-label", "会话名");
  open.replaceWith(input);
  input.focus();
  input.select();

  let settled = false;
  const cancel = () => {
    if (settled) return;
    settled = true;
    renderSessions();
  };
  const commit = async () => {
    if (settled) return;
    settled = true;
    const name = input.value.trim();
    const before = sessionName(row.path).replace(/\.jsonl$/, "");
    if (!name || name === before) {
      renderSessions();
      return;
    }
    try {
      const data = await postJson("/api/sessions/rename", { path: row.path, name });
      applySessions(data);
      showToast("已重命名会话: " + name);
    } catch (error) {
      showToast("重命名失败: " + error.message, true);
      renderSessions();
    }
  };
  input.addEventListener("keydown", (event) => {
    if (event.isComposing || event.keyCode === 229) return;
    if (event.key === "Enter") {
      event.preventDefault();
      commit();
    } else if (event.key === "Escape") {
      event.preventDefault();
      cancel();
    }
  });
  input.addEventListener("blur", () => {
    if (!settled) cancel();
  });
}

async function deleteSession(row) {
  const label = sessionTitleText(row);
  if (!window.confirm(`删除会话「${label}」？删除后无法恢复。`)) return;
  try {
    const data = await postJson("/api/sessions/delete", { path: row.path });
    const next = typeof data.current === "string" ? data.current : "";
    if (next && next !== viewPath) await showSession(next);
    applySessions(data);
    showToast("已删除会话: " + label);
  } catch (error) {
    showToast("删除失败: " + error.message, true);
  }
}

function renderSessions() {
  const query = sessionSearch.value.trim().toLowerCase();
  const rows = sessions.filter((row) => matchesSession(row, query));
  sessionCount.textContent = String(rows.length);
  sessionList.replaceChildren();

  if (rows.length === 0) {
    sessionsEmpty.hidden = false;
    sessionsEmpty.textContent = query
      ? "没有匹配的会话。换个词，或清空搜索。"
      : "还没有会话。点「新对话」开始。";
    return;
  }

  sessionsEmpty.hidden = true;
  const groups = new Map();
  rows.forEach((row) => {
    const label = groupLabel(rowDate(row));
    if (!groups.has(label)) groups.set(label, []);
    groups.get(label).push(row);
  });

  groups.forEach((entries, label) => {
    const group = document.createElement("div");
    group.className = "session-group";
    group.setAttribute("role", "group");
    group.setAttribute("aria-label", label);

    const head = document.createElement("p");
    head.className = "session-group__label";
    const text = document.createElement("span");
    text.textContent = label;
    const count = document.createElement("span");
    count.className = "session-group__count";
    count.textContent = String(entries.length);
    head.append(text, count);

    group.append(head);
    entries.forEach((row) => group.append(sessionRow(row)));
    sessionList.append(group);
  });
}

function updateHeader(path) {
  const name = sessionName(path);
  const row = path ? sessions.find((item) => item.path === path) : undefined;
  const rowTitle = row && typeof row.title === "string" ? row.title.trim() : "";
  const stamp = parseStamp(name);
  let title = "新会话";
  if (rowTitle) {
    title = rowTitle;
  } else if (stamp) {
    title = `${stamp.month}月${stamp.day}日 ${stamp.hour}:${stamp.minute}`;
  } else if (name) {
    title = name.replace(/\.jsonl$/, "");
  }
  sessionTitle.textContent = title;
  sessionSub.textContent = name || "尚未选择会话";
  sessionSub.title = path || "";
  sessionCurrent.textContent = name || "未命名会话";
  sessionCurrent.title = path || "当前会话文件";
}

function applySessions(data) {
  const list = Array.isArray(data.sessions) ? data.sessions : [];
  sessions = list.filter((row) => row && typeof row.path === "string");
  currentPath = typeof data.current === "string" ? data.current : "";

  renderSessions();
  updateHeader(currentPath);
}

async function loadSessions() {
  try {
    const response = await fetch("/api/sessions");
    if (!response.ok) return;
    applySessions(await response.json());
    if (!initialised) {
      initialised = true;
      if (currentPath && currentPath !== viewPath) showSession(currentPath);
    }
  } catch {
    /* 会话条只是导航；加载失败不影响聊天. */
  }
}

function resetChat() {
  if (current) {
    if (current.stream && current.stream.frame) {
      window.cancelAnimationFrame(current.stream.frame);
    }
    if (current.timer) window.clearInterval(current.timer);
  }
  chatEl.textContent = "";
  current = null;
  toolLines.clear();
  follow = true;
  showWelcome(true);
  threadScroll.scrollTop = 0;
}

function showSession(path) {
  const next = typeof path === "string" ? path : "";
  viewPath = next;
  currentPath = next;
  historySeq += 1;
  childDialog.close();
  modeSwitch.disabled = true;
  loadSettingsSummary();
  updateHeader(next);
  resetChat();
  if (!next) return;
  loadHistory(next, historySeq);
}

function afterSwitch(data) {
  applySessions(data);
  if ((data.current || "") !== viewPath) showSession(data.current || "");
  commandsPromise = null;
  closeDrawer(false);
}

async function switchSession(path) {
  if (!path) return;
  if (path === currentPath && path === viewPath) {
    closeDrawer();
    inputEl.focus();
    return;
  }
  try {
    const data = await postJson("/api/sessions/open", { path });
    afterSwitch(data);
    inputEl.focus();
  } catch (error) {
    showToast(error.message, true);
    await loadSessions();
  }
}

async function createSession() {
  try {
    const data = await postJson("/api/sessions/new", {});
    afterSwitch(data);
    inputEl.focus();
  } catch (error) {
    showToast(error.message, true);
  }
}

/* ---------- 消息与事件 ---------- */

const TOAST_INFO_MS = 3200;
const TOAST_ERROR_MS = 5000;
const MAX_TOASTS = 3;

function dismissToast(toast) {
  if (!toast.isConnected || toast.classList.contains("is-leaving")) return;
  toast.classList.add("is-leaving");
  window.setTimeout(() => toast.remove(), 180);
}

function showToast(text, isError = false) {
  const message = String(text || "").trim();
  if (!message || !toastsEl) return;
  for (const existing of toastsEl.children) {
    if (existing.classList.contains("is-leaving")) continue;
    if (existing.dataset.message === message && existing.dataset.error === String(isError)) {
      return;
    }
  }
  const toast = document.createElement("div");
  toast.className = isError ? "toast toast--error" : "toast";
  toast.dataset.message = message;
  toast.dataset.error = String(isError);
  toast.setAttribute("role", isError ? "alert" : "status");
  toast.append(icon("info"));
  const body = document.createElement("span");
  body.className = "toast__text";
  body.textContent = message;
  toast.append(body);
  while (toastsEl.children.length >= MAX_TOASTS) {
    toastsEl.firstElementChild.remove();
  }
  toastsEl.append(toast);
  window.setTimeout(() => dismissToast(toast), isError ? TOAST_ERROR_MS : TOAST_INFO_MS);
}

function appendCommandOutput(text) {
  const box = document.createElement("div");
  box.className = "command-output";
  box.setAttribute("role", "status");
  box.append(icon("info"));
  const body = document.createElement("span");
  body.textContent = text;
  box.append(body);
  chatEl.appendChild(box);
  showWelcome(false);
  scrollToEnd();
}

// 项目上下文与移除通知都以 user 角色的 system-reminder 落盘, 历史里会原样回来.
// 这类消息不该占满一屏气泡, 收成一行可展开的注入说明.
const INJECTION_PREFIX = /^\s*<system-reminder\b[^>]*\bkind="([^"]+)"/;

function injectionKind(text) {
  const match = INJECTION_PREFIX.exec(text);
  return match ? match[1] : null;
}

function appendInjection(text, kind) {
  const box = document.createElement("div");
  box.className = "msg msg--note";
  const details = document.createElement("details");
  details.className = "inject";
  const summary = document.createElement("summary");
  summary.className = "inject__sum";
  summary.textContent = `上下文注入 · ${kind} · ${(text.length / 1024).toFixed(1)} KB`;
  const body = document.createElement("pre");
  body.className = "inject__body";
  body.textContent = text;
  details.append(summary, body);
  box.append(details);
  chatEl.appendChild(box);
  showWelcome(false);
  scrollToEnd(true);
}

function imageDataUrl(item) {
  return "data:" + item.mime_type + ";base64," + item.data;
}

function openImageLightbox(url) {
  lightboxImg.src = url;
  if (!lightboxEl.open) lightboxEl.showModal();
}

function appendUser(text, images = []) {
  const kind = injectionKind(text);
  if (kind) {
    appendInjection(text, kind);
    return;
  }
  const box = document.createElement("div");
  box.className = "msg msg--user";
  const who = document.createElement("span");
  who.className = "msg__who";
  who.textContent = "你";
  box.append(who);
  if (text) {
    const body = document.createElement("div");
    body.className = "msg__body";
    body.textContent = text;
    box.append(body);
  }
  const picked = Array.isArray(images)
    ? images.filter(
        (item) =>
          item && typeof item.data === "string" && typeof item.mime_type === "string",
      )
    : [];
  if (picked.length > 0) {
    const strip = document.createElement("div");
    strip.className = "msg__images";
    picked.forEach((item) => {
      const url = imageDataUrl(item);
      // 点开页内大图. data: 链接在新标签打开会被浏览器拦, 所以用对话框放大.
      const button = document.createElement("button");
      button.type = "button";
      button.className = "msg__image";
      button.setAttribute("aria-label", "放大图片");
      button.addEventListener("click", () => openImageLightbox(url));
      const pic = document.createElement("img");
      pic.src = url;
      pic.alt = "用户发送的图片";
      pic.loading = "lazy";
      button.append(pic);
      strip.append(button);
    });
    box.append(strip);
  }
  chatEl.appendChild(box);
  showWelcome(false);
  scrollToEnd(true);
}

// 一轮对话一个容器: 一个头像, 一块单行思考预览, 正文与工具都挂在 turn__body 里.
// 思考默认收成一行, 展开与收起完全由用户控制, 展开状态按会话与轮次记忆.
const THINKING_KEY = "tao.thinking";

function thinkingStore() {
  try {
    const value = JSON.parse(window.localStorage.getItem(THINKING_KEY) || "{}");
    return value && typeof value === "object" ? value : {};
  } catch {
    return {};
  }
}

function thinkingKey(index) {
  return (viewPath || "memory") + "#" + index;
}

function thinkingIsOpen(index) {
  return thinkingStore()[thinkingKey(index)] === true;
}

function saveThinkingOpen(turn, open) {
  const store = thinkingStore();
  const key = thinkingKey(turn.index);
  if (open) store[key] = true;
  else delete store[key];
  try {
    window.localStorage.setItem(THINKING_KEY, JSON.stringify(store));
  } catch {
    /* 隐私模式没有 localStorage; 展开状态只在本次生效. */
  }
}

function latestThinkingLine(text) {
  const lines = String(text).split("\n").map((line) => line.trim());
  const last = lines.filter(Boolean).pop() || "";
  return last.length > 110 ? "…" + last.slice(-110) : last;
}

function refreshThinkingMeta(turn) {
  if (!turn || !turn.thinkingMeta) return;
  let seconds = turn.duration;
  if (seconds === null || seconds === undefined) {
    seconds = turn.startedAt ? (Date.now() - turn.startedAt) / 1000 : null;
  }
  const parts = [];
  if (seconds !== null && seconds !== undefined) parts.push(seconds.toFixed(1) + " 秒");
  if (turn.steps > 0) parts.push(turn.steps + " 步");
  if (turn.tools > 0) parts.push(turn.tools + " 工具");
  turn.thinkingMeta.textContent = parts.join(" · ");
}

function updateThinkingLine(turn) {
  const text = turn.thinkingText.textContent;
  turn.thinkingLine.textContent = latestThinkingLine(text) || "思考中…";
}

function createTurn(streaming = true, index = null) {
  const turnIndex = index === null ? chatEl.querySelectorAll(".turn").length : index;
  const box = document.createElement("section");
  box.className = "msg msg--agent turn";
  box.dataset.streaming = String(streaming);

  const head = document.createElement("div");
  head.className = "msg__head";
  const avatar = document.createElement("span");
  avatar.className = "msg__avatar";
  avatar.setAttribute("aria-hidden", "true");
  const name = document.createElement("span");
  name.className = "msg__name";
  name.textContent = "tao";
  const tag = document.createElement("span");
  tag.className = "msg__tag";
  tag.textContent = "agent";
  head.append(avatar, name, tag);

  const thinking = document.createElement("div");
  thinking.className = "thinking";
  thinking.dataset.open = String(thinkingIsOpen(turnIndex));
  thinking.dataset.state = streaming ? "running" : "done";
  thinking.hidden = true;

  const thinkingHead = document.createElement("button");
  thinkingHead.type = "button";
  thinkingHead.className = "thinking__head";
  thinkingHead.setAttribute("aria-expanded", thinking.dataset.open);
  const dot = document.createElement("span");
  dot.className = "thinking__dot";
  dot.setAttribute("aria-hidden", "true");
  const line = document.createElement("span");
  line.className = "thinking__line";
  line.textContent = "思考中…";
  const meta = document.createElement("span");
  meta.className = "thinking__meta";
  const chev = icon("chevron");
  thinkingHead.append(dot, line, meta, chev);

  const wrap = document.createElement("div");
  wrap.className = "thinking__wrap";
  const clip = document.createElement("div");
  clip.className = "thinking__clip";
  const thinkingText = document.createElement("pre");
  thinkingText.className = "thinking__body";
  clip.append(thinkingText);
  wrap.append(clip);
  thinking.append(thinkingHead, wrap);

  const body = document.createElement("div");
  body.className = "turn__body";

  const turn = {
    box,
    thinking,
    thinkingLine: line,
    thinkingMeta: meta,
    thinkingText,
    body,
    group: null,
    groups: [],
    text: null,
    stream: null,
    index: turnIndex,
    steps: 0,
    tools: 0,
    startedAt: streaming ? Date.now() : null,
    duration: null,
    timer: null,
    thinkingBreak: false,
  };

  thinkingHead.addEventListener("click", () => {
    const open = thinking.dataset.open === "true";
    thinking.dataset.open = String(!open);
    thinkingHead.setAttribute("aria-expanded", String(!open));
    saveThinkingOpen(turn, !open);
  });

  if (streaming) {
    turn.timer = window.setInterval(() => refreshThinkingMeta(turn), 500);
  }

  box.append(head, thinking, body);
  chatEl.appendChild(box);
  showWelcome(false);
  scrollToEnd();
  return turn;
}

function ensureTurn() {
  if (!current) current = createTurn(true);
  return current;
}

function newTextBlock(turn) {
  const text = document.createElement("div");
  text.className = "text";
  turn.body.appendChild(text);
  turn.text = text;
  turn.stream = null;
  turn.group = null; // 正文把工具组拆开, 与 DSH 的过程组规则一致
  return text;
}

// 平滑出字: 网络到的增量先进队列, 每帧按积压量放一批, 避免一阵一阵地跳.
function appendText(turn, delta) {
  if (!turn.text) newTextBlock(turn);
  if (!turn.stream) {
    turn.stream = {
      queue: "",
      frame: 0,
      splitter: markdown.createBlockSplitter(),
      throttle: markdown.createTailThrottle(),
      tailEl: null,
      tailCode: null,
    };
  }
  turn.stream.queue += delta;
  if (!turn.stream.frame) {
    turn.stream.frame = window.requestAnimationFrame(() => pumpStream(turn));
  }
}

function pumpStream(turn) {
  const stream = turn.stream;
  if (!stream) return;
  stream.frame = 0;
  if (stream.queue.length === 0) return;
  const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const take = reduced ? stream.queue.length : Math.max(1, Math.min(64, Math.ceil(stream.queue.length / 5)));
  const batch = stream.queue.slice(0, take);
  stream.queue = stream.queue.slice(take);
  applyStreamFrame(turn, stream, stream.splitter.push(batch));
  if (stream.queue.length > 0) {
    stream.frame = window.requestAnimationFrame(() => pumpStream(turn));
  }
}

// 一帧只处理这一帧新到的字符: 完成的块渲染一次就留下, 尾巴按类型分两条路.
function applyStreamFrame(turn, stream, frame) {
  for (const source of frame.blocks) {
    const block = document.createElement("div");
    block.className = "block";
    block.innerHTML = markdown.render(source);
    if (stream.tailEl) turn.text.insertBefore(block, stream.tailEl);
    else turn.text.appendChild(block);
  }
  if (frame.fence && frame.fence.offset === 0) {
    renderFenceTail(turn, stream, frame.fence);
    return;
  }
  stream.tailCode = null;
  if (!frame.tailChanged) return;
  if (frame.tail === "") {
    if (stream.tailEl) {
      stream.tailEl.remove();
      stream.tailEl = null;
    }
    return;
  }
  const started = performance.now();
  // 最后一批不会再调度新帧，即使在降频窗口内也要展示完整尾部。
  if (stream.queue.length && !stream.throttle.due(started)) return;
  ensureTailEl(turn, stream).innerHTML = markdown.render(frame.tail);
  stream.throttle.record(started, performance.now() - started);
}

// 没闭合的围栏只往后长, 已转义的新字符直接贴进 <code>, 不重渲染整块.
function renderFenceTail(turn, stream, fence) {
  if (!fence.reset && stream.tailCode) {
    stream.tailCode.insertAdjacentHTML("beforeend", fence.appended);
    return;
  }
  const element = ensureTailEl(turn, stream);
  const language = fence.info ? ' class="language-' + markdown.escapeHtml(fence.info) + '"' : "";
  element.innerHTML = "<pre><code" + language + "></code></pre>";
  stream.tailCode = element.querySelector("code");
  stream.tailCode.insertAdjacentHTML("beforeend", fence.appended);
}

function ensureTailEl(turn, stream) {
  if (!stream.tailEl) {
    stream.tailEl = document.createElement("div");
    stream.tailEl.className = "block stream-tail";
    turn.text.appendChild(stream.tailEl);
  }
  return stream.tailEl;
}

function finishStream(turn) {
  const stream = turn.stream;
  if (!stream) return;
  if (stream.frame) window.cancelAnimationFrame(stream.frame);
  if (stream.queue) {
    stream.splitter.push(stream.queue);
    stream.queue = "";
  }
  const done = stream.splitter.finish();
  if (turn.text && done.text.trim()) turn.text.innerHTML = done.html;
  turn.stream = null;
}

function appendDelta(data) {
  const turn = ensureTurn();
  if (data.thinking) {
    if (turn.thinking.hidden) turn.thinking.hidden = false;
    // 不同 step 的思考之间空一行, 不把整轮拼成一段.
    if (turn.thinkingBreak) {
      turn.thinkingText.textContent += "\n\n";
      turn.thinkingBreak = false;
    }
    turn.thinkingText.textContent += data.thinking;
    updateThinkingLine(turn);
    refreshThinkingMeta(turn);
  }
  if (data.delta) appendText(turn, data.delta);
  scrollToEnd();
}

function toolSummary(name, args) {
  const value = args && typeof args === "object" ? args : {};
  const first = (...keys) => {
    for (const key of keys) {
      const item = value[key];
      if (typeof item === "string" && item.trim()) return item.trim();
    }
    for (const item of Object.values(value)) {
      if (typeof item === "string" && item.trim()) return item.trim();
    }
    return "";
  };
  let text = "";
  if (name === "read" || name === "write" || name === "edit") {
    text = first("path", "file_path", "description");
  } else if (name === "bash") {
    text = first("command", "description");
  } else if (name === "dispatch_task") {
    text = [value.name, value.task].filter(Boolean).join(" · ");
  } else if (name === "grep" || name === "find") {
    text = first("pattern", "query", "url");
  } else {
    text = first("path", "query", "description", "command");
  }
  text = text.split("\n")[0].replace(/\s+/g, " ").trim();
  return text.length > 72 ? text.slice(0, 72) + "…" : text;
}

// 与 DSH 的中文工具标题同一套口径; 未登记的工具统一显示“工具调用”, 原始名留在悬停提示里.
const TOOL_DISPLAY_NAMES = {
  read: "读取",
  write: "写入",
  edit: "编辑",
  bash: "运行命令",
  ls: "查看目录",
  grep: "搜索文件内容",
  find: "查找文件",
  skill: "加载技能",
  dispatch_task: "分派任务",
  subagent: "创建子代理",
  send_message: "给子代理发消息",
  list_agents: "查看子代理",
  wait_agent: "等待子代理",
  team_task_add: "创建团队任务",
  team_task_claim: "领取团队任务",
  team_task_complete: "完成团队任务",
  team_task_release: "释放团队任务",
  team_task_reopen: "重开团队任务",
  team_task_reassign: "重新分配任务",
  team_task_list: "查看团队任务",
  schedule_create: "创建定时任务",
  schedule_list: "查看定时任务",
  schedule_view: "查看定时任务详情",
  schedule_edit: "编辑定时任务",
  im_history: "查看 IM 记录",
  im_read: "读取 IM 消息",
  im_send: "发送 IM 消息",
  im_reply: "回复 IM 消息",
  whale_memory_save: "记住",
  whale_memory_search: "回忆",
};

function toolDisplayName(name) {
  const raw = typeof name === "string" && name.trim() ? name.trim() : "tool";
  return TOOL_DISPLAY_NAMES[raw] || "工具调用";
}

function statusLabel(status) {
  if (status === "error") return "失败";
  if (status === "ok") return "";
  return "运行中";
}

function buildTool(data, status = "running") {
  const toolName = data.name || "tool";
  const isBash = toolName === "bash";
  const box = document.createElement("div");
  box.className = "tool";
  box.dataset.status = status;
  box.dataset.tool = toolName;
  box.dataset.open = "false";
  box.title = isBash ? "bash" : toolName;

  const head = document.createElement("button");
  head.type = "button";
  head.className = "tool__head";
  head.setAttribute("aria-expanded", "false");

  const dot = document.createElement("span");
  dot.className = "tool__dot";
  dot.setAttribute("aria-hidden", "true");
  const name = document.createElement("span");
  name.className = "tool__name";
  name.textContent = toolDisplayName(toolName);
  name.title = toolName;
  const summary = document.createElement("span");
  summary.className = "tool__summary";
  const args = data.args !== undefined ? data.args : data.arguments;
  summary.textContent = toolSummary(toolName, args);
  const state = document.createElement("span");
  state.className = "tool__state";
  state.textContent = statusLabel(status);
  const chev = icon("chevron");
  chev.classList.add("tool__chev");
  head.append(dot, name, summary, state, chev);

  const body = document.createElement("div");
  body.className = "tool__body";
  const inLabel = document.createElement("p");
  inLabel.className = "tool__label";
  inLabel.textContent = isBash ? "命令" : "输入";
  const inText = document.createElement("pre");
  inText.className = "tool__in";
  const command =
    isBash && args && typeof args === "object" && typeof args.command === "string"
      ? args.command
      : null;
  inText.textContent =
    command !== null
      ? command
      : typeof data.text === "string"
        ? data.text
        : argumentsText(args);
  const outLabel = document.createElement("p");
  outLabel.className = "tool__label";
  outLabel.textContent = "输出";
  const outText = document.createElement("pre");
  outText.className = "tool__out";
  outText.hidden = true;
  body.append(inLabel, inText, outLabel, outText);
  if (!inText.textContent) {
    inLabel.hidden = true;
    inText.hidden = true;
  }
  if (!summary.textContent) summary.hidden = true;

  head.addEventListener("click", () => {
    const open = box.dataset.open === "true";
    box.dataset.open = String(!open);
    head.setAttribute("aria-expanded", String(!open));
  });

  box.append(head, body);
  return { box, head, name, summary, state, inText, outText, outLabel };
}

function ensureToolGroup(turn) {
  if (turn.group && turn.group.box === turn.body.lastElementChild) return turn.group;
  const box = document.createElement("details");
  box.className = "tool-group";
  box.open = true;
  const head = document.createElement("summary");
  head.className = "tool-group__head";
  const count = document.createElement("span");
  count.className = "tool-group__count";
  head.append(icon("chevron"), count);
  const body = document.createElement("div");
  body.className = "tool-group__body";
  box.append(head, body);
  turn.body.appendChild(box);
  turn.group = { box, body, count, counts: new Map(), total: 0 };
  turn.groups.push(turn.group);
  return turn.group;
}

function addToolCount(group, name) {
  const label = toolDisplayName(name);
  group.total += 1;
  group.counts.set(label, (group.counts.get(label) || 0) + 1);
  const parts = [...group.counts.entries()]
    .sort((left, right) => right[1] - left[1] || left[0].localeCompare(right[0]))
    .map(([tool, count]) => `${tool} ${count}`)
    .join(" · ");
  group.count.textContent = `工具 ${group.total} 次 · ${parts}`;
}

function appendToolTo(turn, data, { status = "running", track = true } = {}) {
  const group = ensureToolGroup(turn);
  const entry = buildTool(data, status);
  group.body.appendChild(entry.box);
  addToolCount(group, data.name || "tool");
  if (track && data.id) toolLines.set(data.id, entry);
  return entry;
}

function appendTool(data) {
  const turn = ensureTurn();
  const entry = appendToolTo(turn, data);
  turn.tools += 1;
  refreshThinkingMeta(turn);
  showWelcome(false);
  scrollToEnd();
  return entry;
}

function settleTool(entry, failed, text) {
  entry.box.dataset.status = failed ? "error" : "ok";
  entry.box.title = failed ? "失败" : "完成";
  entry.state.textContent = failed ? "失败" : "";
  if (typeof text === "string" && text) {
    entry.outText.textContent = text;
    entry.outText.hidden = false;
    entry.outLabel.hidden = false;
  }
}

function finishTool(data) {
  const entry = data.id ? toolLines.get(data.id) : undefined;
  if (!entry) return;
  if (data.name) {
    entry.name.textContent = toolDisplayName(data.name);
    entry.name.title = data.name;
  }
  settleTool(entry, data.status === "error", data.text);
  if (data.id) toolLines.delete(data.id);
  scrollToEnd();
}

function finishTurn() {
  if (!current) return;
  finishStream(current);
  if (current.timer) {
    window.clearInterval(current.timer);
    current.timer = null;
  }
  if (current.startedAt) current.duration = (Date.now() - current.startedAt) / 1000;
  current.thinking.dataset.state = "done";
  refreshThinkingMeta(current);
  current.groups.forEach((group) => {
    group.box.open = false;
  });
  current.box.dataset.streaming = "false";
  if (!current.body.childElementCount && current.thinking.hidden) {
    current.box.remove();
  }
  current = null;
}

function argumentsText(value) {
  if (value === undefined || value === null) return "";
  if (typeof value === "string") return value;
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return "";
  }
}

function renderHistory(messages) {
  const pending = Array.from(chatEl.childNodes);
  chatEl.classList.add("is-history");
  chatEl.replaceChildren();
  const historyTools = new Map();
  const turns = [];
  let turn = null;
  let count = 0;

  const beginTurn = () => {
    turn = createTurn(false, turns.length);
    turns.push(turn);
    return turn;
  };

  const markTime = (target, row) => {
    if (!target || typeof row.timestamp !== "number") return;
    if (target.firstAt === undefined) target.firstAt = row.timestamp;
    target.lastAt = row.timestamp;
  };

  messages.forEach((row) => {
    if (!row || typeof row !== "object") return;
    if (row.role === "user") {
      if (typeof row.text === "string" && /^source=subagent name=lead\/[a-z0-9-]+ status=/.test(row.text)) {
        appendCommandOutput(row.text);
        return;
      }
      turn = null; // 下一条助手消息开新一轮
      appendUser(
        typeof row.text === "string" ? row.text : "",
        Array.isArray(row.images) ? row.images : [],
      );
      count += 1;
      return;
    }
    if (row.role === "assistant") {
      const text = typeof row.text === "string" ? row.text : "";
      const thinking = typeof row.thinking === "string" ? row.thinking : "";
      const calls = Array.isArray(row.tool_calls) ? row.tool_calls : [];
      if (!turn && (text || thinking || calls.length > 0)) beginTurn();
      if (!turn) return;
      markTime(turn, row);
      if (thinking) {
        turn.thinking.hidden = false;
        turn.thinkingText.textContent +=
          (turn.thinkingText.textContent ? "\n\n" : "") + thinking;
        updateThinkingLine(turn);
      }
      if (text) {
        const made = document.createElement("div");
        made.className = "text";
        made.innerHTML = markdown.render(text);
        turn.body.appendChild(made);
        turn.group = null;
      }
      turn.steps += 1;
      if (calls.length > 0) {
        calls.forEach((call) => {
          if (!call || typeof call.name !== "string") return;
          const entry = appendToolTo(
            turn,
            { id: call.id, name: call.name, args: call.arguments },
            { track: false },
          );
          if (call.id) historyTools.set(call.id, entry);
        });
        turn.tools += calls.length;
      }
      if (text || thinking || calls.length > 0) refreshThinkingMeta(turn);
      count += 1;
      return;
    }
    if (row.role === "tool") {
      const entry = row.tool_call_id ? historyTools.get(row.tool_call_id) : undefined;
      if (entry) {
        markTime(turn, row);
        settleTool(entry, row.is_error === true, typeof row.text === "string" ? row.text : "");
        historyTools.delete(row.tool_call_id);
      } else {
        if (!turn) beginTurn();
        markTime(turn, row);
        const made = appendToolTo(turn, { name: "tool" }, {
          status: row.is_error ? "error" : "ok",
          track: false,
        });
        made.outText.textContent = typeof row.text === "string" ? row.text : "";
        made.outText.hidden = false;
        made.outLabel.hidden = false;
        turn.tools += 1;
        refreshThinkingMeta(turn);
      }
      count += 1;
    }
  });

  historyTools.forEach((entry) => {
    if (entry.box.dataset.status === "running") {
      settleTool(entry, false, "");
      entry.box.title = "已调用";
    }
  });

  turns.forEach((made) => {
    if (typeof made.firstAt === "number" && typeof made.lastAt === "number" && made.lastAt >= made.firstAt) {
      made.duration = (made.lastAt - made.firstAt) / 1000;
    }
    made.thinking.dataset.state = "done";
    refreshThinkingMeta(made);
    made.groups.forEach((group) => {
      group.box.open = false;
    });
    made.box.dataset.streaming = "false";
  });

  pending.forEach((node) => chatEl.appendChild(node));
  if (count > 0) {
    showWelcome(false);
    scrollToEnd(true);
  }
  requestAnimationFrame(() => chatEl.classList.remove("is-history"));
}

async function loadHistory(path, seq) {
  const target = typeof path === "string" ? path : "";
  try {
    const url = target ? "/api/history?path=" + encodeURIComponent(target) : "/api/history";
    const response = await fetch(url);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "HTTP " + response.status);
    if (seq !== historySeq) return 0;
    const resolved = typeof data.path === "string" ? data.path : target;
    viewPath = resolved;
    currentPath = resolved;
    updateHeader(resolved);
    renderHistory(Array.isArray(data.messages) ? data.messages : []);
    if (data.draft) {
      appendDelta({ delta: data.draft.text, thinking: data.draft.thinking });
      setBusy(true);
    }
    const cutoff = data.last_event_id;
    return typeof cutoff === "number" && cutoff >= 0 ? cutoff : 0;
  } catch (error) {
    if (seq === historySeq && window.location.protocol !== "file:") {
      showToast("读取会话历史失败: " + error.message, true);
    }
    return 0;
  }
}

function onEvent(name, handler) {
  source.addEventListener(name, (event) => {
    let data = {};
    try {
      data = JSON.parse(event.data || "{}");
    } catch {
      data = {};
    }
    handler(data);
  });
}

async function postJson(path, payload) {
  const response = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  let data = {};
  try {
    data = await response.json();
  } catch {
    data = {};
  }
  if (!response.ok) {
    throw new Error(data.error || "HTTP " + response.status);
  }
  return data;
}

async function getJson(path) {
  const response = await fetch(path);
  let data = {};
  try {
    data = await response.json();
  } catch {
    data = {};
  }
  if (!response.ok) {
    throw new Error(data.error || "HTTP " + response.status);
  }
  return data;
}

/* ---------- 输入与命令 ---------- */

function autoGrow() {
  inputEl.style.height = "auto";
  inputEl.style.height = Math.min(inputEl.scrollHeight, 200) + "px";
}

/* 图片附件: 粘贴, 拖拽与文件选择三个入口都汇到 addImages. */

function readImageFile(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(reader.error || new Error("读取图片失败"));
    reader.readAsDataURL(file);
  });
}

function renderAttachments() {
  attachmentsEl.replaceChildren();
  attachmentsEl.hidden = attachments.length === 0;
  attachments.forEach((item, index) => {
    const wrap = document.createElement("div");
    wrap.className = "attachment";
    const pic = document.createElement("img");
    pic.src = imageDataUrl(item);
    pic.alt = item.name || "图片";
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "attachment__remove";
    remove.setAttribute("aria-label", "移除图片");
    remove.textContent = "×";
    remove.addEventListener("click", () => {
      attachments.splice(index, 1);
      renderAttachments();
      inputEl.focus();
    });
    wrap.append(pic, remove);
    attachmentsEl.append(wrap);
  });
}

function clearAttachments() {
  attachments = [];
  renderAttachments();
}

async function addImages(files) {
  const picked = Array.from(files || []);
  for (const file of picked) {
    if (!file || !IMAGE_MIMES.has(file.type)) {
      showToast("只支持 PNG、JPEG、GIF 或 WebP 图片", true);
      continue;
    }
    if (file.size > MAX_IMAGE_BYTES) {
      showToast("单张图片不能超过 5MB", true);
      continue;
    }
    if (attachments.length >= MAX_IMAGES) {
      showToast("一次最多 4 张图片", true);
      break;
    }
    let url = "";
    try {
      url = await readImageFile(file);
    } catch {
      showToast("读取图片失败", true);
      continue;
    }
    const comma = url.indexOf(",");
    if (comma < 0) {
      showToast("读取图片失败", true);
      continue;
    }
    attachments.push({
      data: url.slice(comma + 1),
      mime_type: file.type,
      name: file.name || "图片",
    });
  }
  renderAttachments();
}

async function loadCommands() {
  if (!commandsPromise) {
    commandsPromise = fetch("/api/commands")
      .then((response) => response.json())
      .then((data) => (Array.isArray(data.commands) ? data.commands : []))
      .catch(() => []);
  }
  return commandsPromise;
}

function typedName(entry) {
  if (entry.kind === "extension") return "/cmd " + entry.name;
  return entry.name;
}

function kindLabel(kind) {
  if (kind === "skill") return "技能";
  if (kind === "extension") return "扩展";
  return "内置";
}

function renderMenu(entries) {
  menuEntries = entries;
  menuIndex = 0;
  menuEl.replaceChildren();

  entries.forEach((entry, index) => {
    const row = document.createElement("div");
    row.className = "slash-row";
    row.id = "slash-option-" + index;
    row.setAttribute("role", "option");
    row.setAttribute("aria-selected", index === 0 ? "true" : "false");

    const name = document.createElement("span");
    name.className = "slash-name";
    name.textContent = typedName(entry);

    const kind = document.createElement("span");
    kind.className = "slash-kind";
    kind.textContent = kindLabel(entry.kind);

    const description = document.createElement("span");
    description.className = "slash-description";
    description.textContent = entry.description || "";

    row.append(name, kind, description);
    row.addEventListener("click", () => applyEntry(entry));
    menuEl.append(row);
  });

  menuEl.classList.remove("hidden");
  menuVisible = true;
  inputEl.setAttribute("aria-expanded", "true");
  slashButton.setAttribute("aria-expanded", "true");
  inputEl.setAttribute("aria-activedescendant", "slash-option-0");
}

async function updateMenu() {
  const value = inputEl.value;
  if (!value.startsWith("/") || value.includes("\n")) {
    hideMenu();
    return;
  }
  const token = value.trimStart();
  const entries = await loadCommands();
  if (inputEl.value.trimStart() !== token) return;
  const matches = entries.filter((entry) => typedName(entry).startsWith(token));
  if (matches.length === 0) {
    hideMenu();
    return;
  }
  renderMenu(matches);
}

async function showAllCommands() {
  const entries = await loadCommands();
  if (entries.length === 0) return;
  renderMenu(entries);
}

function moveMenu(delta) {
  if (!menuVisible || menuEntries.length === 0) return;
  menuIndex = (menuIndex + delta + menuEntries.length) % menuEntries.length;
  const rows = menuEl.querySelectorAll(".slash-row");
  rows.forEach((row, index) => {
    row.setAttribute("aria-selected", index === menuIndex ? "true" : "false");
  });
  const active = menuEl.querySelector('[aria-selected="true"]');
  if (active) active.scrollIntoView({ block: "nearest" });
  inputEl.setAttribute("aria-activedescendant", "slash-option-" + menuIndex);
}

function hideMenu() {
  menuVisible = false;
  menuIndex = 0;
  menuEntries = [];
  menuEl.classList.add("hidden");
  menuEl.replaceChildren();
  inputEl.setAttribute("aria-expanded", "false");
  inputEl.removeAttribute("aria-activedescendant");
  slashButton.setAttribute("aria-expanded", "false");
}

function applyEntry(entry) {
  inputEl.value = entry.kind === "extension" ? typedName(entry) + " " : typedName(entry);
  autoGrow();
  hideMenu();
  inputEl.focus();
  inputEl.setSelectionRange(inputEl.value.length, inputEl.value.length);
}

async function sendCurrent() {
  if (modeSaving) return;
  const text = inputEl.value.trim();
  const images = attachments.map(({ data, mime_type }) => ({ data, mime_type }));
  if (!text && images.length === 0) return;
  hideMenu();
  if (images.length === 0 && (text === "/settings" || text.startsWith("/settings "))) {
    inputEl.value = "";
    autoGrow();
    await openSettings();
    return;
  }

  if (busy) {
    if (images.length > 0) {
      showToast("图片要等这一轮结束后再发", true);
      inputEl.focus();
      return;
    }
    appendUser(text);
    inputEl.value = "";
    autoGrow();
    hideMenu();
    const commandLike =
      text === "/cmd" ||
      text.startsWith("/cmd ") ||
      text === "/help" ||
      text === "/commands" ||
      text === "/quit";
    try {
      if (commandLike) {
        const data = await postJson("/api/chat", { text });
        if (data.output) appendCommandOutput(data.output);
      } else {
        await postJson("/api/steer", { text });
      }
    } catch (error) {
      showToast(error.message, true);
    }
    inputEl.focus();
    return;
  }

  appendUser(text, images);
  inputEl.value = "";
  autoGrow();
  clearAttachments();
  setBusy(true);
  try {
    const payload = images.length > 0 ? { text, images } : { text };
    const data = await postJson("/api/chat", payload);
    if (data.output !== undefined) {
      if (data.output) appendCommandOutput(data.output);
      setBusy(false);
    }
  } catch (error) {
    showToast(error.message, true);
    setBusy(false);
  }
  inputEl.focus();
}

async function abortTurn() {
  try {
    await postJson("/api/abort", {});
    setStatus("busy", "正在中止");
  } catch (error) {
    showToast(error.message, true);
    setBusy(false);
  }
}

/* ---------- 设置 ---------- */

function updateModelChip(data) {
  const provider = typeof data.provider === "string" ? data.provider : "";
  const model = typeof data.model === "string" ? data.model : "";
  const thinking = typeof data.thinking === "string" ? data.thinking : "";
  modelName.textContent = model || "未配置";
  const full = [provider, model].filter(Boolean).join(" / ");
  settingsButton.title = full
    ? `${full}${thinking ? " · 思考 " + thinking : ""} · 点开设置`
    : "模型与思考设置";
  if (thinking) {
    modelThinking.hidden = false;
    modelThinking.textContent = "思考 " + thinking;
  } else {
    modelThinking.hidden = true;
    modelThinking.textContent = "";
  }
}

async function loadSettingsSummary() {
  try {
    const seq = historySeq;
    const data = await postJson("/api/settings", {});
    if (seq !== historySeq) return;
    updateModelChip(data);
    syncMode(data);
  } catch {
    modelName.textContent = "未连接";
  }
}

function normalizeProviders(catalog) {
  const raw = catalog && Array.isArray(catalog.providers) ? catalog.providers : [];
  const providers = [];
  for (const item of raw) {
    if (!item || typeof item.id !== "string") continue;
    const models = Array.isArray(item.models) ? item.models : [];
    providers.push({
      id: item.id,
      models: models
        .filter((model) => model && typeof model.id === "string")
        .map((model) => ({
          id: model.id,
          name: typeof model.name === "string" ? model.name : null,
          context_window: Number.isFinite(model.context_window) ? model.context_window : 128000,
          max_output: Number.isFinite(model.max_output) ? model.max_output : 16384,
          input: Array.isArray(model.input)
            ? model.input.filter((value) => value === "text" || value === "image")
            : ["text"],
          reasoning: model.reasoning === true,
        })),
    });
  }
  return providers;
}

// 焦点留在按钮上。方向键只移动高亮，确认后才触发联动。
function createPicker(button) {
  const panel = button.closest("dialog");
  const caption = document.createElement("span");
  button.append(caption, icon("chevron"));
  const list = document.createElement("div");
  list.id = button.id + "-options";
  list.className = "picker-list";
  list.setAttribute("role", "listbox");
  list.setAttribute("aria-label", button.labels[0].textContent);
  list.hidden = true;
  button.setAttribute("aria-controls", list.id);
  button.after(list);
  let active = 0;

  function close() {
    list.hidden = true;
    button.setAttribute("aria-expanded", "false");
    button.removeAttribute("aria-activedescendant");
  }

  function highlight(index) {
    list.children[active]?.classList.remove("is-active");
    active = Math.max(0, Math.min(index, list.children.length - 1));
    const row = list.children[active];
    row.classList.add("is-active");
    button.setAttribute("aria-activedescendant", row.id);
    row.scrollIntoView({ block: "nearest" });
  }

  function open() {
    button.focus({ preventScroll: true });
    const rect = button.getBoundingClientRect();
    const below = window.innerHeight - rect.bottom;
    const above = below < 240 && rect.top > below;
    Object.assign(list.style, {
      width: rect.width + "px",
      left: rect.left + "px",
      top: above ? "auto" : rect.bottom + 5 + "px",
      bottom: above ? window.innerHeight - rect.top + 5 + "px" : "auto",
      maxHeight: Math.min(240, (above ? rect.top : below) - 14) + "px",
    });
    list.hidden = false;
    button.setAttribute("aria-expanded", "true");
    highlight(Array.from(list.children).findIndex((row) => row.dataset.value === button.value));
  }

  function selectRow(row) {
    button.value = row.dataset.value;
    caption.textContent = row.textContent;
    for (const item of list.children) item.setAttribute("aria-selected", String(item === row));
  }

  function commit(row) {
    close();
    button.focus({ preventScroll: true });
    if (row.dataset.value === button.value) return;
    selectRow(row);
    button.dispatchEvent(new Event("change", { bubbles: true }));
  }

  button.addEventListener("click", () => list.hidden ? open() : close());
  button.addEventListener("keydown", (event) => {
    const key = event.key;
    if (key === "Escape" && list.hidden) return;
    if (!["Enter", " ", "Escape", "ArrowUp", "ArrowDown", "Home", "End"].includes(key)) return;
    event.preventDefault();
    event.stopPropagation();
    if (key === "Escape") return close();
    if (key === "Enter" || key === " ") return list.hidden ? open() : commit(list.children[active]);
    const wasClosed = list.hidden;
    if (wasClosed) open();
    if (key === "Home") highlight(0);
    else if (key === "End") highlight(list.children.length - 1);
    else if (!wasClosed) highlight(active + (key === "ArrowDown" ? 1 : -1));
  });
  list.addEventListener("mousedown", (event) => event.preventDefault());
  list.addEventListener("click", (event) => {
    const row = event.target.closest('[role="option"]');
    if (row) commit(row);
  });
  button.addEventListener("blur", close);
  panel.addEventListener("close", close);
  panel.addEventListener("scroll", close);
  window.addEventListener("resize", close);

  return (options, value) => {
    close();
    if (value && !options.some((item) => item.value === value)) {
      options = [...options, { value, label: value }];
    }
    list.replaceChildren(...options.map((item, index) => {
      const row = document.createElement("div");
      row.id = list.id + "-" + index;
      row.setAttribute("role", "option");
      row.dataset.value = item.value;
      row.append(item.label, icon("check"));
      return row;
    }));
    button.disabled = !options.length;
    if (button.disabled) {
      button.value = "";
      caption.textContent = "暂无选项";
      return;
    }
    selectRow(list.children[options.findIndex((item) => item.value === value)] || list.firstChild);
  };
}

const fillProviders = createPicker(providerEl);
const fillModels = createPicker(modelEl);
const fillThinking = createPicker(thinkingEl);
const fillFormats = createPicker(byId("sse-format"));
const fillModelProviders = createPicker(modelsProviderEl);

function modelOptionLabel(model) {
  const name = typeof model.name === "string" ? model.name.trim() : "";
  return name && name !== model.id ? `${name} (${model.id})` : model.id;
}

function renderSettingsSelections(providerValue, modelValue) {
  const providerOptions = settingsProviders.map((provider) => ({
    value: provider.id,
    label: provider.id,
  }));
  fillProviders(providerOptions, providerValue);
  const provider = settingsProviders.find((item) => item.id === providerEl.value);
  const modelOptions = provider
    ? provider.models.map((model) => ({ value: model.id, label: modelOptionLabel(model) }))
    : [];
  fillModels(modelOptions, modelValue);
}

async function openSettings() {
  settingsError.textContent = "";
  try {
    const data = await postJson("/api/settings", {});
    let catalog = { providers: [] };
    try {
      catalog = await getJson("/api/models");
    } catch {
      /* 模型配置读不到时仍允许看当前值; 下拉里保留当前 provider/model. */
    }
    settingsProviders = normalizeProviders(catalog);
    const provider = typeof data.provider === "string" ? data.provider : "";
    const model = typeof data.model === "string" ? data.model : "";
    renderSettingsSelections(provider, model);
    fillFormats(data.formats.map((value) => ({ value, label: value })), data.format);
    fillThinking(
      ["", "off", "low", "medium", "high"].map((value) => ({ value, label: value || "未指定" })),
      data.thinking || "",
    );
    updateModelChip(data);
    if (!settingsPanel.open) settingsPanel.showModal();
    providerEl.focus();
  } catch (error) {
    showToast(error.message, true);
  }
}

async function saveSettings() {
  settingsError.textContent = "";
  settingsSave.disabled = true;
  settingsSave.textContent = "保存中…";
  const payload = { provider: providerEl.value.trim(), model: modelEl.value.trim() };
  payload.format = byId("sse-format").value;
  if (thinkingEl.value) payload.thinking = thinkingEl.value;
  try {
    const data = await postJson("/api/settings", payload);
    updateModelChip(data);
    settingsPanel.close();
    showToast(
      "设置已更新：" +
        data.provider +
        " / " +
        data.model +
        (data.thinking ? "，思考 " + data.thinking : ""),
    );
  } catch (error) {
    settingsError.textContent = error.message;
  } finally {
    settingsSave.disabled = false;
    settingsSave.textContent = "保存";
  }
}

/* ---------- 模型配置 ---------- */

function formatTokens(value) {
  if (!Number.isFinite(value)) return "";
  if (value >= 1_000_000 && value % 1_000_000 === 0) return value / 1_000_000 + "M";
  if (value >= 1_000 && value % 1_000 === 0) return value / 1_000 + "K";
  return String(value);
}

function parseTokens(text) {
  const cleaned = String(text || "")
    .trim()
    .replace(/,/g, "")
    .replace(/\s+/g, "");
  const match = /^(\d+(?:\.\d+)?)([kKmM])?$/.exec(cleaned);
  if (!match) return null;
  const suffix = (match[2] || "").toLowerCase();
  const factor = suffix === "m" ? 1_000_000 : suffix === "k" ? 1_000 : 1;
  const value = Math.round(Number(match[1]) * factor);
  return Number.isFinite(value) && value > 0 ? value : null;
}

function cloneModelsProviders(providers, current) {
  return providers.map((provider) => ({
    id: provider.id,
    models: provider.models.map((model) => ({
      id: model.id,
      name: model.name || "",
      context_window: model.context_window,
      max_output: model.max_output,
      input: [...model.input],
      reasoning: !!model.reasoning,
      collapsed: false,
      context_text: null,
      max_text: null,
      locked: current.provider === provider.id && current.model === model.id,
    })),
  }));
}

function textInput(className, value, label) {
  const input = document.createElement("input");
  input.type = "text";
  input.className = className;
  input.value = value || "";
  input.autocomplete = "off";
  input.spellcheck = false;
  input.setAttribute("aria-label", label);
  return input;
}

function modelField(labelText, input) {
  const wrap = document.createElement("label");
  wrap.className = "model-card__field";
  const text = document.createElement("span");
  text.textContent = labelText;
  wrap.append(text, input);
  return wrap;
}

function modelCheckBox(value, label, checked) {
  const wrap = document.createElement("label");
  wrap.className = "model-card__check";
  const input = document.createElement("input");
  input.type = "checkbox";
  input.dataset.input = value;
  input.checked = checked;
  const text = document.createElement("span");
  text.textContent = label;
  wrap.append(input, text);
  return { label: wrap, input };
}

function modelCard(model, index) {
  const card = document.createElement("div");
  card.className = "model-card" + (model.collapsed ? " is-collapsed" : "");
  card.dataset.index = String(index);

  const head = document.createElement("div");
  head.className = "model-card__head";
  const idInput = textInput("model-card__id", model.id, "模型 ID");
  idInput.placeholder = "模型 ID";
  idInput.disabled = model.locked;
  if (model.locked) idInput.title = "当前模型不能改名，请先在运行设置里切换模型";
  idInput.addEventListener("input", () => {
    model.id = idInput.value;
  });
  const nameInput = textInput("model-card__name", model.name, "显示名称");
  nameInput.placeholder = "显示名称（可选）";
  nameInput.addEventListener("input", () => {
    model.name = nameInput.value;
  });

  const toggle = document.createElement("button");
  toggle.type = "button";
  toggle.className = "icon-btn model-card__toggle";
  toggle.title = model.collapsed ? "展开" : "收起";
  toggle.setAttribute("aria-label", toggle.title);
  toggle.setAttribute("aria-expanded", String(!model.collapsed));
  toggle.append(icon("chevron"));
  toggle.addEventListener("click", () => {
    model.collapsed = !model.collapsed;
    card.classList.toggle("is-collapsed", model.collapsed);
    toggle.title = model.collapsed ? "展开" : "收起";
    toggle.setAttribute("aria-label", toggle.title);
    toggle.setAttribute("aria-expanded", String(!model.collapsed));
  });

  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "icon-btn model-card__remove";
  remove.title = model.locked ? "当前模型不能删除，请先切换模型" : "删除模型";
  remove.setAttribute("aria-label", remove.title);
  remove.disabled = model.locked;
  remove.append(icon("trash"));
  remove.addEventListener("click", () => {
    const provider = modelsDraft.find((item) => item.id === modelsProvider);
    if (!provider) return;
    provider.models.splice(index, 1);
    renderModelsPanel();
  });
  head.append(idInput, nameInput, toggle, remove);

  const body = document.createElement("div");
  body.className = "model-card__body";

  const row = document.createElement("div");
  row.className = "model-card__row";
  const contextInput = textInput(
    "model-card__context",
    model.context_text ?? formatTokens(model.context_window),
    "上下文窗口",
  );
  contextInput.placeholder = "例如 1M";
  contextInput.addEventListener("input", () => {
    model.context_text = contextInput.value;
  });
  const maxInput = textInput(
    "model-card__max",
    model.max_text ?? formatTokens(model.max_output),
    "最大输出 token 数",
  );
  maxInput.placeholder = "例如 8192";
  maxInput.addEventListener("input", () => {
    model.max_text = maxInput.value;
  });
  row.append(
    modelField("上下文窗口", contextInput),
    modelField("最大输出 token 数", maxInput),
  );

  const inputsField = document.createElement("div");
  inputsField.className = "model-card__field";
  const legend = document.createElement("span");
  legend.className = "model-card__legend";
  legend.textContent = "输入类型";
  const checks = document.createElement("div");
  checks.className = "model-card__checks";
  const textCheck = modelCheckBox("text", "文本", model.input.includes("text"));
  const imageCheck = modelCheckBox("image", "图片", model.input.includes("image"));
  const syncInputs = () => {
    const selected = [];
    if (textCheck.input.checked) selected.push("text");
    if (imageCheck.input.checked) selected.push("image");
    model.input = selected;
  };
  textCheck.input.addEventListener("change", syncInputs);
  imageCheck.input.addEventListener("change", syncInputs);
  checks.append(textCheck.label, imageCheck.label);
  inputsField.append(legend, checks);

  const reasoning = document.createElement("div");
  reasoning.className = "model-card__reasoning";
  const reasoningLabel = document.createElement("span");
  reasoningLabel.className = "model-card__reasoning-label";
  const reasoningText = document.createElement("span");
  reasoningText.textContent = "推理等级";
  const help = document.createElement("span");
  help.className = "model-card__help";
  help.textContent = "?";
  help.title = "开启后该模型支持思考档位；关闭时 thinking 不向供应商发送档位参数。";
  help.setAttribute("aria-label", help.title);
  reasoningLabel.append(reasoningText, help);

  const switchLabel = document.createElement("label");
  switchLabel.className = "switch";
  switchLabel.title = "启用思考档位";
  const reasonInput = document.createElement("input");
  reasonInput.type = "checkbox";
  reasonInput.className = "model-card__reason";
  reasonInput.checked = model.reasoning;
  reasonInput.setAttribute("aria-label", "推理等级");
  reasonInput.addEventListener("change", () => {
    model.reasoning = reasonInput.checked;
  });
  const track = document.createElement("span");
  track.className = "switch__track";
  switchLabel.append(reasonInput, track);
  reasoning.append(reasoningLabel, switchLabel);

  body.append(row, inputsField, reasoning);
  card.append(head, body);
  return card;
}

function renderModelsPanel() {
  if (!modelsDraft.some((provider) => provider.id === modelsProvider)) {
    modelsProvider = modelsDraft[0] ? modelsDraft[0].id : "";
  }
  const providerOptions = modelsDraft.map((provider) => ({
    value: provider.id,
    label: provider.id,
  }));
  fillModelProviders(providerOptions, modelsProvider);
  modelsProvider = modelsProviderEl.value;
  modelsFileEl.textContent = modelsPath ? "保存位置：" + modelsPath : "";
  modelsListEl.replaceChildren();

  const provider = modelsDraft.find((item) => item.id === modelsProvider);
  if (!provider || provider.models.length === 0) {
    const empty = document.createElement("p");
    empty.className = "models-empty";
    empty.textContent = provider
      ? "这个供应商还没有模型，点「添加模型」。"
      : "还没有可配置的模型。";
    modelsListEl.append(empty);
    return;
  }
  provider.models.forEach((model, index) => {
    modelsListEl.append(modelCard(model, index));
  });
}

async function openModelsPanel() {
  modelsError.textContent = "";
  try {
    const catalog = await getJson("/api/models");
    modelsPath = typeof catalog.models_file === "string" ? catalog.models_file : "";
    const current =
      catalog.current && typeof catalog.current === "object" ? catalog.current : {};
    modelsCurrent = {
      provider: typeof current.provider === "string" ? current.provider : "",
      model: typeof current.model === "string" ? current.model : "",
    };
    modelsDraft = cloneModelsProviders(normalizeProviders(catalog), modelsCurrent);
    modelsProvider = modelsCurrent.provider;
    if (!modelsDraft.some((provider) => provider.id === modelsProvider)) {
      modelsProvider = modelsDraft[0] ? modelsDraft[0].id : "";
    }
    renderModelsPanel();
    if (!modelsPanel.open) modelsPanel.showModal();
    modelsProviderEl.focus();
  } catch (error) {
    showToast(error.message, true);
  }
}

function addModelDraft() {
  const provider = modelsDraft.find((item) => item.id === modelsProvider);
  if (!provider) return;
  provider.models.push({
    id: "",
    name: "",
    context_window: 128000,
    max_output: 16384,
    input: ["text"],
    reasoning: false,
    collapsed: false,
    context_text: null,
    max_text: null,
    locked: false,
  });
  renderModelsPanel();
  const inputs = modelsListEl.querySelectorAll(".model-card .model-card__id");
  const last = inputs[inputs.length - 1];
  if (last) last.focus();
}

async function saveModels() {
  modelsError.textContent = "";
  const providers = [];
  for (const provider of modelsDraft) {
    const models = [];
    const seen = new Set();
    for (const model of provider.models) {
      const id = String(model.id || "").trim();
      if (!id) {
        modelsError.textContent = "模型 ID 不能为空";
        return;
      }
      if (seen.has(id)) {
        modelsError.textContent = `provider ${provider.id} 的模型 ID ${id} 重复`;
        return;
      }
      seen.add(id);
      const contextText =
        model.context_text == null ? formatTokens(model.context_window) : model.context_text;
      const maxText =
        model.max_text == null ? formatTokens(model.max_output) : model.max_text;
      const context = parseTokens(contextText);
      const maxOutput = parseTokens(maxText);
      if (context == null) {
        modelsError.textContent = `${id} 的上下文窗口必须是正整数，可写 1M 或 1000000`;
        return;
      }
      if (maxOutput == null) {
        modelsError.textContent = `${id} 的最大输出 token 数必须是正整数`;
        return;
      }
      if (model.input.length === 0) {
        modelsError.textContent = `${id} 至少选择一种输入类型`;
        return;
      }
      models.push({
        id,
        name: String(model.name || "").trim() || null,
        context_window: context,
        max_output: maxOutput,
        input: model.input,
        reasoning: !!model.reasoning,
      });
    }
    providers.push({ id: provider.id, models });
  }

  modelsSave.disabled = true;
  modelsSave.textContent = "保存中…";
  try {
    await postJson("/api/models", { providers });
    modelsPanel.close();
    showToast("模型配置已保存");
  } catch (error) {
    modelsError.textContent = error.message;
  } finally {
    modelsSave.disabled = false;
    modelsSave.textContent = "保存";
  }
}

/* ---------- 会话概览 ---------- */

const ACTIVITY_STATUS = {
  running: ["运行中", "live", "running"],
  idle: ["空闲", "none", "idle"],
  completed: ["已完成", "ok", "completed"],
  failed: ["失败", "error", "failed"],
  aborted: ["已中止", "none", "aborted"],
};

const SCHEDULE_STATUS = {
  active: ["生效中", "live", "active"],
  paused: ["已暂停", "none", "paused"],
  ended: ["已结束", "none", "completed"],
};

const TASK_STATUS = {
  pending: ["待开始", "none", "pending"],
  in_progress: ["进行中", "live", "in_progress"],
  completed: ["已完成", "ok", "completed"],
};

const ACTIVITY_TAB_NAMES = ["subagents", "schedule", "tasks"];

function activityText(value, fallback = "") {
  return typeof value === "string" ? value : fallback;
}

function activityNumber(value) {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function readActivityTab() {
  try {
    const stored = window.localStorage.getItem(ACTIVITY_TAB_KEY);
    return ACTIVITY_TAB_NAMES.includes(stored) ? stored : "subagents";
  } catch {
    return "subagents";
  }
}

function saveActivityTab(name) {
  try {
    window.localStorage.setItem(ACTIVITY_TAB_KEY, name);
  } catch {
    /* 隐私模式没有 localStorage; 标签页选择只在本次生效. */
  }
}

function activityBasename(value) {
  const parts = activityText(value)
    .split(/[\\/]/)
    .filter(Boolean);
  return parts.length ? parts[parts.length - 1] : "";
}

function activityClock(iso) {
  if (typeof iso !== "string" || !iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return (
    String(date.getHours()).padStart(2, "0") +
    ":" +
    String(date.getMinutes()).padStart(2, "0")
  );
}

function activityDateTime(iso) {
  if (typeof iso !== "string" || !iso) return "时间未知";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "时间未知";
  const now = new Date();
  const year =
    date.getFullYear() === now.getFullYear() ? "" : date.getFullYear() + "-";
  return (
    year +
    String(date.getMonth() + 1).padStart(2, "0") +
    "-" +
    String(date.getDate()).padStart(2, "0") +
    " " +
    String(date.getHours()).padStart(2, "0") +
    ":" +
    String(date.getMinutes()).padStart(2, "0")
  );
}

function activityDuration(seconds) {
  const value = activityNumber(seconds);
  if (value === null || value <= 0) return "";
  if (value % 86400 === 0) return value / 86400 + " 天";
  if (value % 3600 === 0) return value / 3600 + " 小时";
  if (value % 60 === 0) return value / 60 + " 分钟";
  if (value >= 3600) return (value / 3600).toFixed(1) + " 小时";
  if (value >= 60) return (value / 60).toFixed(1) + " 分钟";
  return value + " 秒";
}

function timingSummary(timing) {
  if (!timing || typeof timing !== "object") return "未设置时间";
  if (timing.kind === "after") {
    return "延迟 " + activityDuration(timing.after_seconds);
  }
  if (timing.kind === "at") return "指定时间";
  if (timing.kind === "every") {
    return "每 " + activityDuration(timing.every_seconds);
  }
  if (timing.kind === "cron") {
    return "Cron " + activityText(timing.expression);
  }
  return activityText(timing.kind, "未知规则");
}

function scheduleTargetLabel(target, currentSessionId = "") {
  if (!target || typeof target !== "object") return "默认目标";
  if (target.kind === "session") {
    if (target.session_path) {
      return "投递到 " + (activityBasename(target.session_path) || "已有会话");
    }
    const id = activityText(target.session_id);
    if (id) {
      if (currentSessionId && id === currentSessionId) return "投递到当前会话";
      return "投递到会话 " + id.slice(0, 8);
    }
    return "投递到已有会话";
  }
  if (target.kind === "new_once") return "首次新建会话";
  if (target.kind === "new") return "每次新建会话";
  return "默认目标";
}

function normalizeActivity(raw) {
  const source = raw && typeof raw === "object" ? raw : {};
  const workspace =
    source.workspace && typeof source.workspace === "object" ? source.workspace : {};
  const rows = (value) =>
    Array.isArray(value) ? value.filter((row) => row && typeof row === "object") : [];
  return {
    workspace: {
      name: activityText(workspace.name, "工作区"),
      path: activityText(workspace.path, ""),
    },
    profile: activityText(source.profile, ""),
    session_id: activityText(source.session_id, ""),
    running: source.running === true,
    subagents: rows(source.subagents),
    schedule: rows(source.schedule),
    tasks: rows(source.tasks),
    updated_at: activityText(source.updated_at, ""),
  };
}

function stateMark(kind) {
  const mark = document.createElement("span");
  mark.className = "state-mark";
  mark.dataset.state = kind;
  mark.setAttribute("aria-hidden", "true");
  if (kind === "completed") mark.append(icon("check"));
  else if (kind === "failed") mark.append(icon("alert"));
  else if (kind === "running" || kind === "in_progress") {
    const spinner = document.createElement("span");
    spinner.className = "state-mark__spinner";
    mark.append(spinner);
  } else if (kind === "paused" || kind === "aborted") {
    const bar = document.createElement("span");
    bar.className = "state-mark__bar";
    mark.append(bar);
  } else {
    const ring = document.createElement("span");
    ring.className = "state-mark__ring";
    mark.append(ring);
  }
  return mark;
}

function activityRow({ mark, title, tag, tone, lines }) {
  const row = document.createElement("div");
  row.className = "panel-row";
  row.append(stateMark(mark));
  const main = document.createElement("div");
  main.className = "panel-row__main";
  const top = document.createElement("div");
  top.className = "panel-row__top";
  const name = document.createElement("span");
  name.className = "panel-row__title";
  name.textContent = title;
  top.append(name);
  if (tag) {
    const pill = document.createElement("span");
    pill.className = "panel-row__tag";
    if (tone && tone !== "none") pill.dataset.tone = tone;
    pill.textContent = tag;
    top.append(pill);
  }
  main.append(top);
  lines.forEach((line) => {
    if (!line || !line.text) return;
    const element = document.createElement("p");
    element.className = line.className;
    element.textContent = line.text;
    if (line.title) element.title = line.title;
    main.append(element);
  });
  row.append(main);
  return row;
}

function activityEmpty(iconName, titleText, bodyText) {
  const wrap = document.createElement("div");
  wrap.className = "activity-empty";
  wrap.append(icon(iconName));
  const title = document.createElement("p");
  title.className = "activity-empty__title";
  title.textContent = titleText;
  const body = document.createElement("p");
  body.className = "activity-empty__body";
  body.textContent = bodyText;
  wrap.append(title, body);
  return wrap;
}

function renderActivityPlaceholder(paneName, iconName, titleText, bodyText) {
  activityPanes[paneName].replaceChildren(activityEmpty(iconName, titleText, bodyText));
}

function renderSubagents(data) {
  const pane = activityPanes.subagents;
  pane.replaceChildren();
  if (!data.subagents.length) {
    pane.append(
      activityEmpty(
        "users",
        "还没有子代理",
        "让 agent 派生子代理后，这里会显示它们的任务、状态与会话。",
      ),
    );
    return;
  }
  const list = document.createElement("div");
  list.className = "panel-list";
  data.subagents.forEach((item) => {
    const status = activityText(item.status, "idle");
    const meta = ACTIVITY_STATUS[status] || [status || "未知", "none", "idle"];
    const description = activityText(item.description);
    const preset = activityText(item.preset);
    const metaParts = [];
    if (preset) metaParts.push("预设 " + preset);
    if (item.queued) metaParts.unshift("排队 " + item.queued + " 项");
    if (item.forked_from) metaParts.unshift("分支自 " + item.forked_from);
    const row = activityRow({
      mark: meta[2],
      title: activityText(item.name, "未命名子代理"),
      tag: meta[0],
      tone: meta[1],
      lines: [
        { className: "panel-row__sub", text: description, title: description },
        { className: "panel-row__meta", text: metaParts.join(" · ") },
      ],
    });
    const view = document.createElement("button");
    view.type = "button";
    view.className = "child-view";
    view.textContent = "查看会话";
    view.addEventListener("click", () => showChild(item.name));
    row.querySelector(".panel-row__main").append(view);
    list.append(row);
  });
  pane.append(list);
}

function renderSchedule(data) {
  const pane = activityPanes.schedule;
  pane.replaceChildren();
  if (!data.schedule.length) {
    pane.append(
      activityEmpty(
        "clock",
        "还没有定时任务",
        "对 agent 说一件事和时间，例如「每天 9 点检查部署」，任务会出现在这里。",
      ),
    );
    return;
  }
  const note = document.createElement("p");
  note.className = "schedule-note";
  note.textContent = "定时任务属于整个工作区，切换会话仍可查看。";
  pane.append(note);
  const buildRow = (task) => {
    const status = activityText(task.status, "ended");
    const meta = SCHEDULE_STATUS[status] || [status || "未知", "none", "completed"];
    const prompt = activityText(task.prompt);
    const last =
      task.last_delivery && typeof task.last_delivery === "object"
        ? task.last_delivery
        : null;
    const nextText =
      status === "active"
        ? "下次 " + activityDateTime(task.scheduled_at)
        : status === "paused"
          ? "暂停于 " + activityDateTime(task.scheduled_at)
          : "结束于 " + activityDateTime(task.scheduled_at);
    const timingText = timingSummary(task.timing);
    const delivery = last
      ? scheduleTargetLabel(task.target, data.session_id) +
        " · 最近投递 " +
        activityDateTime(last.delivered_at)
      : scheduleTargetLabel(task.target, data.session_id) + " · 尚未投递";
    return activityRow({
      mark: status === "paused" ? "paused" : status === "ended" ? "completed" : "active",
      title: activityText(task.title, "未命名任务"),
      tag: meta[0],
      tone: meta[1],
      lines: [
        { className: "panel-row__sub", text: prompt, title: prompt },
        {
          className: "panel-row__meta",
          text: timingText + " · " + nextText,
          title: timingText + " · " + nextText,
        },
        { className: "panel-row__meta", text: delivery, title: delivery },
      ],
    });
  };
  const appendGroup = (label, rows) => {
    if (!rows.length) return;
    const heading = document.createElement("p");
    heading.className = "schedule-group";
    heading.textContent = `${label} · ${rows.length}`;
    const list = document.createElement("div");
    list.className = "panel-list";
    rows.forEach((task) => list.append(buildRow(task)));
    pane.append(heading, list);
  };
  const current = data.schedule.filter((task) => task.targets_current === true);
  const shared = data.schedule.filter((task) => task.targets_current !== true);
  appendGroup("当前会话", current);
  appendGroup("工作区共享", shared);
}

function renderTasks(data) {
  const pane = activityPanes.tasks;
  pane.replaceChildren();
  if (!data.tasks.length) {
    pane.append(
      activityEmpty(
        "tree",
        "还没有任务",
        "团队任务板里的任务会按依赖关系显示在这里；让 agent 建任务后就能看到。",
      ),
    );
    return;
  }
  const tasks = data.tasks;
  const completedCount = tasks.filter((task) => task.status === "completed").length;
  const bar = document.createElement("div");
  bar.className = "task-tree-bar";
  const note = document.createElement("span");
  note.className = "task-tree-bar__note";
  note.textContent = `已完成 ${completedCount} / ${tasks.length}`;
  const closeTree = document.createElement("button");
  closeTree.type = "button";
  closeTree.className = "task-tree-bar__close";
  closeTree.textContent = "完成任务树";
  closeTree.disabled = data.running;
  closeTree.title = data.running
    ? "等这一轮结束再完成"
    : completedCount === tasks.length
      ? "整棵树已全部完成，关闭并保留删除记录"
      : `整棵树一起关闭（还有 ${tasks.length - completedCount} 个未完成）`;
  closeTree.addEventListener("click", () => closeTasks());
  bar.append(note, closeTree);
  pane.append(bar);
  const byId = new Map();
  tasks.forEach((task) => {
    const id = activityText(task.id);
    if (id) byId.set(id, task);
  });
  const children = new Map();
  const roots = [];
  tasks.forEach((task) => {
    const id = activityText(task.id);
    const deps = Array.isArray(task.deps)
      ? task.deps.filter((dep) => typeof dep === "string")
      : [];
    const parentId = deps.find((dep) => dep !== id && byId.has(dep));
    if (parentId) {
      if (!children.has(parentId)) children.set(parentId, []);
      children.get(parentId).push(task);
    } else {
      roots.push(task);
    }
  });
  const placed = new Set();
  const buildNode = (task) => {
    const id = activityText(task.id);
    if (id && placed.has(id)) return null;
    if (id) placed.add(id);
    const node = document.createElement("li");
    node.className = "task-node";
    const status = activityText(task.status, "pending");
    const meta = TASK_STATUS[status] || [status || "未知", "none", "pending"];
    const deps = Array.isArray(task.deps)
      ? task.deps.filter((dep) => typeof dep === "string" && dep !== id)
      : [];
    const parentId = deps.find((dep) => byId.has(dep));
    const extraDeps = deps.filter((dep) => dep !== parentId);
    const owner = activityText(task.owner);
    const bits = ["#" + (id || "?"), owner ? "负责人 " + owner : "未领取"];
    if (extraDeps.length) bits.push("还依赖 " + extraDeps.join("、"));
    const description = activityText(task.description);
    const lines = [];
    if (description) {
      lines.push({ className: "panel-row__sub", text: description, title: description });
    }
    lines.push({ className: "panel-row__meta", text: bits.join(" · ") });
    const subject = activityText(task.subject, "未命名任务");
    node.append(
      activityRow({
        mark: meta[2],
        title: subject,
        tag: meta[0],
        tone: meta[1],
        lines,
      }),
    );
    const kids = id ? children.get(id) || [] : [];
    if (kids.length) {
      const ul = document.createElement("ul");
      ul.className = "task-tree";
      kids.forEach((child) => {
        const childNode = buildNode(child);
        if (childNode) ul.append(childNode);
      });
      if (ul.childElementCount) node.append(ul);
    }
    return node;
  };
  const tree = document.createElement("ul");
  tree.className = "task-tree";
  roots.forEach((task) => {
    const node = buildNode(task);
    if (node) tree.append(node);
  });
  tasks.forEach((task) => {
    const id = activityText(task.id);
    if (id && placed.has(id)) return;
    const node = buildNode(task);
    if (node) tree.append(node);
  });
  pane.append(tree);
}

function updateActivityTriggers() {
  const data = activityData;
  const live = data
    ? data.running ||
      data.subagents.some((item) => item.status === "running") ||
      data.schedule.some((item) => item.status === "active") ||
      data.tasks.some((item) => item.status === "in_progress")
    : false;
  activityDot.hidden = !live;
  const title = data
    ? "会话概览：" +
      data.subagents.length +
      " 个子代理，" +
      data.schedule.length +
      " 个定时任务，" +
      data.tasks.length +
      " 个任务"
    : "会话概览：子代理、定时任务与任务树";
  activityButton.title = title;
  activityButton.setAttribute("aria-label", title);
  activityButton.setAttribute("aria-expanded", activityPanel.open ? "true" : "false");
}

function renderActivity() {
  const data = activityData;
  const fingerprint = data
    ? JSON.stringify([
        data.workspace,
        data.profile,
        data.running,
        data.subagents,
        data.schedule,
        data.tasks,
      ])
    : activityError
      ? "error:" + activityError
      : "loading";
  if (fingerprint !== activityRendered) {
    activityRendered = fingerprint;
    const body = activityPanel.querySelector(".activity__body");
    const scrollTop = body ? body.scrollTop : 0;
    if (data) {
      activityWorkspace.textContent = data.workspace.name;
      activityWorkspacePath.textContent = data.workspace.path;
      activityWorkspacePath.title = data.workspace.path;
      activityProfile.hidden = !data.profile;
      activityProfile.textContent = data.profile;
      activityCounts.subagents.textContent = String(data.subagents.length);
      activityCounts.schedule.textContent = String(data.schedule.length);
      activityCounts.tasks.textContent = String(data.tasks.length);
      renderSubagents(data);
      renderSchedule(data);
      renderTasks(data);
    } else {
      const title = activityError ? "读取失败" : "正在读取…";
      const bodyText = activityError || "子代理、定时任务与任务树会出现在这里。";
      renderActivityPlaceholder("subagents", "users", title, bodyText);
      renderActivityPlaceholder("schedule", "clock", title, bodyText);
      renderActivityPlaceholder("tasks", "tree", title, bodyText);
      activityCounts.subagents.textContent = "0";
      activityCounts.schedule.textContent = "0";
      activityCounts.tasks.textContent = "0";
    }
    if (body) body.scrollTop = scrollTop;
  }
  activityUpdated.dataset.state = activityError ? "error" : "ok";
  activityUpdated.textContent = activityError
    ? data
      ? "读取失败，自动重试中"
      : "读取失败，将自动重试"
    : data && data.updated_at
      ? "更新于 " + activityClock(data.updated_at)
      : data
        ? "已更新"
        : "正在读取…";
  updateActivityTriggers();
}

async function refreshActivity() {
  if (activityBusy) return;
  activityBusy = true;
  activityRefresh.disabled = true;
  try {
    const raw = await getJson("/api/overview");
    activityData = normalizeActivity(raw);
    const count = activityData.subagents.length;
    modeTeam.querySelector("span").textContent = count ? "子代理 " + count : "子代理";
    activityError = "";
  } catch (error) {
    activityError =
      error && typeof error.message === "string" ? error.message : "读取失败";
  } finally {
    activityBusy = false;
    activityRefresh.disabled = false;
  }
  if (activityPanel.open) renderActivity();
  else updateActivityTriggers();
}

async function closeTasks() {
  if (activityTaskClosing) return;
  activityTaskClosing = true;
  try {
    const data = await postJson("/api/tasks/close", {});
    const closed = Array.isArray(data.closed) ? data.closed.length : 0;
    activityData = normalizeActivity(data);
    activityError = "";
    renderActivity();
    if (closed > 0) {
      showToast("任务树已关闭");
    }
  } catch (error) {
    showToast(error.message, true);
  } finally {
    activityTaskClosing = false;
  }
}

function scheduleActivityRefresh(delay = 250) {
  if (activityRefreshTimer) window.clearTimeout(activityRefreshTimer);
  activityRefreshTimer = window.setTimeout(() => {
    activityRefreshTimer = null;
    refreshActivity();
  }, delay);
}

function activityTabButton(name) {
  return (
    activityTabs.find((tab) => tab.dataset.activityTab === name) || activityTabs[0]
  );
}

function selectActivityTab(name) {
  const chosen = ACTIVITY_TAB_NAMES.includes(name) ? name : "subagents";
  activityTab = chosen;
  saveActivityTab(chosen);
  activityTabs.forEach((tab) => {
    const selected = tab.dataset.activityTab === chosen;
    tab.setAttribute("aria-selected", selected ? "true" : "false");
    tab.tabIndex = selected ? 0 : -1;
  });
  Object.keys(activityPanes).forEach((key) => {
    activityPanes[key].hidden = key !== chosen;
  });
}

function startActivityPoll() {
  if (activityPoll) return;
  activityPoll = window.setInterval(() => {
    if (!document.hidden && activityPanel.open) refreshActivity();
  }, 1500);
}

function stopActivityPoll() {
  if (!activityPoll) return;
  window.clearInterval(activityPoll);
  activityPoll = null;
}

function openActivity() {
  if (activityPanel.open) return;
  if (mobileQuery.matches) closeDrawer(false);
  selectActivityTab(activityTab);
  renderActivity();
  activityPanel.show();
  activityButton.setAttribute("aria-expanded", "true");
  activityTabButton(activityTab).focus({ preventScroll: true });
  refreshActivity();
  startActivityPoll();
}

function closeActivity() {
  if (activityPanel.open) activityPanel.close();
}

/* ---------- 接线 ---------- */

function connectEvents(since) {
  source = new EventSource("/api/events?since=" + since + "&format=tao%2Fv1");
  source.onopen = () => {
    connected = true;
    setStatus(busy ? "busy" : "idle", busy ? "运行中" : "已连接");
  };
  source.onerror = () => {
    connected = false;
    setStatus("offline", "重连中");
  };
  bindEvents();
}

function bindEvents() {
  onEvent("agent_start", () => {
    finishTurn();
    current = createTurn(true);
    setBusy(true);
    // 首条用户消息已经落盘; 拉一次会话列表, 让自动标题出现在侧栏与顶栏.
    loadSessions();
  });
  onEvent("message_start", (data) => {
    if (data.role === "assistant") {
      ensureTurn();
      current.text = null; // 下一条助手消息的正文单独成块
      current.thinkingBreak = current.thinkingText.textContent.length > 0;
      current.steps += 1;
      refreshThinkingMeta(current);
    }
  });
  onEvent("message_update", appendDelta);
  onEvent("message_end", (data) => {
    if (data.role === "assistant" && current) {
      finishStream(current);
      current.text = null;
      refreshThinkingMeta(current);
    }
  });
  onEvent("tool_start", appendTool);
  onEvent("tool_update", (data) => {
    const entry = data.id ? toolLines.get(data.id) : undefined;
    if (entry && data.text) {
      entry.outText.textContent = data.text;
      entry.outText.hidden = false;
      entry.outLabel.hidden = false;
    }
  });
  onEvent("tool_end", finishTool);
  onEvent("agent_end", () => {
    finishTurn();
    setBusy(false);
    if (!modeAvailable) loadSettingsSummary();
  });
  onEvent("run_error", (data) => {
    finishTurn();
    showToast(data.message || "运行失败", true);
    setBusy(false);
  });
  onEvent("session_changed", (data) => {
    const next = typeof data.path === "string" ? data.path : "";
    if (next && next !== viewPath) {
      showSession(next);
    } else {
      currentPath = next || currentPath;
      updateHeader(currentPath);
    }
    commandsPromise = null;
    closeDrawer(false);
    loadSessions();
  });
  ["agent_start", "tool_end", "agent_end", "run_error", "session_changed"].forEach(
    (name) => {
      onEvent(name, () => scheduleActivityRefresh());
    },
  );
}

inputEl.addEventListener("input", () => {
  autoGrow();
  updateMenu();
});
inputEl.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    hideMenu();
    return;
  }
  if (menuVisible && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
    event.preventDefault();
    moveMenu(event.key === "ArrowDown" ? 1 : -1);
    return;
  }
  if (menuVisible && event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    const entry = menuEntries[menuIndex];
    if (entry) applyEntry(entry);
    return;
  }
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    sendCurrent();
  }
});

sendEl.addEventListener("click", () => {
  if (busy) {
    abortTurn();
  } else {
    sendCurrent();
  }
});
slashButton.addEventListener("click", async () => {
  if (menuVisible) {
    hideMenu();
  } else {
    await showAllCommands();
  }
  inputEl.focus();
});
attachButton.addEventListener("click", () => {
  imageInput.click();
});
imageInput.addEventListener("change", () => {
  addImages(imageInput.files);
  imageInput.value = "";
});
inputEl.addEventListener("paste", (event) => {
  const data = event.clipboardData;
  const files = Array.from((data && data.files) || []).filter(
    (file) => file && file.type.startsWith("image/"),
  );
  if (files.length === 0) return;
  event.preventDefault();
  addImages(files);
});
composerEl.addEventListener("dragover", (event) => {
  const types = event.dataTransfer && event.dataTransfer.types;
  if (!types || !Array.from(types).includes("Files")) return;
  event.preventDefault();
  composerEl.classList.add("is-dragging");
});
composerEl.addEventListener("dragleave", (event) => {
  if (event.relatedTarget && composerEl.contains(event.relatedTarget)) return;
  composerEl.classList.remove("is-dragging");
});
composerEl.addEventListener("drop", (event) => {
  composerEl.classList.remove("is-dragging");
  const files = Array.from((event.dataTransfer && event.dataTransfer.files) || []);
  if (files.length === 0) return;
  event.preventDefault();
  addImages(files);
});
sessionNew.addEventListener("click", createSession);
sessionSearch.addEventListener("input", renderSessions);
sessionSearch.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    event.stopPropagation();
    sessionSearch.value = "";
    renderSessions();
    sessionSearch.blur();
  }
});
sidebarToggle.addEventListener("click", toggleSidebar);
sidebarCollapse.addEventListener("click", () => {
  if (mobileQuery.matches) return;
  const wasCollapsed = collapsed;
  toggleSidebar();
  if (!wasCollapsed) sidebarToggle.focus({ preventScroll: true });
});
sidebarClose.addEventListener("click", () => closeDrawer());
scrim.addEventListener("click", () => closeDrawer());
themeToggle.addEventListener("click", toggleTheme);
activityButton.addEventListener("click", () => {
  if (activityPanel.open) activityPanel.close();
  else openActivity();
});
activityClose.addEventListener("click", () => activityPanel.close());
activityRefresh.addEventListener("click", () => refreshActivity());
activityPanel.addEventListener("close", () => {
  activityButton.setAttribute("aria-expanded", "false");
  stopActivityPoll();
  const active = document.activeElement;
  if (!active || active === document.body || activityPanel.contains(active)) {
    activityButton.focus({ preventScroll: true });
  }
});
activityTabs.forEach((tab) => {
  tab.addEventListener("click", () => selectActivityTab(tab.dataset.activityTab));
  tab.addEventListener("keydown", (event) => {
    const index = activityTabs.indexOf(tab);
    let next = -1;
    if (event.key === "ArrowRight") next = (index + 1) % activityTabs.length;
    else if (event.key === "ArrowLeft") {
      next = (index - 1 + activityTabs.length) % activityTabs.length;
    } else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = activityTabs.length - 1;
    if (next < 0) return;
    event.preventDefault();
    selectActivityTab(activityTabs[next].dataset.activityTab);
    activityTabs[next].focus({ preventScroll: true });
  });
});
document.addEventListener(
  "pointerdown",
  (event) => {
    if (!activityPanel.open || childDialog.open) return;
    const target = event.target;
    if (!(target instanceof Node)) return;
    if (activityPanel.contains(target) || activityButton.contains(target)) return;
    activityPanel.close();
  },
  true,
);
settingsButton.addEventListener("click", openSettings);
settingsClose.addEventListener("click", () => settingsPanel.close());
settingsCancel.addEventListener("click", () => settingsPanel.close());
settingsSave.addEventListener("click", saveSettings);
providerEl.addEventListener("change", () => {
  renderSettingsSelections(providerEl.value, "");
});
settingsPanel.addEventListener("close", () => {
  settingsError.textContent = "";
});
settingsPanel.addEventListener("click", (event) => {
  if (event.target !== settingsPanel) return;
  const rect = settingsPanel.getBoundingClientRect();
  const inside =
    event.clientX >= rect.left &&
    event.clientX <= rect.right &&
    event.clientY >= rect.top &&
    event.clientY <= rect.bottom;
  if (!inside) settingsPanel.close();
});
modelsButton.addEventListener("click", openModelsPanel);
modelsProviderEl.addEventListener("change", () => {
  modelsProvider = modelsProviderEl.value;
  renderModelsPanel();
});
modelsAdd.addEventListener("click", addModelDraft);
modelsClose.addEventListener("click", () => modelsPanel.close());
modelsCancel.addEventListener("click", () => modelsPanel.close());
modelsSave.addEventListener("click", saveModels);
modelsPanel.addEventListener("close", () => {
  modelsError.textContent = "";
});
modelsPanel.addEventListener("click", (event) => {
  if (event.target !== modelsPanel) return;
  const rect = modelsPanel.getBoundingClientRect();
  const inside =
    event.clientX >= rect.left &&
    event.clientX <= rect.right &&
    event.clientY >= rect.top &&
    event.clientY <= rect.bottom;
  if (!inside) modelsPanel.close();
});
lightboxClose.addEventListener("click", () => lightboxEl.close());
lightboxEl.addEventListener("click", (event) => {
  if (event.target === lightboxEl) lightboxEl.close();
});
lightboxEl.addEventListener("close", () => {
  lightboxImg.src = "";
});

document.addEventListener("keydown", (event) => {
  if (childDialog.open) return;
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
    if (settingsPanel.open || modelsPanel.open) return;
    event.preventDefault();
    if (activityPanel.open) activityPanel.close();
    if (mobileQuery.matches && !shell.classList.contains("is-open")) openDrawer();
    sessionSearch.focus();
    sessionSearch.select();
    return;
  }
  if (event.key === "Escape") {
    if (menuVisible) hideMenu();
    if (activityPanel.open) activityPanel.close();
    if (settingsPanel.open) settingsPanel.close();
    if (modelsPanel.open) modelsPanel.close();
    if (mobileQuery.matches && shell.classList.contains("is-open")) closeDrawer();
  }
});

document.querySelectorAll(".prompt").forEach((button) => {
  button.addEventListener("click", () => {
    inputEl.value = button.dataset.prompt || "";
    autoGrow();
    inputEl.focus();
    inputEl.setSelectionRange(inputEl.value.length, inputEl.value.length);
  });
});

window.addEventListener("beforeunload", () => {
  if (source) source.close();
});

async function start() {
  applyCollapse();
  syncSidebarUi();
  autoGrow();
  activityTab = readActivityTab();
  selectActivityTab(activityTab);
  const seq = ++historySeq;
  loadSettingsSummary();
  const cutoff = await loadHistory("", seq);
  initialised = true;
  connectEvents(cutoff);
  loadSessions();
  refreshActivity();
  window.setInterval(() => {
    if (connected && !document.hidden && !activityPanel.open) refreshActivity();
  }, 12000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) refreshActivity();
  });
}

initTheme();
start();
