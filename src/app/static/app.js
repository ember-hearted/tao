/*
 * tao web front-end. No build step, no dependencies.
 *
 * 左侧会话栏列出本机会话文件，右侧渲染一条 SSE 流：文本增量进助手消息，
 * thinking 按输出顺序进入过程组，工具事件变成紧凑的状态行。会话列表、搜索、
 * 桌面折叠与移动抽屉都在这一层；设置走原生 dialog。斜杠菜单只来自
 * /api/commands，工具不会出现。
 */
"use strict";

const SVG_NS = "http://www.w3.org/2000/svg";
const STORE_KEY = "tao.sidebar";
const THEME_KEY = "tao.theme";
const ACTIVITY_TAB_KEY = "tao.activity.tab";
const ACTIVITY_PIN_KEY = "tao.activity.pinned";
const PR_URL = /^https:\/\/github\.com\/[\w-]+\/[\w.-]+\/pull\/([1-9]\d*)$/;
const isMac = /Mac|iPhone|iPad|iPod/.test(navigator.platform || navigator.userAgent || "");

const byId = (id) => document.getElementById(id);
const markdown = window.LearnMarkdown;
const normalizeCotText =
  window.TaoCot && typeof window.TaoCot.normalizeCotText === "function"
    ? window.TaoCot.normalizeCotText
    : (text) => String(text ?? "");

const shell = byId("shell");
const sidebar = byId("sidebar");
const mainEl = byId("main");
const sidebarToggle = byId("sidebar-toggle");
const sidebarClose = byId("sidebar-close");
const sidebarCollapse = byId("sidebar-collapse");
const scrim = byId("scrim");

const chatEl = byId("chat");
const toastsEl = byId("toasts");
const tipEl = byId("tip");
const threadScroll = byId("thread-scroll");
const scrollBottom = byId("scroll-bottom");
const HISTORY_PAGE_SIZE = 40;
let historyHasMore = false;
let historyCursor = null;
let historyLoadingMore = false;
let historyLoadPromise = null;
let historyNav = null;
let historyTarget = "";
// 刚发出的用户气泡; user_entry 事件回来时把会话条目 id 标在它上面.
let liveEntryBox = null;
// 评审台放进输入框的草稿; 原文未改时发给服务端一个按钮标签做显示.
let draftDisplay = null;

const inputEl = byId("input");
const sendEl = byId("send");
const composerEl = document.querySelector(".composer");
const attachmentsEl = byId("attachments");
const attachButton = byId("attach-button");
const attachmentInput = byId("attachment-input");
const composerHint = byId("composer-hint");
const idleComposerHint = composerHint.textContent;
const slashButton = byId("slash-button");
const menuEl = byId("slash-menu");

const sessionList = byId("session-list");
const sessionsEmpty = byId("sessions-empty");
const sessionCount = byId("session-count");
const sessionSearch = byId("session-search");
const sessionNew = byId("session-new");
const sessionCurrent = byId("session-current");

const settingsPanel = byId("settings-panel");
const lightboxEl = byId("image-lightbox");
const lightboxImg = byId("lightbox-image");
const lightboxClose = byId("lightbox-close");
const settingsButton = byId("settings-button");
const modelMenu = byId("model-menu");
const modelMenuProviders = byId("model-menu-providers");
const modelMenuSearch = byId("model-menu-search");
const modelMenuModels = byId("model-menu-models");
const modelMenuThinking = byId("model-menu-thinking");
const modelMenuError = byId("model-menu-error");
const settingsClose = byId("settings-close");
const settingsCancel = byId("settings-cancel");
const settingsSave = byId("settings-save");
const settingsError = byId("settings-error");
const settingsTitle = byId("settings-title");
const settingsBody = document.querySelector("#settings-panel .settings__body");
const settingsTabs = Array.from(document.querySelectorAll("[data-settings-tab]"));
const settingsPanes = {
  general: byId("settings-pane-general"),
  models: byId("settings-pane-models"),
  files: byId("settings-pane-files"),
};
const modelsButton = byId("models-settings-button");
const modelsAddProvider = byId("models-add-provider");
const providersListEl = byId("providers-list");
const thinkingEl = byId("thinking");
const providerEl = byId("provider");
const modelEl = byId("model");
const modelName = byId("model-name");
const modelThinking = byId("model-thinking");
const themeToggle = byId("theme-toggle");
const themeToggleTop = byId("theme-toggle-top");
const themeMeta = document.querySelector('meta[name="theme-color"]');
const lightScheme = window.matchMedia("(prefers-color-scheme: light)");

const activityButton = byId("activity-button");
const leadSchedule = byId("lead-schedule");
const activityDot = byId("activity-dot");
const activityPanel = byId("activity-panel");
const activityPin = byId("activity-pin");
const activityClose = byId("activity-close");
const activityWorkspace = byId("activity-workspace");
const activityWorkspacePath = byId("activity-workspace-path");
const activityProfile = byId("activity-profile");
const activityTabs = Array.from(document.querySelectorAll("[data-activity-tab]"));
const activityPanes = {
  subagents: byId("activity-pane-subagents"),
  schedule: byId("activity-pane-schedule"),
  tasks: byId("activity-pane-tasks"),
  timeline: byId("activity-pane-timeline"),
};
const activityCounts = {
  subagents: byId("activity-count-subagents"),
  schedule: byId("activity-count-schedule"),
  tasks: byId("activity-count-tasks"),
  timeline: byId("activity-count-timeline"),
};
const activityUpdated = byId("activity-updated");
const activityRefresh = byId("activity-refresh");

const mobileQuery = window.matchMedia("(max-width: 900px)");

let busy = false;
let compacting = false;
let compactionPending = false;
let connected = false;
let current = null;
let follow = true;
let lastScrollTop = 0;
let currentPath = "";
let viewPath = "";
let fileSession = null;
let historySeq = 0;
let initialised = false;
let sessions = [];
let archivedSessions = [];
let viewingArchive = false;
let archiveRequest = 0;
let collapsed = readCollapsed();
let otherSessionsOpen = false;
let commandsPromise = null;
let menuVisible = false;
let menuTarget = null;
let filePick = null;
let menuIndex = 0;
let menuEntries = [];
let source = null;
let streamCursor = 0;
let lastFrameAt = 0;
let streamWatchdog = null;
let settingsProviders = [];
let settingsTab = "general";
let modelsDraft = [];
let modelsLoaded = false;
let modelsDirty = false;
let modelsExpandedKey = null;
let protocolPicker = null;
let modelsRemovedProviders = [];
let modelsDraftSeq = 0;
let modelsCurrent = { provider: "", model: "" };
let modelMenuSeq = 0;
let modelMenuSaving = false;
let modelMenuState = { provider: "", model: "", thinking: "", groups: [] };
let modelMenuActiveProvider = "";
let modelMenuQuery = "";
// 草稿附件按选择顺序保存，发送时按 kind 拆成 images 与 files。
let attachments = [];
let readingAttachments = false;
let activityData = null;
let subagentStates = "";
let activityError = "";
let activityTab = "subagents";
let activityPinned = readActivityPinned();
let activityBusy = null;
let activityRendered = "";
let activityPoll = null;
let activityRefreshTimer = null;
let taskCooldownTimer = null;
let activityTaskClosing = false;

const toolLines = new Map();

// 与 read 工具的 MAX_IMAGE_BYTES 对齐; 超限在这里拦下, 不把大图发给后端.
const MAX_IMAGE_BYTES = 5 * 1024 * 1024;
const MAX_IMAGES = 4;
const IMAGE_MIMES = new Set(["image/png", "image/jpeg", "image/gif", "image/webp"]);
const MAX_FILE_BYTES = 10 * 1024 * 1024;
const MAX_FILES = 8;
const MAX_REQUEST_BYTES = 32 * 1024 * 1024;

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

function setConnection(state) {
  settingsButton.dataset.state = state;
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
  for (const button of [themeToggle, themeToggleTop]) {
    button.setAttribute("aria-label", label);
    button.dataset.tip = label;
  }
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

const modeSwitches = [
  {
    field: "pr", group: "mode",
    tip: "在主分支上获取、合并 PR，并管理对应的 Worktree 和会话归档",
    unavailable: "PR 模式需要在主分支且非只读会话中使用",
  },
  { field: "brief", group: "prompt", unavailable: "当前代理不支持人话模式" },
  { field: "align", group: "prompt", unavailable: "当前代理不支持智能对齐" },
].map((mode) => {
  const button = byId(mode.field + "-mode");
  return { ...mode, button, tip: mode.tip || button.dataset.tip, saving: false, available: false };
});
const childDialog = byId("child-dialog");
let modeDrag = null;

function syncMode(data) {
  for (const mode of modeSwitches) {
    const { button, field } = mode;
    mode.available = data[field + "_available"] === true;
    button.disabled = mode.saving || !mode.available;
    button.setAttribute("aria-checked", String(data[field] === true));
    button.dataset.tip = mode.available ? mode.tip : mode.unavailable;
  }
  syncQuickActions(data.quick_actions);
}

async function changeMode(mode, enabled) {
  const { button, field } = mode;
  if (button.disabled || enabled === (button.getAttribute("aria-checked") === "true")) return;
  const seq = historySeq;
  mode.saving = true;
  button.disabled = true;
  try {
    const data = await postJson("/api/settings", { [field]: enabled });
    if (seq === historySeq) syncMode(data);
  } catch (error) {
    showToast(error.message, true);
  } finally {
    mode.saving = false;
    button.disabled = !mode.available;
    if (!button.disabled && document.activeElement === document.body) {
      button.focus({ preventScroll: true });
    }
  }
}

function bindSwitchGesture(button, commit) {
  button.addEventListener("pointerdown", (event) => {
    if (!event.isPrimary || event.button !== 0 || button.disabled) return;
    button.setPointerCapture(event.pointerId);
    modeDrag = { button, x: event.clientX, start: button.ariaChecked === "true" ? 12 : 0 };
  });
  button.addEventListener("pointermove", (event) => {
    if (!modeDrag || modeDrag.button !== button || !event.isPrimary) return;
    const x = Math.min(12, Math.max(0, modeDrag.start + event.clientX - modeDrag.x));
    button.style.setProperty("--knob", x + "px");
  });
  button.addEventListener("pointercancel", () => {
    modeDrag = null;
    button.style.removeProperty("--knob");
  });
  button.addEventListener("click", (event) => {
    const dx =
      modeDrag && modeDrag.button === button && event.detail ? event.clientX - modeDrag.x : 0;
    modeDrag = null;
    button.style.removeProperty("--knob");
    commit(Math.abs(dx) >= 6 ? dx > 0 : button.ariaChecked !== "true");
  });
  button.addEventListener("keydown", (event) => {
    if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
    event.preventDefault();
    commit(event.key === "ArrowRight");
  });
}

for (const mode of modeSwitches) {
  bindSwitchGesture(mode.button, (enabled) => changeMode(mode, enabled));
}

const modeRail = document.querySelector(".mode-rail");
const modeRailSep = byId("mode-rail-sep");
const modeMoreWrap = byId("mode-more-wrap");
const modeMore = byId("mode-more");
const modeMoreMenu = byId("mode-more-menu");
const mobileRailQuery = window.matchMedia("(max-width: 640px)");
let modeMoreOpen = false;
const branchLabel = byId("git-branch");
const worktreeSwitch = byId("worktree-mode");
const worktreeNote = byId("worktree-note");
let worktreeSession = null;
let creatingWorktree = false;
let gitVersion = 0;

function selectWorktree(enabled) {
  worktreeSwitch.setAttribute("aria-checked", String(enabled));
  worktreeNote.hidden = !enabled;
}

bindSwitchGesture(worktreeSwitch, selectWorktree);

function renderGit(git) {
  const branch = git?.branch || "";
  branchLabel.hidden = !branch;
  branchLabel.querySelector("bdi").textContent = branch;
  branchLabel.dataset.tip = `${git?.worktree ? "Worktree" : "Git"} · ${branch} · ${git?.cwd || ""}`;
  const session = branch && git.can_create ? git.session : null;
  if (session === worktreeSession) return;
  worktreeSession = session;
  selectWorktree(false);
  worktreeSwitch.hidden = !session;
  layoutModeRail();
}

function setCreatingWorktree(pending) {
  creatingWorktree = pending;
  worktreeSwitch.disabled = sendEl.disabled = pending;
  worktreeNote.textContent = pending ? "正在创建 Worktree…" : worktreeSwitch.dataset.tip;
}

function setModeMoreOpen(open) {
  modeMoreOpen = open;
  modeMoreMenu.hidden = !open;
  modeMore.setAttribute("aria-expanded", String(open));
  modeMore.dataset.tip = open ? "收起快捷模式" : "更多快捷模式";
}

function railItems() {
  return [
    ...modeSwitches,
    ...[...quickButtons.values()].map((entry) => ({ button: entry.button, group: "prompt" })),
  ];
}

function layoutModeRail() {
  const mobile = mobileRailQuery.matches;
  const leader = byId("main").classList.contains("is-leader");
  const limit = leader || worktreeSwitch.hidden ? (mobile ? 3 : 5) : (mobile ? 1 : 4);
  const items = railItems().filter(item => !leader || item.group !== "mode");
  const shown = items.slice(0, limit);
  for (const [index, item] of items.entries()) {
    if (index < limit) modeRail.insertBefore(item.button, modeMoreWrap);
    else modeMoreMenu.append(item.button);
  }
  const firstPrompt = shown.find((item) => item.group === "prompt");
  if (firstPrompt) modeRail.insertBefore(modeRailSep, firstPrompt.button);
  modeRailSep.hidden = !firstPrompt || !shown.some(item => item.group === "mode");
  const overflow = items.length > limit;
  modeMoreWrap.hidden = !overflow;
  if (!overflow) setModeMoreOpen(false);
}

modeMore.addEventListener("click", () => {
  setModeMoreOpen(!modeMoreOpen);
});

modeMoreMenu.addEventListener("click", (event) => {
  if (event.target instanceof Element && event.target.closest("button")) setModeMoreOpen(false);
});

document.addEventListener("pointerdown", (event) => {
  if (!modeMoreOpen) return;
  const target = event.target instanceof Node ? event.target : null;
  if (target && modeMoreWrap.contains(target)) return;
  setModeMoreOpen(false);
});

document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || !modeMoreOpen) return;
  event.preventDefault();
  setModeMoreOpen(false);
  modeMore.focus({ preventScroll: true });
});

mobileRailQuery.addEventListener("change", layoutModeRail);

let quickSaving = false;
let quickSignature = "";
const quickButtons = new Map();

function normalizeQuickActions(raw) {
  if (!Array.isArray(raw)) return [];
  const actions = [];
  for (const item of raw) {
    if (!item || typeof item.id !== "string" || typeof item.label !== "string") continue;
    if (item.kind !== "button" && item.kind !== "switch") continue;
    actions.push({
      id: item.id,
      label: item.label,
      description: [
        typeof item.description === "string" ? item.description : "",
        item.at_loop_end === true ? "只在主代理生成最终答复时生效" : "",
        item.clear_prompt_on_disable === false ? "开启一次后，关掉开关仍保留提示词" : "",
      ].filter(Boolean).join(" · "),
      icon: typeof item.icon === "string" ? item.icon : "",
      kind: item.kind,
      active: item.active === true,
    });
  }
  return actions;
}

function quickActionsSignature(actions) {
  return actions
    .map((action) =>
      [action.id, action.kind, action.label, action.description, action.icon].join("\u0000"),
    )
    .join("\u0001");
}

function syncQuickActionDisabled() {
  const blocked = quickSaving;
  for (const { button } of quickButtons.values()) {
    button.disabled = blocked;
  }
}

function createQuickButton(action) {
  const button = document.createElement("button");
  button.type = "button";
  button.id = "quick-action-" + action.id;
  button.dataset.quickId = action.id;
  button.dataset.quickKind = action.kind;
  button.setAttribute("aria-label", action.label);
  if (action.description) button.dataset.tip = action.description;
  if (action.kind === "switch") {
    button.className = "mode-switch";
    button.setAttribute("role", "switch");
    button.setAttribute("aria-checked", String(action.active));
    const track = document.createElement("span");
    track.className = "mode-switch__track";
    track.setAttribute("aria-hidden", "true");
    button.append(track);
  } else {
    button.className = "quick-action";
    button.addEventListener("click", () => {
      runQuickAction(action.id, null);
    });
  }
  if (action.icon) {
    const glyph = document.createElement("span");
    glyph.className = "quick-action__icon";
    glyph.setAttribute("aria-hidden", "true");
    glyph.textContent = action.icon;
    button.append(glyph);
  }
  const label = document.createElement("span");
  label.className = "quick-action__label";
  label.textContent = action.label;
  button.append(label);
  if (action.kind === "switch") {
    bindSwitchGesture(button, (enabled) => runQuickAction(action.id, enabled));
  }
  return button;
}

function syncQuickActions(raw) {
  const actions = normalizeQuickActions(raw);
  const signature = quickActionsSignature(actions);
  if (signature !== quickSignature) {
    quickSignature = signature;
    for (const { button } of quickButtons.values()) button.remove();
    quickButtons.clear();
    for (const action of actions) {
      const button = createQuickButton(action);
      quickButtons.set(action.id, { button, action });
    }
  }
  for (const action of actions) {
    const entry = quickButtons.get(action.id);
    if (!entry) continue;
    entry.action = action;
    if (action.kind === "switch") {
      entry.button.setAttribute("aria-checked", String(action.active));
    }
  }
  syncQuickActionDisabled();
  layoutModeRail();
}

layoutModeRail();

// 按钮触发的会话消息由服务端给出: text 给模型, display 是界面上显示的按钮文字.
function parseSends(raw) {
  if (!Array.isArray(raw)) return [];
  const items = [];
  for (const item of raw) {
    const valid = item && typeof item === "object" && !Array.isArray(item);
    const text = valid && typeof item.text === "string" ? item.text.trim() : "";
    const display = valid && typeof item.display === "string" ? item.display.trim() : "";
    if (!text || !display || /[\r\n]/.test(display)) return [];
    items.push({ text, display });
  }
  return items;
}

async function runSends(raw) {
  const sends = parseSends(raw);
  if (Array.isArray(raw) && raw.length > 0 && sends.length === 0) {
    showToast("按钮消息缺少显示文字，已忽略", true);
    return;
  }
  for (const item of sends) await submitMessage(item.text, [], [], { display: item.display });
}

async function runQuickAction(id, enabled) {
  if (quickSaving || agentView) return;
  const seq = historySeq;
  quickSaving = true;
  syncQuickActionDisabled();
  try {
    const payload = enabled === null || enabled === undefined ? { id } : { id, enabled: !!enabled };
    const data = await postJson("/api/quick-actions", payload);
    if (seq !== historySeq) return;
    const settings = data.settings && typeof data.settings === "object" ? data.settings : null;
    if (settings) {
      updateModelChip(settings);
      syncMode(settings);
      syncApproval(settings);
    }
    if (typeof data.output === "string" && data.output) {
      appendCommandOutput(data.output);
    }
    await runSends(data.send);
  } catch (error) {
    if (seq === historySeq) showToast(error.message, true);
  } finally {
    quickSaving = false;
    syncQuickActionDisabled();
  }
}

const agentChat = byId("agent-chat");
const backToLead = byId("back-to-lead");
let agentView = null;
let leadPosition = null;
let archivePreview = 0;

function isAgentNotice(row) {
  return row.role === "user" && /^source=subagent name=lead(?:\/[a-z][a-z0-9-]*)+ status=(?:completed|failed|aborted)\r?\n\r?\n/.test(row.text);
}

async function previewArchive(name, url) {
  const view = ++archivePreview;
  const body = byId("child-messages");
  byId("child-title").textContent = name;
  body.textContent = "正在读取…";
  childDialog.showModal();
  try {
    const data = await getJson(url);
    if (!childDialog.open || view !== archivePreview) return;
    const rows = document.createDocumentFragment();
    for (const row of data.messages) {
      if (isAgentNotice(row)) continue;
      const label = document.createElement("strong");
      label.textContent = { user: "你", assistant: "助手", tool: "工具结果" }[row.role];
      const text = document.createElement("p");
      const calls = (row.tool_calls || []).map(call => call.name + " " + JSON.stringify(call.arguments));
      if (row.role === "user") renderSkillText(text, row.text || "");
      else text.textContent = [row.text, ...calls].filter(Boolean).join("\n");
      rows.append(label);
      appendMessageImages(rows, row.images);
      rows.append(text);
    }
    body.replaceChildren(rows.childNodes.length ? rows : "暂无消息");
    body.scrollTop = 0;
  } catch (error) {
    if (view === archivePreview) body.textContent = error.message;
  }
}

function switchAgent(name) {
  reviews.leave();
  closeActivity();
  closeModelMenu();
  if (name === (agentView?.name || "lead")) return;
  if (agentView) {
    window.clearTimeout(agentView.timer);
    agentView.controller.abort();
  } else {
    leadPosition = {
      top: threadScroll.scrollTop,
      follow: isAtBottom(),
    };
    hideMenu();
  }
  const child = name !== "lead";
  agentView = child ? { name, controller: new AbortController(), timer: null } : null;
  mainEl.classList.toggle("is-child", child);
  chatEl.hidden = composerEl.hidden = child;
  agentChat.hidden = backToLead.hidden = byId("agent-readonly").hidden = !child;
  agentChat.replaceChildren();
  if (child) {
    agentChat.textContent = "正在读取…";
    byId("agent-progress").textContent = "子代理";
    byId("agent-name").textContent = name;
    backToLead.focus({ preventScroll: true });
    refreshChild(agentView);
  } else {
    autoGrow();
    inputEl.focus({ preventScroll: true });
    threadScroll.scrollTop = leadPosition.follow ? threadScroll.scrollHeight : leadPosition.top;
    leadPosition = null;
  }
  syncScrollButton();
  rebuildMessageNav();
}

async function refreshChild(view) {
  if (agentView !== view || view.loading) return;
  window.clearTimeout(view.timer);
  view.timer = null;
  view.loading = true;
  const progress = byId("agent-progress");
  try {
    const data = await getJson("/api/subagents/history?name=" + encodeURIComponent(view.name), {
      signal: view.controller.signal,
    });
    if (agentView !== view) return;
    const key = JSON.stringify([data.running, data.messages]);
    if (key !== view.key) {
      const atEnd = !view.key || isNearBottom();
      const top = threadScroll.scrollTop;
      view.key = key;
      renderHistory(data.messages, agentChat, data.running);
      if (!agentChat.childElementCount) agentChat.textContent = "暂无消息";
      threadScroll.scrollTop = atEnd ? threadScroll.scrollHeight : top;
      syncScrollButton();
    }
    progress.textContent = data.running ? "子代理运行中…" : "子代理会话";
    if (data.running) view.timer = window.setTimeout(() => refreshChild(view), 1500);
  } catch (error) {
    if (agentView !== view) return;
    progress.textContent = "读取失败";
    if (!view.key) agentChat.textContent = error.message;
    else showToast(error.message, true);
  } finally {
    view.loading = false;
  }
}

backToLead.addEventListener("click", () => switchAgent("lead"));
byId("child-close").addEventListener("click", () => childDialog.close());

function setBusy(value) {
  busy = value;
  syncActivityPoll();
  if (!value) renderInteraction(null);
  for (const mode of modeSwitches) mode.button.disabled = mode.saving || !mode.available;
  syncQuickActionDisabled();
  approvalPicker.disabled = approvalSaving || approvalLocked;
  sendEl.classList.toggle("is-stop", value);
  sendEl.setAttribute("aria-label", value ? "停止本轮" : "发送消息");
  sendEl.dataset.tip = value ? "停止本轮" : "发送消息";
  composerHint.textContent = value
    ? `运行中 · Enter 排队 · ${isMac ? "⌘" : "Ctrl"}+Enter 插队 · 点停止中止本轮`
    : idleComposerHint;
  if (value) {
    setConnection("busy");
  } else if (connected) {
    setConnection("idle");
  } else {
    setConnection("offline");
  }
}

function isNearBottom() {
  return threadScroll.scrollHeight - threadScroll.scrollTop - threadScroll.clientHeight < 140;
}

function isAtBottom() {
  return threadScroll.scrollHeight - threadScroll.scrollTop - threadScroll.clientHeight < 2;
}

function syncScrollButton() {
  scrollBottom.classList.toggle("hidden", isNearBottom());
}

// 上滑阅读时暂停自动跟随; 只有 force 或仍在底部时才滚.
function scrollToEnd(force = false) {
  if (agentView) return;
  if (force) follow = true;
  if (force || follow) {
    threadScroll.scrollTop = threadScroll.scrollHeight;
    lastScrollTop = threadScroll.scrollTop;
  }
  syncScrollButton();
}

threadScroll.addEventListener(
  "scroll",
  () => {
    const top = threadScroll.scrollTop;
    if (!agentView && top !== lastScrollTop) follow = isAtBottom();
    lastScrollTop = top;
    syncScrollButton();
    if (!agentView) maybeLoadOlderHistory();
  },
  { passive: true },
);

threadScroll.addEventListener(
  "wheel",
  (event) => {
    if (!agentView && event.deltaY < 0) follow = false;
  },
  { passive: true },
);

scrollBottom.addEventListener("click", () => {
  if (agentView) threadScroll.scrollTop = threadScroll.scrollHeight;
  else scrollToEnd(true);
});

function setupMessageNav() {
  const nav = byId("message-nav");
  const list = nav.querySelector(".message-nav__list");
  let entries = [];
  let active = null;
  let jumpedTo = null;
  let signature = "";
  let jumpSeq = 0;
  const preview = byId("turn-preview");
  let previewed = null;

  function hidePreview() {
    previewed?.removeAttribute("aria-describedby");
    previewed = null;
    preview.hidden = true;
  }

  function summaryOf(text) {
    return String(text || "").slice(0, 120).replace(/\s+/g, " ");
  }

  function showPreview(index) {
    const button = list.children[index];
    const entry = entries[index];
    if (!button || !entry) return;
    hidePreview();
    previewed = button;
    button.setAttribute("aria-describedby", preview.id);
    preview.firstElementChild.textContent = button.textContent;
    // 从当前气泡读取最后一段可见回答，流式更新不用重建刻度。
    let answer = "";
    let row = entry.element?.nextElementSibling;
    while (row && !row.classList.contains("msg--user")) {
      for (const block of row.querySelectorAll(":scope:not([hidden]) > .turn__body > .text")) {
        if (block.textContent.trim()) answer = block.textContent;
      }
      row = row.nextElementSibling;
    }
    preview.lastElementChild.textContent = answer.trim().replace(/\s+/g, " ").slice(0, 280);
    preview.hidden = false;
    const center = button.offsetTop + button.offsetHeight / 2 - list.scrollTop;
    const top = (threadScroll.clientHeight - list.clientHeight) / -2 + 8;
    const limit = list.clientHeight - top - preview.offsetHeight;
    preview.style.top = Math.max(top, Math.min(center - preview.offsetHeight / 2, limit)) + "px";
  }

  function syncFades() {
    list.classList.toggle("fade-top", list.scrollTop > 1);
    list.classList.toggle("fade-bottom", list.scrollTop + list.clientHeight < list.scrollHeight - 1);
  }

  list.addEventListener("scroll", () => {
    syncFades();
    if (previewed && !previewed.matches(":focus-visible")) hidePreview();
  }, { passive: true });
  list.addEventListener("pointerleave", hidePreview);
  list.addEventListener("focusout", hidePreview);

  function followActive() {
    if (!active || nav.matches(":hover, :has(:focus-visible)")) return;
    const center = active.offsetTop + active.offsetHeight / 2;
    const position = center - list.scrollTop;
    if (position < 24 || position > list.clientHeight - 24) {
      list.scrollTop = center - list.clientHeight / 2;
    }
  }

  function select(index) {
    const button = list.children[index];
    if (!button || active === button) return;
    active?.removeAttribute("aria-current");
    if (active) active.tabIndex = -1;
    active = button;
    active.tabIndex = 0;
    active.setAttribute("aria-current", "location");
    followActive();
  }

  function collectEntries() {
    const thread = agentView ? agentChat : chatEl;
    const domMessages = [...thread.querySelectorAll(":scope > .msg--user")];
    if (!agentView && Array.isArray(historyNav)) {
      const known = new Map();
      const next = [];
      for (const item of historyNav) {
        if (!item || typeof item !== "object") continue;
        const text = typeof item.text === "string" ? item.text : "";
        if (isAgentNotice({ role: "user", text }) || injectionKind(text)) continue;
        const entryId = typeof item.entry_id === "string" ? item.entry_id : "";
        const entry = { entryId, summary: summaryOf(text), element: null };
        next.push(entry);
        if (entryId) known.set(entryId, entry);
      }
      for (const message of domMessages) {
        const entryId = message.dataset.entryId || "";
        const entry = entryId ? known.get(entryId) : null;
        if (entry) {
          entry.element = message;
          continue;
        }
        const text = message.querySelector(".msg__body")?.textContent.trim() || "图片消息";
        next.push({ entryId, summary: summaryOf(text), element: message });
      }
      return next;
    }
    return domMessages.map((message) => {
      const text = message.querySelector(".msg__body")?.textContent.trim() || "图片消息";
      return {
        entryId: message.dataset.entryId || "",
        summary: summaryOf(text),
        element: message,
      };
    });
  }

  function syncPosition() {
    if (!entries.length || jumpedTo === threadScroll.scrollTop) return;
    jumpedTo = null;
    if (threadScroll.scrollHeight - threadScroll.clientHeight - threadScroll.scrollTop <= 1) {
      select(entries.length - 1);
      return;
    }
    const loaded = [];
    for (let index = 0; index < entries.length; index += 1) {
      if (entries[index].element?.isConnected) loaded.push(index);
    }
    if (!loaded.length) return;
    const line = threadScroll.scrollTop + threadScroll.clientHeight / 4;
    let lo = 0;
    let hi = loaded.length;
    while (lo < hi) {
      const mid = Math.floor((lo + hi) / 2);
      if (entries[loaded[mid]].element.offsetTop <= line) lo = mid + 1;
      else hi = mid;
    }
    select(loaded[Math.max(0, lo - 1)]);
  }

  async function jump(index) {
    hidePreview();
    const seq = historySeq;
    const token = ++jumpSeq;
    let entry = entries[index];
    if (!entry) return;
    const targetId = entry.entryId;
    while (targetId && !entry.element?.isConnected && !agentView && historyHasMore) {
      const loaded = await loadOlderHistory();
      if (seq !== historySeq || token !== jumpSeq) return;
      rebuild();
      entry = entries.find((item) => item.entryId === targetId);
      if (!entry || !loaded) break;
    }
    if (seq !== historySeq || token !== jumpSeq) return;
    const message = entry?.element;
    if (!message || !message.isConnected) return;
    threadScroll.scrollTop = message.offsetTop - 20;
    // 末尾数条消息可能共用同一个滚动终点，保留用户点选的那条。
    jumpedTo = threadScroll.scrollTop;
    select(entries.indexOf(entry));
    syncScrollButton();
    if (!matchMedia("(prefers-reduced-motion: reduce)").matches) {
      message.animate([{ outline: "3px solid var(--accent-border)" }, { outline: "3px solid transparent" }], 800);
    }
  }

  function rebuild() {
    hidePreview();
    entries = collectEntries();
    const nextSignature = entries
      .map((entry) => (entry.entryId || "live") + "\u0000" + entry.summary)
      .join("\u0001");
    nav.hidden = !entries.length;
    if (nextSignature !== signature) {
      signature = nextSignature;
      active = null;
      jumpedTo = null;
      list.replaceChildren(...entries.map((entry, index) => {
        const button = document.createElement("button");
        button.type = "button";
        button.tabIndex = -1;
        button.setAttribute("aria-label", `第 ${index + 1} 条：${entry.summary}`);
        const label = document.createElement("span");
        label.hidden = true;
        label.textContent = entry.summary;
        button.dataset.index = index;
        button.addEventListener("pointermove", () => {
          if (previewed !== button) showPreview(index);
        });
        button.addEventListener("focus", () => showPreview(index));
        button.append(label);
        button.addEventListener("click", () => {
          void jump(index);
        });
        return button;
      }));
    }
    syncPosition();
    syncFades();
  }

  // 只看顶层用户气泡，历史回填与实时消息共用顺序，流式文本更新不重建导航。
  const observer = new MutationObserver((records) => {
    if (records.some(({ target, addedNodes, removedNodes }) =>
      !target.hidden && [...addedNodes, ...removedNodes].some(node => node.classList?.contains("msg--user"))
    )) rebuild();
  });
  observer.observe(chatEl, { childList: true });
  observer.observe(agentChat, { childList: true });
  nav.addEventListener("keydown", (event) => {
    if (event.key === "Escape") hidePreview();
    const target = {
      ArrowUp: event.target.previousElementSibling,
      ArrowDown: event.target.nextElementSibling,
      Home: list.firstElementChild,
      End: list.lastElementChild,
    }[event.key];
    if (target instanceof HTMLButtonElement) {
      event.preventDefault();
      target.focus({ preventScroll: true });
      list.scrollTop = target.offsetTop - (list.clientHeight - target.offsetHeight) / 2;
      showPreview(Number(target.dataset.index));
    }
  });
  threadScroll.addEventListener("scroll", syncPosition, { passive: true });
  const resize = new ResizeObserver(() => { syncPosition(); followActive(); syncFades(); });
  resize.observe(list);
  resize.observe(chatEl);
  resize.observe(agentChat);
  resize.observe(threadScroll);
  return rebuild;
}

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
  if (!leadBoard.active) saveCollapsed();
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

function sessionName(path) {
  if (!path) return "";
  const parts = String(path).split(/[\\/]/);
  return parts[parts.length - 1] || String(path);
}

function parseStamp(name) {
  const match =
    /^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})(?:-[0-9a-f]{32})?\.jsonl$/.exec(name || "");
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
  if (row.leader && (!title || title.startsWith("执行会话回报("))) return "工作区领队";
  if (title) return title;
  const stamp = parseStamp(row.name);
  if (stamp) return `${stamp.hour}:${stamp.minute}`;
  const base = String(row.name || "").replace(/\.jsonl$/, "");
  return base || timeLabel(rowDate(row));
}

function sessionMetaText(row, date) {
  if (row.waiting) return "待确认";
  if (row.running) return "运行中";
  const size = row.empty === true ? "空会话" : sizeLabel(row.bytes);
  if (parseStamp(row.name)) return size;
  return `${dateLabel(date)} ${timeLabel(date)} · ${size}`;
}

function matchesSession(row, query) {
  if (!query) return true;
  const date = rowDate(row);
  const haystack = [
    row.name,
    row.id,
    row.path,
    sessionTitleText(row),
    row.leader ? "领队" : "",
    sessionMetaText(row, date),
    groupLabel(date),
    sizeLabel(row.bytes),
  ]
    .join(" ")
    .toLowerCase();
  return haystack.includes(query);
}

function actionButton(name, label, handler, { iconOnly = false } = {}) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "conv__act";
  button.dataset.act = name;
  button.setAttribute("aria-label", label);
  button.append(icon(name));
  if (!handler) return button;
  if (viewingArchive || iconOnly) button.dataset.tip = label;
  else button.append(label);
  button.addEventListener("click", () => {
    button.closest(".conv__menu")?.hidePopover();
    handler();
  });
  return button;
}

async function copyText(text) {
  if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      /* 退回 execCommand, 兼容没有授予剪贴板权限的页面. */
    }
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.spellcheck = false;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.append(area);
  area.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  }
  area.remove();
  return ok;
}

async function copySessionId(row) {
  const id = row.id || row.name || sessionName(row.path);
  const ok = await copyText(id);
  showToast(ok ? "已复制会话 ID：" + id : "复制失败", !ok);
}

async function copyCurrentSessionPath() {
  const path = currentPath;
  if (!path) {
    showToast("当前还没有会话文件");
    return;
  }
  const ok = await copyText(path);
  showToast(ok ? "已复制会话文件路径：" + path : "复制失败", !ok);
}

sessionCurrent.addEventListener("click", copyCurrentSessionPath);

async function openSessionDir(row) {
  try {
    await postJson("/api/sessions/open-dir", { path: row.path });
  } catch (error) {
    showToast(error.message, true);
  }
}

function prItems(raw) {
  if (!Array.isArray(raw)) return [];
  const items = [];
  for (const entry of raw) {
    const match = entry && typeof entry.url === "string" ? PR_URL.exec(entry.url) : null;
    if (!match) continue;
    const followups = Number.isInteger(entry.followups) && entry.followups > 0 ? entry.followups : 0;
    items.push({ url: entry.url, number: match[1], followups });
  }
  return items;
}

function sessionRow(row) {
  const date = rowDate(row);
  const item = document.createElement("div");
  item.className = viewingArchive ? "conv is-archived" : "conv";
  if (row.running && !viewingArchive) item.classList.add("is-running");
  item.dataset.path = row.path;
  if (row.current || row.path === currentPath) item.setAttribute("aria-current", "true");

  const open = document.createElement("button");
  open.type = "button";
  open.className = "conv__open";
  open.dataset.tip = `${sessionName(row.path)}\n${groupLabel(date)} ${timeLabel(date)} · ${sizeLabel(row.bytes)}`;
  const verb = viewingArchive ? "预览归档会话" : "打开会话";
  const status = row.running ? `，${sessionMetaText(row, date)}` : "";
  open.setAttribute("aria-label", `${verb} ${sessionTitleText(row)}${status}`);
  // aria-current 落在按钮上, 读屏才会念"当前"; 外层 div 的那份留给样式.
  if (row.current || row.path === currentPath) open.setAttribute("aria-current", "true");

  const title = document.createElement("span");
  title.className = "conv__title";
  title.textContent = sessionTitleText(row);

  const meta = document.createElement("span");
  meta.className = "conv__meta";
  meta.textContent = sessionMetaText(row, date);

  open.append(title, meta);
  const acts = document.createElement("div");
  acts.className = "conv__acts";
  const copy = actionButton("copy", "复制会话 ID", () => copySessionId(row));
  if (viewingArchive) {
    open.addEventListener("click", () =>
      previewArchive(sessionTitleText(row), "/api/history?path=" + encodeURIComponent(row.path)),
    );
    const restore = actionButton("restore", "恢复会话", () => setArchived(row, false));
    restore.append("恢复");
    acts.append(copy, restore);
  } else {
    open.addEventListener("click", () => switchSession(row.path));
    const more = actionButton("more", "更多操作");
    const menu = document.createElement("div");
    menu.className = "conv__menu";
    menu.popover = "auto";
    more.popoverTargetElement = menu;
    copy.autofocus = true;
    menu.append(
      copy,
      actionButton("edit", "重命名会话", () => startRename(item, row)),
      actionButton("folder", "打开会话文件", () => openSessionDir(row)),
    );
    if (row.leader || (leadBoard.available && !sessions.some(item => item.leader))) {
      const label = row.leader ? "降格为普通会话" : "升格为领队";
      menu.append(actionButton("tree", label, () => leadBoard.changeRole(row)));
    }
    // 空会话是临时草稿: 不能归档, 切换会话时后端会自动关闭它.
    if (!row.leader && row.empty !== true && Number(row.bytes) > 0) {
      acts.append(
        actionButton("archive", "归档会话", () => setArchived(row, true), { iconOnly: true }),
      );
    }
    acts.append(more, menu);
  }

  item.append(open);
  const prs = prItems(row.prs);
  if (prs.length > 0) {
    const latest = prs[prs.length - 1];
    const link = document.createElement("a");
    link.className = "conv__pr";
    link.href = latest.url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.append(icon("pull-request"));
    const lines = prs.map((item) => `PR #${item.number}`);
    const count = prs.length > 1 ? `，共 ${prs.length} 个 PR` : "";
    let label = `打开${prs.length > 1 ? "最近提交的" : "已提交的"} PR #${latest.number}${count}`;
    if (latest.followups > 0) {
      lines[lines.length - 1] += ` · 后续 ${latest.followups} 轮对话`;
      label += `，此后有 ${latest.followups} 轮对话`;
      link.dataset.followup = "true";
    }
    link.dataset.tip = lines.join("\n");
    link.setAttribute("aria-label", label);
    item.append(link);
  }
  const verdict = typeof row.review_verdict === "string" ? row.review_verdict : "";
  if (verdict === "accept" || verdict === "revise" || verdict === "reject") {
    const review = document.createElement("span");
    review.className = "conv__review";
    review.dataset.verdict = verdict;
    review.textContent = `评审 ${verdictLabel(verdict)}`;
    review.dataset.tip = review.textContent;
    item.append(review);
  }
  item.append(acts);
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
  input.spellcheck = false;
  input.maxLength = 60;
  input.value = sessionTitleText(row);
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
    const before = sessionTitleText(row);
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

async function setArchived(row, archived) {
  const action = archived ? "archive" : "restore";
  const verb = archived ? "归档" : "恢复";
  try {
    const data = await postJson("/api/sessions/" + action, { path: row.path });
    sessionsRequest += 1;
    applySessions(data);
    if (currentPath !== viewPath) showSession(currentPath);
    if (viewingArchive) await loadArchive();
    showToast("已" + verb + "会话：" + sessionTitleText(row));
  } catch (error) {
    showToast(verb + "失败：" + error.message, true);
  }
}

async function loadArchive() {
  const request = ++archiveRequest;
  try {
    const data = await getJson("/api/sessions?archived=1");
    if (request !== archiveRequest) return;
    archivedSessions = data.sessions;
    if (viewingArchive) renderSessions();
  } catch (error) {
    if (viewingArchive && request === archiveRequest) showToast(error.message, true);
  }
}

function selectSessionList(archived) {
  viewingArchive = archived;
  byId("sessions-heading").setAttribute("aria-pressed", String(!archived));
  byId("sessions-archived").setAttribute("aria-pressed", String(archived));
  sessionList.setAttribute("aria-labelledby", archived ? "sessions-archived" : "sessions-heading");
  sessionSearch.placeholder = archived ? "搜索已归档会话" : "搜索会话";
  renderSessions();
  if (archived) loadArchive();
}

function sessionChildren(parent, children, nested) {
  const members = children.get(parent.id);
  if (!members) return null;
  const list = document.createElement("ul");
  list.className = "session-children";
  list.setAttribute("aria-label", sessionTitleText(parent) + " 的成员会话");
  for (const member of members) {
    if (nested.has(member)) continue;
    nested.add(member);
    const item = document.createElement("li");
    item.append(sessionRow(member));
    const branch = sessionChildren(member, children, nested);
    if (branch) item.append(branch);
    list.append(item);
  }
  return list;
}

function renderSessions() {
  const query = sessionSearch.value.trim().toLowerCase();
  const list = viewingArchive ? archivedSessions : sessions;
  const rows = list.filter((row) => matchesSession(row, query));
  sessionCount.textContent = String(rows.length);
  sessionList.replaceChildren();

  if (rows.length === 0) {
    sessionsEmpty.hidden = false;
    sessionsEmpty.textContent = query
      ? "没有匹配的会话。换个词，或清空搜索。"
      : viewingArchive ? "还没有归档的会话。" : "还没有会话。点「新对话」开始。";
    return;
  }

  sessionsEmpty.hidden = true;
  const leader = !viewingArchive && !query && rows.find(row => row.leader);
  const children = new Map();
  const nested = new Set();
  if (leader?.id) {
    for (const row of rows) {
      const parent = row.lead_parent_id;
      if (!parent || row.leader) continue;
      if (!children.has(parent)) children.set(parent, []);
      children.get(parent).push(row);
    }
  }
  const branch = leader && sessionChildren(leader, children, nested);
  const groups = new Map();
  rows.forEach((row) => {
    if (nested.has(row)) return;
    const label = row.leader ? "工作区领队" : groupLabel(rowDate(row));
    if (!groups.has(label)) groups.set(label, []);
    groups.get(label).push(row);
  });

  let others;
  const otherCount = rows.length - nested.size - 1;
  if (leadBoard.active && leader && otherCount > 0) {
    others = document.createElement("details");
    others.className = "session-others";
    others.open = otherSessionsOpen;
    const summary = document.createElement("summary");
    summary.textContent = "其他会话 · " + otherCount;
    others.append(summary);
    others.ontoggle = () => {
      if (others.isConnected) otherSessionsOpen = others.open;
    };
  }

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
    count.textContent = String(entries.length + (entries[0].leader ? nested.size : 0));
    head.append(text, count);

    group.append(head);
    entries.forEach((row) => group.append(sessionRow(row)));
    if (entries[0].leader && branch) group.append(branch);
    if (others && !entries[0].leader) others.append(group);
    else sessionList.append(group);
  });
  if (others) sessionList.append(others);
}

function applySessions(data) {
  const list = Array.isArray(data.sessions) ? data.sessions : [];
  sessions = list.filter((row) => row && typeof row.path === "string");
  sessions.sort((a, b) => Number(!!b.leader) - Number(!!a.leader));
  currentPath = typeof data.current === "string" ? data.current : "";

  leadBoard.sync();
  renderSessions();
}

let sessionsRequest = 0;
async function loadSessions() {
  const request = ++sessionsRequest;
  try {
    const response = await fetch(apiUrl("/api/sessions"));
    if (!response.ok) return;
    const data = await response.json();
    if (request !== sessionsRequest) return;
    applySessions(data);
    if (!initialised) {
      initialised = true;
      if (currentPath && currentPath !== viewPath) showSession(currentPath);
    }
  } catch {
    /* 会话条只是导航；加载失败不影响聊天. */
  }
}

function resetChat() {
  fileSession = null;
  fileViewer.close();
  if (current) {
    window.clearInterval(current.phaseTimer);
    window.clearTimeout(current.liveClear);
    if (current.stream && current.stream.frame) {
      window.cancelAnimationFrame(current.stream.frame);
    }
  }
  chatEl.textContent = "";
  current = null;
  toolLines.clear();
  follow = true;
  threadScroll.scrollTop = 0;
  lastScrollTop = 0;
  historyHasMore = false;
  historyCursor = null;
  historyLoadingMore = false;
  historyLoadPromise = null;
  historyNav = null;
  historyTarget = "";
  liveEntryBox = null;
}

function showSession(path, { reloadCurrent = false } = {}) {
  reviews.reset();
  if (agentView) switchAgent("lead");
  activityData = null;
  leadSchedule.hidden = true;
  window.clearTimeout(taskCooldownTimer);
  subagentStates = "";
  hideMenu();
  closeActivity();
  closeModelMenu();
  scheduleActivityRefresh(0);
  const next = typeof path === "string" ? path : "";
  compacting = false;
  setBusy(false);
  if (next !== viewPath) clearAttachments();
  viewPath = next;
  currentPath = next;
  leadBoard.sync();
  historySeq += 1;
  setCreatingWorktree(false);
  renderGit(null);
  childDialog.close();
  approvalLocked = true;
  approvalPicker.disabled = true;
  for (const mode of modeSwitches) {
    mode.available = false;
    mode.button.disabled = true;
  }
  loadSettingsSummary();
  resetChat();
  renderStats(null);
  renderPlanDock(null);
  renderQueue([]);
  loadingEvents = null;
  composerEl.hidden = !next;
  if (!next && !reloadCurrent) {
    rebuildMessageNav();
    syncScrollButton();
    return;
  }
  const pending = [];
  loadingEvents = pending;
  loadHistory(next, historySeq).then(cutoff => {
    if (pending !== loadingEvents) return;
    loadingEvents = null;
    historyCutoff = cutoff;
    for (const { id, apply } of pending) {
      if (!id || id > cutoff) apply();
    }
  });
}

function afterSwitch(data) {
  sessionsRequest += 1;
  if (viewingArchive) selectSessionList(false);
  applySessions(data);
  if ((data.current || "") !== viewPath) showSession(data.current || "");
  commandsPromise = null;
  closeDrawer(false);
}

async function switchSession(path) {
  if (!path) return;
  if (path === currentPath && path === viewPath) {
    reviews.leave();
    if (agentView) switchAgent("lead");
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
    const seq = historySeq;
    const data = await postJson("/api/sessions/new", {});
    selectWorktree(false);
    if (seq === historySeq && data.current === viewPath) showSession(viewPath);
    afterSwitch(data);
    inputEl.focus();
  } catch (error) {
    showToast(error.message, true);
  }
}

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

// 不用原生 title 提示框; 提示文案放在 data-tip, 悬停或聚焦时显示自绘浮层.
function hideTip() {
  tipEl.hidden = true;
}

function showTip(target) {
  const text = target.getAttribute("data-tip");
  if (!text) {
    hideTip();
    return;
  }
  const dialog = target.closest("dialog[open]");
  const host = dialog && dialog.matches(":modal") ? dialog : document.body;
  if (tipEl.parentElement !== host) host.append(tipEl);
  tipEl.textContent = text;
  tipEl.hidden = false;
  const rect = target.getBoundingClientRect();
  const gap = 6;
  const margin = 8;
  const width = tipEl.offsetWidth;
  const height = tipEl.offsetHeight;
  const left = Math.min(
    Math.max(rect.left + rect.width / 2 - width / 2, margin),
    Math.max(margin, window.innerWidth - width - margin),
  );
  let top = rect.bottom + gap;
  if (top + height > window.innerHeight - margin) {
    top = Math.max(margin, rect.top - height - gap);
  }
  tipEl.style.left = `${Math.round(left)}px`;
  tipEl.style.top = `${Math.round(top)}px`;
}

function tipTarget(event) {
  const node = event.target instanceof Element ? event.target : null;
  return node ? node.closest("[data-tip]") : null;
}

document.addEventListener("pointerover", (event) => {
  const target = tipTarget(event);
  if (target) showTip(target);
});
document.addEventListener("pointerout", (event) => {
  const target = tipTarget(event);
  if (!target) return;
  const next = event.relatedTarget;
  if (next instanceof Node && target.contains(next)) return;
  hideTip();
});
document.addEventListener("focusin", (event) => {
  const target = tipTarget(event);
  if (target) showTip(target);
});
document.addEventListener("focusout", hideTip);
document.addEventListener("pointerdown", hideTip);
window.addEventListener("scroll", hideTip, true);
window.addEventListener("resize", hideTip);

function appendCommandOutput(text, thread = chatEl) {
  const box = document.createElement("div");
  box.className = "command-output";
  box.setAttribute("role", "status");
  box.append(icon("info"));
  const body = document.createElement("span");
  body.textContent = text;
  box.append(body);
  appendChatBox(thread, box);
}

function compactionSummaryText(row) {
  const folded = row && typeof row.folded === "number" ? row.folded : null;
  const tokens = row && typeof row.tokens_after === "number" ? row.tokens_after : null;
  if (folded !== null && tokens !== null) {
    return `已压缩 ${folded} 条历史记录（约 ${tokens} tokens）`;
  }
  if (tokens !== null) return `约 ${tokens} tokens`;
  return "上下文已压缩";
}

function appendCompaction(row = {}, thread = chatEl) {
  const running = row.state === "running";
  const box = document.createElement("div");
  box.className = "msg msg--compaction";
  box.dataset.state = running ? "running" : "done";
  if (typeof row.entry_id === "string" && row.entry_id) box.dataset.entryId = row.entry_id;
  const text = typeof row.text === "string" ? row.text : "";
  const card = document.createElement(text && !running ? "details" : "div");
  card.className = "compaction";
  const head = document.createElement(text && !running ? "summary" : "div");
  head.className = "compaction__head";
  const title = document.createElement("span");
  title.className = "compaction__title";
  title.textContent = "上下文压缩";
  const state = document.createElement("span");
  state.className = "compaction__state";
  state.setAttribute("role", "status");
  state.textContent = running ? "正在压缩…" : compactionSummaryText(row);
  head.append(title, state);
  card.append(head);
  if (text && !running) {
    const body = document.createElement("div");
    body.className = "compaction__body";
    body.innerHTML = markdown.render(text);
    window.TaoFileLinks.decorate(body);
    card.append(body);
  }
  box.append(card);
  appendChatBox(thread, box, true);
  return box;
}

function appendChatBox(thread, box, force = false) {
  thread.appendChild(box);
  if (thread !== chatEl) return;
  scrollToEnd(force);
}

// 项目上下文与移除通知都以 user 角色的 system-reminder 落盘, 历史里会原样回来.
// 这类消息不该占满一屏气泡, 收成一行可展开的注入说明.
const INJECTION_PREFIX = /^\s*<system-reminder\b[^>]*\bkind="([^"]+)"/;

function injectionKind(text) {
  const match = INJECTION_PREFIX.exec(text);
  return match ? match[1] : null;
}

function foldToggleFor(pre) {
  let button = pre.nextElementSibling;
  if (button && button.classList.contains("fold-toggle")) return button;
  button = document.createElement("button");
  button.type = "button";
  button.className = "fold-toggle";
  button.setAttribute("aria-expanded", "false");
  button.textContent = "显示更多";
  button.addEventListener("click", () => {
    pre.dataset.fold = pre.dataset.fold === "expanded" ? "collapsed" : "expanded";
    syncFoldToggle(pre, button);
  });
  pre.after(button);
  return button;
}

function syncFoldToggle(pre, button) {
  const expanded = pre.dataset.fold === "expanded";
  button.textContent = expanded ? "收起" : "显示更多";
  button.setAttribute("aria-expanded", String(expanded));
}

function refreshFold(pre) {
  if (!pre.getClientRects().length) return;
  const expanded = pre.dataset.fold === "expanded";
  pre.dataset.fold = "collapsed";
  const current = pre.nextElementSibling;
  const existing = current && current.classList.contains("fold-toggle") ? current : null;
  const hiddenHeight = pre.scrollHeight - pre.clientHeight;
  const lineHeight = parseFloat(getComputedStyle(pre).lineHeight);
  if (hiddenHeight < 3 * lineHeight) {
    delete pre.dataset.fold;
    if (existing) existing.remove();
    return;
  }
  if (expanded) pre.dataset.fold = "expanded";
  syncFoldToggle(pre, existing || foldToggleFor(pre));
}

function setupFolds(root) {
  if (!root) return;
  for (const pre of root.querySelectorAll(".msg--agent .text pre, .inject__body")) refreshFold(pre);
}

new ResizeObserver(() => setupFolds(threadScroll)).observe(threadScroll);

function appendInjection(text, kind, thread) {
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
  details.addEventListener("toggle", () => {
    if (details.open) setupFolds(details);
  });
  box.append(details);
  appendChatBox(thread, box, true);
}

function imageDataUrl(item) {
  return "data:" + item.mime_type + ";base64," + item.data;
}

function imageButton(item) {
  const url = imageDataUrl(item);
  const button = document.createElement("button");
  button.type = "button";
  button.className = "msg__image";
  button.setAttribute("aria-label", item.name ? `放大图片：${item.name}` : "放大图片");
  button.addEventListener("click", () => openImageLightbox(url));
  const pic = document.createElement("img");
  pic.src = url;
  pic.alt = item.name || "图片";
  pic.loading = "lazy";
  button.append(pic);
  return button;
}

function openImageLightbox(url) {
  lightboxImg.src = url;
  if (!lightboxEl.open) lightboxEl.showModal();
}

const skillMirror = byId("skill-mirror");
const skillNames = new Set();

function renderSkillText(node, text, draft = false) {
  node.replaceChildren();
  let start = 0;
  const pattern = /(?:^|(?<=[\s\u3400-\u9fff、。，！？；：（]))(?:\/(skill:)?|^(skill:))([a-z0-9]+(?:-[a-z0-9]+)*)(?=$|[\s\u3400-\u9fff、。，！？；：）])/gu;
  for (const match of text.matchAll(pattern)) {
    if (!match[1] && !match[2] && !skillNames.has(match[0])) continue;
    const chip = document.createElement("span");
    chip.className = "skill-tag";
    chip.textContent = draft ? match[0] : match[3];
    node.append(text.slice(start, match.index), chip);
    start = match.index + match[0].length;
  }
  node.append(text.slice(start));
}

function syncSkillMirror() {
  renderSkillText(skillMirror, inputEl.value, true);
  skillMirror.style.top = inputEl.offsetTop + "px";
  skillMirror.style.height = inputEl.clientHeight + "px";
  skillMirror.scrollTop = inputEl.scrollTop;
}

inputEl.addEventListener("scroll", () => { skillMirror.scrollTop = inputEl.scrollTop; });
new ResizeObserver(syncSkillMirror).observe(inputEl);

function messageButton(label, action) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = label;
  button.addEventListener("click", action);
  return button;
}

function messageIconButton(name, label, action) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "message-actions__btn";
  button.dataset.tip = label;
  button.setAttribute("aria-label", label);
  button.append(icon(name));
  button.addEventListener("click", action);
  return button;
}

function setMessageIcon(button, name, label) {
  const use = button.querySelector("use");
  if (use) use.setAttribute("href", "#i-" + name);
  button.dataset.tip = label;
  button.setAttribute("aria-label", label);
}

const copyFeedbackTimers = new WeakMap();
const COPY_FEEDBACK_MS = 1600;

function showCopied(button) {
  const previous = copyFeedbackTimers.get(button);
  if (previous) window.clearTimeout(previous);
  button.dataset.copied = "true";
  setMessageIcon(button, "check", "已复制");
  copyFeedbackTimers.set(
    button,
    window.setTimeout(() => {
      copyFeedbackTimers.delete(button);
      delete button.dataset.copied;
      setMessageIcon(button, "copy", "复制");
    }, COPY_FEEDBACK_MS),
  );
}

function messageCopyButton(text, feedback) {
  const copy = messageIconButton("copy", "复制", async () => {
    const ok = await copyText(text);
    showToast(ok ? feedback : "复制失败", !ok);
    if (ok) showCopied(copy);
  });
  return copy;
}

function appendReplyActions(turn, { text, entryId }) {
  if (!text.trim()) return;
  const actions = document.createElement("div");
  actions.className = "message-actions";
  actions.append(messageCopyButton(text, "已复制回复"));
  if (entryId && viewPath && isChatThread(turn.box.parentElement)) {
    const path = viewPath;
    const fork = messageIconButton("fork", "从此处分支", async () => {
      fork.disabled = true;
      try {
        const data = await postJson("/api/sessions/fork", { path, entry_id: entryId });
        afterSwitch(data);
        inputEl.focus();
        showToast("已切换到新分支");
      } catch (error) {
        showToast(error.message, true);
      } finally {
        fork.disabled = false;
      }
    });
    actions.append(fork);
  }
  turn.body.append(actions);
}

function editQueuedMessage(row, save) {
  const existing = row.querySelector(".message-edit");
  if (existing) return existing.querySelector("textarea").focus();
  const editor = document.createElement("div");
  editor.className = "message-edit";
  const field = document.createElement("textarea");
  field.value = row.dataset.text;
  field.spellcheck = false;
  field.setAttribute("aria-label", "编辑消息");
  const submit = messageButton("保存", async () => {
    submit.disabled = true;
    try {
      if (await save(field.value.trim())) editor.remove();
    } finally {
      submit.disabled = false;
    }
  });
  const cancel = messageButton("取消", () => editor.remove());
  editor.append(field, cancel, submit);
  row.append(editor);
  field.focus();
}

// 重新编辑或重发从原消息处重新开始: 它和它后面的旧回复一起从界面上移除.
function trimChatFrom(box, entryId, text) {
  let node = box;
  while (node) {
    const next = node.nextElementSibling;
    node.remove();
    node = next;
  }
  if (!Array.isArray(historyNav)) return;
  const index = historyNav.findIndex(item => item && item.entry_id === entryId);
  if (index < 0) return;
  historyNav = historyNav.slice(0, index + 1);
  historyNav[index] = { ...historyNav[index], text: String(text || "").slice(0, 240) };
}

function isChatThread(thread) {
  return thread === chatEl ||
    Boolean(thread && thread.classList && thread.classList.contains("history-chunk"));
}

function appendUser(text, images = [], thread = chatEl, sending = false, files = []) {
  const kind = injectionKind(text);
  if (kind && !sending) {
    appendInjection(text, kind, thread);
    return;
  }
  const box = document.createElement("div");
  box.className = "msg msg--user";
  if (thread === agentChat) {
    const who = document.createElement("span");
    who.className = "msg__who";
    who.textContent = "任务";
    box.append(who);
  }
  appendMessageImages(box, images);
  appendMessageFiles(box, files);
  const body = document.createElement("div");
  body.className = "msg__body";
  const render = () => {
    if (body.isContentEditable) return;
    body.hidden = !text;
    renderSkillText(body, text);
    window.TaoFileLinks.decorate(body);
  };
  render();
  if (text.includes("/")) loadCommands().then(render);
  box.append(body);
  if (isChatThread(thread)) {
    const actions = document.createElement("div");
    actions.className = "message-actions";
    const status = document.createElement("span");
    status.setAttribute("role", "status");
    status.textContent = sending ? "发送中…" : "";
    const send = value => submitMessage(value, images, files, { edit: box });
    const edit = messageIconButton("edit", "重新编辑", () => {
      const controls = [...actions.children];
      body.hidden = false;
      body.textContent = text;
      body.contentEditable = "plaintext-only";
      body.setAttribute("aria-label", "编辑消息");
      const cancel = () => {
        body.removeAttribute("contenteditable");
        body.removeAttribute("aria-label");
        body.onkeydown = null;
        render();
        actions.replaceChildren(...controls);
        edit.focus();
      };
      const submit = messageButton("发送", () => send(body.innerText.trim()));
      body.onkeydown = event => {
        if (event.isComposing || event.keyCode === 229) return;
        if (event.key === "Escape") {
          event.preventDefault();
          event.stopPropagation();
          cancel();
        } else if (event.key === "Enter" && !event.shiftKey) {
          event.preventDefault();
          submit.click();
        }
      };
      actions.replaceChildren(status, messageButton("取消", cancel), submit);
      body.focus();
      window.getSelection().collapse(body, body.childNodes.length);
    });
    actions.append(status);
    if (text) actions.append(messageCopyButton(text, "已复制消息"));
    actions.append(edit, messageIconButton("resend", "重新发送", () => send(text)));
    box.dataset.delivery = sending ? "sending" : "sent";
    box.append(actions);
  }
  appendChatBox(thread, box, true);
  return box;
}

function appendMessageImages(box, images) {
  const picked = Array.isArray(images)
    ? images.filter(
        (item) =>
          item && typeof item.data === "string" && typeof item.mime_type === "string",
      )
    : [];
  if (picked.length > 0) {
    const strip = document.createElement("div");
    strip.className = "msg__images";
    picked.forEach((item) => strip.append(imageButton(item)));
    box.append(strip);
  }
}

function appendMessageFiles(box, files) {
  const picked = Array.isArray(files)
    ? files.filter((item) => item && typeof item.name === "string" && item.name)
    : [];
  if (picked.length === 0) return;
  const strip = document.createElement("div");
  strip.className = "msg__files";
  picked.forEach((item) => {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "msg__file";
    chip.disabled = !item.id;
    if (item.id) chip.dataset.attachment = item.id;
    chip.append(icon("paperclip"), item.name);
    strip.append(chip);
  });
  box.append(strip);
}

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
  const tail = text.trimEnd();
  const last = tail.split(/\n|(?<=[。！？])|(?<=[.!?])\s+/).filter(Boolean).pop();
  return last?.trim() || tail;
}

function elapsed(ms) {
  if (!Number.isFinite(ms) || ms < 0) return "";
  return ms < 1000 ? Math.round(ms) + " 毫秒" : (ms / 1000).toFixed(1) + " 秒";
}

function processStepCount(turn) {
  const archived = turn.steps.childElementCount;
  const liveNodes = Boolean(
    turn.reasoningSegment || turn.body.querySelector(":scope > .tool, :scope > .thinking__reasoning"),
  );
  const liveAnswer =
    turn.box.dataset.streaming === "true" && Boolean(turn.body.querySelector(":scope > .text"));
  const liveProcess = liveNodes || liveAnswer;
  if (archived) return archived + (liveProcess ? 1 : 0);
  return liveProcess || turn.entries.length ? 1 : 0;
}

function setProcessStat(node, text) {
  node.textContent = text;
  node.hidden = !text;
}

const phaseLabels = {
  waiting: "等待模型", thinking: "接收思考", answer: "接收回答", args: "正在生成工具参数",
  approval: "等待审批", question: "等待回答", tool: "执行工具", job: "等待后台任务", finishing: "处理中",
};

function setRunIssue(turn, issue) {
  turn.issue = issue;
  if (issue?.phase === "failed") turn.failed = true;
  if (!issue) {
    delete turn.phaseText.dataset.issue;
    showPhase(turn);
    return;
  }
  turn.phaseText.dataset.issue = issue.phase;
  const label = issue.phase === "retrying" ? "正在重试" : "请求失败";
  const text = label + " · " + issue.description;
  if (turn.phaseText.textContent !== text) turn.phaseText.textContent = text;
}

function showPhase(turn) {
  if (turn.issue) return;
  const phase = turn.phase;
  if (!phase) return;
  const now = Date.now();
  const seconds = start => Math.max(0, Math.floor((now - start) / 1000));
  const parts = [phaseLabels[phase.kind] + " " + seconds(phase.start) + " 秒"];
  if (phase.kind === "waiting") {
    if (seconds(phase.start) >= 30) parts.push("尚未收到模型数据");
  } else if (phase.last != null) {
    const idle = seconds(phase.last);
    parts.push(idle >= 30 ? `已 ${idle} 秒未收到模型数据` : `最近数据 ${idle} 秒前`);
  }
  if (phase.kind === "args") {
    for (const [index, call] of turn.generating) parts.push(`#${index + 1} ${call.name || "工具"} ${call.bytes} B`);
  }
  const text = parts.join(" · ");
  if (turn.phaseText.textContent !== text) turn.phaseText.textContent = text;
}

function syncPhaseClock(turn) {
  if (document.hidden) {
    window.clearInterval(turn.phaseTimer);
    turn.phaseTimer = 0;
  } else if (turn.phase && !turn.phaseTimer) {
    turn.phaseTimer = window.setInterval(() => showPhase(turn), 1000);
  }
}

function startPhase(turn, kind, last = null, since = null) {
  const start = since ?? (turn.phase?.kind === kind ? turn.phase.start : Date.now());
  turn.phase = { kind, start, last };
  syncPhaseClock(turn);
  if (turn.issue?.phase === "retrying") setRunIssue(turn, null);
  else showPhase(turn);
}

function toolPhase(turn) {
  const entry = toolLines.values().next().value;
  if (!entry) return startPhase(turn, "finishing");
  startPhase(turn, pendingInteraction?.kind || (entry.waitingJob ? "job" : "tool"));
}

function liveActivityText(turn) {
  const running = [...turn.body.querySelectorAll(":scope > .tool")].find(
    (box) => box.dataset.status === "running",
  );
  if (running) {
    const name = running.querySelector(".tool__name")?.textContent?.trim() || "";
    const summary = running.querySelector(".tool__summary");
    const detail = summary && !summary.hidden ? summary.textContent.trim() : "";
    if (running.dataset.tool === "bash") return detail ? "执行 " + detail : "执行命令";
    if (running.dataset.tool === "grep") {
      const progress = running.querySelector(".tool__out")?.textContent;
      if (progress) return progress;
    }
    return [name, detail].filter(Boolean).join(" ") || name || "正在执行";
  }
  if (turn.phase?.kind === "thinking" && turn.reasoningSegment) {
    return turn.reasoningSegment.line.textContent.trim();
  }
  return "";
}

function refreshLiveStatus(turn) {
  const slot = turn.liveStatus;
  if (!slot) return;
  const running = turn.box.dataset.streaming === "true";
  const expanded = !turn.thinking.hidden && turn.thinking.dataset.open === "true";
  const show = running && !expanded;
  if (show) {
    if (turn.liveClear) {
      window.clearTimeout(turn.liveClear);
      turn.liveClear = 0;
    }
    slot.hidden = false;
    slot.textContent = liveActivityText(turn);
    slot.dataset.active = "true";
    return;
  }
  slot.dataset.active = "false";
  if (!slot.textContent) return;
  const clear = () => {
    if (slot.dataset.active === "true") return;
    slot.textContent = "";
    turn.liveClear = 0;
  };
  if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
    clear();
    return;
  }
  if (turn.liveClear) window.clearTimeout(turn.liveClear);
  turn.liveClear = window.setTimeout(clear, 180);
}

function refreshProcessHead(turn) {
  const steps = processStepCount(turn);
  const tools = turn.entries.length;
  const time = elapsed(turn.duration);
  setProcessStat(turn.thinkingLine, steps ? steps + " 步" : "");
  setProcessStat(turn.thinkingTools, tools ? tools + " 工具" : "");
  setProcessStat(turn.thinkingTime, time);
  const expandable = !turn.thinking.hidden;
  const visible = expandable || steps > 0 || tools > 0 || Boolean(time);
  turn.thinkingHead.hidden = !visible;
  turn.thinkingHead.classList.toggle("is-static", !expandable);
  if (expandable) {
    turn.thinkingHead.setAttribute("aria-expanded", turn.thinking.dataset.open);
    turn.thinkingHead.setAttribute("aria-controls", turn.thinking.id);
  } else {
    turn.thinkingHead.removeAttribute("aria-expanded");
    turn.thinkingHead.removeAttribute("aria-controls");
  }
  refreshLiveStatus(turn);
  turn.box.querySelector(".msg__head")?.classList.toggle("is-expandable", expandable);
}

const STEP_WINDOW = 3;

function syncStepWindow(turn, toggled = false) {
  const groups = turn.steps.children;
  const earlier = Math.max(0, groups.length - STEP_WINDOW);
  // 步骤只追加。除手动切换外，只有刚移出窗口的一步需要隐藏。
  if (toggled) {
    for (let i = 0; i < earlier; i++) groups[i].hidden = !turn.earlierStepsOpen;
  } else if (earlier && !turn.earlierStepsOpen) {
    groups[earlier - 1].hidden = true;
  }
  let toggle = turn.earlierToggle;
  if (earlier === 0) {
    if (toggle) toggle.hidden = true;
    return;
  }
  if (!toggle) {
    toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "thinking__earlier";
    toggle.addEventListener("click", () => {
      turn.earlierStepsOpen = !turn.earlierStepsOpen;
      syncStepWindow(turn, true);
    });
    turn.steps.before(toggle);
    turn.earlierToggle = toggle;
  }
  toggle.hidden = false;
  toggle.textContent = (turn.earlierStepsOpen ? "收起更早的 " : "展开更早的 ") + earlier + " 步";
  toggle.setAttribute("aria-expanded", String(Boolean(turn.earlierStepsOpen)));
}

function archiveStep(turn) {
  turn.nextStep = false;
  turn.reply = null;
  finishStream(turn);
  pruneEmptyText(turn);
  if (!turn.body.childElementCount) return;
  const step = turn.steps.childElementCount + 1;
  const group = document.createElement("div");
  group.className = "process-group";
  const label = document.createElement("span");
  label.className = "process-group__step";
  label.textContent = "Step " + step;
  for (const node of turn.body.children) node.classList.remove("text--answer");
  group.append(label, ...turn.body.children);
  turn.steps.append(group);
  turn.text = null;
  turn.reasoningSegment = null;
  turn.thinking.hidden = false;
  syncStepWindow(turn);
  refreshProcessHead(turn);
}

function foldFinalStep(turn) {
  finishStream(turn);
  pruneEmptyText(turn);
  const children = [...turn.body.children];
  const answer = [...children].reverse().find((node) => node.classList.contains("text")) || null;
  const processNodes = children.filter((node) => node !== answer);
  if (answer) answer.classList.add("text--answer");
  if (answer && turn.reply) appendReplyActions(turn, turn.reply);
  if (!processNodes.length) {
    turn.reasoningSegment = null;
    if (answer) turn.text = answer;
    return;
  }
  const step = turn.steps.childElementCount + 1;
  const group = document.createElement("div");
  group.className = "process-group";
  const label = document.createElement("span");
  label.className = "process-group__step";
  label.textContent = "Step " + step;
  group.append(label, ...processNodes);
  turn.steps.append(group);
  turn.text = answer;
  turn.reasoningSegment = null;
  turn.thinking.hidden = false;
  syncStepWindow(turn);
  refreshProcessHead(turn);
}

function finishProcess(turn) {
  turn.thinking.dataset.state = "done";
  const last = turn.entries.at(-1);
  const stopped = turn.stopped || last?.box.dataset.status === "stopped";
  const state = stopped ? "aborted" : turn.failed ? "failed" : "completed";
  if (turn.failed || stopped) turn.box.dataset.interrupted = "true";
  window.clearInterval(turn.phaseTimer);
  turn.phaseTimer = 0;
  turn.phase = null;
  turn.generating.clear();
  if (stopped || turn.issue?.phase === "retrying") setRunIssue(turn, null);
  if (!turn.issue) turn.phaseText.textContent = stopped ? "已停止" : turn.failed ? "请求失败" : "已完成";
  const mark = stateMark(state);
  turn.mark.replaceWith(mark);
  turn.mark = mark;
  refreshProcessHead(turn);
}

function createReasoningSegment(turn) {
  const details = document.createElement("details");
  details.className = "thinking__reasoning";
  const summary = document.createElement("summary");
  const line = document.createElement("span");
  line.className = "thinking__line";
  summary.append(icon("chevron"), line);
  const pre = document.createElement("pre");
  pre.className = "thinking__body";
  const content = document.createTextNode("");
  pre.append(content);
  details.append(summary, pre);
  turn.body.append(details);
  return { line, content, preview: "", push: window.TaoCot?.createCotStream?.() };
}

function appendThinking(turn, value) {
  if (turn.text) {
    finishStream(turn);
    turn.text = null;
    turn.reasoningSegment = null;
  }
  const segment = turn.reasoningSegment ??= createReasoningSegment(turn);
  if (segment.push) {
    const added = segment.push(value);
    if (added) segment.content.appendData(added);
    segment.preview = (segment.preview + added).slice(-240);
  } else {
    segment.raw = (segment.raw || "") + value;
    segment.content.data = normalizeCotText(segment.raw);
    segment.preview = segment.content.data.slice(-240);
  }
  segment.line.textContent = latestThinkingLine(segment.preview) || "思考中…";
  refreshProcessHead(turn);
}

function createTurn(streaming = true, index = null, thread = chatEl) {
  const turnIndex = index === null ? thread.querySelectorAll(".turn").length : index;
  const key = thread === agentChat ? agentView.name + "#" + turnIndex : turnIndex;
  const box = document.createElement("section");
  box.className = "msg msg--agent turn";
  box.dataset.streaming = String(streaming);

  const head = document.createElement("div");
  head.className = "msg__head";
  const brand = document.createElement("div");
  brand.className = "msg__brand";
  const avatar = document.createElement("span");
  avatar.className = "msg__avatar";
  avatar.setAttribute("aria-hidden", "true");
  const tauMark = icon("tau");
  tauMark.setAttribute("viewBox", "0 0 12 12");
  tauMark.setAttribute("shape-rendering", "crispEdges");
  avatar.append(tauMark);
  brand.append(avatar);
  if (thread === agentChat) {
    const name = document.createElement("span");
    name.className = "msg__name";
    name.textContent = agentView.name;
    const tag = document.createElement("span");
    tag.className = "msg__tag";
    tag.textContent = "agent";
    brand.append(name, tag);
  }
  const liveStatus = document.createElement("span");
  liveStatus.className = "msg__live";
  liveStatus.dataset.active = "false";

  const thinking = document.createElement("div");
  thinking.className = "thinking";
  thinking.dataset.open = String(thinkingIsOpen(key));
  thinking.dataset.state = streaming ? "running" : "done";
  thinking.hidden = true;
  thinking.id = "thinking-" + String(key).replace(/[^a-zA-Z0-9_-]+/g, "-");

  const thinkingHead = document.createElement("button");
  thinkingHead.type = "button";
  thinkingHead.className = "thinking__head is-static";
  thinkingHead.hidden = true;
  thinkingHead.setAttribute("aria-controls", thinking.id);
  const mark = stateMark(streaming ? "running" : "completed");
  const line = document.createElement("span");
  line.className = "thinking__label thinking__stat";
  const meta = document.createElement("span");
  meta.className = "thinking__meta";
  const tools = document.createElement("span");
  tools.className = "thinking__stat";
  const time = document.createElement("span");
  time.className = "thinking__stat";
  meta.append(tools, time);
  const chev = icon("chevron");
  thinkingHead.append(mark, line, meta, chev);
  const phaseText = document.createElement("span");
  phaseText.className = "msg__phase";
  head.append(brand, phaseText, liveStatus, thinkingHead);

  const wrap = document.createElement("div");
  wrap.className = "thinking__wrap";
  wrap.hidden = thinking.dataset.open !== "true";
  const steps = document.createElement("div");
  steps.className = "thinking__steps";
  wrap.append(steps);
  thinking.append(wrap);

  const body = document.createElement("div");
  body.className = "turn__body";

  const turn = {
    box,
    thinking,
    thinkingHead,
    thinkingLine: line,
    thinkingTools: tools,
    thinkingTime: time,
    liveStatus,
    phaseText,
    issue: null,
    generating: new Map(),
    liveClear: 0,
    body,
    nextStep: false,
    reply: null,
    text: null,
    stream: null,
    index: key,
    steps,
    mark,
    entries: [],
    startedAt: streaming ? Date.now() : null,
    duration: null,
    reasoningSegment: null,
    earlierStepsOpen: false,
    earlierToggle: null,
  };

  const process = document.createElement("div");
  process.className = "turn__process";
  process.append(head, thinking);
  head.addEventListener("click", () => {
    if (thinking.hidden) return;
    const open = thinking.dataset.open === "true";
    const pinned = open && process.getBoundingClientRect().top < threadScroll.getBoundingClientRect().top;
    thinking.dataset.open = String(!open);
    wrap.hidden = open;
    thinkingHead.setAttribute("aria-expanded", String(!open));
    saveThinkingOpen(turn, !open);
    refreshLiveStatus(turn);
    if (pinned) process.scrollIntoView({ block: "start" });
  });

  box.append(process, body);
  appendChatBox(thread, box);
  if (streaming && box.previousElementSibling?.dataset.turnId) leadBoard.updateReportVisibility();
  if (streaming) startPhase(turn, "waiting");
  refreshLiveStatus(turn);
  return turn;
}

function ensureTurn() {
  if (!current) current = createTurn(true);
  return current;
}

function pinAlignment(turn, text) {
  if (turn.nextStep) archiveStep(turn);
  for (const node of turn.body.querySelectorAll(":scope > .text")) node.remove();
  const block = document.createElement("div");
  block.className = "text text--alignment";
  block.setAttribute("aria-label", "智能对齐");
  block.innerHTML = markdown.render(text);
  window.TaoFileLinks.decorate(block);
  setupFolds(block);
  turn.body.before(block);
  turn.text = null;
}

function newTextBlock(turn) {
  const text = document.createElement("div");
  text.className = "text";
  turn.body.appendChild(text);
  turn.text = text;
  turn.stream = null;
  return text;
}

// 平滑出字: 网络到的增量先进队列, 每帧按积压量放一批, 避免一阵一阵地跳.
function appendText(turn, delta) {
  if (!turn.text) newTextBlock(turn);
  refreshProcessHead(turn);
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
    window.TaoFileLinks.decorate(block);
    if (stream.tailEl) turn.text.insertBefore(block, stream.tailEl);
    else turn.text.appendChild(block);
    setupFolds(block);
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
  const tailEl = ensureTailEl(turn, stream);
  const html = markdown.render(frame.tail);
  const paragraph = tailEl.firstChild;
  // 只追加纯文本段落的新增部分；行内标记闭合或转义时仍按完整 HTML 重建。
  const plain = paragraph?.tagName === "P" && !paragraph.nextSibling && !paragraph.childElementCount;
  const content = plain && /^<p>[^<&\0]*<\/p>$/.test(html) ? html.slice(3, -4) : null;
  const previous = content && paragraph.textContent;
  if (previous && content.startsWith(previous) && !/[\uD800-\uDBFF]$/.test(previous)) {
    // 限制末节点的重排范围，也避免每个分片都新建节点。
    const added = content.slice(previous.length);
    if (added && paragraph.lastChild.length >= 512) paragraph.append(added);
    else if (added) paragraph.lastChild.appendData(added);
  } else {
    tailEl.innerHTML = html;
    setupFolds(tailEl);
  }
  window.TaoFileLinks.decorate(tailEl);
  stream.throttle.record(started, performance.now() - started);
}

// 没闭合的围栏只往后长, 已转义的新字符直接贴进 <code>, 不重渲染整块.
function renderFenceTail(turn, stream, fence) {
  if (!fence.reset && stream.tailCode) {
    stream.tailCode.insertAdjacentHTML("beforeend", fence.appended);
    setupFolds(stream.tailEl);
    return;
  }
  const element = ensureTailEl(turn, stream);
  const language = fence.info ? ' class="language-' + markdown.escapeHtml(fence.info) + '"' : "";
  element.innerHTML = "<pre><code" + language + "></code></pre>";
  stream.tailCode = element.querySelector("code");
  stream.tailCode.insertAdjacentHTML("beforeend", fence.appended);
  setupFolds(element);
}

function ensureTailEl(turn, stream) {
  if (!stream.tailEl) {
    stream.tailEl = document.createElement("div");
    stream.tailEl.className = "block stream-tail";
    turn.text.appendChild(stream.tailEl);
  }
  return stream.tailEl;
}

// 只折叠领队同一条回复中重起一遍的汇报。保留完整原文，不跨工具或轮次合并。
function foldRepeatedReport(body) {
  const parts = [...body.children];
  if (parts.length < 2 || parts.some(node => node.tagName !== "P")) return;
  const paragraphs = parts.map(node => node.textContent.trim());
  const prefix = paragraphs[0].slice(0, 6);
  if (prefix.length < 6) return;
  const split = paragraphs.findIndex((text, index) => index > 0 && text.startsWith(prefix));
  if (split < 1) return;
  const first = paragraphs.slice(0, split).join("");
  const last = paragraphs.slice(split).join("");
  if (first !== last) {
    // 数量、步骤编号或关键状态改变时保留两段。近似复述要求开头和大部分词组相同。
    const facts = text => {
      const markers = text.match(/[a-z]+\d+|\d+(?:\.\d+)?%?|失败|未通过|取消|阻塞|撤回|回滚|不允许|已允许/gi) || [];
      // 同一编号在末尾再次提及（如“还在等 s9”）不代表增加了任务。
      return markers.filter((value, i) => !/^[a-z]/i.test(value) || markers.indexOf(value) === i).join(",");
    };
    if (first.length < 48 || facts(first) !== facts(last)) return;
    const pairs = text => {
      const clean = Array.from(text.replace(/[\s\p{P}]/gu, ""));
      return new Set(clean.slice(1).map((char, i) => clean[i] + char));
    };
    const a = pairs(first);
    const b = pairs(last);
    const shared = [...a].filter(pair => b.has(pair)).length;
    if (!shared || shared < 0.5 * Math.max(a.size, b.size)) return;
  }
  const details = document.createElement("details");
  details.className = "previous-report";
  const summary = document.createElement("summary");
  summary.textContent = "查看相似的前一段汇报";
  details.append(summary, ...parts.slice(0, split));
  body.append(details);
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
  if (turn.text && done.text.trim()) {
    turn.text.innerHTML = done.html;
    if (leadBoard.active) foldRepeatedReport(turn.text);
    window.TaoFileLinks.decorate(turn.text);
    setupFolds(turn.text);
  }
  turn.stream = null;
  pruneEmptyText(turn);
}

function pruneEmptyText(turn) {
  for (const node of [...turn.body.children]) {
    if (!node.classList.contains("text")) continue;
    if (node.textContent.trim() || node.querySelector("img, pre, hr, table")) continue;
    node.remove();
    if (turn.text === node) turn.text = null;
  }
}

function appendDelta(data) {
  if (!data.thinking && !data.delta) return;
  const turn = ensureTurn();
  if (turn.nextStep) archiveStep(turn);
  startPhase(turn, data.delta ? "answer" : "thinking", Date.now());
  if (data.thinking) appendThinking(turn, data.thinking);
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
  if (name === "lead_assign") return first("label", "title").slice(0, 25);
  if (name === "lead_read_report") return "核验成员回报";
  if (name === "read" || name === "write" || name === "edit") {
    text = first("path", "file_path", "description");
  } else if (name === "bash") {
    text = first("command", "description");
  } else if (name === "job_output" || name === "job_kill") {
    const action = name === "job_kill" ? "终止" : value.wait ? "等待输出" : "读取输出";
    text = [value.job_id, action].filter(Boolean).join(" · ");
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
  job_list: "后台任务列表",
  job_output: "后台任务",
  job_kill: "后台任务",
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

let toolLabels = {};
function toolDisplayName(name) {
  const raw = typeof name === "string" && name.trim() ? name.trim() : "tool";
  if (Object.hasOwn(TOOL_DISPLAY_NAMES, raw)) return TOOL_DISPLAY_NAMES[raw];
  return Object.hasOwn(toolLabels, raw) ? toolLabels[raw] : "工具调用";
}

const toolStates = {
  running: ["执行中", "running"],
  ok: ["已完成", "completed"],
  error: ["失败", "failed"],
  stopped: ["已停止", "aborted"],
  unknown: ["无结果", "idle"],
};

function buildTool(data) {
  const toolName = data.name || "tool";
  const isBash = toolName === "bash";
  const box = document.createElement("div");
  box.className = "tool";
  box.dataset.status = "running";
  box.dataset.tool = toolName;
  box.dataset.open = "false";
  box.dataset.tip = isBash ? "bash" : toolName;

  const head = document.createElement("button");
  head.type = "button";
  head.className = "tool__head";
  head.setAttribute("aria-expanded", "false");

  const mark = stateMark("running");
  const name = document.createElement("span");
  name.className = "tool__name";
  name.textContent = toolDisplayName(toolName);
  name.dataset.tip = toolName;
  const summary = document.createElement("span");
  summary.className = "tool__summary";
  const args = data.args !== undefined ? data.args : data.arguments;
  summary.textContent = toolSummary(toolName, args);
  if (toolName === "skill" && args?.name) {
    summary.textContent = args.name;
    summary.classList.add("skill-tag");
  }
  const state = document.createElement("span");
  state.className = "tool__state";
  state.textContent = toolStates.running[0];
  const time = document.createElement("span");
  time.className = "tool__time";
  const chev = icon("chevron");
  chev.classList.add("tool__chev");
  head.append(mark, name, summary, state, time, chev);

  const body = document.createElement("div");
  body.className = "tool__body";
  const inLabel = document.createElement("p");
  inLabel.className = "tool__label";
  inLabel.textContent = isBash ? "命令" : "输入";
  if (["read", "edit", "write"].includes(toolName) && typeof args?.path === "string") {
    const link = document.createElement("button");
    link.type = "button";
    link.className = "file-link";
    link.textContent = "预览文件";
    const temporary = toolName === "write" && args.temporary === true;
    const relative = args.path.replace(/^(?:\.[/\\])+/, "");
    link.dataset.filePath = temporary && !/^temp[/\\]/.test(relative) ? `temp/${relative}` : args.path;
    if (toolName === "read" && args.offset > 0) link.dataset.line = String(args.offset);
    inLabel.append(" · ", link);
  }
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
  outText.hidden = outLabel.hidden = true;
  body.append(inLabel, inText, outLabel, outText);
  if (!inText.textContent) {
    inLabel.hidden = true;
    inText.hidden = true;
  }
  if (!summary.textContent) summary.hidden = true;
  head.disabled = !inText.textContent || toolName === "skill";

  head.addEventListener("click", () => {
    const open = box.dataset.open === "true";
    box.dataset.open = String(!open);
    head.setAttribute("aria-expanded", String(!open));
  });

  box.append(head, body);
  const waitingJob = toolName === "job_output" && args?.wait === true;
  return { box, head, name, summary, state, time, mark, inText, outText, outLabel, waitingJob };
}

function appendToolTo(turn, data, { track = true } = {}) {
  if (turn.nextStep) archiveStep(turn);
  finishStream(turn);
  turn.text = null;
  turn.reasoningSegment = null;
  const entry = buildTool(data);
  turn.entries.push(entry);
  turn.body.append(entry.box);
  if (track && data.id) toolLines.set(data.id, entry);
  refreshProcessHead(turn);
  return entry;
}

function appendTool(data) {
  if (data.id && toolLines.has(data.id)) return toolLines.get(data.id);
  const turn = ensureTurn();
  const entry = appendToolTo(turn, data);
  toolPhase(turn);
  scrollToEnd();
  return entry;
}

function addAgentLink(box, text) {
  if (!["dispatch_task", "subagent"].includes(box.dataset.tool)) return;
  const child = /^(?:spawned |[^\s]+ → )(lead\/[a-z0-9-]+)(?:\s|$)/.exec(text)?.[1];
  if (!child) return;
  const head = box.querySelector(".tool__head");
  const link = document.createElement("button");
  link.type = "button";
  link.className = "agent-link";
  link.dataset.agent = child;
  link.append(child.slice(5), icon("arrow"));
  link.addEventListener("click", event => {
    event.preventDefault();
    switchAgent(child);
  });
  head.after(link);
}

function showToolOutput(entry, text) {
  if (entry.box.dataset.tool === "skill" && entry.box.dataset.status !== "error") return;
  if (entry.box.dataset.tool === "lead_read_report" && entry.box.dataset.status !== "error") return;
  entry.outText.textContent = text;
  entry.head.disabled = entry.outText.hidden = entry.outLabel.hidden = false;
}

function settleTool(entry, data) {
  const status = data.stopped ? "stopped" : data.status || (data.is_error ? "error" : "ok");
  const [label, kind] = toolStates[status] || toolStates.unknown;
  entry.box.dataset.status = status;
  entry.state.textContent = label;
  entry.time.textContent = elapsed(data.duration_ms);
  entry.mark.replaceWith(stateMark(kind));
  if (typeof data.text === "string" && data.text) {
    if (status === "ok") addAgentLink(entry.box, data.text);
    showToolOutput(entry, data.text);
  }
}

function finishTool(data) {
  if (data.name === "workspace_note_update" && data.status === "ok" && leadBoard.active) {
    leadBoard.refresh();
  }
  const entry = data.id ? toolLines.get(data.id) : undefined;
  if (!entry) return;
  if (data.name) {
    entry.name.textContent = toolDisplayName(data.name);
    entry.name.dataset.tip = data.name;
  }
  settleTool(entry, data);
  if (data.id) toolLines.delete(data.id);
  if (current) {
    toolPhase(current);
    refreshLiveStatus(current);
  }
  scrollToEnd();
}

function finishTurn(failed = false) {
  if (!current) return;
  finishStream(current);
  current.failed ||= failed;
  current.duration = Date.now() - current.startedAt;
  for (const entry of current.entries) {
    if (entry.box.dataset.status === "running") {
      settleTool(entry, { status: current.failed && !current.stopped ? "error" : "stopped" });
    }
  }
  toolLines.clear();
  foldFinalStep(current);
  current.box.dataset.streaming = "false";
  finishProcess(current);
  if (current.box.previousElementSibling?.dataset.turnId) leadBoard.updateReportVisibility();
  refreshLiveStatus(current);
  if (!current.failed && !current.stopped && !current.body.childElementCount && current.thinking.hidden && !current.box.querySelector(".text--alignment")) {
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

function renderHistory(messages, thread = chatEl, running = false, { indexBase = 0 } = {}) {
  const pending = thread === chatEl ? Array.from(thread.childNodes) : [];
  thread.classList.add("is-history");
  thread.replaceChildren();
  const historyTools = new Map();
  const turns = [];
  let turn = null;
  let count = 0;
  let userTime;
  let report = false;

  const beginTurn = () => {
    turn = createTurn(false, indexBase + turns.length, thread);
    if (Number.isFinite(userTime)) turn.firstAt = userTime;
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
    if (row.role === "compaction") {
      appendCompaction(row, thread);
      turn = null;
      count += 1;
      return;
    }
    if (row.role === "user") {
      report = isAgentNotice(row);
      if (report) return;
      userTime = row.timestamp;
      turn = null; // 下一条助手消息开新一轮
      if (row.lead_mail?.length) {
        thread.append(leadBoard.mailCard(row.lead_mail));
        count += 1;
        return;
      }
      const box = appendUser(
        typeof row.text === "string" ? row.text : "",
        Array.isArray(row.images) ? row.images : [],
        thread, false, Array.isArray(row.files) ? row.files : [],
      );
      // 注入说明折叠成一行, appendUser 不返回气泡, 不能给它标条目 id.
      if (box && typeof row.entry_id === "string" && row.entry_id) box.dataset.entryId = row.entry_id;
      count += 1;
      return;
    }
    if (row.role === "assistant") {
      const text = typeof row.text === "string" ? row.text : "";
      const thinking = typeof row.thinking === "string" ? row.thinking : "";
      const calls = Array.isArray(row.tool_calls) ? row.tool_calls : [];
      const reason = row.issue?.phase === "failed" ? row.issue.description : row.error;
      if (!turn && (text || thinking || calls.length > 0 || row.stopped || row.failed || reason)) beginTurn();
      if (!turn) return;
      markTime(turn, row);
      if (thinking || text || calls.length) archiveStep(turn);
      if (row.stopped) turn.stopped = true;
      if (row.failed) turn.failed = true;
      if (reason && !row.stopped) setRunIssue(turn, { phase: "failed", description: reason });
      if (thinking) appendThinking(turn, thinking);
      if (text && row.alignment) {
        pinAlignment(turn, text);
      } else if (text) {
        const made = newTextBlock(turn);
        made.innerHTML = markdown.render(text);
        if (report) foldRepeatedReport(made);
        window.TaoFileLinks.decorate(made);
        setupFolds(made);
        if (!calls.length) turn.reply = { text, entryId: row.entry_id };
      }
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
      }
      count += 1;
      return;
    }
    if (row.role === "tool") {
      if (!turn) beginTurn();
      markTime(turn, row);
      const entry = historyTools.get(row.tool_call_id) ||
        appendToolTo(turn, { name: row.name || "tool" }, { track: false });
      settleTool(entry, row);
      historyTools.delete(row.tool_call_id);
      count += 1;
    }
  });

  const live = running ? turn || beginTurn() : null;
  historyTools.forEach((entry, id) => {
    if (!live?.box.contains(entry.box)) settleTool(entry, { status: "unknown" });
    else if (thread === chatEl) toolLines.set(id, entry);
  });

  turns.forEach((made) => {
    if (typeof made.firstAt === "number" && typeof made.lastAt === "number" && made.lastAt >= made.firstAt) {
      made.duration = made.lastAt - made.firstAt;
    }
    if (made === live) {
      made.thinking.dataset.state = "running";
      const mark = stateMark("running");
      made.mark.replaceWith(mark);
      made.mark = mark;
      made.startedAt = made.firstAt ?? Date.now();
      made.nextStep = true;
      if (thread === chatEl) {
        current = made;
        if (toolLines.size) toolPhase(made);
        else startPhase(made, "waiting");
      }
    } else {
      foldFinalStep(made);
      finishProcess(made);
    }
    made.box.dataset.streaming = String(made === live);
    refreshLiveStatus(made);
  });

  if (thread !== chatEl) return;
  pending.forEach((node) => chatEl.appendChild(node));
  leadBoard.updateReportVisibility();
  if (count > 0) {
    scrollToEnd(true);
  }
  requestAnimationFrame(() => chatEl.classList.remove("is-history"));
}

function prependHistory(messages) {
  const chunk = document.createElement("div");
  chunk.className = "history-chunk";
  const indexBase = chatEl.querySelectorAll(".turn").length;
  renderHistory(messages, chunk, false, { indexBase });
  const nodes = Array.from(chunk.childNodes);
  const height = threadScroll.scrollHeight;
  const top = threadScroll.scrollTop;
  for (let index = nodes.length - 1; index >= 0; index -= 1) chatEl.prepend(nodes[index]);
  leadBoard.updateReportVisibility();
  nodes.forEach(setupFolds);
  threadScroll.scrollTop = top + (threadScroll.scrollHeight - height);
  syncScrollButton();
}

function maybeLoadOlderHistory() {
  if (agentView || historyLoadingMore || !historyHasMore || !historyCursor) return;
  if (threadScroll.scrollTop > 160) return;
  void loadOlderHistory();
}

function loadOlderHistory() {
  if (agentView || !historyHasMore || !historyCursor) return Promise.resolve(false);
  if (historyLoadPromise) return historyLoadPromise;
  const seq = historySeq;
  const cursor = historyCursor;
  const target = historyTarget;
  historyLoadingMore = true;
  const request = (async () => {
    let loaded = false;
    let continueLoading = false;
    await Promise.resolve();
    try {
      const params = new URLSearchParams();
      if (target) params.set("path", target);
      params.set("limit", String(HISTORY_PAGE_SIZE));
      params.set("before", cursor);
      params.set("nav", "0"); // 首屏已有完整导航。
      const response = await fetch(apiUrl("/api/history?" + params.toString()));
      const data = await response.json().catch(() => ({}));
      if (!response.ok) {
        const error = new Error(data.error || "HTTP " + response.status);
        error.code = typeof data.code === "string" ? data.code : "";
        throw error;
      }
      if (seq !== historySeq) return false;
      historyHasMore = Boolean(data.has_more);
      historyCursor = typeof data.cursor === "string" ? data.cursor : null;
      const rows = Array.isArray(data.messages) ? data.messages : [];
      if (rows.length) {
        prependHistory(rows);
        loaded = true;
        continueLoading = historyHasMore &&
          threadScroll.scrollHeight <= threadScroll.clientHeight + 40;
      }
    } catch (error) {
      if (seq === historySeq) {
        if (error.code === "history_cursor_gone") {
          // 游标指向的消息已被回退或编辑删掉, 旧页全部过期, 直接重拉当前会话历史。
          showToast("会话历史已变化，已重新加载");
          showSession(viewPath, { reloadCurrent: true });
          return false;
        }
        if (window.location.protocol !== "file:") {
          showToast("读取更早历史失败: " + error.message, true);
        }
      }
    } finally {
      if (seq === historySeq) {
        historyLoadingMore = false;
        historyLoadPromise = null;
      }
    }
    if (continueLoading && seq === historySeq) {
      const more = await loadOlderHistory();
      return loaded || more;
    }
    return loaded;
  })();
  historyLoadPromise = request;
  return request;
}

async function loadHistory(path, seq) {
  const target = typeof path === "string" ? path : "";
  try {
    const base = target ? "/api/history?path=" + encodeURIComponent(target) : "/api/history";
    const url = base + (base.includes("?") ? "&" : "?") + "limit=" + HISTORY_PAGE_SIZE;
    const response = await fetch(apiUrl(url));
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "HTTP " + response.status);
    if (seq !== historySeq) return 0;
    const resolved = typeof data.path === "string" ? data.path : target;
    viewPath = resolved;
    currentPath = resolved;
    leadBoard.sync();
    fileSession = data.file_session || null;
    composerEl.hidden = Boolean(agentView) || (!resolved && data.file_session === null);
    toolLabels = data.tool_labels || {};
    historyTarget = target;
    historyHasMore = Boolean(data.has_more);
    historyCursor = typeof data.cursor === "string" ? data.cursor : null;
    historyLoadingMore = false;
    historyLoadPromise = null;
    historyNav = Array.isArray(data.nav) ? data.nav : null;
    renderHistory(Array.isArray(data.messages) ? data.messages : [], chatEl, data.running);
    compacting = data.compacting === true;
    if (compacting) {
      if (!chatEl.querySelector('.msg--compaction[data-state="running"]')) {
        appendCompaction({ state: "running" });
      }
      setBusy(true);
      composerHint.textContent = "正在压缩上下文… 点击停止可取消";
    }
    if (data.draft) appendDelta({ delta: data.draft.text, thinking: data.draft.thinking });
    const activity = data.model_activity;
    if (current && activity) {
      const now = Date.now();
      const last = activity.idle_ms == null ? null : now - activity.idle_ms;
      for (const call of activity.calls) current.generating.set(call.index, call);
      startPhase(current, activity.kind, last, now - activity.elapsed_ms);
      refreshLiveStatus(current);
    }
    if (data.running && current && data.issue?.phase === "retrying") setRunIssue(current, data.issue);
    if (data.running || data.draft) setBusy(true);
    if (historyHasMore && threadScroll.scrollHeight <= threadScroll.clientHeight + 40) {
      maybeLoadOlderHistory();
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

let loadingEvents = null;
let historyCutoff = 0;

function onEvent(name, handler) {
  source.addEventListener(name, (event) => {
    if (event.currentTarget !== source) return;
    let data = {};
    try {
      data = JSON.parse(event.data || "{}");
    } catch {
      data = {};
    }
    const id = Number(event.lastEventId);
    lastFrameAt = Date.now();
    if (id) streamCursor = id;
    // 历史消息的游标不覆盖任务树快照。
    if (name === "tasks_changed" || name === "lead") return handler(data);
    if (id && id <= historyCutoff) return;
    if (loadingEvents && name !== "session_changed") {
      loadingEvents.push({ id, apply: () => handler(data) });
    } else {
      handler(data);
    }
  });
}

const workspaces = createWorkspacePicker({
  list: () => getJson("/api/workspaces"),
  open: payload => postJson("/api/workspaces", payload),
  setHidden: (id, hidden) => postJson("/api/workspaces/visibility", { id, hidden }),
  // webkitRelativePath 不提供服务器绝对路径, 目录选择交给本机系统对话框。
  pick: () => postJson("/api/workspaces/pick", {}),
  icon,
});

function apiUrl(path) {
  if (workspaces.id === "main") return path;
  return path + (path.includes("?") ? "&" : "?") + "workspace=" + encodeURIComponent(workspaces.id);
}

let detailedStats = true;
try {
  detailedStats = localStorage.getItem("tao.statsView") !== "compact";
} catch { /* 浏览器禁用了本地存储。 */ }

let sessionStats = null;
const statsState = createStatsPopover();
const statsView = {
  "context-meter": { heading: "", tip: "", rows: [] },
  performance: { heading: "", tip: "", rows: [] },
  usage: { heading: "", tip: "", rows: [] },
};

function fillStatsPopover(id) {
  const view = statsView[id];
  const title = byId("stats-title");
  const total = document.createElement("span");
  total.textContent = view.total;
  title.replaceChildren(view.heading, total);
  if (view.icon) title.prepend(icon(view.icon));
  byId("context-bar").hidden = id !== "context-meter" || !sessionStats.context_window;
  const list = byId("stats-details");
  list.replaceChildren();
  for (const [key, value] of view.rows) {
    if (value == null || value === "") continue;
    const term = document.createElement("dt");
    term.textContent = key;
    const reading = document.createElement("dd");
    reading.textContent = value.toLocaleString();
    list.append(term, reading);
  }
}

function placeStatsPopover() {
  const pop = byId("stats-popover");
  const anchor = pop.parentElement;
  if (!anchor) return;
  const margin = 8;
  pop.style.right = "0px";
  pop.style.left = "auto";
  const rect = pop.getBoundingClientRect();
  if (rect.left < margin) {
    const anchorLeft = anchor.getBoundingClientRect().left;
    pop.style.right = "auto";
    pop.style.left = Math.round(margin - anchorLeft) + "px";
  }
  const next = pop.getBoundingClientRect();
  if (next.right > window.innerWidth - margin) {
    const anchorRight = anchor.getBoundingClientRect().right;
    pop.style.left = "auto";
    pop.style.right = Math.round(anchorRight - (window.innerWidth - margin)) + "px";
  }
}

function syncStatsPopover() {
  const openId = statsState.openId;
  const pop = byId("stats-popover");
  for (const id of Object.keys(statsView)) {
    const button = byId(id);
    const open = openId === id;
    button.setAttribute("aria-expanded", open ? "true" : "false");
    updateStatsTip(id);
  }
  if (!openId) {
    pop.hidden = true;
    hideTip();
    return;
  }
  const anchor = byId(openId).parentElement;
  if (pop.parentElement !== anchor) anchor.append(pop);
  pop.hidden = false;
  hideTip();
  placeStatsPopover();
}

function updateStatsTip(id) {
  const button = byId(id);
  const clipped = button.lastChild?.scrollWidth > button.lastChild?.clientWidth;
  if (!statsState.isOpen(id) && (id === "context-meter" || clipped)) button.dataset.tip = statsView[id].tip;
  else button.removeAttribute("data-tip");
}

function onStatsClick(id) {
  const next = statsState.toggle(id);
  if (next) fillStatsPopover(next);
  syncStatsPopover();
}

function renderStats(stats) {
  sessionStats = stats;
  const bar = byId("session-stats");
  if (!stats?.steps) {
    bar.hidden = true;
    byId("context-meter").parentElement.hidden = true;
    if (statsState.openId) {
      statsState.close();
      syncStatsPopover();
    }
    return;
  }
  const speed = stats.tokens_per_second == null ? "" : stats.tokens_per_second.toFixed(1) + " tok/s";
  const prompt = stats.input + stats.cache_read + stats.cache_write;
  const percent = cachePercent(stats.cache_read, prompt);
  const hit = percent && "缓存命中 " + percent;
  const total = stats.total ? compactTokens(stats.total) + " tokens" : "";
  const counts = stats.turns + " 轮 " + stats.steps + " 步";
  function pill(id, glyph, label, title, value, rows) {
    const button = byId(id);
    const meter = id === "context-meter";
    const interactive = meter || (detailedStats && rows.some(([, v]) => v !== "" && v != null));
    button.hidden = button.parentElement.hidden = !label;
    button.disabled = !interactive;
    if (interactive) button.setAttribute("aria-haspopup", "dialog");
    else button.removeAttribute("aria-haspopup");
    if ((!interactive || !label) && statsState.isOpen(id)) statsState.close();
    const tip = meter ? contextLabel(stats, true) : title + " · " + label;
    Object.assign(statsView[id], { heading: title, tip, rows, total: value, icon: glyph });
    const text = document.createElement("span");
    text.textContent = label;
    const mark = meter ? document.createElement("i") : icon(glyph);
    mark.setAttribute("aria-hidden", "true");
    button.replaceChildren(mark, text);
    button.setAttribute("aria-label", tip);
  }
  const seconds = ms => ms == null ? "" : (ms / 1000).toFixed(2) + " 秒";
  const label = (left, right) => [detailedStats && left, right].filter(Boolean).join(" · ");
  const used = stats.context_tokens;
  const limit = stats.context_window;
  const ratio = limit && used ? Math.min(100, 100 * used / limit) : 0;
  const reading = !used ? "" : limit ? Math.round(ratio) + "%" : compactTokens(used);
  byId("context-meter").style.setProperty("--used", ratio + "%");
  byId("context-bar").style.setProperty("--used", ratio + "%");
  pill("context-meter", null, reading, "上下文已用 " + (limit ? reading : ""),
    used ? compactTokens(used) + (limit ? " / " + compactTokens(limit) : "") : "", [
      ["最近输入（含缓存）", used], ["上下文窗口", limit || null],
    ]);
  pill("performance", "gauge", label(counts, speed), "会话性能", counts, [
    ["模型总耗时", seconds(stats.llm_ms || null)], ["工具累计耗时", seconds(stats.tool_ms || null)],
    ["平均首个输出耗时", seconds(stats.first_token_ms)], ["生成速度", speed],
  ]);
  pill("usage", "database", label(total, hit), "Token 用量", stats.total?.toLocaleString(), [
    ["缓存命中率", percent], ["输入（未缓存）", stats.input],
    ["缓存读取", stats.cache_read], ["缓存写入", stats.cache_write || null], ["输出", stats.output],
  ]);
  bar.hidden = byId("usage").hidden && byId("performance").hidden;
  if (!statsState.openId && !byId("stats-popover").hidden) syncStatsPopover();
  for (const id of Object.keys(statsView)) updateStatsTip(id);
  if (statsState.openId) {
    fillStatsPopover(statsState.openId);
    syncStatsPopover();
  }
}

for (const id of Object.keys(statsView)) {
  byId(id).addEventListener("click", () => onStatsClick(id));
  new ResizeObserver(() => updateStatsTip(id)).observe(byId(id));
}

document.addEventListener("pointerdown", (event) => {
  if (!statsState.openId) return;
  const target = event.target instanceof Node ? event.target : null;
  if (!target) {
    statsState.close();
    syncStatsPopover();
    return;
  }
  const still = statsState.pointerDown({
    inPopover: byId("stats-popover").contains(target),
    onTrigger: target instanceof Element && Boolean(target.closest("#performance, #usage, #context-meter")),
  });
  if (!still) syncStatsPopover();
}, true);

document.addEventListener("keydown", (event) => {
  const closed = statsState.escape(event.key);
  if (!closed) return;
  event.preventDefault();
  event.stopImmediatePropagation();
  syncStatsPopover();
  const trigger = byId(closed);
  if (trigger) trigger.focus({ preventScroll: true });
}, true);

async function postJson(path, payload, signal) {
  const response = await fetch(apiUrl(path), {
    signal,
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
    throw Object.assign(new Error(data.error || "HTTP " + response.status), { status: response.status });
  }
  return data;
}

async function getJson(path, options) {
  const response = await fetch(apiUrl(path), options);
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

function autoGrow() {
  inputEl.style.height = "auto";
  inputEl.style.height = Math.min(inputEl.scrollHeight, 200) + "px";
  syncSkillMirror();
}

/* 附件: 图片与其它文件都进同一张列表, 粘贴、拖拽与文件选择三个入口都汇到 addAttachments. */

function readFileData(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(reader.error || new Error("读取附件失败"));
    reader.readAsDataURL(file);
  });
}

function renderAttachments() {
  attachmentsEl.replaceChildren();
  attachmentsEl.hidden = attachments.length === 0;
  attachments.forEach((item, index) => {
    const wrap = document.createElement("div");
    wrap.className = item.kind === "image" ? "attachment" : "attachment attachment--file";
    if (item.kind === "image") {
      wrap.append(imageButton(item));
    } else {
      const name = document.createElement("span");
      name.className = "attachment__name";
      name.textContent = item.name || "附件";
      name.dataset.tip = item.name || "附件";
      wrap.append(icon("paperclip"), name);
    }
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "attachment__remove";
    remove.setAttribute("aria-label", item.kind === "image" ? "移除图片" : "移除附件");
    remove.textContent = "×";
    remove.addEventListener("click", () => {
      attachments.splice(index, 1);
      renderAttachments();
      inputEl.focus();
    });
    wrap.append(remove);
    attachmentsEl.append(wrap);
  });
  syncSkillMirror();
}

function clearAttachments() {
  attachments = [];
  renderAttachments();
}

async function addAttachments(files) {
  if (readingAttachments) return showToast("附件读取中，请稍后再添加", true);
  const draft = attachments;
  let added = false;
  readingAttachments = true;
  attachButton.disabled = true;
  attachButton.setAttribute("aria-busy", "true");
  try {
    for (const file of Array.from(files || [])) {
      const image = IMAGE_MIMES.has(file.type);
      const kind = image ? "image" : "file";
      if (!file.size) {
        showToast(`${file.name} 是空文件，请重新选择`, true);
        continue;
      }
      if (file.size > (image ? MAX_IMAGE_BYTES : MAX_FILE_BYTES)) {
        showToast(image ? "单张图片不能超过 5MB" : "单个附件不能超过 10MB", true);
        continue;
      }
      if (draft.filter(item => item.kind === kind).length >= (image ? MAX_IMAGES : MAX_FILES)) {
        showToast(image ? "一次最多 4 张图片" : "一次最多 8 个文件", true);
        continue;
      }
      const encoded = draft.reduce((sum, item) => sum + item.data.length, 0);
      if (encoded + 4 * Math.ceil(file.size / 3) >= MAX_REQUEST_BYTES) {
        showToast(`${file.name} 加入后超过单次发送上限，请分开发送`, true);
        continue;
      }
      try {
        const url = await readFileData(file);
        if (draft !== attachments) return;
        draft.push({
          kind,
          data: url.slice(url.indexOf(",") + 1),
          mime_type: file.type || "application/octet-stream",
          name: file.name || (image ? "图片" : "附件"),
        });
        added = true;
        renderAttachments();
      } catch {
        showToast(`读取 ${file.name} 失败，请重新选择`, true);
      }
    }
  } finally {
    readingAttachments = false;
    attachButton.disabled = false;
    attachButton.removeAttribute("aria-busy");
  }
  return added;
}

async function loadCommands() {
  if (!commandsPromise) {
    commandsPromise = fetch(apiUrl("/api/commands"))
      .then((response) => response.json())
      .then((data) => {
        const entries = Array.isArray(data.commands) ? data.commands : [];
        skillNames.clear();
        for (const item of entries) if (item.kind === "skill") skillNames.add(item.name);
        syncSkillMirror();
        return entries;
      })
      .catch(() => []);
  }
  return commandsPromise;
}

function kindLabel(kind) {
  if (kind === "file") return "附件";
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
    name.textContent = slashTypedName(entry);

    const kind = document.createElement("span");
    kind.className = "slash-kind";
    kind.textContent = kindLabel(entry.kind);

    const description = document.createElement("span");
    description.className = "slash-description";
    description.textContent = [entry.argument_hint, entry.description].filter(Boolean).join(" · ");

    row.append(name, kind, description);
    row.addEventListener("mousedown", event => event.preventDefault());
    row.addEventListener("click", () => applyEntry(entry));
    menuEl.append(row);
  });

  menuEl.classList.remove("hidden");
  menuVisible = true;
  inputEl.setAttribute("aria-expanded", "true");
  slashButton.setAttribute("aria-expanded", "true");
  inputEl.setAttribute("aria-activedescendant", "slash-option-0");
}

function menuTargetCurrent() {
  return menuTarget && menuTarget.value === inputEl.value &&
    menuTarget.caret === inputEl.selectionStart && menuTarget.end === inputEl.selectionEnd;
}

async function updateMenu(manual = false) {
  const { value, selectionStart: caret, selectionEnd: end } = inputEl;
  const target = (!manual && fileTarget(value, caret, end)) || slashTarget(value, caret, end, manual);
  hideMenu();
  if (!target) return;
  menuTarget = { ...target, value, caret };
  if (target.token === "@file") {
    return renderMenu([{ kind: "file", name: "@file", description: "选择本地文件 · Enter 或 Tab" }]);
  }
  const pending = menuTarget;
  const entries = await loadCommands();
  if (pending !== menuTarget || !menuTargetCurrent()) return;
  const matches = slashMatches(entries, target.token, target.inline);
  if (matches.length) renderMenu(matches);
  else hideMenu();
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
  menuTarget = null;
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
  if (!menuTargetCurrent()) return hideMenu();
  if (entry.kind === "file") {
    const target = menuTarget;
    hideMenu();
    if (readingAttachments) return showToast("附件读取中，请稍后再添加", true);
    filePick = { ...target, draft: attachments };
    attachmentInput.click();
    return;
  }
  const { start, end, value } = menuTarget;
  let insert = slashInsert(entry);
  if (start && !/\s/.test(value[start - 1])) insert = " " + insert;
  // 已有分隔空格时复用它，光标落在空格之后。
  const reuse = insert.endsWith(" ") && value[end] === " ";
  if (entry.kind === "skill") skillNames.add(entry.name);
  inputEl.setRangeText(insert, start, reuse ? end + 1 : end, "end");
  autoGrow();
  hideMenu();
  inputEl.focus();
}

async function sendCurrent({ promote = false } = {}) {
  if (compacting) return showToast("正在生成历史摘要，请稍后发送");
  if (creatingWorktree || agentView || modeSwitches.some(mode => mode.saving) || approvalSaving) return;
  if (readingAttachments) return showToast("附件读取中，请稍后发送", true);
  const text = inputEl.value.trim();
  const display = draftDisplay && draftDisplay.value.trim() === text ? draftDisplay.display : "";
  const images = attachments
    .filter((item) => item.kind !== "file")
    .map(({ data, mime_type }) => ({ data, mime_type }));
  const files = attachments
    .filter((item) => item.kind === "file")
    .map(({ data, mime_type, name }) => ({ data, mime_type, name }));
  const attached = images.length + files.length;
  if (!text && attached === 0) return;
  if (attached && /^\/(?:help|commands|quit|settings|cmd|compact)(?:\s|$)/.test(text)) {
    hideMenu();
    showToast(`${text.split(/\s/, 1)[0]} 不接收附件，请移除附件或另发消息`, true);
    inputEl.focus();
    return;
  }
  if (/^\/compact(?:\s|$)/.test(text)) {
    hideMenu();
    if (busy || text !== "/compact") {
      showToast("请在本轮结束后单独发送 /compact", true);
      return;
    }
    const seq = historySeq;
    inputEl.value = "";
    autoGrow();
    clearAttachments();
    inputEl.focus();
    compacting = true;
    compactionPending = true;
    setBusy(true);
    composerHint.textContent = "正在压缩上下文… 点击停止可取消";
    const card = appendCompaction({ state: "running" });
    try {
      const data = await postJson("/api/chat", { text });
      if (seq !== historySeq) return;
      card.remove();
      if (typeof data.output === "string" && data.output) showToast(data.output);
      if (data.compaction_applied === true) showSession(viewPath, { reloadCurrent: true });
    } catch (error) {
      if (seq === historySeq) {
        card.remove();
        showToast(error.message, true);
      }
    } finally {
      compactionPending = false;
      if (seq === historySeq) {
        compacting = false;
        setBusy(false);
      }
    }
    return;
  }
  if (/^\/plan(?:\s|$)/.test(text) && (busy || (!attached && text === "/plan"))) {
    showToast(busy ? "等本轮结束后再规划" : "请在 /plan 后写下目标或添加附件", true);
    inputEl.focus();
    return;
  }
  hideMenu();
  if (text === "/settings" || text.startsWith("/settings ")) {
    inputEl.value = "";
    autoGrow();
    await openSettings();
    return;
  }

  if (busy && files.length) return showToast("文件要等这一轮结束后再发", true);
  const draft = worktreeSwitch.ariaChecked === "true" && !busy
    ? { text: inputEl.value, attachments, seq: historySeq } : null;
  inputEl.value = "";
  autoGrow();
  clearAttachments();
  inputEl.focus();
  const sent = await submitMessage(text, images, files, { promote, display });
  if (!sent && draft && draft.seq === historySeq && !inputEl.value && !attachments.length && !readingAttachments) {
    inputEl.value = draft.text;
    attachments = draft.attachments;
    renderAttachments();
    autoGrow();
  }
}

const queueBox = byId("queue");
let queueVersion = 0;
let queueItems = [];

function renderQueue(items) {
  queueVersion++;
  queueItems = items;
  queueBox.hidden = !items.length;
  const old = new Map([...queueBox.children].map(row => [row.dataset.id, row]));
  for (const [index, item] of items.entries()) {
    let row = old.get(item.id);
    old.delete(item.id);
    if (!row) {
      row = document.createElement("div");
      row.className = "queue-row";
      row.dataset.id = item.id;
      const body = document.createElement("span");
      const change = async (action, text) => {
        const seq = historySeq;
        try {
          const result = await postJson("/api/queue", { id: item.id, action, text }, AbortSignal.timeout(15000));
          if (seq === historySeq) renderQueue(result.queued_messages);
          return true;
        } catch (error) {
          showToast("排队操作未完成：" + error.message, true);
          scheduleActivityRefresh(0);
          return false;
        }
      };
      row.append(body, messageButton("编辑", () =>
        editQueuedMessage(row, value => change("edit", value))),
        messageButton("插队", () => change("promote")),
        messageButton("移除", () => change("remove")));
    }
    row.dataset.text = item.text;
    row.dataset.mode = item.mode || "follow_up";
    const promote = row.children[2];
    const promoted = row.dataset.mode === "steer";
    promote.disabled = promoted;
    promote.textContent = promoted ? "插队中" : "插队";
    const images = item.image_count ? `[${item.image_count} 张图片] ` : "";
    renderSkillText(
      row.firstChild,
      (promoted ? "插队中 " : "排队 ") + (index + 1) + " · " + images + item.text,
    );
    if (queueBox.children[index] !== row) queueBox.insertBefore(row, queueBox.children[index] || null);
  }
  for (const row of old.values()) row.remove();
}

function delivery(box, state, text) {
  box.dataset.delivery = state;
  box.querySelector('[role="status"]').textContent = state === "sent" ? "" : text;
}

async function submitMessage(text, images = [], files = [], { promote = false, edit = null, display = "" } = {}) {
  if (creatingWorktree || agentView || (!text && !images.length && !files.length)) return false;
  if (edit && busy) {
    showToast("请等本轮结束后再重新编辑", true);
    return false;
  }
  if (busy && (files.length || /^\/plan(?:\s|$)/.test(text))) {
    showToast("文件和规划命令请等本轮结束后再发", true);
    return false;
  }
  const editId = edit ? edit.dataset.entryId || "" : "";
  if (edit && !editId) {
    showToast("这条消息还没有写入会话, 请刷新后再编辑", true);
    return false;
  }
  const seq = historySeq;
  const wasBusy = busy;
  const steer = !edit && wasBusy && !/^\/(?:cmd(?:\s|$)|(?:help|commands|quit)$)/.test(text);
  const session = !edit && !wasBusy && worktreeSwitch.ariaChecked === "true" ? worktreeSession : null;
  if (edit) trimChatFrom(edit, editId, text);
  const label = typeof display === "string" ? display.trim() : "";
  const box = appendUser(label || text, images, chatEl, true, files);
  if (editId) box.dataset.entryId = editId;
  else if (!steer) liveEntryBox = box;
  if (!wasBusy) setBusy(true);
  const version = queueVersion;
  try {
    const payload = steer ? { text } : { text, interactive: true };
    if (label) payload.display = label;
    if (editId) payload.edit_entry_id = editId;
    if (images.length) payload.images = images;
    if (files.length) payload.files = files;
    if (session) {
      payload.worktree = true;
      payload.worktree_session = session;
      setCreatingWorktree(true);
      delivery(box, "sending", "正在创建 Worktree…");
    }
    const timeout = AbortSignal.timeout(session ? 90000 : 15000);
    const data = await postJson(steer ? "/api/steer" : "/api/chat", payload, timeout);
    if (data?.ok !== true) throw new Error("未收到发送确认");
    if (seq !== historySeq) return true;
    if (data.file_session) fileSession = data.file_session;
    if (data.files?.length) {
      files.splice(0, files.length, ...data.files);
      box.querySelectorAll(".msg__file").forEach((chip, i) => {
        chip.dataset.attachment = files[i].id;
        chip.disabled = false;
      });
    }
    if (steer) {
      box.remove();
      if (promote && data.id) {
        try {
          const promoted = await postJson("/api/queue", { id: data.id, action: "promote" }, AbortSignal.timeout(15000));
          if (seq !== historySeq) return true;
          const queued = promoted?.queued_messages || data.queued_messages;
          if (queued && version === queueVersion) renderQueue(queued);
        } catch (error) {
          if (seq !== historySeq) return true;
          if (data.queued_messages && version === queueVersion) renderQueue(data.queued_messages);
          showToast("插队未完成：" + error.message, true);
        }
      } else if (data.queued_messages && version === queueVersion) {
        renderQueue(data.queued_messages);
      }
      scheduleActivityRefresh(0);
    } else {
      delivery(box, "sent", "");
      if (data.output !== undefined) {
        if (data.output) appendCommandOutput(data.output);
        if (!wasBusy) setBusy(false);
      } else if (!wasBusy) {
        gitVersion++;
        if (worktreeSession) renderGit(null);
        scheduleActivityRefresh(0);
      }
    }
    return true;
  } catch (error) {
    if (seq !== historySeq) return false;
    const message = error.status && error.status !== 504
      ? "发送失败：" + error.message
      : "发送未确认，请检查服务连接和会话记录后再重发";
    if (edit) {
      showToast(message, true);
      showSession(viewPath, { reloadCurrent: true });
      return false;
    }
    if (steer && error.status === 400 && images.length &&
        !inputEl.value && !attachments.length && !readingAttachments) {
      box.remove();
      inputEl.value = text;
      attachments = images.map(image => ({ ...image, kind: "image" }));
      renderAttachments();
      autoGrow();
    } else {
      delivery(box, "failed", message);
    }
    showToast(message, true);
    if (!wasBusy && !current) setBusy(false);
    return false;
  } finally {
    if (session && seq === historySeq) setCreatingWorktree(false);
  }
}

async function abortTurn() {
  try {
    await postJson("/api/abort", {});
  } catch (error) {
    showToast(error.message, true);
    setBusy(false);
  }
}

function updateModelChip(data) {
  const provider = typeof data.provider === "string" ? data.provider : "";
  const model = typeof data.model === "string" ? data.model : "";
  const thinking = typeof data.thinking === "string" ? data.thinking : "";
  modelName.textContent = model || "未配置";
  const full = [provider, model].filter(Boolean).join(" / ");
  settingsButton.dataset.tip = full
    ? `${full}${thinking ? " · 思考 " + thinking : ""} · 点击切换模型与思考`
    : "切换模型与思考模式";
  if (thinking) {
    modelThinking.hidden = false;
    modelThinking.textContent = "思考 " + thinking;
  } else {
    modelThinking.hidden = true;
    modelThinking.textContent = "";
  }
}

let notifiedExtensionErrors = new Set();

function notifyExtensionErrors(data) {
  const rows = data && Array.isArray(data.extension_errors) ? data.extension_errors : [];
  const current = new Set();
  for (const row of rows) {
    if (!row || typeof row.path !== "string" || typeof row.error !== "string") continue;
    const key = row.path + "\u0000" + row.error;
    if (current.has(key)) continue;
    current.add(key);
    if (!notifiedExtensionErrors.has(key)) {
      showToast("扩展加载失败: " + row.path + ": " + row.error, true);
    }
  }
  notifiedExtensionErrors = current;
}

async function loadSettingsSummary() {
  try {
    const seq = historySeq;
    const data = await postJson("/api/settings", {});
    if (seq !== historySeq) return;
    updateModelChip(data);
    syncMode(data);
    syncApproval(data);
    reviews.setLanguage(data.output_language);
    notifyExtensionErrors(data);
  } catch {
    modelName.textContent = "未连接";
  }
}

const MODEL_THINKING_OPTIONS = [
  { value: "off", label: "off", title: "关闭思考" },
  { value: "low", label: "low", title: "低强度思考" },
  { value: "medium", label: "medium", title: "中等强度思考" },
  { value: "high", label: "high", title: "高强度思考" },
];

function modelMenuNote(text) {
  const note = document.createElement("p");
  note.className = "model-menu__empty";
  note.textContent = text;
  return note;
}

function modelMenuGroups(providers, provider, model) {
  const groups = [];
  for (const item of providers) {
    const models = Array.isArray(item.models)
      ? item.models.map((entry) => ({ id: entry.id, label: modelOptionLabel(entry) }))
      : [];
    if (models.length > 0) groups.push({ provider: item.id, models });
  }
  const known = groups.some(
    (group) => group.provider === provider && group.models.some((entry) => entry.id === model),
  );
  if (model && !known) {
    const current = { id: model, label: model };
    const group = groups.find((item) => item.provider === provider);
    if (group) group.models.unshift(current);
    else groups.unshift({ provider, models: [current] });
  }
  return groups;
}

function modelMenuActiveGroup() {
  return (
    modelMenuState.groups.find((group) => group.provider === modelMenuActiveProvider) ||
    modelMenuState.groups.find((group) => group.provider === modelMenuState.provider) ||
    modelMenuState.groups[0] ||
    null
  );
}

function modelMenuButton(label, selected) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "model-menu__item";
  button.setAttribute("aria-pressed", String(selected));
  const text = document.createElement("span");
  text.textContent = label;
  button.append(text, icon("check"));
  return button;
}

function renderModelMenuProviders() {
  const groups = modelMenuState.groups.filter((group) => group.models.length > 0);
  modelMenuProviders.replaceChildren(
    ...groups.map((group) => {
      const name = group.provider || "当前";
      const button = document.createElement("button");
      button.type = "button";
      button.className = "model-menu__provider";
      button.dataset.provider = group.provider;
      button.setAttribute("aria-pressed", String(group.provider === modelMenuActiveProvider));
      button.textContent = name;
      button.disabled = modelMenuSaving;
      button.addEventListener("click", () => {
        if (modelMenuActiveProvider === group.provider) return;
        modelMenuActiveProvider = group.provider;
        modelMenuQuery = "";
        modelMenuSearch.value = "";
        for (const item of modelMenuProviders.children) {
          item.setAttribute("aria-pressed", String(item.dataset.provider === group.provider));
        }
        renderModelMenuModels();
      });
      return button;
    }),
  );
  modelMenuProviders.hidden = groups.length <= 1;
  const total = groups.reduce((sum, group) => sum + group.models.length, 0);
  modelMenuSearch.hidden = total <= 4;
}

function renderModelMenuModels() {
  const group = modelMenuActiveGroup();
  modelMenuModels.replaceChildren();
  if (group === null) {
    modelMenuModels.append(modelMenuNote("没有可选模型"));
    return;
  }
  const query = modelMenuQuery.trim().toLowerCase();
  const entries = query
    ? group.models.filter(
        (entry) =>
          entry.id.toLowerCase().includes(query) || entry.label.toLowerCase().includes(query),
      )
    : group.models;
  if (entries.length === 0) {
    modelMenuModels.append(modelMenuNote("没有匹配的模型"));
    return;
  }
  for (const entry of entries) {
    const selected = group.provider === modelMenuState.provider && entry.id === modelMenuState.model;
    const button = modelMenuButton(entry.label, selected);
    button.dataset.provider = group.provider;
    button.dataset.model = entry.id;
    button.disabled = modelMenuSaving;
    button.addEventListener("click", () => {
      if (selected) {
        closeModelMenu();
        return;
      }
      applyModelMenu({ provider: group.provider, model: entry.id });
    });
    modelMenuModels.append(button);
  }
}

function renderModelMenuThinking() {
  const thinking = modelMenuState.thinking;
  modelMenuThinking.replaceChildren(
    ...MODEL_THINKING_OPTIONS.map((option) => {
      const selected = option.value === thinking;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "model-menu__think";
      button.dataset.thinking = option.value;
      button.dataset.tip = option.title;
      button.setAttribute("aria-pressed", String(selected));
      button.textContent = option.label;
      button.disabled = modelMenuSaving;
      button.addEventListener("click", () => {
        if (selected) {
          closeModelMenu();
          return;
        }
        applyModelMenu({ thinking: option.value });
      });
      return button;
    }),
  );
}

function renderModelMenu() {
  renderModelMenuProviders();
  renderModelMenuModels();
  renderModelMenuThinking();
}

function setModelMenuBusy(value) {
  modelMenuSaving = value;
  for (const control of modelMenu.querySelectorAll("button, input")) control.disabled = value;
}

function positionModelMenu() {
  const rect = settingsButton.getBoundingClientRect();
  const width = Math.min(300, window.innerWidth - 16);
  const left = Math.max(8, Math.min(rect.right - width, window.innerWidth - width - 8));
  const top = rect.bottom + 6;
  const below = window.innerHeight - top - 12;
  const above = rect.top - 12;
  const openAbove = below < 180 && above > below;
  const maxHeight = Math.max(140, Math.min(420, openAbove ? above : below));
  Object.assign(modelMenu.style, {
    width: width + "px",
    left: left + "px",
    top: openAbove ? "auto" : top + "px",
    bottom: openAbove ? window.innerHeight - rect.top + 6 + "px" : "auto",
    maxHeight: maxHeight + "px",
  });
}

function closeModelMenu({ restoreFocus = false } = {}) {
  if (modelMenu.hidden) return;
  modelMenuSeq += 1;
  modelMenu.hidden = true;
  settingsButton.setAttribute("aria-expanded", "false");
  modelMenuError.textContent = "";
  if (restoreFocus && !agentView) settingsButton.focus({ preventScroll: true });
}

async function openModelMenu() {
  if (!modelMenu.hidden) return;
  const seq = ++modelMenuSeq;
  modelMenuError.textContent = "";
  modelMenu.hidden = false;
  settingsButton.setAttribute("aria-expanded", "true");
  modelMenuProviders.hidden = true;
  modelMenuSearch.hidden = true;
  modelMenuModels.replaceChildren(modelMenuNote("正在读取…"));
  modelMenuThinking.replaceChildren();
  positionModelMenu();
  const [settingsResult, catalogResult] = await Promise.allSettled([
    postJson("/api/settings", {}),
    getJson("/api/models"),
  ]);
  if (seq !== modelMenuSeq || modelMenu.hidden) return;
  if (settingsResult.status !== "fulfilled") {
    closeModelMenu();
    showToast(settingsResult.reason?.message || "读取模型设置失败", true);
    return;
  }
  const data = settingsResult.value;
  const catalog = catalogResult.status === "fulfilled" ? catalogResult.value : null;
  if (catalog !== null) settingsProviders = normalizeProviders(catalog);
  const provider = typeof data.provider === "string" ? data.provider : "";
  const model = typeof data.model === "string" ? data.model : "";
  const thinking = typeof data.thinking === "string" ? data.thinking : "";
  const groups = modelMenuGroups(settingsProviders, provider, model);
  modelMenuState = { provider, model, thinking, groups };
  modelMenuActiveProvider = groups.some((group) => group.provider === provider)
    ? provider
    : groups[0]?.provider || "";
  modelMenuQuery = "";
  modelMenuSearch.value = "";
  updateModelChip(data);
  renderModelMenu();
  positionModelMenu();
  const target =
    modelMenu.querySelector('.model-menu__item[aria-pressed="true"]') ||
    modelMenu.querySelector(".model-menu__item:not(:disabled)") ||
    modelMenu.querySelector('.model-menu__think[aria-pressed="true"]');
  target?.focus({ preventScroll: true });
}

async function applyModelMenu(payload) {
  if (modelMenuSaving) return;
  setModelMenuBusy(true);
  modelMenuError.textContent = "";
  try {
    const data = await postJson("/api/settings", payload);
    modelMenuState = {
      ...modelMenuState,
      provider: typeof data.provider === "string" ? data.provider : "",
      model: typeof data.model === "string" ? data.model : "",
      thinking: typeof data.thinking === "string" ? data.thinking : "",
    };
    updateModelChip(data);
    modelMenuSaving = false;
    renderModelMenu();
    const target = "thinking" in payload
      ? modelMenu.querySelector(`.model-menu__think[data-thinking="${payload.thinking}"]`)
      : modelMenu.querySelector('.model-menu__item[aria-pressed="true"]');
    target?.focus({ preventScroll: true });
  } catch (error) {
    modelMenuError.textContent = error.message;
  } finally {
    setModelMenuBusy(false);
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
      api: item.api || "openai-completions",
      base_url: typeof item.base_url === "string" ? item.base_url : "",
      api_key_env:
        typeof item.api_key_env === "string" && item.api_key_env ? item.api_key_env : null,
      has_api_key: item.has_api_key === true,
      builtin: item.builtin === true,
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
          reasoning_field: model.reasoning_field ?? null,
          extra_body:
            model.extra_body && typeof model.extra_body === "object" && !Array.isArray(model.extra_body)
              ? model.extra_body
              : null,
        })),
    });
  }
  return providers;
}

// 焦点留在按钮上。方向键只移动高亮，确认后才触发联动。
function createPicker(button, signal) {
  const panel = button.closest("dialog");
  const caption = document.createElement("span");
  button.append(caption, icon("chevron"));
  const list = document.createElement("div");
  list.id = button.id + "-options";
  list.className = "picker-list";
  list.setAttribute("role", "listbox");
  list.setAttribute("aria-label", button.getAttribute("aria-label") || button.labels[0].textContent);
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
    const width = panel ? rect.width : Math.min(window.innerWidth - 20, 180);
    Object.assign(list.style, {
      width: width + "px",
      left: Math.min(rect.left, window.innerWidth - width - 10) + "px",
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
  panel?.addEventListener("close", close, { signal });
  panel?.addEventListener("scroll", close, { capture: true, signal });
  window.addEventListener("resize", close, { signal });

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
      if (item.title) row.dataset.tip = item.title;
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

const approvalPicker = byId("approval");
const defaultApproval = byId("default-approval");
const workspaceApproval = byId("workspace-approval");
const fillApproval = createPicker(approvalPicker);
const fillDefaultApproval = createPicker(defaultApproval);
const fillWorkspaceApproval = createPicker(workspaceApproval);
const approvalOptions = [
  { value: "read-only", label: "只读", title: "不允许写文件和执行命令" },
  { value: "workspace-write", label: "工作区放行", title: "工作区内完全放行，工作区外非读取操作直接拒绝" },
  { value: "bypass", label: "完全放开", title: "跳过审批，不询问也不拦截敏感命令" },
  { value: "auto-review", label: "自动审批", title: "AI 审批，仅高危操作询问用户，可能误放行且额外消耗模型额度" },
];
const compatibleApprovals = [
  { value: "ask", label: "按需审批", title: "写文件和执行命令前询问，确认后执行" },
  { value: "allow", label: "自动允许", title: "自动执行普通命令并修改文件，敏感命令仍需确认" },
];
const legacyApprovals = { "full-access": "bypass", "danger-full-access": "bypass" };

function approvalMode(value) {
  return legacyApprovals[value] || value;
}

function approvalChoices(mode, enabled, inherited, parent) {
  const primary = approvalOptions.filter(item =>
    item.value !== "auto-review" || enabled || mode === "auto-review");
  const choices = primary.concat(compatibleApprovals.filter(item => item.value === mode));
  if (inherited) {
    const source = approvalOptions.concat(compatibleApprovals).find(item => item.value === inherited);
    choices.unshift({
      value: "inherit", label: "继承 · " + (source?.label || inherited),
      title: "继承" + parent + "审批模式，" + (source?.title || inherited),
    });
  }
  return choices;
}

function renderApprovalDefaults(globalMode, workspaceMode, locked) {
  const enabled = byId("auto-review").checked;
  fillDefaultApproval(approvalChoices(globalMode, enabled), globalMode);
  fillWorkspaceApproval(approvalChoices(workspaceMode, enabled, globalMode, "全局"), workspaceMode);
  defaultApproval.disabled = workspaceApproval.disabled = locked;
}

for (const control of [defaultApproval, byId("auto-review")]) {
  control.addEventListener("change", () => {
    renderApprovalDefaults(defaultApproval.value, workspaceApproval.value, defaultApproval.disabled);
  });
}

let approvalLocked = true;
let approvalSaving = false;
let currentApproval;

function syncApproval(data) {
  toolLabels = data.tool_labels || {};
  approvalLocked = data.approval_locked;
  const effective = approvalMode(data.pending_approval || data.approval);
  const value = approvalLocked ? effective : approvalMode(data.session_approval) || effective;
  const inherited = data.workspace_approval === "inherit" ? data.default_approval : data.workspace_approval;
  const choices = approvalChoices(value, data.auto_review, approvalMode(inherited), "工作区");
  currentApproval = { choices, value };
  fillApproval(choices, value);
  approvalPicker.disabled = approvalLocked || approvalSaving;
  approvalPicker.dataset.mode = approvalMode(data.approval);
  approvalPicker.dataset.tip = data.pending_approval ? "本轮和后台任务结束后切换审批模式" : approvalLocked ? "启动配置已锁定审批模式" :
    choices.find(item => item.value === value)?.title || "当前会话审批模式";
}

approvalPicker.addEventListener("change", async () => {
  const seq = historySeq;
  approvalSaving = true;
  approvalPicker.disabled = true;
  try {
    const data = await postJson("/api/settings", {
      approval: approvalPicker.value, session_id: fileSession,
    });
    if (seq !== historySeq) return;
    syncApproval(data);
    syncMode(data);
    if (data.pending_approval) showToast("本轮沿用原审批模式，新设置在本轮和后台任务结束后生效");
    scheduleActivityRefresh(0);
  } catch (error) {
    if (seq === historySeq) {
      fillApproval(currentApproval.choices, currentApproval.value);
      showToast(error.message, true);
    }
  } finally {
    approvalSaving = false;
    approvalPicker.disabled = approvalLocked;
  }
});

const fillProviders = createPicker(providerEl);
const fillModels = createPicker(modelEl);
const fillThinking = createPicker(thinkingEl);
const fillStatsView = createPicker(byId("stats-view"));
const fillFormats = createPicker(byId("sse-format"));
const fillWorktree = createPicker(byId("worktree-location"));
const fillOutputLanguage = createPicker(byId("output-language"));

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

const fileCategories = {
  code: "代码", image: "图片", document: "文档", audio: "音频",
  video: "视频", archive: "压缩包", text: "文本",
};
let fileSettings = null;

function openFileSettings() {
  if (!settingsPanel.open) return openSettings("files");
  selectSettingsTab("files");
  byId("settings-tab-files").focus();
  return fileSettings.ready;
}

async function loadFileSettings(state) {
  const status = byId("file-settings-status");
  const fields = byId("file-settings-fields");
  const retry = byId("file-settings-retry");
  fields.hidden = retry.hidden = true;
  status.textContent = "正在加载文件设置…";
  try {
    const config = await postJson("/api/files/settings", {}, AbortSignal.timeout(15000));
    if (state !== fileSettings) return;
    state.config = config;
    state.initial = JSON.stringify(config);
    renderFileSettings(state);
    fields.hidden = false;
    status.textContent = "";
  } catch (error) {
    if (state !== fileSettings) return;
    state.config = null;
    status.textContent = "文件设置加载失败：" + error.message;
    retry.hidden = false;
    retry.onclick = () => { state.ready = loadFileSettings(state); };
  }
}

function renderFileSettings(state) {
  const config = state.config;
  const extensions = byId("file-extensions");
  const input = byId("file-extension");
  const status = byId("file-settings-status");
  const fields = byId("file-settings-fields");
  const opening = byId("file-opening");
  const categories = byId("file-categories");
  state.pickers?.abort();
  state.pickers = new AbortController();
  opening.replaceChildren();
  extensions.replaceChildren();
  categories.replaceChildren();

  function addRow(parent, key, label) {
    const values = parent === opening ? config : config.rules;
    const row = document.createElement("div");
    row.className = "field";
    const title = document.createElement("label");
    title.textContent = label;
    const controls = document.createElement("div");
    controls.className = "file-rule";
    const select = document.createElement("button");
    select.type = "button";
    select.className = "picker";
    select.setAttribute("role", "combobox");
    title.htmlFor = select.id = "file-rule-" + key;
    const path = document.createElement("small");
    path.id = select.id + "-path";
    select.setAttribute("aria-describedby", path.id);
    controls.append(select);
    row.append(title, controls);
    parent.append(row);
    const fill = createPicker(select, state.pickers.signal);
    function update() {
      const value = values[key] ?? "";
      const choices = [];
      if (parent === categories) choices.push({ label: "跟随默认", value: "" });
      choices.push(key === "fallback" ? { label: "手动打开", value: "ask" } : { label: "内置预览", value: "preview" });
      choices.push({ label: "系统默认应用", value: "system" });
      const custom = !choices.some(option => option.value === value);
      path.textContent = custom ? value : "";
      path.hidden = !custom;
      if (custom) choices.push({ label: value.split(/[\\/]/).pop(), value });
      choices.push({ label: custom ? "更换应用…" : "选择应用…", value: "pick" });
      fill(choices, value);
    }
    select.onchange = async () => {
      let value = select.value;
      status.textContent = "";
      if (value === "pick") {
        update();
        fields.inert = settingsSave.disabled = true;
        status.textContent = "正在选择应用…";
        try {
          const result = await postJson("/api/files/pick", {});
          if (state !== fileSettings) return;
          status.textContent = "";
          if (!result.path) return;
          value = result.path;
        } catch (error) {
          if (state === fileSettings) status.textContent = "选择应用失败：" + error.message;
          return;
        } finally {
          if (state === fileSettings) {
            fields.inert = settingsSave.disabled = false;
            select.focus();
          }
        }
      }
      if (value) values[key] = value;
      else delete values[key];
      update();
    };
    update();
    if (parent === extensions) {
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "btn btn--ghost";
      remove.textContent = "移除";
      remove.setAttribute("aria-label", "移除 " + key + " 规则");
      remove.onclick = () => {
        delete values[key];
        row.remove();
        input.focus();
      };
      controls.append(remove);
    }
    controls.append(path);
    return select;
  }

  addRow(opening, "default", "默认打开方式");
  addRow(opening, "fallback", "无法预览时");
  for (const key of Object.keys(config.rules)) {
    if (key.startsWith(".")) addRow(extensions, key, key);
  }
  for (const [key, label] of Object.entries(fileCategories)) addRow(categories, key, label);
  input.value = "";
  input.setCustomValidity("");
  input.oninput = () => input.setCustomValidity("");
  byId("file-extension-form").onsubmit = (event) => {
    event.preventDefault();
    const key = "." + input.value.trim().toLowerCase().replace(/^\./, "");
    if (!/^\.[\p{L}\p{N}_+-]+(?:\.[\p{L}\p{N}_+-]+)*$/u.test(key)) {
      input.setCustomValidity("请输入扩展名，例如 .pdf");
      input.reportValidity();
      return;
    }
    input.value = "";
    if (Object.hasOwn(config.rules, key)) {
      byId("file-rule-" + key).focus();
      return;
    }
    config.rules[key] = config.default;
    addRow(extensions, key, key).focus();
  };
}

function selectSettingsTab(name) {
  settingsTab = Object.hasOwn(settingsPanes, name) ? name : "general";
  if (settingsTab === "files" && !fileSettings) {
    fileSettings = {};
    fileSettings.ready = loadFileSettings(fileSettings);
  }
  for (const tab of settingsTabs) {
    const active = tab.dataset.settingsTab === settingsTab;
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
  }
  for (const [key, pane] of Object.entries(settingsPanes)) {
    pane.hidden = key !== settingsTab;
  }
  settingsTitle.textContent = { general: "常规", models: "模型", files: "文件打开方式" }[settingsTab];
  settingsBody.scrollTop = 0;
}

async function openSettings(tab = "general") {
  settingsError.textContent = "";
  try {
    const [settingsResult, catalogResult] = await Promise.allSettled([
      postJson("/api/settings", {}),
      getJson("/api/models"),
    ]);
    if (settingsResult.status !== "fulfilled") throw settingsResult.reason;
    const data = settingsResult.value;
    /* 模型配置读不到时仍允许看当前值; 下拉里保留当前 provider/model. */
    const catalog = catalogResult.status === "fulfilled" ? catalogResult.value : null;
    settingsProviders = normalizeProviders(catalog);
    const provider = typeof data.provider === "string" ? data.provider : "";
    const model = typeof data.model === "string" ? data.model : "";
    renderSettingsSelections(provider, model);
    fillFormats(data.formats.map((value) => ({ value, label: value })), data.format);
    const outputLanguage = byId("output-language");
    fillOutputLanguage([
      { value: "auto", label: "跟随用户" },
      { value: "zh", label: "中文" },
      { value: "en", label: "English" },
    ], data.output_language || "auto");
    outputLanguage.dataset.initial = data.output_language || "auto";
    const worktreeLocation = byId("worktree-location");
    fillWorktree([
      { value: "workspace", label: "工作区 .worktree", title: "放在仓库根目录的 .worktree" },
      { value: "home", label: "用户目录 ~/.tao-worktrees", title: "放在用户目录的 .tao-worktrees" },
    ], data.worktree || "workspace");
    worktreeLocation.dataset.initial = data.worktree || "workspace";
    fillStatsView([
      { value: "compact", label: "简洁" },
      { value: "detailed", label: "详细" },
    ], detailedStats ? "detailed" : "compact");
    const sandboxToggle = byId("sandbox");
    sandboxToggle.checked = data.pending_sandbox ?? data.sandbox ?? data.default_sandbox;
    sandboxToggle.dataset.initial = sandboxToggle.checked ? "1" : "0";
    const autoTitleToggle = settingsPanel.querySelector('[data-setting="auto_title"]');
    const autoTitleRounds = settingsPanel.querySelector('[data-setting="auto_title_rounds"]');
    autoTitleToggle.checked = data.auto_title === true;
    autoTitleToggle.dataset.initial = autoTitleToggle.checked ? "1" : "0";
    autoTitleRounds.value = String(data.auto_title_rounds ?? 3);
    autoTitleRounds.dataset.initial = autoTitleRounds.value;
    const autoReviewToggle = settingsPanel.querySelector('[data-setting="auto_review"]');
    autoReviewToggle.checked = data.auto_review === true;
    autoReviewToggle.dataset.initial = autoReviewToggle.checked ? "1" : "0";
    defaultApproval.dataset.initial = approvalMode(data.default_approval) || "workspace-write";
    workspaceApproval.dataset.initial = approvalMode(data.workspace_approval) || "inherit";
    renderApprovalDefaults(defaultApproval.dataset.initial, workspaceApproval.dataset.initial, data.approval_locked);
    fillThinking(
      ["", "off", "low", "medium", "high"].map((value) => ({ value, label: value || "未指定" })),
      data.thinking || "",
    );

    modelsLoaded = catalog !== null;
    modelsDirty = false;
    modelsExpandedKey = null;
    modelsRemovedProviders = [];
    modelsDraftSeq = 0;
    if (catalog !== null) {
      const current =
        catalog.current && typeof catalog.current === "object" ? catalog.current : {};
      modelsCurrent = {
        provider: typeof current.provider === "string" ? current.provider : "",
        model: typeof current.model === "string" ? current.model : "",
      };
      modelsDraft = cloneModelsProviders(normalizeProviders(catalog), modelsCurrent);
    } else {
      modelsCurrent = { provider: "", model: "" };
      modelsDraft = [];
    }
    renderModelsPanel();

    updateModelChip(data);
    syncApproval(data);
    fileSettings?.pickers?.abort();
    fileSettings = null;
    settingsPanes.files.inert = false;
    byId("file-settings-fields").inert = settingsSave.disabled = false;
    settingsSave.textContent = "保存";
    selectSettingsTab(tab);
    if (!settingsPanel.open) settingsPanel.showModal();
    if (settingsTab === "files") {
      byId("settings-tab-files").focus();
      await fileSettings.ready;
    }
  } catch (error) {
    showToast(error.message, true);
  }
}

function collectModelsPayload() {
  const seenProviders = new Map();
  const prepared = [];
  for (const provider of modelsDraft) {
    const providerId = String(provider.id || "").trim();
    if (!providerId) {
      return {
        error: "供应商 ID 不能为空",
        providerKey: provider.key,
        focus: { selector: ".provider-card__id" },
      };
    }
    if (seenProviders.has(providerId)) {
      const existing = seenProviders.get(providerId);
      const target = provider.is_new ? provider : existing;
      return {
        error: `供应商 ID ${providerId} 重复`,
        providerKey: target.key,
        focus: { selector: target.is_new ? ".provider-card__id" : ".provider-card__head" },
      };
    }
    seenProviders.set(providerId, provider);
    const baseUrl = String(provider.base_url || "").trim();
    if (!baseUrl) {
      return {
        error: `供应商 ${providerId} 的 Base URL 不能为空`,
        providerKey: provider.key,
        focus: { selector: ".provider-card__base-url" },
      };
    }
    prepared.push({ provider, providerId, baseUrl });
  }
  const providers = [];
  for (const { provider, providerId, baseUrl } of prepared) {
    if ((provider.is_new || !provider.builtin) && provider.models.length === 0) {
      return {
        error: `供应商 ${providerId} 至少需要一个模型`,
        providerKey: provider.key,
        focus: { selector: ".models-add" },
      };
    }
    const models = [];
    const seen = new Set();
    for (let index = 0; index < provider.models.length; index += 1) {
      const model = provider.models[index];
      const id = String(model.id || "").trim();
      if (!id) {
        return {
          error: "模型 ID 不能为空",
          providerKey: provider.key,
          focus: { selector: ".model-card__id", index },
        };
      }
      if (seen.has(id)) {
        return {
          error: `provider ${providerId} 的模型 ID ${id} 重复`,
          providerKey: provider.key,
          focus: { selector: ".model-card__id", index },
        };
      }
      seen.add(id);
      const contextText =
        model.context_text == null ? formatTokens(model.context_window) : model.context_text;
      const maxText =
        model.max_text == null ? formatTokens(model.max_output) : model.max_text;
      const context = parseTokens(contextText);
      const maxOutput = parseTokens(maxText);
      if (context == null) {
        return {
          error: `${id} 的上下文窗口必须是正整数，可写 1M 或 1000000`,
          providerKey: provider.key,
          focus: { selector: ".model-card__context", index },
        };
      }
      if (maxOutput == null) {
        return {
          error: `${id} 的最大输出 token 数必须是正整数`,
          providerKey: provider.key,
          focus: { selector: ".model-card__max", index },
        };
      }
      if (model.input.length === 0) {
        return {
          error: `${id} 至少选择一种输入类型`,
          providerKey: provider.key,
          focus: { selector: ".model-card__check input", index },
        };
      }
      const extraBody = parseExtraBody(model.extra_body_text, model.extra_body);
      if (extraBody.error) {
        return {
          error: `${id} 的额外请求体${extraBody.error}`,
          providerKey: provider.key,
          focus: { selector: ".model-card__extra-body", index },
        };
      }
      models.push({
        id,
        name: String(model.name || "").trim() || null,
        context_window: context,
        max_output: maxOutput,
        input: model.input,
        reasoning: !!model.reasoning,
        reasoning_field: model.reasoning_field,
        extra_body: extraBody.value,
      });
    }
    const entry = { id: providerId, api: provider.api, base_url: baseUrl, models };
    const apiKey = String(provider.api_key_text || "").trim();
    if (apiKey) entry.api_key = apiKey;
    providers.push(entry);
  }
  const submittedIds = new Set(providers.map((item) => item.id));
  const removed = modelsRemovedProviders.filter((id) => !submittedIds.has(id));
  const payload = { providers };
  if (removed.length > 0) payload.removed_providers = removed;
  return { payload };
}

function focusProviderIssue(providerKey, focus) {
  if (!providerKey) return;
  modelsExpandedKey = providerKey;
  const provider = modelsDraft.find((item) => item.key === providerKey);
  if (provider && focus && focus.index != null && provider.models[focus.index]) {
    provider.models[focus.index].collapsed = false;
  }
  renderModelsPanel();
  const card = providerCardEl(providerKey);
  if (!card) return;
  let target = null;
  if (focus && focus.index != null) {
    const model = card.querySelectorAll(".model-card")[focus.index];
    target = model ? model.querySelector(focus.selector) : null;
  } else if (focus && focus.selector) {
    target = card.querySelector(focus.selector);
  }
  if (target instanceof HTMLElement) {
    target.scrollIntoView({ block: "nearest" });
    target.focus({ preventScroll: true });
  }
}

async function saveSettings() {
  if (settingsSave.disabled) return;
  settingsError.textContent = "";
  let modelsPayload = null;
  if (modelsDirty) {
    const collected = collectModelsPayload();
    if (collected.error) {
      settingsError.textContent = collected.error;
      selectSettingsTab("models");
      focusProviderIssue(collected.providerKey, collected.focus);
      return;
    }
    modelsPayload = collected.payload;
  }
  settingsSave.disabled = true;
  settingsSave.textContent = "保存中…";
  const payload = { provider: providerEl.value.trim(), model: modelEl.value.trim() };
  payload.format = byId("sse-format").value;
  if (!defaultApproval.disabled && defaultApproval.value !== defaultApproval.dataset.initial) {
    payload.default_approval = defaultApproval.value;
  }
  if (!workspaceApproval.disabled && workspaceApproval.value !== workspaceApproval.dataset.initial) {
    payload.workspace_approval = workspaceApproval.value;
  }
  if (thinkingEl.value) payload.thinking = thinkingEl.value;
  const worktreeLocation = byId("worktree-location");
  if (worktreeLocation.value !== worktreeLocation.dataset.initial) {
    payload.worktree = worktreeLocation.value;
  }
  const outputLanguage = byId("output-language");
  if (outputLanguage.value !== outputLanguage.dataset.initial) {
    payload.output_language = outputLanguage.value;
  }
  const sandbox = byId("sandbox");
  if (sandbox.checked !== (sandbox.dataset.initial === "1")) payload.sandbox = sandbox.checked;
  const autoTitle = settingsPanel.querySelector('[data-setting="auto_title"]');
  const autoTitleRounds = settingsPanel.querySelector('[data-setting="auto_title_rounds"]');
  const rounds = Number(autoTitleRounds.value);
  if (!Number.isInteger(rounds) || rounds < 1 || rounds > 99) {
    settingsSave.disabled = false;
    settingsSave.textContent = "保存";
    settingsError.textContent = "自动更新标题轮数应为 1 到 99 的整数";
    selectSettingsTab("general");
    autoTitleRounds.focus();
    return;
  }
  if (autoTitle.checked !== (autoTitle.dataset.initial === "1")) {
    payload.auto_title = autoTitle.checked;
  }
  if (autoTitleRounds.value !== autoTitleRounds.dataset.initial) {
    payload.auto_title_rounds = rounds;
  }
  const autoReview = settingsPanel.querySelector('[data-setting="auto_review"]');
  if (autoReview.checked !== (autoReview.dataset.initial === "1")) {
    payload.auto_review = autoReview.checked;
  }
  const viewer = settingsPanel.querySelector('[data-setting="file_viewer"]');
  const draft = fileSettings;
  viewer.inert = true;
  try {
    if (draft?.config && JSON.stringify(draft.config) !== draft.initial) {
      try {
        const saved = await postJson("/api/files/settings", { settings: draft.config }, AbortSignal.timeout(15000));
        if (draft !== fileSettings || !settingsPanel.open) return;
        draft.config = saved;
        draft.initial = JSON.stringify(saved);
        renderFileSettings(draft);
      } catch (error) {
        if (draft !== fileSettings || !settingsPanel.open) return;
        selectSettingsTab("files");
        throw new Error("文件设置保存失败：" + error.message);
      }
    }
    if (modelsPayload !== null) {
      await postJson("/api/models", modelsPayload);
      modelsDirty = false;
      modelsRemovedProviders = [];
    }
    const data = await postJson("/api/settings", payload);
    updateModelChip(data);
    syncApproval(data);
    reviews.setLanguage(data.output_language);
    detailedStats = byId("stats-view").value === "detailed";
    try {
      localStorage.setItem("tao.statsView", byId("stats-view").value);
    } catch { /* 仅本次生效。 */ }
    renderStats(sessionStats);
    settingsPanel.close();
    if (payload.default_approval || payload.workspace_approval) {
      syncMode(data);
      showToast(data.pending_approval ? "审批模式已保存，本轮和后台任务结束后生效" : "审批模式已保存");
      return;
    }
    if (data.pending_sandbox === true || data.pending_sandbox === false) {
      showToast("本轮沿用原沙箱设置，新设置在本轮和后台任务结束后生效");
      return;
    }
    showToast(
      "设置已更新：" +
        data.provider +
        " / " +
        data.model +
        (data.thinking ? "，思考 " + data.thinking : "") +
        (data.sandbox ? "，沙箱开" : "，沙箱关"),
    );
  } catch (error) {
    settingsError.textContent = error.message;
  } finally {
    if (!draft || draft === fileSettings) {
      viewer.inert = false;
      settingsSave.disabled = false;
      settingsSave.textContent = "保存";
    }
  }
}

function formatTokens(value) {
  if (!Number.isFinite(value)) return "";
  if (value >= 1_000_000 && value % 1_000_000 === 0) return value / 1_000_000 + "M";
  if (value >= 1_000 && value % 1_000 === 0) return value / 1_000 + "K";
  return String(value);
}

function formatExtraBody(value) {
  if (!value || typeof value !== "object" || Array.isArray(value)) return "";
  return JSON.stringify(value, null, 2);
}

function parseExtraBody(text, fallback) {
  if (text == null) return { value: fallback ?? null };
  const cleaned = String(text).trim();
  if (!cleaned) return { value: null };
  try {
    const parsed = JSON.parse(cleaned);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return { error: "必须是 JSON 对象" };
    }
    return { value: parsed };
  } catch {
    return { error: "不是合法 JSON" };
  }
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
    key: provider.id,
    id: provider.id,
    api: provider.api,
    base_url: provider.base_url || "",
    api_key_env: provider.api_key_env || null,
    has_api_key: !!provider.has_api_key,
    builtin: !!provider.builtin,
    is_new: false,
    api_key_text: "",
    models: provider.models.map((model) => ({
      id: model.id,
      name: model.name || "",
      context_window: model.context_window,
      max_output: model.max_output,
      input: [...model.input],
      reasoning: !!model.reasoning,
      reasoning_field: model.reasoning_field,
      extra_body: model.extra_body ?? null,
      extra_body_text: formatExtraBody(model.extra_body),
      collapsed: true,
      context_text: null,
      max_text: null,
      locked: current.provider === provider.id && current.model === model.id,
    })),
  }));
}

function providerCardEl(key) {
  return (
    Array.from(providersListEl.querySelectorAll(".provider-card")).find(
      (card) => card.dataset.key === key,
    ) || null
  );
}

function apiKeyPlaceholder(provider) {
  if (provider.is_new) return "可选，支持 $ENV，留空无需鉴权";
  if (provider.api_key_env) return `已配置环境变量 $${provider.api_key_env}，留空保持不变`;
  if (provider.has_api_key) return "已配置，留空保持不变";
  return "未配置，留空无需鉴权";
}

function providerField(labelText, input) {
  const wrap = document.createElement(input.matches(".picker") ? "div" : "label");
  wrap.className = "provider-card__field";
  const text = document.createElement("span");
  text.textContent = labelText;
  wrap.append(text, input);
  return wrap;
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

function modelCard(provider, model, index) {
  const card = document.createElement("div");
  card.className = "model-card" + (model.collapsed ? " is-collapsed" : "");
  card.dataset.index = String(index);

  const head = document.createElement("div");
  head.className = "model-card__head";
  const idInput = textInput("model-card__id", model.id, "模型 ID");
  idInput.placeholder = "模型 ID";
  idInput.disabled = model.locked;
  if (model.locked) idInput.dataset.tip = "当前模型不能改名，请先在上方切换当前模型";
  idInput.addEventListener("input", () => {
    model.id = idInput.value;
    modelsDirty = true;
  });
  const nameInput = textInput("model-card__name", model.name, "显示名称");
  nameInput.placeholder = "显示名称（可选）";
  nameInput.addEventListener("input", () => {
    model.name = nameInput.value;
    modelsDirty = true;
  });

  const toggle = document.createElement("button");
  toggle.type = "button";
  toggle.className = "icon-btn model-card__toggle";
  const toggleLabel = model.collapsed ? "展开" : "收起";
  toggle.dataset.tip = toggleLabel;
  toggle.setAttribute("aria-label", toggleLabel);
  toggle.setAttribute("aria-expanded", String(!model.collapsed));
  toggle.append(icon("chevron"));
  toggle.addEventListener("click", () => {
    model.collapsed = !model.collapsed;
    card.classList.toggle("is-collapsed", model.collapsed);
    const toggleLabel = model.collapsed ? "展开" : "收起";
    toggle.dataset.tip = toggleLabel;
    toggle.setAttribute("aria-label", toggleLabel);
    toggle.setAttribute("aria-expanded", String(!model.collapsed));
  });

  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "icon-btn model-card__remove";
  const removeLabel = model.locked ? "当前模型不能删除，请先切换模型" : "删除模型";
  remove.dataset.tip = removeLabel;
  remove.setAttribute("aria-label", removeLabel);
  remove.disabled = model.locked;
  remove.append(icon("trash"));
  remove.addEventListener("click", () => {
    provider.models.splice(index, 1);
    modelsDirty = true;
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
    modelsDirty = true;
  });
  const maxInput = textInput(
    "model-card__max",
    model.max_text ?? formatTokens(model.max_output),
    "最大输出 token 数",
  );
  maxInput.placeholder = "例如 8192";
  maxInput.addEventListener("input", () => {
    model.max_text = maxInput.value;
    modelsDirty = true;
  });
  row.append(
    modelField("上下文窗口", contextInput),
    modelField("最大输出 token 数", maxInput),
  );

  const replayInput = textInput(
    "model-card__reasoning-field",
    model.reasoning_field,
    "思考回放字段",
  );
  replayInput.placeholder = "例如 reasoning_content，留空将思考合入正文";
  replayInput.addEventListener("input", () => {
    model.reasoning_field = replayInput.value.trim() || null;
    modelsDirty = true;
  });
  const replayField = modelField("思考回放字段", replayInput);
  replayField.classList.add("model-card__replay");
  if (provider.api !== "anthropic-messages") row.append(replayField);

  const extraInput = document.createElement("textarea");
  extraInput.className = "model-card__extra-body";
  extraInput.rows = 4;
  extraInput.spellcheck = false;
  extraInput.placeholder = '例如 {"enable_thinking": true}，留空表示不追加';
  extraInput.value = model.extra_body_text ?? formatExtraBody(model.extra_body);
  extraInput.setAttribute("aria-label", "额外请求体");
  extraInput.addEventListener("input", () => {
    model.extra_body_text = extraInput.value;
    modelsDirty = true;
  });
  const extraField = modelField("额外请求体", extraInput);
  extraField.classList.add("model-card__extra");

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
    modelsDirty = true;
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
  const helpTip = provider.api === "anthropic-messages"
    ? "仅在模型支持自适应思考和 output_config.effort 时开启。"
    : "开启后该模型支持思考档位；关闭时 thinking 不向供应商发送档位参数。";
  help.dataset.tip = helpTip;
  help.setAttribute("aria-label", helpTip);
  reasoningLabel.append(reasoningText, help);

  const switchLabel = document.createElement("label");
  switchLabel.className = "switch";
  switchLabel.dataset.tip = "启用思考档位";
  const reasonInput = document.createElement("input");
  reasonInput.type = "checkbox";
  reasonInput.className = "model-card__reason";
  reasonInput.checked = model.reasoning;
  reasonInput.setAttribute("aria-label", "推理等级");
  reasonInput.addEventListener("change", () => {
    model.reasoning = reasonInput.checked;
    modelsDirty = true;
  });
  const track = document.createElement("span");
  track.className = "switch__track";
  switchLabel.append(reasonInput, track);
  reasoning.append(reasoningLabel, switchLabel);

  body.append(row, extraField, inputsField, reasoning);
  card.append(head, body);
  return card;
}

function renderProviderCard(provider, index) {
  const expanded = provider.key === modelsExpandedKey;
  const card = document.createElement("div");
  card.className = "provider-card" + (expanded ? " is-expanded" : "");
  card.dataset.key = provider.key;

  const head = document.createElement("button");
  head.type = "button";
  head.className = "provider-card__head";
  head.setAttribute("aria-expanded", String(expanded));
  const chevron = icon("chevron");
  chevron.classList.add("provider-card__chevron");
  const name = document.createElement("span");
  const providerId = String(provider.id || "").trim();
  name.className = "provider-card__name" + (providerId ? "" : " is-empty");
  name.textContent = providerId || "未命名供应商";
  const meta = document.createElement("span");
  meta.className = "provider-card__meta";
  meta.textContent = `${provider.models.length} 个模型`;
  head.append(chevron, name, meta);
  head.addEventListener("click", () => {
    const key = provider.key;
    modelsExpandedKey = modelsExpandedKey === key ? null : key;
    renderModelsPanel();
    const next = providerCardEl(key);
    const toggle = next ? next.querySelector(".provider-card__head") : null;
    if (toggle instanceof HTMLElement) toggle.focus({ preventScroll: true });
  });
  card.append(head);

  if (expanded) {
    const body = document.createElement("div");
    body.className = "provider-card__body";
    body.id = `provider-card-body-${index}`;
    head.setAttribute("aria-controls", body.id);

    const makeKeyInput = () => {
      const input = textInput("provider-card__api-key", provider.api_key_text, "API Key");
      input.placeholder = apiKeyPlaceholder(provider);
      input.addEventListener("input", () => {
        provider.api_key_text = input.value;
        modelsDirty = true;
      });
      return input;
    };

    const row = document.createElement("div");
    row.className = "provider-card__row";
    if (provider.is_new) {
      const idInput = textInput("provider-card__id", provider.id, "供应商 ID");
      idInput.placeholder = "例如 my-provider";
      idInput.addEventListener("input", () => {
        provider.id = idInput.value;
        modelsDirty = true;
        const label = String(provider.id || "").trim();
        name.textContent = label || "未命名供应商";
        name.classList.toggle("is-empty", !label);
      });
      row.append(providerField("供应商 ID", idInput));
    }
    const api = document.createElement("button");
    api.type = "button";
    api.className = "picker provider-card__api";
    api.id = `provider-api-${index}`;
    api.setAttribute("role", "combobox");
    api.setAttribute("aria-label", "接口协议");
    api.addEventListener("change", () => {
      provider.api = api.value;
      modelsDirty = true;
      renderModelsPanel();
      providerCardEl(provider.key)?.querySelector(".provider-card__api")?.focus();
    });
    row.append(providerField("接口协议", api));
    const anthropic = provider.api === "anthropic-messages";
    const baseInput = textInput("provider-card__base-url", provider.base_url, "Base URL");
    baseInput.placeholder = anthropic ? "https://api.anthropic.com" : "https://api.example.com/v1";
    baseInput.addEventListener("input", () => {
      provider.base_url = baseInput.value;
      modelsDirty = true;
    });
    row.append(providerField("Base URL", baseInput), providerField("API Key", makeKeyInput()));
    body.append(row);

    const note = document.createElement("p");
    note.className = "provider-card__note";
    const endpoint = anthropic ? "/v1/messages · x-api-key" : "/chat/completions · Bearer";
    note.textContent = `${endpoint} · 密钥写入本机模型配置文件且不会回显`;
    body.append(note);

    const modelsWrap = document.createElement("div");
    modelsWrap.className = "provider-card__models";
    if (provider.models.length === 0) {
      const empty = document.createElement("p");
      empty.className = "models-empty";
      empty.textContent = provider.is_new
        ? "这个供应商还没有模型，点「添加模型」添加后才能保存。"
        : "这个供应商还没有模型，点「添加模型」。";
      modelsWrap.append(empty);
    } else {
      provider.models.forEach((model, modelIndex) => {
        modelsWrap.append(modelCard(provider, model, modelIndex));
      });
    }
    body.append(modelsWrap);

    const foot = document.createElement("div");
    foot.className = "provider-card__foot";
    const addModel = document.createElement("button");
    addModel.type = "button";
    addModel.className = "btn models-add";
    const addLabel = document.createElement("span");
    addLabel.textContent = "添加模型";
    addModel.append(icon("plus"), addLabel);
    addModel.addEventListener("click", () => addModelDraft(provider.key));
    foot.append(addModel);
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "provider-delete";
    remove.textContent = "删除供应商";
    const inUse = !provider.is_new && provider.id === modelsCurrent.provider;
    if (inUse) {
      remove.disabled = true;
      remove.dataset.tip = "当前正在使用的供应商不能删除，请先切换当前模型";
    } else {
      remove.dataset.tip = provider.is_new ? "从草稿中移除" : "保存后删除该供应商";
    }
    remove.addEventListener("click", () => removeProviderDraft(provider.key));
    foot.append(remove);
    body.append(foot);
    card.append(body);
  }
  return card;
}

function renderModelsPanel() {
  protocolPicker?.abort();
  protocolPicker = null;
  if (!modelsLoaded) {
    providersListEl.replaceChildren();
    const failed = document.createElement("p");
    failed.className = "models-empty";
    failed.textContent = "模型配置读取失败，暂时无法编辑。";
    providersListEl.append(failed);
    modelsAddProvider.disabled = true;
    return;
  }
  modelsAddProvider.disabled = false;
  if (
    modelsExpandedKey &&
    !modelsDraft.some((provider) => provider.key === modelsExpandedKey)
  ) {
    modelsExpandedKey = null;
  }
  providersListEl.replaceChildren();
  if (modelsDraft.length === 0) {
    const empty = document.createElement("p");
    empty.className = "models-empty";
    empty.textContent = "还没有供应商，点「添加供应商」开始配置模型。";
    providersListEl.append(empty);
    return;
  }
  modelsDraft.forEach((provider, index) => {
    const card = renderProviderCard(provider, index);
    providersListEl.append(card);
    const api = card.querySelector(".provider-card__api");
    if (!api) return;
    protocolPicker = new AbortController();
    const fill = createPicker(api, protocolPicker.signal);
    fill([
      { label: "OpenAI Chat Completions", value: "openai-completions" },
      { label: "Anthropic Messages", value: "anthropic-messages" },
    ], provider.api);
  });
}

function addModelDraft(providerKey) {
  const provider = modelsDraft.find((item) => item.key === providerKey);
  if (!provider) return;
  provider.models.push({
    id: "",
    name: "",
    context_window: 128000,
    max_output: 16384,
    input: ["text"],
    reasoning: false,
    extra_body: null,
    extra_body_text: "",
    collapsed: false,
    context_text: null,
    max_text: null,
    locked: false,
  });
  modelsDirty = true;
  modelsExpandedKey = provider.key;
  renderModelsPanel();
  const card = providerCardEl(provider.key);
  if (!card) return;
  const inputs = card.querySelectorAll(".model-card .model-card__id");
  const last = inputs[inputs.length - 1];
  if (last instanceof HTMLElement) {
    last.scrollIntoView({ block: "nearest" });
    last.focus({ preventScroll: true });
  }
}

function addProviderDraft() {
  if (!modelsLoaded) return;
  let key = "";
  do {
    modelsDraftSeq += 1;
    key = `new-${modelsDraftSeq}`;
  } while (modelsDraft.some((provider) => provider.key === key));
  modelsDraft.unshift({
    key,
    id: "",
    api: "openai-completions",
    base_url: "",
    api_key_env: null,
    has_api_key: false,
    builtin: false,
    is_new: true,
    api_key_text: "",
    models: [],
  });
  modelsExpandedKey = key;
  modelsDirty = true;
  renderModelsPanel();
  const card = providerCardEl(key);
  const input = card ? card.querySelector(".provider-card__id") : null;
  if (input instanceof HTMLElement) {
    input.scrollIntoView({ block: "nearest" });
    input.focus({ preventScroll: true });
  }
}

function removeProviderDraft(key) {
  const provider = modelsDraft.find((item) => item.key === key);
  if (!provider) return;
  if (!provider.is_new && provider.id === modelsCurrent.provider) return;
  modelsDraft = modelsDraft.filter((item) => item.key !== key);
  if (!provider.is_new && provider.id) {
    if (!modelsRemovedProviders.includes(provider.id)) {
      modelsRemovedProviders.push(provider.id);
    }
  }
  if (modelsExpandedKey === key) modelsExpandedKey = null;
  modelsDirty = true;
  renderModelsPanel();
}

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
  rate_limit: ["限流中", "error", "paused"],
  failed: ["待重试", "error", "failed"],
  cancelled: ["已取消", "none", "paused"],
  blocked: ["阻塞", "error", "paused"],
  queued: ["排队中", "none", "pending"],
  pending: ["待开始", "none", "pending"],
  in_progress: ["进行中", "live", "in_progress"],
  completed: ["已完成", "ok", "completed"],
};

const ACTIVITY_TAB_NAMES = ["subagents", "schedule", "tasks", "timeline"];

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

function readActivityPinned() {
  try {
    return window.localStorage.getItem(ACTIVITY_PIN_KEY) === "true";
  } catch {
    return false;
  }
}

function saveActivityPinned() {
  try {
    window.localStorage.setItem(ACTIVITY_PIN_KEY, String(activityPinned));
  } catch {
    /* 隐私模式没有 localStorage; 钉住状态只在本次生效. */
  }
}

function syncActivityPin() {
  activityPin.setAttribute("aria-pressed", String(activityPinned));
  const label = activityPinned ? "取消钉住会话概览" : "钉住会话概览";
  activityPin.setAttribute("aria-label", label);
  activityPin.dataset.tip = activityPinned ? "取消钉住面板" : "钉住面板，保持可见";
  activityPanel.classList.toggle("is-pinned", activityPinned);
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
    return ["Cron", activityText(timing.expression), activityText(timing.timezone)].filter(Boolean).join(" ");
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

function normalizeActivity(raw, previous = null) {
  const source = raw && typeof raw === "object" ? raw : {};
  const workspace =
    source.workspace && typeof source.workspace === "object" ? source.workspace : {};
  const rows = (value) =>
    Array.isArray(value) ? value.filter((row) => row && typeof row === "object") : [];
  const session = activityText(source.session_id);
  const revision = activityNumber(source.task_revision);
  const cached = previous?.session_id === session &&
    (!Array.isArray(source.tasks) || (revision !== null && revision < previous.task_revision))
    ? previous : null;
  const tasks = cached?.tasks ?? rows(source.tasks);
  return {
    workspace: {
      name: activityText(workspace.name, "工作区"),
      path: activityText(workspace.path, ""),
    },
    profile: activityText(source.profile, ""),
    session_id: session,
    running: source.running === true,
    subagents: rows(source.subagents),
    schedule: rows(source.schedule),
    tasks,
    plan: cached?.plan ?? buildTaskPlan(tasks),
    can_plan: source.can_plan === true,
    task_history: cached?.task_history ?? rows(source.task_history),
    task_revision: cached?.task_revision ?? revision,
    updated_at: activityText(source.updated_at, ""),
  };
}

function applyActivity(raw) {
  const previous = activityData;
  activityData = normalizeActivity(raw, previous);
  renderLeadSchedule();
  if (activityData.tasks === previous?.tasks) return;
  renderPlanDock(activityData.plan);
  window.clearTimeout(taskCooldownTimer);
  // 限流到期会改变重试权限，但不会写入新的任务事件。
  const deadline = Math.min(...activityData.tasks.map(task => task.cooldown_until ?? Infinity));
  if (Number.isFinite(deadline)) {
    const now = Date.parse(activityData.updated_at) || Date.now();
    const delay = Math.min(2147483647, Math.max(250, deadline - now));
    taskCooldownTimer = window.setTimeout(() => scheduleActivityRefresh(0), delay);
  }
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
    if (line.title) element.dataset.tip = line.title;
    main.append(element);
  });
  row.append(main);
  return row;
}

function activityEmpty(text) {
  const wrap = document.createElement("div");
  wrap.className = "activity-empty";
  wrap.textContent = text;
  return wrap;
}

function renderSubagents(data) {
  const pane = activityPanes.subagents;
  pane.replaceChildren();
  if (!data.subagents.length) {
    pane.append(activityEmpty("暂无子代理"));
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
    view.textContent = "进入会话";
    view.setAttribute("aria-label", "进入会话：" + item.name);
    view.addEventListener("click", () => switchAgent(item.name));
    row.querySelector(".panel-row__main").append(view);
    list.append(row);
  });
  pane.append(list);
}

function renderLeadSchedule() {
  if (!leadBoard.active || !activityData) return;
  const rows = activityData.schedule.filter(t => t.status === "active" || t.status === "paused");
  leadSchedule.hidden = !rows.length;
  if (!rows.length) return;
  leadSchedule.querySelector("button span").textContent = "定时任务 · " + rows.length;
  const list = leadSchedule.querySelector("ul");
  list.replaceChildren(...rows.map(task => {
    const row = document.createElement("li");
    const title = document.createElement("span");
    title.textContent = activityText(task.title, "未命名任务");
    const scope = task.targets_current ? "当前会话" : "工作区共享";
    title.dataset.tip = scope + " · " + title.textContent;
    const when = document.createElement("span");
    when.textContent = task.status === "paused" ? "已暂停" : "下次 " + activityDateTime(task.scheduled_at);
    row.append(title, when);
    return row;
  }));
}

function renderSchedule(data) {
  const pane = activityPanes.schedule;
  pane.replaceChildren();
  if (!data.schedule.length) {
    pane.append(activityEmpty("暂无定时任务"));
    return;
  }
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
          ? "原定 " + activityDateTime(task.scheduled_at)
          : "结束于 " + activityDateTime(task.scheduled_at);
    const timingText = timingSummary(task.timing);
    const history = Array.isArray(task.history) ? task.history.slice().reverse() : [];
    const target = scheduleTargetLabel(task.target, data.session_id);
    const delivery = target + (last ? " · 最近投递 " + activityDateTime(last.delivered_at) : " · 尚未投递");
    const row = activityRow({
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
    if (history.length) {
      const log = document.createElement(history.length > 1 ? "details" : "div");
      log.className = "schedule-history";
      history.forEach((run, index) => {
        const line = document.createElement(index === 0 && history.length > 1 ? "summary" : "p");
        const status = run.status === "skipped_precheck" ? "跳过（前置检查未通过）"
          : run.status === "failed" ? "投递失败" : "已投递";
        line.textContent = [status, activityText(run.reason), activityDateTime(run.recorded_at)].filter(Boolean).join(" · ");
        log.append(line);
      });
      row.querySelector(".panel-row__main").append(log);
    }
    return row;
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

function taskStatusMeta(task) {
  const status = activityText(task.status, "pending");
  const meta = TASK_STATUS[status] || [status || "未知", "none", "pending"];
  return { status, label: meta[0], tone: meta[1], mark: meta[2] };
}

const taskDetail = document.createElement("aside");
taskDetail.className = "task-detail";
taskDetail.id = "task-detail";
taskDetail.hidden = true;
taskDetail.tabIndex = 0;
taskDetail.setAttribute("aria-label", "任务详情");
document.body.append(taskDetail);
let detailTimer;
let detailAnchor;

function hideTaskDetail() {
  clearTimeout(detailTimer);
  taskDetail.hidden = true;
  detailAnchor = null;
}

function leaveTaskDetail() {
  clearTimeout(detailTimer);
  detailTimer = setTimeout(hideTaskDetail, 180);
}

taskDetail.addEventListener("pointerenter", () => clearTimeout(detailTimer));
taskDetail.addEventListener("pointerleave", leaveTaskDetail);
taskDetail.addEventListener("focusin", () => clearTimeout(detailTimer));
taskDetail.addEventListener("focusout", leaveTaskDetail);
activityPanel.querySelector(".activity__body").addEventListener("scroll", hideTaskDetail);
window.addEventListener("resize", hideTaskDetail);
document.addEventListener("keydown", event => {
  if (event.key !== "Escape" || taskDetail.hidden) return;
  event.stopImmediatePropagation();
  if (taskDetail.contains(document.activeElement)) detailAnchor?.focus({ preventScroll: true });
  hideTaskDetail();
}, true);

function taskMarkdown(source) {
  const wrap = document.createElement("div");
  wrap.className = "msg--agent task-markdown";
  const body = document.createElement("div");
  body.className = "text";
  body.innerHTML = markdown.render(source);
  wrap.append(body);
  return wrap;
}

function retryTime(task) {
  return new Date(task.cooldown_until).toLocaleTimeString("zh-CN", { hour12: false });
}

function taskActions(task, session) {
  const labels = { retry: "重试", cancel: "取消执行", remove: "移除任务" };
  const actions = document.createElement("div");
  actions.className = "task-actions";
  for (const action of task.actions) {
    if (!Object.hasOwn(labels, action)) continue;
    const button = messageButton(labels[action], async () => {
      for (const child of actions.children) child.disabled = true;
      try {
        await postJson("/api/tasks/action", {
          session_id: session, id: task.id, expected_revision: task.revision, action,
        });
        hideTaskDetail();
        showToast({ retry: "已提交重试", cancel: "已取消执行", remove: "任务已移除" }[action]);
      } catch (error) {
        showToast(error.message, true);
      } finally {
        for (const child of actions.children) child.disabled = false;
        refreshActivity();
      }
    });
    button.dataset.action = action;
    actions.append(button);
  }
  return actions;
}

function showTaskDetail(task, anchor) {
  clearTimeout(detailTimer);
  if (anchor === detailAnchor) return;
  detailAnchor = anchor;
  const meta = document.createElement("small");
  meta.textContent = [
    "#" + task.id, taskStatusMeta(task).label, task.owner || task.queued_for || task.failure?.worker || "未领取",
    task.attempts && "尝试 " + task.attempts + " 次",
    "P" + task.priority, "权重 " + task.weight, taskPercent(task.progress) + "%",
    task.revision && "修订 " + task.revision,
  ].filter(Boolean).join(" · ");
  taskDetail.replaceChildren(meta, taskMarkdown(task.subject));
  if (task.actions?.length) taskDetail.append(taskActions(task, activityData.session_id));
  for (const [label, value] of [
    ["限流", task.cooldown_until && retryTime(task) + " 后可重试"],
    ["上次执行", task.failure?.reason],
    ["说明", task.description], ["验收", task.acceptance], ["阻塞", task.blocked_reason],
    ["结果", task.result], ["写域", task.write_scopes?.join("、")],
    ["依赖", task.dependencies.map(dep =>
      (dep.done ? "已完成 " : "等待 ") + "#" + dep.id + " " + (dep.subject || "关联任务已关闭")
    ).join("\n\n")],
  ]) {
    if (!value) continue;
    const heading = document.createElement("small");
    heading.textContent = label;
    taskDetail.append(heading, taskMarkdown(value));
  }
  taskDetail.hidden = false;
  taskDetail.scrollTop = 0;
  const rect = anchor.getBoundingClientRect();
  const x = activityPanel.getBoundingClientRect().left - taskDetail.offsetWidth - 6;
  taskDetail.style.left = Math.max(8, x) + "px";
  const y = x >= 8 ? rect.top : rect.bottom + 6;
  taskDetail.style.top = Math.max(8, Math.min(y, innerHeight - taskDetail.offsetHeight - 8)) + "px";
}

function taskCard(task) {
  const card = document.createElement("button");
  card.className = "task-card";
  card.type = "button";
  card.dataset.taskId = task.id;
  const title = document.createElement("span");
  title.className = "task-card__title";
  title.innerHTML = markdown.inline(activityText(task.subject, "未命名任务"));
  for (const link of title.querySelectorAll("a")) link.replaceWith(link.textContent);
  const meta = taskStatusMeta(task);
  const status = document.createElement("span");
  status.className = "panel-row__tag";
  status.dataset.tone = meta.tone;
  status.textContent = meta.label;
  card.append(title, status);
  if (meta.tone === "error") {
    const waiting = task.dependencies.filter(dep => !dep.done).map(dep => "#" + dep.id);
    const reason = task.blocked_reason || (waiting.length ? "等待 " + waiting.join("、") : task.failure?.reason);
    const retry = task.cooldown_until && retryTime(task) + " 后可重试";
    const notice = document.createElement("span");
    notice.className = "task-card__notice";
    notice.textContent = [reason, retry].filter(Boolean).join(" · ");
    if (notice.textContent) card.append(notice);
  }
  card.setAttribute("aria-controls", taskDetail.id);
  const show = () => showTaskDetail(task, card);
  card.addEventListener("pointerenter", e => { if (e.pointerType === "mouse") show(); });
  card.addEventListener("pointerleave", leaveTaskDetail);
  card.addEventListener("focus", () => { if (card.matches(":focus-visible")) show(); });
  card.addEventListener("blur", leaveTaskDetail);
  card.addEventListener("click", () => {
    show();
    taskDetail.focus({ preventScroll: true });
  });
  return card;
}

function planAction(label, prefix) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "plan-action";
  button.textContent = label;
  button.dataset.tip = "填入输入框，确认后发送";
  button.addEventListener("click", () => {
    if (agentView) switchAgent("lead");
    closeActivity();
    if (mobileQuery.matches && activityPanel.open) activityPanel.close();
    const draft = inputEl.value.replace(/^\/plan\s+/, "");
    inputEl.value = prefix + draft;
    inputEl.dispatchEvent(new Event("input"));
    inputEl.focus();
    inputEl.setSelectionRange(inputEl.value.length, inputEl.value.length);
  });
  return button;
}

function taskPercent(fraction) {
  return fraction < 1 ? Math.min(99, Math.round(fraction * 100)) : 100;
}

function taskPlanBar(plan, data) {
  const { steps, next, progress } = plan;
  const count = status => steps.filter(step => step.status === status).length;
  const done = count("completed");
  const active = count("in_progress");
  const blocked = count("blocked");
  const queued = count("queued");
  const bar = document.createElement("div");
  bar.className = "task-tree-bar";
  const head = document.createElement("div");
  head.className = "task-tree-bar__head";
  const note = document.createElement("span");
  note.className = "task-tree-bar__note";
  note.textContent = taskPercent(progress) + "% · 已完成 " + done + " / " + steps.length + " 步";
  note.dataset.tip = "各层按权重分配进度，只统计最末级步骤";
  const closeTree = document.createElement("button");
  closeTree.type = "button";
  closeTree.className = "task-tree-bar__close";
  closeTree.textContent = "关闭计划";
  closeTree.disabled = data.running || data.subagents?.some(agent => agent.status === "running");
  closeTree.dataset.tip = closeTree.disabled
    ? "等执行结束后关闭计划"
    : "关闭全部任务并保留时间线";
  closeTree.addEventListener("click", () => closeTasks());
  head.append(note);
  if (data.can_plan) head.append(closeTree);
  const meter = document.createElement("div");
  meter.className = "task-tree-bar__meter";
  meter.setAttribute("role", "progressbar");
  meter.setAttribute("aria-label", "任务完成进度");
  meter.setAttribute("aria-valuemin", "0");
  meter.setAttribute("aria-valuemax", "100");
  meter.setAttribute("aria-valuenow", String(taskPercent(progress)));
  const fill = document.createElement("span");
  fill.className = "task-tree-bar__fill";
  fill.style.width = taskPercent(progress) + "%";
  meter.append(fill);
  const stats = document.createElement("div");
  stats.className = "task-tree-bar__stats";
  const stat = (label, count, tone) => {
    if (!count) return;
    const item = document.createElement("span");
    item.className = "task-stat";
    item.dataset.tone = tone;
    const dot = document.createElement("i");
    dot.setAttribute("aria-hidden", "true");
    item.append(dot, label + " " + count);
    stats.append(item);
  };
  stat("进行", active, "live");
  stat("排队", queued, "none");
  stat("可执行", count("pending"), "none");
  stat("阻塞", blocked, "error");
  stat("限流", count("rate_limit"), "error");
  stat("待重试", count("failed"), "error");
  stat("取消", count("cancelled"), "none");
  bar.append(head, meter);
  if (stats.childElementCount) bar.append(stats);
  if (data.can_plan && !closeTree.disabled) {
    const actions = document.createElement("div");
    actions.className = "plan-actions";
    if (next) {
      actions.append(planAction("按计划执行", "请按已确认的计划执行，遵守依赖和优先级，逐步记录结果。\n"));
    }
    actions.append(planAction("调整计划", "/plan 请按以下反馈调整当前计划，等我确认后再执行。\n"));
    bar.append(actions);
  }
  return bar;
}

const planDock = byId("plan-dock");
planDock.addEventListener("click", () => {
  selectActivityTab("tasks");
  openActivity({ focus: false });
  const pane = activityPanes.tasks;
  const card = [...pane.querySelectorAll(".task-card")].find(el => el.dataset.taskId === planDock.dataset.taskId);
  if (!card) return;
  for (let list = card.closest(".task-children"); list; list = list.parentElement.closest(".task-children")) {
    if (list.hidden) list.parentElement.querySelector(".task-toggle").click();
  }
  pane.querySelector(".is-target")?.classList.remove("is-target");
  card.classList.add("is-target");
  card.focus({ preventScroll: true });
  card.scrollIntoView({ block: "center", inline: "nearest" });
  setTimeout(() => card.classList.remove("is-target"), 2200);
});

function renderPlanDock(plan) {
  planDock.hidden = !plan?.roots.length;
  if (planDock.hidden) return;
  const goal = plan.roots.length === 1 ? plan.roots[0].subject : plan.roots.length + " 个目标";
  const waiting = plan.steps.find(step => step.status === "rate_limit");
  const target = waiting || plan.next || plan.steps.find(step => step.status === "failed") || plan.steps.find(step => step.status === "in_progress") || plan.roots[0];
  planDock.dataset.taskId = target.id;
  const label = waiting ? "限流 · " + retryTime(waiting) + " 后重试 · " + target.subject
    : target.status === "failed" ? "待重试 · " + target.subject
    : plan.roots.length === 1 && target === plan.roots[0]
    ? goal : goal + (plan.next ? " · 下一步 " : " · ") + target.subject;
  const preview = document.createElement("span");
  preview.innerHTML = markdown.inline(label);
  byId("plan-goal").textContent = preview.textContent;
  byId("plan-progress").textContent = "计划 " + taskPercent(plan.progress) + "%";
  planDock.dataset.tip = "定位任务 · " + preview.textContent;
}

const TASK_OPS = {
  add: "创建", plan: "规划", claim: "领取", complete: "完成", release: "释放",
  reopen: "重开", reassign: "改派", delete: "关闭", block: "阻塞", unblock: "解除阻塞", update: "调整",
};

function renderTimeline(history) {
  const pane = activityPanes.timeline;
  if (!history.length) {
    pane.replaceChildren(activityEmpty("暂无变更"));
    return;
  }
  const details = document.createElement("div");
  details.className = "task-history";
  const list = document.createElement("ol");
  for (const change of history) {
    const row = document.createElement("li");
    const meta = document.createElement("small");
    meta.textContent = [
      activityDateTime(change.at), change.owner || change.failure?.worker,
      change.attempts && "第 " + change.attempts + " 次", "#" + change.id, "修订 " + change.revision,
    ].filter(Boolean).join(" · ");
    const title = document.createElement("span");
    const failure = change.op === "release" && change.failure;
    const op = failure ? { cancelled: "取消", rate_limit: "限流", failed: "失败" }[failure.kind] : TASK_OPS[change.op];
    title.innerHTML = markdown.inline((op || "更新") + " · " + change.subject);
    row.append(title, meta);
    const note = failure?.reason || change.blocked_reason || change.result;
    if (note) row.append(taskMarkdown(note));
    list.append(row);
  }
  details.append(list);
  pane.replaceChildren(details);
}

function renderTasks(data) {
  const pane = activityPanes.tasks;
  const sameSession = pane.dataset.session === data.session_id;
  hideTaskDetail();
  const collapsed = new Set(sameSession
    ? [...pane.querySelectorAll(".task-children[hidden]")].map(list => list.dataset.parent)
    : []);
  pane.dataset.session = data.session_id || "";
  pane.replaceChildren();
  const plan = data.plan || buildTaskPlan(data.tasks);
  const { roots } = plan;
  if (roots.length) pane.append(taskPlanBar(plan, data));
  if (!roots.length) {
    const empty = activityEmpty(data.can_plan ? "暂无任务" : "暂无任务，当前会话仅可查看计划");
    if (data.can_plan) empty.append(planAction("制定计划", "/plan 请为以下目标制定计划，等我确认后再执行。\n"));
    pane.append(empty);
    return;
  }
  const buildNode = (task, root) => {
    const node = document.createElement("li");
    node.className = "task-node task-node--tree";
    node.dataset.status = task.status;
    if (task.status === "in_progress") node.classList.add("task-node--active");
    if (root) node.classList.add("task-node--root");
    const card = taskCard(task);
    node.append(card);
    if (task.children.length) {
      node.classList.add("task-node--branch");
      const list = document.createElement("ul");
      list.className = "task-children";
      list.dataset.parent = task.id;
      list.hidden = collapsed.has(task.id);
      task.children.forEach(child => list.append(buildNode(child, false)));
      if (task.status === "in_progress") list.classList.add("is-active");
      const toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = "task-toggle";
      toggle.append(icon("chevron"));
      toggle.setAttribute("aria-label", task.subject + " 的子任务，已完成 " + taskPercent(task.progress) + "%");
      toggle.setAttribute("aria-expanded", String(!list.hidden));
      toggle.addEventListener("click", () => {
        list.hidden = !list.hidden;
        toggle.setAttribute("aria-expanded", String(!list.hidden));
      });
      node.prepend(toggle);
      node.append(list);
    }
    return node;
  };
  const tree = document.createElement("ul");
  tree.className = "task-tree";
  roots.forEach(task => tree.append(buildNode(task, true)));
  pane.append(tree);
}

function updateActivityTriggers() {
  const data = activityData;
  activityDot.hidden = !activityLive(data);
  const title = data
    ? "会话概览：" +
      data.subagents.length +
      " 个子代理，" +
      data.schedule.length +
      " 个定时任务，" +
      data.tasks.length +
      " 个任务"
    : "会话概览：子代理、定时任务、任务树与时间线";
  activityButton.dataset.tip = title;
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
        data.task_history,
        data.session_id,
        data.can_plan,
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
      activityWorkspacePath.textContent = data.workspace.path || "未提供工作区路径";
      activityWorkspacePath.parentElement.hidden = false;
      activityProfile.hidden = !data.profile;
      activityProfile.textContent = data.profile;
      activityCounts.subagents.textContent = String(data.subagents.length);
      activityCounts.schedule.textContent = String(data.schedule.length);
      activityCounts.tasks.textContent = String(data.tasks.length);
      renderSubagents(data);
      renderSchedule(data);
      renderTasks(data);
      activityCounts.timeline.textContent = String(data.task_history.length);
      renderTimeline(data.task_history);
    } else {
      activityWorkspacePath.parentElement.hidden = true;
      for (const name of ACTIVITY_TAB_NAMES) {
        activityPanes[name].replaceChildren(activityEmpty(activityError || "正在读取…"));
        activityCounts[name].textContent = "0";
      }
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

const interactionForm = byId("interaction");
const interactionFields = byId("interaction-fields");
const interactionDismiss = byId("interaction-dismiss");
const interactionSubmit = byId("interaction-submit");
const interactionStatus = byId("interaction-status");
let pendingInteraction = null;

function renderInteraction(item, sessionId, workspace) {
  if (item?.request_id === pendingInteraction?.request_id) return;
  pendingInteraction = item ? { ...item, session_id: sessionId } : null;
  syncActivityPoll();
  if (current && toolLines.size) toolPhase(current);
  interactionForm.hidden = !item;
  if (item) reviews.leave();
  interactionFields.replaceChildren();
  if (!item) return;
  const approval = item.kind === "approval";
  byId("interaction-title").textContent = approval ? "权限审批 · " + item.tool : "需要你回答";
  interactionDismiss.textContent = approval ? "拒绝" : "跳过";
  interactionSubmit.textContent = approval ? "仅本次允许" : "提交回答";
  interactionDismiss.disabled = interactionSubmit.disabled = false;
  interactionStatus.textContent = "";
  if (approval) {
    const args = document.createElement("pre");
    args.textContent = argumentsText(item.arguments);
    interactionFields.append("工作目录：" + workspace, args);
  } else {
    const question = document.createElement("div");
    question.id = "interaction-question";
    question.textContent = item.question;
    interactionFields.append(question);
    if (item.options.length) {
      for (const option of item.options) {
        const label = document.createElement("label");
        const radio = document.createElement("input");
        radio.type = "radio";
        radio.name = "answer";
        radio.value = option;
        label.append(radio, option);
        if (option === item.recommended) {
          const badge = document.createElement("span");
          badge.className = "interaction__badge";
          badge.textContent = "推荐";
          label.append(badge);
        }
        interactionFields.append(label);
      }
      const customLabel = document.createElement("label");
      customLabel.id = "interaction-custom-label";
      const customRadio = document.createElement("input");
      customRadio.type = "radio";
      customRadio.name = "answer";
      customRadio.dataset.custom = "true";
      const customText = document.createElement("textarea");
      customText.name = "custom";
      customText.spellcheck = false;
      customText.placeholder = "自定义输入";
      customText.setAttribute("aria-labelledby", question.id + " " + customLabel.id);
      customText.addEventListener("input", () => { customRadio.checked = true; });
      customText.addEventListener("focus", () => { customRadio.checked = true; });
      customRadio.addEventListener("change", () => {
        if (customRadio.checked) customText.focus();
      });
      customLabel.append(customRadio, "其他（自定义输入）");
      interactionFields.append(customLabel, customText);
    } else {
      const answer = document.createElement("textarea");
      answer.name = "answer";
      answer.spellcheck = false;
      answer.setAttribute("aria-labelledby", question.id);
      interactionFields.append(answer);
    }
  }
  interactionFields.parentElement.scrollTop = 0;
}

async function respondToInteraction(dismiss) {
  const item = pendingInteraction;
  if (!item || interactionSubmit.disabled) return;
  const payload = { request_id: item.request_id, session_id: item.session_id };
  if (item.kind === "approval") {
    payload.action = dismiss ? "deny" : "allow_once";
  } else if (dismiss) {
    payload.action = "skip";
  } else {
    const picked = interactionFields.querySelector('input[name="answer"]:checked');
    const custom = interactionFields.querySelector('textarea[name="custom"]');
    const answer = item.options.length
      ? picked?.dataset.custom ? custom?.value.trim() || "" : picked?.value || ""
      : interactionFields.querySelector('textarea[name="answer"]')?.value.trim() || "";
    if (!answer) {
      interactionStatus.textContent = item.options.length
        ? picked?.dataset.custom ? "请输入自定义回答" : "请选择选项或填写自定义回答"
        : "请输入回答";
      (picked?.dataset.custom && custom ? custom : interactionFields.querySelector("input, textarea"))?.focus();
      return;
    }
    payload.action = "answer";
    payload.answer = answer;
  }
  interactionSubmit.disabled = interactionDismiss.disabled = true;
  interactionStatus.textContent = "提交中…";
  try {
    await postJson("/api/interactions/respond", payload, AbortSignal.timeout(15000));
    if (pendingInteraction === item) renderInteraction(null);
  } catch (error) {
    if (pendingInteraction === item) {
      interactionStatus.textContent = error.message;
      interactionSubmit.disabled = interactionDismiss.disabled = false;
    }
  } finally {
    scheduleActivityRefresh(0);
  }
}

interactionForm.addEventListener("input", () => { interactionStatus.textContent = ""; });
interactionDismiss.addEventListener("click", () => respondToInteraction(true));
interactionForm.addEventListener("submit", event => {
  event.preventDefault();
  respondToInteraction(false);
});

async function refreshActivity({ poll = false } = {}) {
  if (activityBusy) {
    if (!poll) activityBusy.again = true;
    return;
  }
  activityBusy = { again: false };
  activityRefresh.disabled = true;
  try {
    const seq = historySeq;
    const version = queueVersion;
    const gitRequest = gitVersion;
    // 请求期间若 SSE 已更新阶段或提示，不用旧快照覆盖它。
    const phase = current?.phase;
    const issue = current?.issue;
    const raw = await getJson(poll ? "/api/overview?tasks=0" : "/api/overview");
    if (seq !== historySeq || gitRequest !== gitVersion) return scheduleActivityRefresh(0);
    if (poll && activityText(raw.session_id) !== activityData?.session_id) return scheduleActivityRefresh(0);
    if (current && current.phase === phase && current.issue === issue && !current.failed && !current.stopped) {
      if (raw.issue?.phase === "retrying" || (raw.issue === null && issue)) {
        setRunIssue(current, raw.issue);
      }
    }
    renderGit(raw.git);
    renderStats(raw.stats);
    if (version === queueVersion) renderQueue(raw.queued_messages || []);
    const workspaceName = raw.workspace?.name || "工作区";
    byId("workspace-name").textContent = workspaceName;
    byId("workspace-switch").setAttribute("aria-label", "切换或添加工作区，当前 " + workspaceName);
    document.head.querySelector("title").textContent = workspaceName + " · tao";
    byId("workspace-switch").dataset.tip = "切换或添加工作区 · " + (raw.workspace?.path || "");
    renderInteraction(raw.pending_interaction, raw.session_id, raw.git?.cwd || raw.workspace?.path);
    applyActivity(raw);
    const nextSubagentStates = activityData.subagents
      .map(item => `${item.name}:${item.status}`)
      .join("|");
    if (nextSubagentStates !== subagentStates) {
      subagentStates = nextSubagentStates;
      if (initialised) {
        loadSessions();
        reviews.updated();
      }
    }
    if (agentView && !agentView.timer) {
      const status = activityData.subagents.find(item => item.name === agentView.name)?.status;
      if (status === "running" || status !== agentView.status) refreshChild(agentView);
      agentView.status = status;
    }
    activityError = "";
  } catch (error) {
    activityError =
      error && typeof error.message === "string" ? error.message : "读取失败";
    if (!poll && connected && !activityRefreshTimer) scheduleActivityRefresh(1500);
  } finally {
    if (activityBusy.again) scheduleActivityRefresh(0);
    activityBusy = null;
    activityRefresh.disabled = false;
  }
  if (activityPanel.open) renderActivity();
  else updateActivityTriggers();
}

async function closeTasks() {
  if (activityTaskClosing) return;
  const seq = historySeq;
  activityTaskClosing = true;
  try {
    const data = await postJson("/api/tasks/close", {
      session_id: activityData.session_id,
      task_revision: activityData.task_revision,
    });
    if (seq !== historySeq) return;
    const closed = Array.isArray(data.closed) ? data.closed.length : 0;
    applyActivity(data);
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
  if (document.hidden) return;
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
  hideTaskDetail();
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
  if (activityPanel.open) syncActivityPoll();
}

// 任务树和时间线由事件驱动。定时请求只取用量、审批、子代理等其余数据。
function syncActivityPoll() {
  window.clearTimeout(activityPoll);
  if (document.hidden) return;
  if (!busy && !pendingInteraction && activityPanel.open && ["tasks", "timeline"].includes(activityTab)) return;
  const active = busy || pendingInteraction || activityPanel.open;
  if (!active && !connected) return;
  activityPoll = window.setTimeout(() => {
    syncActivityPoll();
    refreshActivity({ poll: true });
  }, active ? 1500 : 12000);
}

function openActivity({ focus = true } = {}) {
  if (activityPanel.open) return;
  if (mobileQuery.matches) closeDrawer(false);
  selectActivityTab(activityTab);
  renderActivity();
  activityPanel.show();
  activityButton.setAttribute("aria-expanded", "true");
  if (focus) activityTabButton(activityTab).focus({ preventScroll: true });
  refreshActivity();
  syncActivityPoll();
}

function closeActivity(force = false) {
  if (activityPinned && !force) return;
  if (activityPinned && force) {
    activityPinned = false;
    saveActivityPinned();
    syncActivityPin();
  }
  if (activityPanel.open) activityPanel.close();
}

function checkStream() {
  window.clearTimeout(streamWatchdog);
  if (document.hidden || !source) return;
  // 服务重启后, 未恢复工作区的 SSE 会返回 404, 浏览器将不再自动重连。
  if (source.readyState === EventSource.CLOSED && workspaces.id !== "main") {
    streamWatchdog = window.setTimeout(reconnectWorkspace, 1000, source);
    return;
  }
  const remaining = 30000 - (Date.now() - lastFrameAt);
  if (remaining > 0) {
    streamWatchdog = window.setTimeout(checkStream, Math.min(remaining, 30000));
    return;
  }
  source.close();
  connected = false;
  syncActivityPoll();
  setConnection("offline");
  connectEvents(streamCursor);
}

function connectEvents(since) {
  streamCursor = since;
  lastFrameAt = Date.now();
  source = new EventSource(apiUrl("/api/events?since=" + since + "&format=tao%2Fv1"));
  source.addEventListener("heartbeat", event => {
    lastFrameAt = Date.now();
    if (event.lastEventId) streamCursor = Number(event.lastEventId);
  });
  source.addEventListener("stream_reset", event => {
    lastFrameAt = Date.now();
    historyCutoff = streamCursor = Number(event.lastEventId);
    showSession("", { reloadCurrent: true });
    loadSessions();
  });
  source.onopen = () => {
    lastFrameAt = Date.now();
    connected = true;
    leadBoard.refresh();
    syncActivityPoll();
    scheduleActivityRefresh(0);
    setConnection(busy ? "busy" : "idle");
  };
  source.onerror = event => {
    if (event.currentTarget !== source) return;
    connected = false;
    syncActivityPoll();
    setConnection("offline");
    if (source.readyState === EventSource.CLOSED) checkStream();
  };
  bindEvents();
  checkStream();
}

function finishObservedCompaction() {
  if (!compacting || compactionPending) return;
  compacting = false;
  chatEl.querySelector('.msg--compaction[data-state="running"]')?.remove();
}

function bindEvents() {
  onEvent("client_prompt", ({ text }) => {
    finishTurn();
    delivery(appendUser(text, [], chatEl, true), "sent", "");
  });
  onEvent("agent_start", () => {
    finishObservedCompaction();
    finishTurn();
    current = createTurn(true);
    setBusy(true);
    // 首条用户消息已经落盘; 拉一次会话列表, 让自动标题出现在侧栏.
    loadSessions();
  });
  onEvent("user_entry", (data) => {
    if (data.lead_mail?.length) {
      chatEl.insertBefore(leadBoard.mailCard(data.lead_mail), current?.box || null);
      leadBoard.updateReportVisibility();
      return;
    }
    if (!liveEntryBox || typeof data.entry_id !== "string" || !data.entry_id) return;
    liveEntryBox.dataset.entryId = data.entry_id;
    liveEntryBox = null;
  });
  onEvent("message_start", (data) => {
    if (data.role !== "assistant") return;
    const turn = ensureTurn();
    turn.nextStep = true;
    turn.generating.clear();
    startPhase(turn, "waiting", null, Date.now());
    refreshLiveStatus(turn);
  });
  onEvent("run_issue", issue => {
    setRunIssue(ensureTurn(), issue);
    scrollToEnd();
  });
  onEvent("message_update", appendDelta);
  onEvent("message_reset", () => {
    const turn = ensureTurn();
    if (turn.stream) {
      if (turn.stream.frame) window.cancelAnimationFrame(turn.stream.frame);
      turn.stream = null;
    }
    for (const node of turn.body.querySelectorAll(":scope > .text, :scope > .thinking__reasoning")) {
      node.remove();
    }
    turn.text = null;
    turn.reasoningSegment = null;
    turn.nextStep = false;
    startPhase(turn, "waiting", null, Date.now());
    refreshProcessHead(turn);
  });
  onEvent("tool_args_progress", ({index, name, bytes}) => {
    if (!current) return;
    current.generating.set(index, { name, bytes });
    startPhase(current, "args", Date.now());
    refreshLiveStatus(current);
  });
  onEvent("queue_returned", data => {
    renderQueue(queueItems.filter(item => item.id !== data.id));
    delivery(appendUser(data.text, data.images, chatEl, true), "failed", "本轮已结束，排队消息未送达");
  });
  onEvent("message_end", (data) => {
    if (data.role === "user" && data.message?.queue_id) {
      renderQueue(queueItems.filter(item => item.id !== data.message.queue_id));
      finishTurn();
      const { source_text, content } = data.message;
      const blocks = Array.isArray(content) ? content : [];
      const text = source_text ?? (typeof content === "string"
        ? content : blocks.filter(block => block.type === "text").map(block => block.text).join(""));
      const images = blocks.filter(block => block.type === "image");
      const box = appendUser(text, images, chatEl, true);
      delivery(box, "sent", "");
      if (typeof data.entry_id === "string" && data.entry_id) {
        box.dataset.entryId = data.entry_id;
      }
    }
    if (data.role === "assistant" && current) {
      current.generating.clear();
      startPhase(current, "finishing");
      refreshLiveStatus(current);
      finishStream(current);
      const text = data.message?.content
        ?.filter(block => block.type === "text")
        .map(block => block.text)
        .join("");
      if (text && data.message.alignment) {
        pinAlignment(current, text);
      } else if (text && data.message.stop_reason !== "toolUse") {
        current.reply = { text, entryId: data.entry_id };
        if (current.text) current.text.classList.add("text--answer");
      }
      if (data.message?.stop_reason === "aborted") current.stopped = true;
      if (data.message?.stop_reason === "error") current.failed = true;
    }
  });
  onEvent("tool_start", appendTool);
  onEvent("tool_update", (data) => {
    const entry = data.id ? toolLines.get(data.id) : undefined;
    if (entry && data.text) {
      showToolOutput(entry, data.text);
      if (current && entry.box.dataset.tool === "grep") refreshLiveStatus(current);
    }
  });
  onEvent("tool_end", finishTool);
  onEvent("turn_end", data => {
    if (current && data.stop_reason === "aborted") current.stopped = true;
    if (current && data.stop_reason === "error") current.failed = true;
  });
  onEvent("agent_end", () => {
    finishObservedCompaction();
    liveEntryBox = null;
    finishTurn();
    setBusy(false);
    reviews.updated();
    if (leadBoard.active) leadBoard.refresh();
    loadSettingsSummary();
    loadSessions();
  });
  onEvent("run_error", (data) => {
    if (data.cancelled && (!compacting || compactionPending)) return;
    finishObservedCompaction();
    liveEntryBox = null;
    if (data.issue && current) setRunIssue(current, data.issue);
    finishTurn(true);
    if (!data.issue && !data.cancelled) showToast(data.message || "运行失败", true);
    setBusy(false);
    loadSessions();
  });
  onEvent("sessions_updated", loadSessions);
  onEvent("lead", leadBoard.refresh);
  onEvent("history_changed", () => {
    // 回退、重新编辑或压缩改了历史视图; 正在流式输出的页面自己管, 其余页面重拉。
    if (current || (busy && !compacting) || compactionPending) return;
    showSession(viewPath, { reloadCurrent: true });
  });
  onEvent("tasks_changed", () => scheduleActivityRefresh(0));
  onEvent("settings_changed", () => {
    commandsPromise = null;
    loadSettingsSummary();
    scheduleActivityRefresh();
  });
  onEvent("session_changed", (data) => {
    const next = typeof data.path === "string" ? data.path : "";
    if (next !== viewPath) {
      showSession(next);
    } else {
      gitVersion++;
      reviews.reset();
      renderGit(null);
      fileViewer.close();
      currentPath = next;
      loadSettingsSummary();
    }
    commandsPromise = null;
    closeDrawer(false);
    loadSessions();
  });
  ["agent_start", "tool_start", "tool_end", "agent_end", "run_error", "session_changed"].forEach(
    (name) => {
      onEvent(name, () => scheduleActivityRefresh());
    },
  );
}

inputEl.addEventListener("input", () => {
  autoGrow();
  updateMenu();
});
inputEl.addEventListener("selectionchange", () => {
  if (menuTarget && !menuTargetCurrent()) hideMenu();
});
inputEl.addEventListener("keydown", (event) => {
  if (event.isComposing || event.keyCode === 229) return;
  if (event.key === "Escape") {
    hideMenu();
    return;
  }
  if (menuVisible && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
    event.preventDefault();
    moveMenu(event.key === "ArrowDown" ? 1 : -1);
    return;
  }
  if (event.key === "Enter" && event.repeat && !event.shiftKey) {
    event.preventDefault();
    return;
  }
  if (menuTarget?.token === "@file" && !event.shiftKey &&
      (event.key === "Enter" || event.key === "Tab")) {
    event.preventDefault();
    applyEntry(menuEntries[menuIndex]);
    return;
  }
  if (event.key === "Enter" && !event.shiftKey && (event.ctrlKey || event.metaKey)) {
    event.preventDefault();
    sendCurrent({ promote: true });
    return;
  }
  if (menuVisible && (event.key === "Enter" || event.key === "Tab") && !event.shiftKey) {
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
    await updateMenu(true);
  }
  inputEl.focus();
});
attachButton.addEventListener("click", () => {
  filePick = null;
  attachmentInput.click();
});
attachmentInput.addEventListener("cancel", finishFilePick);
attachmentInput.addEventListener("change", finishFilePick);
async function finishFilePick() {
  const pick = filePick;
  filePick = null;
  const files = Array.from(attachmentInput.files);
  attachmentInput.value = "";
  if (pick && (pick.draft !== attachments || inputEl.value !== pick.value)) return;
  const added = files.length && await addAttachments(files);
  if (!pick || pick.draft !== attachments || inputEl.value !== pick.value) return;
  inputEl.focus();
  if (added) {
    inputEl.setRangeText("", pick.start, pick.end, "end");
    autoGrow();
    hideMenu();
  } else {
    inputEl.setSelectionRange(pick.end, pick.end);
    updateMenu();
  }
}
inputEl.addEventListener("paste", (event) => {
  const data = event.clipboardData;
  const files = Array.from((data && data.files) || []);
  if (files.length === 0) return;
  event.preventDefault();
  addAttachments(files);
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
  addAttachments(files);
});
sessionNew.addEventListener("click", createSession);
byId("sessions-heading").addEventListener("click", () => selectSessionList(false));
byId("sessions-archived").addEventListener("click", () => selectSessionList(true));
sessionList.parentElement.addEventListener("scroll", () => {
  sessionList.querySelector(".conv__menu:popover-open")?.hidePopover();
});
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
themeToggleTop.addEventListener("click", toggleTheme);
byId("lead-refresh").addEventListener("click", () => scheduleActivityRefresh(0));
leadSchedule.querySelector("button").onclick = () => {
  selectActivityTab("schedule");
  openActivity();
};
activityButton.addEventListener("click", () => {
  if (activityPanel.open) closeActivity(true);
  else openActivity();
});
activityPin.addEventListener("click", () => {
  activityPinned = !activityPinned;
  saveActivityPinned();
  syncActivityPin();
  if (activityPinned) openActivity();
});
activityClose.addEventListener("click", () => closeActivity(true));
activityRefresh.addEventListener("click", () => refreshActivity());
activityPanel.addEventListener("close", () => {
  hideTaskDetail();
  activityButton.setAttribute("aria-expanded", "false");
  syncActivityPoll();
  if (activityPinned) {
    activityPinned = false;
    saveActivityPinned();
    syncActivityPin();
  }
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
    if (taskDetail.contains(target) || planDock.contains(target)) return;
    if (!detailAnchor?.contains(target)) hideTaskDetail();
    if (activityPanel.contains(target) || activityButton.contains(target)) return;
    closeActivity();
  },
  true,
);
document.addEventListener(
  "pointerdown",
  (event) => {
    if (modelMenu.hidden) return;
    const target = event.target;
    if (!(target instanceof Node)) return;
    if (modelMenu.contains(target) || settingsButton.contains(target)) return;
    closeModelMenu();
  },
  true,
);
settingsButton.addEventListener("click", () => {
  if (modelMenu.hidden) openModelMenu();
  else closeModelMenu();
});
modelMenuSearch.addEventListener("input", () => {
  modelMenuQuery = modelMenuSearch.value;
  renderModelMenuModels();
});
modelMenuSearch.addEventListener("keydown", (event) => {
  if (event.key !== "Enter") return;
  event.preventDefault();
  modelMenuModels.querySelector(".model-menu__item:not(:disabled)")?.click();
});
modelsButton.addEventListener("click", () => openSettings("general"));
settingsClose.addEventListener("click", () => settingsPanel.close());
settingsCancel.addEventListener("click", () => settingsPanel.close());
settingsSave.addEventListener("click", saveSettings);
settingsTabs.forEach((tab, index) => {
  tab.addEventListener("click", () => selectSettingsTab(tab.dataset.settingsTab));
  tab.addEventListener("keydown", (event) => {
    const key = event.key;
    let next = -1;
    if (key === "ArrowDown" || key === "ArrowRight") {
      next = (index + 1) % settingsTabs.length;
    } else if (key === "ArrowUp" || key === "ArrowLeft") {
      next = (index - 1 + settingsTabs.length) % settingsTabs.length;
    } else if (key === "Home") {
      next = 0;
    } else if (key === "End") {
      next = settingsTabs.length - 1;
    }
    if (next < 0) return;
    event.preventDefault();
    selectSettingsTab(settingsTabs[next].dataset.settingsTab);
    settingsTabs[next].focus({ preventScroll: true });
  });
});
providerEl.addEventListener("change", () => {
  renderSettingsSelections(providerEl.value, "");
});
modelsAddProvider.addEventListener("click", addProviderDraft);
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
lightboxClose.addEventListener("click", () => lightboxEl.close());
lightboxEl.addEventListener("click", (event) => {
  if (event.target === lightboxEl) lightboxEl.close();
});
lightboxEl.addEventListener("close", () => {
  lightboxImg.src = "";
});

document.addEventListener("keydown", (event) => {
  if (childDialog.open || byId("review-dialog").open) return;
  if (event.key === "Escape" && sessionList.querySelector(".conv__menu:popover-open")) return;
  if (event.key === "Escape" && !modelMenu.hidden) {
    event.preventDefault();
    closeModelMenu({ restoreFocus: true });
    return;
  }
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "k") {
    if (settingsPanel.open) return;
    event.preventDefault();
    closeActivity();
    if (mobileQuery.matches && !shell.classList.contains("is-open")) openDrawer();
    if (!mobileQuery.matches && collapsed) toggleSidebar();
    sessionSearch.focus();
    sessionSearch.select();
    return;
  }
  if (event.key === "Escape") {
    if (agentView && !document.querySelector("dialog[open]") && !shell.classList.contains("is-open")) {
      switchAgent("lead");
      return;
    }
    if (menuVisible) hideMenu();
    closeActivity();
    if (settingsPanel.open) settingsPanel.close();
    if (mobileQuery.matches && shell.classList.contains("is-open")) closeDrawer();
  }
});

window.addEventListener("resize", () => {
  closeModelMenu();
  if (statsState.openId) placeStatsPopover();
});

window.addEventListener("beforeunload", () => {
  if (source) source.close();
});

async function reconnectWorkspace(closed) {
  if (source !== closed) return;
  const ready = await workspaces.prepare({ reconnect: true });
  if (!ready || source !== closed) return;
  resetChat();
  setBusy(false);
  commandsPromise = null;
  historyCutoff = 0;
  loadingEvents = null;
  await loadWorkspace();
}

async function loadWorkspace() {
  const seq = ++historySeq;
  loadSettingsSummary();
  loadCommands();
  const cutoff = await loadHistory("", seq);
  initialised = true;
  connectEvents(cutoff);
  loadSessions();
  refreshActivity();
}

async function start() {
  applyCollapse();
  syncSidebarUi();
  autoGrow();
  activityTab = readActivityTab();
  selectActivityTab(activityTab);
  syncActivityPin();
  shell.inert = true;
  const ready = await workspaces.prepare();
  shell.inert = false;
  if (!ready) return;
  await loadWorkspace();
  if (activityPinned) openActivity({ focus: false });
  document.addEventListener("visibilitychange", () => {
    window.clearTimeout(activityRefreshTimer);
    activityRefreshTimer = null;
    checkStream();
    syncActivityPoll();
    if (current) {
      syncPhaseClock(current);
      if (!document.hidden) showPhase(current);
    }
    if (!document.hidden) refreshActivity();
  });
}

const leadBoard = createLeadBoard({
  getJson, postJson, showToast, sessionTitleText, switchSession, loadSessions, scrollToEnd, createPicker,
  sessions: () => sessions,
  current: () => viewPath,
  taskMarkdown,
  roleChanged() {
    renderLeadSchedule();
    otherSessionsOpen = false;
    collapsed = leadBoard.active || readCollapsed();
    closeDrawer(false);
    applyCollapse();
    syncSidebarUi();
    renderSessions();
    layoutModeRail();
    reviews.leave();
    selectWorktree(false);
    loadSettingsSummary();
    commandsPromise = null;
  },
});

const reviews = createReviewBoard({
  getJson,
  postJson,
  session: () => ({ path: viewPath, seq: historySeq, busy }),
  prepare() {
    if (pendingInteraction) {
      showToast("请先处理会话中的待答请求");
      return false;
    }
    if (agentView) switchAgent("lead");
    hideMenu();
    closeModelMenu();
    closeActivity();
    return true;
  },
  draft(text, display = "") {
    const base = inputEl.value;
    inputEl.value = [base, text].filter(Boolean).join("\n\n");
    const label = typeof display === "string" ? display.trim() : "";
    draftDisplay = !base.trim() && label ? { value: inputEl.value, display: label } : null;
    inputEl.dispatchEvent(new Event("input", { bubbles: true }));
    inputEl.focus();
    showToast("已加入会话草稿，请核对后发送");
  },
  async run(base, action) {
    const seq = historySeq;
    try {
      const data = await postJson("/api/changeset/run", { base, action });
      if (seq !== historySeq) return;
      if (data.send) await runSends(data.send);
    } catch (error) {
      if (seq === historySeq) showToast(error.message, true);
    }
  },
});

const fileViewer = createFileViewer({
  container: threadScroll,
  request: (ref, signal) => postJson("/api/files/preview", { ...ref, session_id: fileSession }, signal),
  rawUrl: (ref) => {
    const params = new URLSearchParams({ session_id: fileSession });
    if (ref.attachment) params.set("attachment", ref.attachment);
    else params.set("path", ref.path);
    return apiUrl(`/api/files/raw?${params}`);
  },
  open: (ref) => postJson("/api/files/open", { ...ref, session_id: fileSession }),
  markdown, copyText, openImageLightbox, notify: showToast, settings: () => openFileSettings(),
});

initTheme();
const rebuildMessageNav = setupMessageNav();
start();
