#!/usr/bin/env node
/*
 * tao Web 外壳的端到端行为校验. 用 Edge/Chrome 的 headless 模式跑真实页面,
 * 不引依赖: 原生 WebSocket 连 CDP, 在页面上下文里调用前端函数与点击 DOM.
 *
 * 主要检查:
 *   1. markdown 渲染: 粗体包代码不再漏 **, 软换行并成一段.
 *   2. 过程栏: 每段思考预览一行，保留最新一步，按发生顺序回放。
 *   3. 会话行: hover 出重命名和归档按钮, 改名、归档、预览与恢复走真实接口.
 *   4. 设置和模型配置: 鼠标与键盘只能展开页面内的选项列表.
 *
 * 跑法:
 *   node scripts/verify_web_ui.mjs --url http://127.0.0.1:8000 [--mutate]
 * --mutate 会新建一个临时会话再改名、归档和恢复. 对临时 serve 实例跑最安全,
 * 对正在用的实例跑会切走当前会话.
 */
"use strict";

import { evaluate, launchPage, sleep, waitUntil } from "./lib/browser.mjs";

function parseArgs(argv) {
  const options = { url: "http://127.0.0.1:8000", mutate: false, edge: process.env.EDGE_PATH || "" };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--url") options.url = argv[++i];
    else if (arg === "--edge") options.edge = argv[++i];
    else if (arg === "--mutate") options.mutate = true;
    else if (arg.startsWith("--")) throw new Error(`未知参数: ${arg}`);
  }
  return options;
}



function pushCheck(checks, name, ok, detail) {
  checks.push({ name, ok, detail: detail || "" });
}

async function checkRenderer(cdp, checks) {
  const cases = [
    ["粗体包行内代码", "**`read`** — 只读", "<p><strong><code>read</code></strong> — 只读</p>"],
    ["段内软换行并成一段", "a\nb", "<p>a b</p>"],
    ["标题独立成块", "## 步骤", '<h2 class="md-h">步骤</h2>'],
    [
      "链接目标受限",
      "[点我](javascript:alert(1))",
      "<p>[点我](javascript:alert(1))</p>",
    ],
  ];
  for (const [name, input, expected] of cases) {
    const actual = await evaluate(cdp, `window.LearnMarkdown.render(${JSON.stringify(input)})`);
    pushCheck(checks, name, actual === expected, actual);
  }
}

async function checkSlashMenu(cdp, checks) {
  const result = await evaluate(cdp, `(async () => {
    const saved = commandsPromise;
    const draft = inputEl.value;
    const tick = () => new Promise(resolve => requestAnimationFrame(resolve));
    const type = async (before, after = "") => {
      inputEl.value = before + after;
      inputEl.setSelectionRange(before.length, before.length);
      inputEl.dispatchEvent(new Event("input"));
      await tick();
    };
    const key = (key, isComposing = false) => inputEl.dispatchEvent(
      new KeyboardEvent("keydown", {key, isComposing, bubbles: true, cancelable: true})
    );
    try {
      commandsPromise = Promise.resolve([
        {kind: "builtin", name: "/help"}, {kind: "skill", name: "/demo"}
      ]);
      inputEl.focus();
      await type("首行\\n请用/de", "检查");
      const opened = menuVisible && menuEntries.length === 1;
      key("Enter", true);
      const composing = menuVisible && inputEl.value.endsWith("/de检查");
      key("Enter");
      const middle = inputEl.value === "首行\\n请用 /demo 检查" &&
        inputEl.selectionStart === inputEl.value.indexOf("检查") && !menuVisible;
      await type("用 /skill:de", " 继续");
      menuEl.querySelector(".slash-row").click();
      const explicit = inputEl.value === "用 /demo 继续";
      await type("先", "后");
      slashButton.click();
      await tick();
      key("Tab");
      const button = inputEl.value === "先 /demo 后";
      await type("/skill:demo 我在输入文字");
      const closed = !menuVisible;
      let resolve;
      commandsPromise = new Promise(done => { resolve = done; });
      await type("用 /");
      key("Escape");
      resolve([{kind: "skill", name: "/demo"}]);
      await tick();
      return {opened, composing, middle, explicit, button, closed, cancelled: !menuVisible};
    } finally {
      commandsPromise = saved;
      inputEl.value = draft;
      hideMenu();
      autoGrow();
    }
  })()`);
  pushCheck(checks, "句中技能补全保留前后文与光标，不干扰输入法",
    result.opened && result.composing && result.middle, JSON.stringify(result));
  pushCheck(checks, "兼容 /skill: 前缀和按钮插入，后续文字关闭菜单",
    result.explicit && result.button && result.closed, JSON.stringify(result));
  pushCheck(checks, "取消后迟到的技能列表不重开菜单", result.cancelled);
}

async function checkReports(cdp, checks) {
  const result = await evaluate(cdp, `(() => {
    const before = modeSwitch.getAttribute("aria-checked");
    const first = "s5 核验全部通过，包括 11 种错误参数均被拒绝，未确认的写操作全部被拒。我把 s8 的依赖补上 s9，避免它在接线前被派出去。";
    const last = "s5 核验全部通过，11 种错误参数都被拒绝，未确认的写操作全部被拒。我把 s8 的依赖补上 s9，避免它提前被派出去。现在等待 s9 接线。";
    try {
      modeSwitch.setAttribute("aria-checked", "true");
      resetChat();
      const text = first + "\\n\\n" + last;
      appendDelta({delta:text});
      finishTurn();
      const live = chatEl.querySelector(".previous-report");
      const folded = live && !live.open && live.textContent.includes(first) && chatEl.innerText.includes(last);
      resetChat();
      const report = text => [
        {role:"user", text:"source=subagent name=lead/test status=completed\\n\\n核验"},
        {role:"assistant", text},
      ];
      renderHistory(report(text));
      const history = Boolean(chatEl.querySelector(".previous-report"));
      resetChat();
      renderHistory(report(first + "\\n\\n" + last.replace("11", "12")));
      const changed = !chatEl.querySelector(".previous-report");
      return {folded, history, changed};
    } finally {
      modeSwitch.setAttribute("aria-checked", before);
      resetChat();
    }
  })()`);
  pushCheck(checks, "超管相似汇报在流式结束和回放时可展开，数字变化不折叠",
    result.folded && result.history && result.changed, JSON.stringify(result));
}

async function checkMessageActions(cdp, checks) {
  const result = await evaluate(cdp, `(async () => {
    const original = window.fetch;
    const draft = inputEl.value;
    const wasBusy = busy;
    const pause = () => new Promise(resolve => setTimeout(resolve, 20));
    const sent = [];
    const actions = [];
    let items = [];
    let offline = true;
    window.fetch = async (path, options) => {
      if (path === "/api/overview") return Response.json({queued_messages:items});
      if (path === "/api/chat") {
        if (offline) throw new TypeError("offline");
        sent.push(JSON.parse(options.body));
        return Response.json({ok:true, output:""});
      }
      if (path === "/api/steer") {
        items.push({id:String(items.length), text:JSON.parse(options.body).text});
        return Response.json({ok:true, queued_messages:items});
      }
      if (path === "/api/queue") {
        const {id, text, action} = JSON.parse(options.body);
        actions.push(action);
        if (action === "promote") items.reverse();
        if (action === "edit") items.find(x => x.id === id).text = text;
        if (action === "remove") items = items.filter(x => x.id !== id);
        return Response.json({ok:true, queued_messages:items});
      }
      return original(path, options);
    };
    try {
      setBusy(false);
      inputEl.value = "用 /skill:demo 测试";
      autoGrow();
      const chip = skillMirror.querySelector(".skill-tag")?.textContent;
      await sendCurrent();
      const failed = chatEl.querySelector('[data-delivery="failed"]');
      const feedback = failed.querySelector('[role="status"]').textContent;
      const tag = failed.querySelector(".skill-tag")?.textContent;
      offline = false;
      failed.dataset.entryId = "u1";
      failed.querySelector('[aria-label="重新编辑"]').click();
      failed.querySelector(".msg__body").textContent = "改后重发";
      failed.querySelector(".message-actions button:last-child").click();
      await pause();
      chatEl.querySelector('.msg--user:last-child [aria-label="重新发送"]').click();
      await pause();
      setBusy(true);
      await submitMessage("甲");
      await submitMessage("乙");
      queueBox.lastChild.children[2].click();
      await pause();
      queueBox.firstChild.children[1].click();
      queueBox.querySelector("textarea").value = "乙改";
      queueBox.querySelector(".message-edit button:last-child").click();
      await pause();
      queueBox.lastChild.children[3].click();
      await pause();
      const queue = queueBox.innerText;
      const tool = buildTool({name:"skill",args:{name:"demo"}});
      settleTool(tool, {text:"技能内容"});
      const toolHidden = tool.box.querySelector(".skill-tag")?.textContent === "demo" && !tool.box.textContent.includes("技能内容");
      return {chip, tag, feedback, sent, queue, actions, toolHidden};
    } finally {
      window.fetch = original;
      inputEl.value = draft;
      autoGrow();
      renderQueue([]);
      setBusy(wasBusy);
      resetChat();
    }
  })()`);
  pushCheck(checks, "断网保留用户消息、显示未确认并支持编辑重发和原文重发",
    result.feedback.includes("未确认") && result.sent.map(x => x.text).join() === "改后重发,改后重发", JSON.stringify(result));
  pushCheck(checks, "排队消息可编辑、插队和移除", result.queue.includes("乙改") &&
    !result.queue.includes("甲") && result.actions.join() === "promote,edit,remove", JSON.stringify(result));
  pushCheck(checks, "输入和消息区区分技能标签，成功工具隐藏正文",
    result.chip === "/skill:demo" && result.tag === "demo" && result.toolHidden, JSON.stringify(result));
}

async function checkStats(cdp, checks) {
  const result = await evaluate(cdp, `(() => {
    const original = sessionStats;
    const preference = detailedStats;
    const sample = {turns: 2, steps: 4, llm_ms: 2500, tool_ms: 1250, first_token_ms: 500,
      context_tokens: 50, context_window: 200, tokens_per_second: 32, input: 20, cache_read: 70, cache_write: 10, output: 40, total: 140};
    detailedStats = true;
    renderStats(sample);
    const bar = byId("session-stats");
    const detail = bar.innerText;
    renderStats({...sample, total:25265});
    const abbreviated = byId("usage").textContent;
    renderStats(sample);
    const meter = byId("context-meter");
    meter.click();
    const context = byId("stats-popover").innerText;
    meter.click();
    const performance = byId("performance");
    const usageButton = byId("usage");
    const pop = byId("stats-popover");
    performance.click();
    const openBox = pop.getBoundingClientRect();
    const triggerBox = performance.getBoundingClientRect();
    const popStyle = getComputedStyle(pop);
    const opened = {
      hidden: pop.hidden,
      tag: pop.tagName,
      role: pop.getAttribute("role"),
      expanded: performance.getAttribute("aria-expanded"),
      usageExpanded: usageButton.getAttribute("aria-expanded"),
      haspopup: performance.getAttribute("aria-haspopup"),
      above: openBox.height > 0 && openBox.bottom <= triggerBox.top + 1,
      position: popStyle.position,
      z: popStyle.zIndex,
      radius: popStyle.borderTopLeftRadius,
      dialog: document.getElementById("stats-dialog"),
      backdrop: document.querySelector(".stats-backdrop, #stats-backdrop"),
      tip: performance.hasAttribute("data-tip"),
      native: document.body.querySelectorAll("[title]").length,
      text: byId("stats-details").innerText,
    };
    performance.click();
    const toggled = pop.hidden === true && performance.getAttribute("aria-expanded") === "false"
      && !performance.hasAttribute("data-tip");
    usageButton.click();
    const usage = byId("stats-details").innerText;
    document.dispatchEvent(new KeyboardEvent("keydown", {
      key: "Escape", bubbles: true, cancelable: true,
    }));
    const escaped = pop.hidden === true && usageButton.getAttribute("aria-expanded") === "false"
      && document.activeElement === usageButton;
    usageButton.click();
    document.body.dispatchEvent(new PointerEvent("pointerdown", {
      bubbles: true, cancelable: true,
    }));
    const outside = pop.hidden === true && usageButton.getAttribute("aria-expanded") === "false";
    detailedStats = false;
    renderStats(sample);
    const compact = bar.innerText + meter.innerText;
    renderStats(null);
    const hidden = bar.hidden;
    detailedStats = preference;
    renderStats(original);
    return {detail, context, abbreviated, time: opened.text, usage, compact, hidden, opened, toggled, escaped, outside};
  })()`);
  pushCheck(checks, "输入框下方显示轮次、速度、用量和缓存命中率",
    result.abbreviated.includes("25.3K") && ["2 轮 4 步", "32.0 tok/s", "140 tokens", "70%"].every(s => result.detail.includes(s)), result.detail);
  pushCheck(checks, "两个统计按钮分别展示计时与 token 明细",
    ["最近输入（含缓存）", "上下文窗口", "50 / 200"].every(s => result.context.includes(s)) &&
    ["2.50 秒", "1.25 秒", "0.50 秒"].every(s => result.time.includes(s)) &&
    ["缓存读取", "70", "缓存写入", "10"].every(s => result.usage.includes(s)), JSON.stringify(result));
  pushCheck(checks, "简洁模式显示速度、上下文与命中率，空会话隐藏统计",
    result.hidden && result.compact.includes("25%") && result.compact.includes("32.0 tok/s") && result.compact.includes("70%") &&
    !result.compact.includes("步") && !result.compact.includes("tokens"), result.compact);
  const opened = result.opened;
  pushCheck(checks, "性能与用量在触发器上方展开浮层，没有遮罩",
    opened.hidden === false && opened.tag === "DIV" && opened.role === "dialog" &&
    opened.expanded === "true" && opened.usageExpanded === "false" && opened.haspopup === "dialog" &&
    opened.above === true && opened.position === "absolute" && opened.z === "100" &&
    opened.radius === "12px" && opened.dialog === null && opened.backdrop === null &&
    opened.tip === false && opened.native === 0 && result.toggled === true &&
    result.escaped === true && result.outside === true,
    JSON.stringify({ opened, toggled: result.toggled, escaped: result.escaped, outside: result.outside }));
}

async function checkNoNativeTitles(cdp, checks) {
  // 以前只查回到底部按钮和任务树, 工作区与用量上的 title 会漏过去.
  const result = await evaluate(cdp, `(() => {
    const original = sessionStats;
    const preference = detailedStats;
    detailedStats = true;
    renderStats({turns: 1, steps: 1, tokens_per_second: 1, input: 1, cache_read: 0,
      cache_write: 0, output: 1, total: 2});
    byId("usage").click();
    byId("workspace-switch").click();
    const native = document.body.querySelectorAll("[title]").length;
    const workspace = byId("workspace-dialog").querySelectorAll("[title]").length;
    const stats = byId("stats-popover").querySelectorAll("[title]").length;
    byId("workspace-dialog").close();
    if (!byId("stats-popover").hidden) byId("usage").click();
    detailedStats = preference;
    renderStats(original);
    return {
      native,
      workspace,
      stats,
      dialogOpen: byId("workspace-dialog").open,
      popHidden: byId("stats-popover").hidden,
    };
  })()`);
  pushCheck(
    checks,
    "整个页面没有原生 title，包括工作区切换和用量浮层",
    result.native === 0 && result.workspace === 0 && result.stats === 0 &&
      result.dialogOpen === false && result.popHidden === true,
    JSON.stringify(result),
  );
}

async function checkChrome(cdp, checks) {
  const result = await evaluate(cdp, `(() => {
    const toggle = byId("theme-toggle");
    const collapse = byId("sidebar-collapse");
    const chip = byId("settings-button");
    const icon = chip.querySelector("svg.icon use");
    const topToggle = byId("theme-toggle-top");
    const shellEl = byId("shell");
    const wasCollapsed = shellEl.classList.contains("is-collapsed");
    shellEl.classList.remove("is-collapsed");
    const topToggleHiddenOpen = Boolean(topToggle) && getComputedStyle(topToggle).display === "none";
    shellEl.classList.add("is-collapsed");
    const topToggleShownCollapsed = Boolean(topToggle) && getComputedStyle(topToggle).display !== "none";
    shellEl.classList.toggle("is-collapsed", wasCollapsed);
    const tr = toggle.getBoundingClientRect();
    const cr = collapse.getBoundingClientRect();
    return {
      placement: byId("sidebar").contains(toggle) &&
        toggle.parentElement.classList.contains("sidebar__head-actions") &&
        toggle.nextElementSibling === collapse &&
        tr.right <= cr.left + 1 &&
        Math.abs(tr.top + tr.height / 2 - (cr.top + cr.height / 2)) < 2,
      detached: !document.querySelector(".stage__head #theme-toggle"),
      topToggle: Boolean(topToggle) &&
        topToggle.querySelector("use")?.getAttribute("href") === "#i-moon" &&
        topToggleHiddenOpen &&
        topToggleShownCollapsed,
      statusRemoved: !byId("status") && !byId("status-text"),
      chipIcon: Boolean(icon) && icon.getAttribute("href") === "#i-spark",
      chipState: chip.dataset.state || "",
    };
  })()`);
  pushCheck(
    checks,
    "主题按钮移到会话栏收起按钮左侧",
    result.placement && result.detached,
    JSON.stringify(result),
  );
  pushCheck(
    checks,
    "收起侧栏后顶栏左侧仍显示明暗切换",
    result.topToggle,
    JSON.stringify(result),
  );
  pushCheck(
    checks,
    "连接状态用模型按钮图标表示，不单设状态指示",
    result.statusRemoved && result.chipIcon && result.chipState === "idle",
    JSON.stringify(result),
  );
}

async function checkPickers(cdp, checks) {
  const run = (expression) => evaluate(cdp, expression);
  async function click(selector) {
    const point = await run(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      el.scrollIntoView({ block: "nearest" });
      const r = el.getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    })()`);
    for (const type of ["mousePressed", "mouseReleased"]) {
      await cdp.send("Input.dispatchMouseEvent", { type, ...point, button: "left", clickCount: 1 });
    }
  }
  async function key(key) {
    for (const type of ["keyDown", "keyUp"]) await cdp.send("Input.dispatchKeyEvent", { type, key });
  }
  await run("openSettings()");
  pushCheck(checks, "常规设置不再切换过程显示方式", await run('!byId("process-view")'));
  const generalIds = ["stats-view", "default-approval", "sse-format"];
  for (const id of [...generalIds, "provider", "model", "thinking"]) {
    await run(`selectSettingsTab(${JSON.stringify(generalIds.includes(id) ? "general" : "models")})`);
    if (id === "default-approval" && await run(`byId("${id}").disabled`)) continue;
    await click("#" + id);
    const ok = await run(`(() => {
      const button = byId("${id}");
      const list = byId(button.getAttribute("aria-controls"));
      const row = byId(button.getAttribute("aria-activedescendant"));
      return !document.querySelector("select, datalist, input[list]") &&
        button.getAttribute("aria-expanded") === "true" && list?.role === "listbox" &&
        list.offsetHeight > 0 && list.contains(row) && row.ariaSelected === "true";
    })()`);
    pushCheck(checks, id + " 展开页面内列表", ok);
    if (id === "provider") {
      await key("Escape");
      await run(`settingsProviders = [
        { id: "a", models: [{ id: "model-a" }] },
        { id: "b", models: [{ id: "model-b" }] },
      ]; renderSettingsSelections("a", "model-a")`);
      await click("#provider");
      await key("ArrowDown");
      await key("Escape");
      pushCheck(checks, "取消选择不改变模型", await run(
        'settingsPanel.open && providerEl.value === "a" && modelEl.value === "model-a"',
      ));
      await click("#provider");
      await click('#provider-options [role="option"]:last-child');
      pushCheck(checks, "供应商切换联动模型", await run(
        'providerEl.value === "b" && modelEl.value === "model-b"',
      ));
    } else if (id === "thinking") {
      await key("End");
      await key("Enter");
      pushCheck(checks, "键盘确认思考档位", await run('thinkingEl.value === "high"'));
      await click("#thinking");
      await click('#thinking-options [role="option"]');
      pushCheck(checks, "点击恢复未指定档位", await run('thinkingEl.value === ""'));
    } else {
      await key("Escape");
      pushCheck(checks, id + " Esc 只收起列表", await run(
        `byId("${id}").ariaExpanded === "false" && byId("${id}").closest("dialog").open`,
      ));
    }
  }
  await run("settingsPanel.close()");
}

async function checkModelMenu(cdp, checks) {
  const result = await evaluate(
    cdp,
    `(async () => {
      const fetchReal = window.fetch;
      const requests = [];
      const savedProviders = settingsProviders;
      const catalog = {
        current: { provider: "provider-a", model: "model-a" },
        providers: [
          {
            id: "provider-a",
            base_url: "http://a.invalid/v1",
            models: [
              { id: "model-a", name: "Model A", context_window: 128000, max_output: 4096, input: ["text"] },
              { id: "model-b", name: "Model B", context_window: 128000, max_output: 4096, input: ["text"] },
              { id: "model-fast", name: "Fast", context_window: 128000, max_output: 4096, input: ["text"] },
              { id: "model-pro", name: "Pro", context_window: 128000, max_output: 4096, input: ["text"] },
              { id: "model-mini", name: "Mini", context_window: 128000, max_output: 4096, input: ["text"] },
            ],
          },
          {
            id: "provider-b",
            base_url: "http://b.invalid/v1",
            models: [
              { id: "model-c", name: "Other C", context_window: 128000, max_output: 4096, input: ["text"] },
            ],
          },
        ],
      };
      const state = { provider: "provider-a", model: "model-a", thinking: "high" };
      const settings = () => ({
        provider: state.provider,
        model: state.model,
        thinking: state.thinking,
        format: "ag-ui",
        formats: ["ag-ui", "tao/v1"],
        approval: "ask",
        default_approval: "ask",
        approval_locked: false,
        tool_labels: {},
        management: false,
        management_available: true,
        brief: false,
        brief_available: true,
      });
      const tick = () => new Promise((resolve) => setTimeout(resolve, 20));
      async function until(test, label) {
        for (let i = 0; i < 100; i += 1) {
          if (test()) return true;
          await tick();
        }
        throw new Error("等待超时: " + label);
      }
      window.fetch = (path, options) => {
        if (path === "/api/models") return Promise.resolve(Response.json(catalog));
        if (path === "/api/settings") {
          const body = options && options.body ? JSON.parse(options.body) : {};
          if (Object.keys(body).length > 0) {
            requests.push(body);
            Object.assign(state, body);
          }
          return Promise.resolve(Response.json(settings()));
        }
        return fetchReal(path, options);
      };
      try {
        settingsPanel.close();
        settingsButton.click();
        await until(() => modelMenu.querySelectorAll(".model-menu__item").length > 0, "快捷菜单展开");
        const opened = {
          settings: settingsPanel.open,
          hidden: modelMenu.hidden,
          expanded: settingsButton.getAttribute("aria-expanded"),
          controls: settingsButton.getAttribute("aria-controls"),
          models: [...modelMenuModels.querySelectorAll(".model-menu__item")].map((el) => ({
            provider: el.dataset.provider,
            model: el.dataset.model,
            label: el.textContent,
            selected: el.getAttribute("aria-pressed") === "true",
          })),
          providers: [...modelMenuProviders.querySelectorAll(".model-menu__provider")].map((el) => ({
            id: el.dataset.provider,
            active: el.getAttribute("aria-pressed") === "true",
          })),
          providerHidden: modelMenuProviders.hidden,
          searchHidden: modelMenuSearch.hidden,
          focused: document.activeElement?.id || "",
          thinking: [...modelMenuThinking.querySelectorAll(".model-menu__think")].map((el) => ({
            value: el.dataset.thinking,
            selected: el.getAttribute("aria-pressed") === "true",
          })),
        };
        modelMenuProviders.querySelector('[data-provider="provider-b"]').click();
        const otherProvider = {
          active: modelMenuProviders.querySelector('[aria-pressed="true"]').dataset.provider,
          models: [...modelMenuModels.querySelectorAll(".model-menu__item")].map(
            (el) => el.dataset.model,
          ),
        };
        modelMenuProviders.querySelector('[data-provider="provider-a"]').click();
        modelMenuSearch.value = "fast";
        modelMenuSearch.dispatchEvent(new Event("input", { bubbles: true }));
        const filtered = [...modelMenuModels.querySelectorAll(".model-menu__item")].map(
          (el) => el.dataset.model,
        );
        modelMenuSearch.value = "nothing";
        modelMenuSearch.dispatchEvent(new Event("input", { bubbles: true }));
        const noMatch = modelMenuModels.querySelector(".model-menu__empty")?.textContent || "";
        modelMenuSearch.value = "";
        modelMenuSearch.dispatchEvent(new Event("input", { bubbles: true }));
        modelMenuModels.querySelector('[data-provider="provider-a"][data-model="model-b"]').click();
        await until(() => byId("model-name").textContent === "model-b", "切换模型");
        const modelApplied = {
          request: requests[0],
          chip: byId("model-name").textContent,
          tip: settingsButton.dataset.tip,
          open: !modelMenu.hidden,
          focused: document.activeElement?.dataset.model || "",
        };
        modelMenuThinking.querySelector('[data-thinking="low"]').click();
        await until(() => byId("model-thinking").textContent === "思考 low", "切换思考档位");
        const thinkingApplied = {
          request: requests[1],
          chip: byId("model-thinking").textContent,
          focused: document.activeElement?.dataset.thinking || "",
        };
        modelMenuModels.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true }));
        const insideStays = !modelMenu.hidden;
        document.body.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true }));
        const outsideCloses =
          modelMenu.hidden && settingsButton.getAttribute("aria-expanded") === "false";
        settingsButton.click();
        await until(() => modelMenu.querySelectorAll(".model-menu__item").length > 0, "再次展开");
        document.activeElement.dispatchEvent(
          new KeyboardEvent("keydown", { key: "Escape", bubbles: true }),
        );
        const escaped = modelMenu.hidden && document.activeElement === settingsButton;
        settingsButton.click();
        await until(() => modelMenu.querySelectorAll(".model-menu__item").length > 0, "第三次展开");
        settingsButton.click();
        const toggled = modelMenu.hidden;
        return {
          opened,
          otherProvider,
          filtered,
          noMatch,
          modelApplied,
          thinkingApplied,
          insideStays,
          outsideCloses,
          escaped,
          toggled,
        };
      } finally {
        window.fetch = fetchReal;
        settingsProviders = savedProviders;
        if (!modelMenu.hidden) closeModelMenu();
        await loadSettingsSummary();
      }
    })()`,
  );
  const models = result.opened.models;
  pushCheck(
    checks,
    "右上角模型标签直接展开模型与思考菜单，不打开设置面板",
    result.opened.settings === false &&
      result.opened.hidden === false &&
      result.opened.expanded === "true" &&
      result.opened.controls === "model-menu" &&
      models.length === 5 &&
      models.map((item) => item.label).join(",") ===
        "Model A (model-a),Model B (model-b),Fast (model-fast),Pro (model-pro),Mini (model-mini)" &&
      result.opened.providers.map((item) => item.id).join(",") === "provider-a,provider-b" &&
      result.opened.providers[0].active &&
      !result.opened.providerHidden &&
      !result.opened.searchHidden &&
      result.opened.focused === "model-menu-search" &&
      models[0].selected &&
      result.opened.thinking.map((item) => item.value).join(",") === "off,low,medium,high" &&
      result.opened.thinking.find((item) => item.selected)?.value === "high",
    JSON.stringify(result.opened),
  );
  pushCheck(
    checks,
    "模型多时按供应商分栏并支持搜索过滤",
    result.otherProvider.active === "provider-b" &&
      result.otherProvider.models.join(",") === "model-c" &&
      result.filtered.join(",") === "model-fast" &&
      result.noMatch === "没有匹配的模型",
    JSON.stringify({
      otherProvider: result.otherProvider,
      filtered: result.filtered,
      noMatch: result.noMatch,
    }),
  );
  pushCheck(
    checks,
    "点选模型立即提交并更新标签",
    JSON.stringify(result.modelApplied.request) ===
      JSON.stringify({ provider: "provider-a", model: "model-b" }) &&
      result.modelApplied.chip === "model-b" &&
      result.modelApplied.tip.includes("思考 high") &&
      result.modelApplied.open &&
      result.modelApplied.focused === "model-b",
    JSON.stringify(result.modelApplied),
  );
  pushCheck(
    checks,
    "点选思考档位立即提交并更新标签",
    JSON.stringify(result.thinkingApplied.request) === JSON.stringify({ thinking: "low" }) &&
      result.thinkingApplied.chip === "思考 low" &&
      result.thinkingApplied.focused === "low",
    JSON.stringify(result.thinkingApplied),
  );
  pushCheck(
    checks,
    "菜单内点击不关闭，外部点击与 Esc 收起并回焦",
    result.insideStays && result.outsideCloses && result.escaped && result.toggled,
    JSON.stringify(result),
  );
}

async function clickSelector(cdp, selector) {
  const point = await evaluate(
    cdp,
    `(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) return null;
      el.scrollIntoView({ block: "nearest" });
      const r = el.getBoundingClientRect();
      return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    })()`,
  );
  if (!point) throw new Error(`找不到元素: ${selector}`);
  for (const type of ["mousePressed", "mouseReleased"]) {
    await cdp.send("Input.dispatchMouseEvent", { type, ...point, button: "left", clickCount: 1 });
  }
}

async function checkModelsConfig(cdp, checks) {
  const run = (expression) => evaluate(cdp, expression);
  await run("openSettings('models')");
  const initial = await run(`(() => {
    const cards = [...document.querySelectorAll("#providers-list .provider-card")];
    const body = document.querySelector("#settings-panel .settings__body");
    return {
      count: cards.length,
      allCollapsed: cards.length > 0 && cards.every((card) =>
        card.querySelector(".provider-card__head")?.getAttribute("aria-expanded") === "false"),
      bodies: document.querySelectorAll("#providers-list .provider-card__body").length,
      addModels: document.querySelectorAll("#providers-list .models-add").length,
      addProvider: !!byId("models-add-provider"),
      noNative: !document.querySelector("select, datalist, input[list]"),
      bodyOverflow: body ? body.scrollHeight - body.clientHeight : 0,
    };
  })()`);
  pushCheck(
    checks,
    "模型配置默认全部收起且无添加模型按钮",
    initial.allCollapsed &&
      initial.bodies === 0 &&
      initial.addModels === 0 &&
      initial.addProvider &&
      initial.noNative,
    JSON.stringify(initial),
  );
  if (initial.count === 4) {
    pushCheck(
      checks,
      "4 个供应商默认收起时设置页不滚动",
      initial.bodyOverflow <= 1,
      JSON.stringify({ overflow: initial.bodyOverflow }),
    );
  }
  const initialCount = initial.count;
  await clickSelector(cdp, "#models-add-provider");
  const draft = await run(`(() => {
    const card = document.querySelector("#providers-list .provider-card");
    const idInput = card?.querySelector(".provider-card__id");
    const keyInput = card?.querySelector(".provider-card__api-key");
    return {
      count: modelsDraft.length,
      isNewFirst: modelsDraft[0]?.is_new === true,
      expanded: card?.querySelector(".provider-card__head")?.getAttribute("aria-expanded") === "true",
      bodies: document.querySelectorAll("#providers-list .provider-card__body").length,
      hasId: !!idInput,
      hasBaseUrl: !!card?.querySelector(".provider-card__base-url"),
      keyIsInput: keyInput?.tagName === "INPUT",
      keyPlaceholder: keyInput?.placeholder || "",
      focused: document.activeElement === idInput,
      addModel: !!card?.querySelector(".models-add"),
      emptyHint: card?.querySelector(".models-empty")?.textContent || "",
    };
  })()`);
  pushCheck(
    checks,
    "添加供应商生成展开草稿并聚焦供应商 ID",
    draft.count === initialCount + 1 &&
      draft.isNewFirst &&
      draft.expanded &&
      draft.bodies === 1 &&
      draft.hasId &&
      draft.hasBaseUrl &&
      draft.keyIsInput &&
      draft.focused &&
      draft.addModel &&
      draft.emptyHint.includes("添加模型"),
    JSON.stringify(draft),
  );
  pushCheck(
    checks,
    "新增供应商 API Key 是可选的文本输入",
    draft.keyPlaceholder.includes("$ENV") && draft.keyPlaceholder.includes("留空"),
    JSON.stringify({ placeholder: draft.keyPlaceholder }),
  );
  await run(`(() => {
    const card = document.querySelector("#providers-list .provider-card");
    const idInput = card.querySelector(".provider-card__id");
    idInput.value = "verify-provider";
    idInput.dispatchEvent(new Event("input", { bubbles: true }));
    const urlInput = card.querySelector(".provider-card__base-url");
    urlInput.value = "https://example.com/v1";
    urlInput.dispatchEvent(new Event("input", { bubbles: true }));
    return true;
  })()`);
  await clickSelector(cdp, "#providers-list .provider-card .models-add");
  const withModel = await run(`(() => {
    const card = document.querySelector("#providers-list .provider-card");
    const models = card?.querySelectorAll(".model-card") || [];
    const modelId = card?.querySelector(".model-card__id");
    return {
      modelCount: models.length,
      draftModels: modelsDraft[0]?.models?.length || 0,
      modelIdFocused: document.activeElement === modelId,
      providerName: card?.querySelector(".provider-card__name")?.textContent || "",
      meta: card?.querySelector(".provider-card__meta")?.textContent || "",
    };
  })()`);
  pushCheck(
    checks,
    "草稿供应商内添加模型",
    withModel.modelCount === 1 &&
      withModel.draftModels === 1 &&
      withModel.modelIdFocused &&
      withModel.providerName === "verify-provider" &&
      withModel.meta === "1 个模型",
    JSON.stringify(withModel),
  );
  await clickSelector(cdp, "#providers-list .provider-card .provider-delete");
  const restored = await run(`(() => {
    const cards = [...document.querySelectorAll("#providers-list .provider-card")];
    return {
      count: modelsDraft.length,
      cards: cards.length,
      anyNew: modelsDraft.some((provider) => provider.is_new),
      bodies: document.querySelectorAll("#providers-list .provider-card__body").length,
      addModels: document.querySelectorAll("#providers-list .models-add").length,
    };
  })()`);
  pushCheck(
    checks,
    "删除草稿恢复供应商列表",
    restored.count === initialCount &&
      restored.cards === initialCount &&
      !restored.anyNew &&
      restored.bodies === 0 &&
      restored.addModels === 0,
    JSON.stringify(restored),
  );
  await run("settingsPanel.close()");
}

async function checkHistory(cdp, checks) {
  const state = await evaluate(
    cdp,
    `(() => {
      const turns = [...document.querySelectorAll("#chat .turn")];
      return {
        turns: turns.length,
        heads: turns.map((turn) => turn.querySelectorAll(".msg__head").length),
        thinking: turns.map((turn) => turn.querySelectorAll(".thinking").length),
        lines: turns
          .map((turn) => turn.querySelector(".thinking__line"))
          .filter(Boolean)
          .map((node) => node.textContent),
        metas: turns
          .map((turn) => turn.querySelector(".thinking__meta"))
          .filter(Boolean)
          .map((node) => node.textContent),
        groups: [...document.querySelectorAll("#chat .thinking__reasoning")].map((group) => group.open),
        summaries: [...document.querySelectorAll("#chat .tool__summary")].map((node) => node.textContent),
      };
    })()`,
  );
  if (state.turns === 0) {
    checks.push({ name: "历史按轮分组", ok: true, detail: "当前会话没有历史, 跳过" });
    return;
  }
  pushCheck(checks, "历史每个用户轮一个头像", state.heads.every((count) => count === 1), JSON.stringify(state.heads));
  pushCheck(checks, "历史每轮最多一个过程栏", state.thinking.every((count) => count <= 1), JSON.stringify(state.thinking));
  pushCheck(
    checks,
    "历史思考是单行预览",
    state.lines.length > 0 && state.lines.every((text) => text.length > 0),
    JSON.stringify(state.lines.slice(0, 3)),
  );
  pushCheck(
    checks,
    "历史过程显示耗时与工具次数",
    state.metas.some(text => text.includes("秒") && text.includes("工具")),
    JSON.stringify(state.metas.slice(0, 3)),
  );
  pushCheck(checks, "历史每段思考默认收起", state.groups.every((open) => open === false), JSON.stringify(state.groups));
  pushCheck(
    checks,
    "历史工具摘要来自参数",
    state.summaries.length > 0 && state.summaries.every((text) => text.length > 0),
    JSON.stringify(state.summaries.slice(0, 4)),
  );

  await evaluate(
    cdp,
    `localStorage.setItem("tao.thinking", JSON.stringify({ [(viewPath || "memory") + "#0"]: true }))`,
  );
  const reloaded = cdp.once("Page.loadEventFired");
  await cdp.send("Page.reload");
  await reloaded;
  await waitUntil(cdp, `typeof source !== "undefined" && source !== null`, 10000, "重载后恢复连接");
  await waitUntil(cdp, `document.querySelectorAll("#chat .turn").length > 0`, 10000, "重载后历史出现");
  const restored = await evaluate(
    cdp,
    `document.querySelector("#chat .turn .thinking")?.dataset.open`,
  );
  pushCheck(checks, "过程栏展开状态在重载后恢复", restored === "true", String(restored));
}

async function checkThinking(cdp, checks) {
  await evaluate(
    cdp,
    `(() => {
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      chatEl.replaceChildren();
      send("client_prompt", { text: "终端发来的问题" });
      send("agent_start", {});
      send("message_start", { role: "assistant" });
      send("message_update", { thinking: "先想一下" });
      send("message_update", { delta: "**\\\`read\\\`** 只读" });
      return true;
    })()`,
  );
  await sleep(250);

  const setup = await evaluate(
    cdp,
    `(() => {
      const turn = chatEl.lastElementChild;
      const thinking = turn.querySelector(".thinking");
      return {
        prompt: chatEl.firstElementChild.textContent.includes("终端发来的问题"),
        heads: turn.querySelectorAll(".msg__head").length,
        hidden: thinking.hidden,
        open: turn.querySelector(".thinking__reasoning").open,
        line: turn.querySelector(".thinking__line").innerText,
        meta: turn.querySelector(".thinking__meta")?.textContent ?? "",
        html: turn.querySelector(".text").innerHTML,
        blocks: turn.querySelectorAll(".text .block").length,
        current: current !== null,
      };
    })()`,
  );
  pushCheck(checks, "终端或 ACP 的问题显示在回复之前", setup.prompt, String(setup.prompt));
  pushCheck(checks, "一轮只有一个头像", setup.heads === 1, String(setup.heads));
  pushCheck(checks, "思考默认收成一行", setup.hidden && !setup.open, JSON.stringify(setup));
  pushCheck(checks, "预览行显示最新思考", setup.line === "先想一下", setup.line);
  pushCheck(checks, "运行中不显示最终统计", setup.meta === "", setup.meta);
  pushCheck(
    checks,
    "流式尾巴已按 markdown 渲染",
    setup.html.includes("<strong><code>read</code></strong>"),
    setup.html,
  );
  pushCheck(checks, "流式已切出块", setup.blocks >= 1, String(setup.blocks));

  const opened = await evaluate(
    cdp,
    `(() => {
      const reasoning = chatEl.lastElementChild.querySelector(".thinking__reasoning");
      const body = reasoning.querySelector(".thinking__body");
      const toggle = reasoning.querySelector("summary");
      toggle.click();
      const expanded = reasoning.open && body.checkVisibility();
      toggle.click();
      return { expanded, collapsed: !reasoning.open && !body.checkVisibility() };
    })()`,
  );
  pushCheck(checks, "思考可直接展开再收起", opened.expanded && opened.collapsed, JSON.stringify(opened));

  await evaluate(
    cdp,
    `(() => {
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      send("message_end", { role: "assistant" });
      send("tool_start", { id: "call-1", name: "read", args: { path: "a.txt" } });
      send("tool_end", { id: "call-1", name: "read", status: "ok", duration_ms: 320, text: "FILE" });
      send("message_start", { role: "assistant" });
      send("message_update", { thinking: "第二轮" });
      send("message_update", { delta: "完成" });
      send("message_end", { role: "assistant" });
      return true;
    })()`,
  );
  await sleep(250);

  const formatted = await evaluate(
    cdp,
    `(() => {
      const turn = chatEl.lastElementChild;
      const thinking = turn.querySelector(".thinking");
      return {
        html: turn.querySelector(".text").innerHTML,
        latest: turn.querySelector(".turn__body .thinking__line").innerText,
        thinkingText: [...turn.querySelectorAll(".thinking__body")].map((node) => node.textContent),
        thinkingOrder: (() => {
          const rows = [...turn.querySelectorAll(".thinking__reasoning")];
          const tool = thinking.querySelector(".tool");
          if (rows.length < 2 || !tool) return false;
          const after = Node.DOCUMENT_POSITION_FOLLOWING;
          return Boolean(rows[0].compareDocumentPosition(tool) & after)
            && Boolean(tool.compareDocumentPosition(rows[1]) & after);
        })(),
        meta: turn.querySelector(".thinking__meta")?.textContent ?? "",
        current: current !== null,
      };
    })()`,
  );
  pushCheck(
    checks,
    "消息结束后粗体与代码都渲染",
    formatted.html.includes("<strong><code>read</code></strong>") && !formatted.html.includes("**"),
    formatted.html,
  );
  pushCheck(checks, "最新一步的思考留在正文", formatted.latest === "第二轮", formatted.latest);
  pushCheck(
    checks,
    "同一轮多段思考按输出顺序分开，工具夹在两段之间",
    formatted.thinkingText[0] === "先想一下" &&
      formatted.thinkingText[1] === "第二轮" &&
      formatted.thinkingOrder === true,
    JSON.stringify(formatted.thinkingText),
  );
  pushCheck(checks, "轮未结束时流指针保留", formatted.current === true, String(formatted.current));

  const grouped = await evaluate(
    cdp,
    `(() => {
      source.dispatchEvent(new MessageEvent("agent_end", { data: JSON.stringify({}) }));
      const turns = document.querySelectorAll("#chat .turn");
      const groups = document.querySelectorAll("#chat .process-group");
      const thinking = turns[0].querySelector(".thinking");
      if (thinking.dataset.open !== "true") turns[0].querySelector(".thinking__head").click();
      const tool = thinking.querySelector(".tool");
      const reasoning = thinking.querySelector(".thinking__reasoning");
      const reasoningBody = reasoning.querySelector(".thinking__body");
      const nested = !reasoning.open && !reasoningBody.checkVisibility() && tool.checkVisibility();
      reasoning.querySelector("summary").click();
      const nestedOpen = reasoning.open && reasoningBody.checkVisibility() && tool.checkVisibility();
      return {
        turns: turns.length,
        groups: groups.length,
        labels: [...thinking.querySelectorAll(".process-group__step")].map(node => node.innerText),
        labeledAnswer: !!turns[0].querySelector(".turn__body .process-group__step"),
        stage: thinking.querySelector(".text")?.textContent,
        answer: turns[0].querySelector(".turn__body > .text").innerText.trim(),
        tools: thinking.querySelectorAll(".tool").length,
        nested: nested && nestedOpen,
        duration: tool.querySelector(".tool__time").textContent,
        allTools: turns[0].querySelectorAll(".tool").length,
        count: turns[0].querySelector(".thinking__label").textContent,
        summary: tool.querySelector(".tool__summary").textContent,
        state: tool.querySelector(".tool__state").textContent,
        heads: turns[0].querySelectorAll(".msg__head").length,
        thinkingBlocks: turns[0].querySelectorAll(".thinking").length,
        meta: turns[0].querySelector(".thinking__meta").textContent,
        open: thinking.dataset.open,
        stored: localStorage.getItem("tao.thinking"),
        current,
      };
    })()`,
  );
  pushCheck(checks, "一轮结束后仍只有一个头像", grouped.heads === 1 && grouped.turns === 1, JSON.stringify(grouped));
  pushCheck(checks, "一轮只有一个过程栏", grouped.thinkingBlocks === 1, String(grouped.thinkingBlocks));
  pushCheck(
    checks,
    "结束后显示耗时与工具数",
    grouped.meta.includes("秒") && grouped.meta.includes("工具"),
    grouped.meta,
  );
  pushCheck(checks, "展开状态写进存储", (grouped.stored || "").includes('#0":true'), String(grouped.stored));
  pushCheck(checks, "工具收进同一过程栏，不在正文重复", grouped.groups === 1 && grouped.tools === 1 && grouped.allTools === 1, JSON.stringify(grouped));
  pushCheck(
    checks,
    "流式阶段回复跟随工具折叠，最新回复留在正文",
    grouped.stage?.trim() === "read 只读" && grouped.answer === "完成",
    JSON.stringify(grouped),
  );
  pushCheck(checks, "过程栏显示已收起的步数", grouped.count === "1 步" || grouped.count === "2 步", grouped.count);
  pushCheck(checks, "流式过程只为已归档的步骤标号",
    grouped.labels.join() === "Step 1" && !grouped.labeledAnswer, JSON.stringify(grouped.labels));
  pushCheck(checks, "工具摘要取调用参数", grouped.summary === "a.txt", grouped.summary);
  pushCheck(checks, "工具完成状态与执行耗时", grouped.state === "已完成" && grouped.duration === "320 毫秒", grouped.duration);
  pushCheck(checks, "独立折叠思考不影响步骤", grouped.nested);
  pushCheck(checks, "轮末流指针清空", grouped.current === null, String(grouped.current));
  pushCheck(checks, "展开后轮末也不收起", grouped.open === "true", grouped.open);

  const preserved = await evaluate(
    cdp,
    `(() => {
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      chatEl.replaceChildren();
      send("agent_start", {});
      send("message_start", { role: "assistant" });
      send("message_update", { delta: "第一段\\n\\n" });
      return true;
    })()`,
  );
  void preserved;
  await sleep(250);
  const marked = await evaluate(
    cdp,
    `(() => {
      const block = document.querySelector("#chat .text .block");
      if (!block) return false;
      block.dataset.probe = "1";
      return true;
    })()`,
  );
  pushCheck(checks, "流式已生成可标记的块", marked === true, String(marked));
  await evaluate(
    cdp,
    `source.dispatchEvent(
      new MessageEvent("message_update", { data: JSON.stringify({ delta: "第二段\\n\\n" }) }),
    )`,
  );
  await sleep(250);
  const kept = await evaluate(
    cdp,
    `(() => ({
      kept: !!document.querySelector("#chat .text .block[data-probe='1']"),
      blocks: document.querySelectorAll("#chat .text .block").length,
    }))()`,
  );
  pushCheck(checks, "已完成块的 DOM 被保留", kept.kept === true && kept.blocks >= 2, JSON.stringify(kept));

  const queued = await evaluate(
    cdp,
    `(() => {
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      chatEl.replaceChildren();
      send("agent_start", {});
      send("message_start", { role: "assistant" });
      send("message_update", { delta: "字".repeat(200) });
      return {
        queued: current.stream ? current.stream.queue.length : -1,
        shown: chatEl.lastElementChild.querySelector(".text")?.textContent.length ?? -1,
      };
    })()`,
  );
  pushCheck(checks, "增量先入队再平滑放出", queued.queued > 0 && queued.shown < 200, JSON.stringify(queued));
  const drained = await waitUntil(
    cdp,
    `current.stream?.queue.length === 0 && chatEl.lastElementChild.querySelector(".text").textContent.length`,
    2000,
    "流式队列放完",
  );
  pushCheck(checks, "队列会在一段时间内放完", drained === 200, String(drained));

  const scrolled = await evaluate(
    cdp,
    `(() => {
      chatEl.style.minHeight = "2400px";
      threadScroll.scrollTop = 0;
      threadScroll.dispatchEvent(new Event("scroll"));
      const shown = !scrollBottom.classList.contains("hidden");
      const button = scrollBottom.getBoundingClientRect();
      const inner = document.querySelector(".composer__inner").getBoundingClientRect();
      const radius = getComputedStyle(scrollBottom).borderTopLeftRadius;
      const placement = {
        round: Math.abs(button.width - button.height) < 1 &&
          (radius.includes("%") ? Number.parseFloat(radius) >= 50 : Number.parseFloat(radius) >= button.width / 2 - 0.5),
        centered: Math.abs(button.left + button.width / 2 - (inner.left + inner.width / 2)) <= 1,
        above: inner.top - button.bottom >= 0 && inner.top - button.bottom <= 12,
        arrow: scrollBottom.querySelector("svg use")?.getAttribute("href") === "#i-arrow-down",
        tip: scrollBottom.dataset.tip,
        native: scrollBottom.hasAttribute("title"),
        iconOnly: scrollBottom.textContent.trim() === "" && !!scrollBottom.querySelector("svg use"),
        gap: Math.round(inner.top - button.bottom),
        width: button.width,
      };
      scrollBottom.click();
      const hidden = scrollBottom.classList.contains("hidden");
      chatEl.style.minHeight = "";
      return { shown, hidden, near: isNearBottom(), placement };
    })()`,
  );
  pushCheck(checks, "上滑出现回到底部按钮", scrolled.shown === true, JSON.stringify(scrolled));
  pushCheck(
    checks,
    "回到底部按钮在输入区上方居中，圆形下箭头并带提示",
    scrolled.placement.round &&
      scrolled.placement.centered &&
      scrolled.placement.above &&
      scrolled.placement.arrow &&
      scrolled.placement.tip === "回到底部" &&
      scrolled.placement.iconOnly &&
      !scrolled.placement.native,
    JSON.stringify(scrolled.placement),
  );
  pushCheck(checks, "回到底部恢复跟随", scrolled.hidden === true && scrolled.near === true, JSON.stringify(scrolled));

  await evaluate(
    cdp,
    `(() => {
      source.dispatchEvent(new MessageEvent("message_end", { data: JSON.stringify({ role: "assistant" }) }));
      source.dispatchEvent(new MessageEvent("agent_end", { data: JSON.stringify({}) }));
      return true;
    })()`,
  );
}

async function checkProcess(cdp, checks) {
  const run = expression => evaluate(cdp, expression);
  const result = await run(`(() => {
    resetChat();
    renderHistory([
      {role:"user", text:"原始问题", timestamp:10},
      {role:"assistant", thinking:"先检查。最后一句。", text:"检查第一份", tool_calls:[{id:"t", name:"read", arguments:{path:"a.txt"}}]},
      {role:"tool", tool_call_id:"t", duration_ms:320, text:"文件"},
      {role:"user", text:"source=subagent name=lead/a status=completed\\n\\n内部结果 A"},
      {role:"user", text:"source=subagent name=lead/b status=failed\\n\\n内部结果 B"},
      {role:"assistant", text:"实际回答", timestamp:1560},
    ]);
    const header = chatEl.querySelector(".thinking__head");
    const step = chatEl.querySelector(".tool");
    const sameWidth = node => Math.abs(node.getBoundingClientRect().width - chatEl.getBoundingClientRect().width) < 1;
    if (!step.offsetHeight) header.click();
    const history = !chatEl.textContent.includes("内部结果") && !chatEl.querySelector(".command-output") &&
      chatEl.querySelectorAll(".turn").length === 1 && chatEl.innerText.includes("实际回答");
    const aligned = chatEl.querySelector(".msg__head").contains(header) && sameWidth(step) &&
      chatEl.querySelector(".thinking__line").innerText === "最后一句。" &&
      header.innerText.includes("工具") && step.innerText.includes("320 毫秒");
    const divider = getComputedStyle(chatEl.querySelector(".thinking")).borderBottomWidth === "0px";
    const noDividers = () => [...chatEl.querySelectorAll(
      ".thinking__steps, .process-group, .tool, .tool__body, .tool__out"
    )].every(node => {
      const style = getComputedStyle(node);
      return style.borderTopWidth === "0px" && style.borderBottomWidth === "0px";
    });
    step.querySelector(".tool__head").click();
    const details = step.querySelector(".tool__body");
    const cleanSteps = details.offsetHeight > 0 && noDividers();
    const stage = chatEl.innerText.indexOf("检查第一份");
    const ordered = stage >= 0 && stage < chatEl.innerText.indexOf("320 毫秒");
    header.click();
    const folded = ordered && !chatEl.innerText.includes("检查第一份") &&
      chatEl.innerText.includes("实际回答");
    const collapsed = !step.offsetHeight && !chatEl.querySelector(".thinking__body").offsetHeight;
    resetChat();
    renderHistory([
      {role:"assistant", text:"第一阶段"},
      {role:"assistant", text:"第二阶段"},
      {role:"assistant", text:"最终回答"},
      {role:"user", text:"下一问"},
      {role:"assistant", text:"准备回答"},
      {role:"assistant", text:"下一答"},
    ]);
    const toggle = chatEl.querySelector(".thinking__head");
    if (toggle.getAttribute("aria-expanded") === "true") toggle.click();
    const onlyAnswer = chatEl.innerText.includes("最终回答") &&
      !/第[一二]阶段|Step /.test(toggle.closest(".turn").innerText);
    toggle.click();
    const stages = onlyAnswer && chatEl.innerText.includes("第一阶段") && chatEl.innerText.includes("第二阶段");
    const nextToggle = chatEl.querySelectorAll(".thinking__head")[1];
    if (nextToggle.getAttribute("aria-expanded") !== "true") nextToggle.click();
    const labels = [...chatEl.querySelectorAll(".process-group__step")];
    const numbered = labels.map(node => node.innerText).join() === "Step 1,Step 2,Step 1" &&
      labels.every(node => node.checkVisibility() &&
        node.getBoundingClientRect().bottom <= node.nextElementSibling.getBoundingClientRect().top);
    resetChat();
    appendTool({id:"a",name:"read",args:{path:"a.txt"}});
    appendTool({id:"b",name:"grep",args:{pattern:"b"}});
    const tools = [...chatEl.querySelectorAll(".turn__body .tool")];
    const running = tools.length === 2 && tools.every(tool =>
      tool.checkVisibility() && tool.querySelector(".state-mark__spinner"));
    finishTool({id:"b",status:"error",text:"没有结果",duration_ms:23});
    const parallel = tools[0]?.dataset.status === "running" && tools[1]?.dataset.status === "error";
    finishTool({id:"a",status:"error",stopped:true,duration_ms:90});
    finishTurn();
    const status = [...chatEl.querySelectorAll(".tool__state")].map(el => el.textContent).join();
    const stopped = !chatEl.querySelector(".state-mark__spinner") && status === "已停止,失败";
    const cleanTools = noDividers();
    resetChat();
    return {history, aligned, collapsed, running, parallel, stopped, divider, folded, stages, numbered,
      cleanSteps: cleanSteps && cleanTools};
  })()`);
  pushCheck(checks, "内部子代理回传不渲染为命令输出或打断回复", result.history);
  pushCheck(checks, "过程栏与步骤同正文宽，回放耗时和最后一句", result.aligned);
  pushCheck(checks, "思考区与正文之间不再画分隔线", result.divider);
  pushCheck(checks, "过程步骤及工具详情无内部横线", result.cleanSteps);
  pushCheck(checks, "历史阶段回复随工具按序展开，折叠后仍显示最终回复", result.folded);
  pushCheck(checks, "无思考和工具时仍可展开先前的阶段回复", result.stages);
  pushCheck(checks, "历史步骤按顺序标号，下一轮从 Step 1 开始", result.numbered);
  pushCheck(checks, "收起一行同时隐藏思考与工具", result.collapsed);
  pushCheck(checks, "无思考也显示当前工具，跟随并发完成顺序", result.running && result.parallel);
  pushCheck(checks, "已停止和失败分别显示并停止转圈", result.stopped);
}

async function checkFolds(cdp, checks) {
  const run = expression => evaluate(cdp, expression);
  const history = await run(`(async () => {
    const tick = () => new Promise(resolve => requestAnimationFrame(resolve));
    resetChat();
    const longCode = "\\\`\\\`\\\`js\\n" +
      Array.from({ length: 40 }, (_, i) => "const line" + i + " = " + i + ";").join("\\n") + "\\n\\\`\\\`\\\`";
    const shortCode = "\\\`\\\`\\\`js\\nconst ok = true;\\n\\\`\\\`\\\`";
    renderHistory([
      { role: "user", text: "看代码" },
      { role: "assistant", text: longCode },
      { role: "user", text: "再看" },
      { role: "assistant", text: shortCode },
    ]);
    const pres = [...chatEl.querySelectorAll(".turn__body .text pre")];
    const [preLong, preShort] = pres;
    const button = preLong.nextElementSibling;
    const collapsedHeight = preLong.clientHeight;
    const initial = {
      fold: preLong.dataset.fold,
      button: button && button.className,
      text: button && button.textContent,
      expanded: button && button.getAttribute("aria-expanded"),
      clipped: collapsedHeight < preLong.scrollHeight,
      shortFold: preShort.dataset.fold || "",
      shortButton: !!preShort.nextElementSibling,
    };
    button.click();
    const expanded = {
      fold: preLong.dataset.fold,
      text: button.textContent,
      expanded: button.getAttribute("aria-expanded"),
      taller: preLong.clientHeight > collapsedHeight,
    };
    button.click();
    const recollapsed = {
      fold: preLong.dataset.fold,
      text: button.textContent,
      same: preLong.clientHeight === collapsedHeight,
    };
    resetChat();
    appendInjection(
      Array.from({ length: 60 }, (_, i) => "context line " + i).join("\\n"),
      "demo",
      chatEl,
    );
    const details = chatEl.querySelector("details.inject");
    details.open = true;
    await tick();
    await new Promise(resolve => setTimeout(resolve, 20));
    const injectPre = details.querySelector(".inject__body");
    const injectButton = injectPre.nextElementSibling;
    const inject = {
      fold: injectPre.dataset.fold,
      text: injectButton && injectButton.textContent,
      clipped: injectPre.clientHeight < injectPre.scrollHeight,
    };
    injectButton.click();
    inject.expandedFold = injectPre.dataset.fold;
    inject.expandedText = injectButton.textContent;
    resetChat();
    return { initial, expanded, recollapsed, inject };
  })()`);
  pushCheck(
    checks,
    "长代码块默认折叠预览并显示更多按钮",
    history.initial.fold === "collapsed" &&
      history.initial.button === "fold-toggle" &&
      history.initial.text === "显示更多" &&
      history.initial.expanded === "false" &&
      history.initial.clipped,
    JSON.stringify(history.initial),
  );
  pushCheck(
    checks,
    "短代码块不折叠也不显示按钮",
    history.initial.shortFold === "" && !history.initial.shortButton,
    JSON.stringify(history.initial),
  );
  pushCheck(
    checks,
    "代码块可展开全文并再次收起",
    history.expanded.fold === "expanded" &&
      history.expanded.text === "收起" &&
      history.expanded.expanded === "true" &&
      history.expanded.taller &&
      history.recollapsed.fold === "collapsed" &&
      history.recollapsed.text === "显示更多" &&
      history.recollapsed.same,
    JSON.stringify({ expanded: history.expanded, recollapsed: history.recollapsed }),
  );
  pushCheck(
    checks,
    "上下文注入打开后默认折叠预览",
    history.inject.fold === "collapsed" &&
      history.inject.text === "显示更多" &&
      history.inject.clipped &&
      history.inject.expandedFold === "expanded" &&
      history.inject.expandedText === "收起",
    JSON.stringify(history.inject),
  );

  await run(`(() => {
    resetChat();
    const send = (name, data) =>
      source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
    send("agent_start", {});
    send("message_start", { role: "assistant" });
    send("message_update", { delta: "\\\`\\\`\\\`js\\n" + Array.from({ length: 40 }, (_, i) => "let v" + i + " = " + i + ";").join("\\n") });
    return true;
  })()`);
  await waitUntil(
    cdp,
    `current && current.stream === null || (current && current.stream && current.stream.queue.length === 0 && chatEl.querySelector(".turn__body .text pre"))`,
    3000,
    "流式代码块预览出现",
  );
  const streaming = await run(`(() => {
    const pre = chatEl.querySelector(".turn__body .text pre");
    const button = pre && pre.nextElementSibling;
    const during = {
      fold: pre && pre.dataset.fold,
      text: button && button.textContent,
      clipped: pre && pre.clientHeight < pre.scrollHeight,
    };
    const send = (name, data) =>
      source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
    send("message_update", { delta: "\\n\\\`\\\`\\\`\\n\\n" });
    return during;
  })()`);
  await waitUntil(
    cdp,
    `(() => {
      const turn = chatEl.lastElementChild;
      return turn && !current?.stream?.queue?.length && turn.querySelector(".turn__body .text pre");
    })()`,
    3000,
    "流式代码块收尾",
  );
  const finished = await run(`(() => {
    const send = (name, data) =>
      source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
    send("message_end", { role: "assistant" });
    send("agent_end", {});
    const turn = chatEl.lastElementChild;
    const pre = turn.querySelector(".turn__body .text pre");
    const button = pre && pre.nextElementSibling;
    return { fold: pre && pre.dataset.fold, text: button && button.textContent };
  })()`);
  pushCheck(
    checks,
    "流式代码块结束后仍保持折叠预览",
    streaming.fold === "collapsed" &&
      streaming.text === "显示更多" &&
      streaming.clipped &&
      finished.fold === "collapsed" &&
      finished.text === "显示更多",
    JSON.stringify({ streaming, finished }),
  );
  await run("resetChat()");
}

async function checkImages(cdp, checks) {
  const png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";
  const result = await evaluate(
    cdp,
    `(() => {
      resetChat();
      const item = { data: ${JSON.stringify(png)}, mime_type: "image/png" };
      appendUser("看图片", [item, item]);
      const box = chatEl.querySelector(".msg--user");
      const children = [...box.children].map(el => el.className);
      const images = [...box.querySelectorAll(".msg__image")];
      const rects = images.map(img => img.getBoundingClientRect());
      const body = box.querySelector(".msg__body").getBoundingClientRect();
      const boxRect = box.getBoundingClientRect();
      const rowAligned = rects.length === 2 && rects.every(r => Math.abs(r.top - rects[0].top) < 1) &&
        rects[1].left > rects[0].right;
      const thumb = rects.length === 2 && rects.every(r => Math.abs(r.width - 64) < 1 && Math.abs(r.height - 64) < 1);
      const above = rects.length === 2 && rects[0].bottom <= body.top + 1;
      const rightAligned = rects.length === 2 &&
        Math.abs(rects[1].right - body.right) < 1 &&
        Math.abs(rects[1].right - boxRect.right) < 1;
      images[0].click();
      const opened = lightboxEl.open && lightboxImg.src.startsWith("data:image/png;base64,");
      lightboxClose.click();
      const closed = !lightboxEl.open;
      resetChat();
      return { children, count: images.length, rowAligned, thumb, above, rightAligned, opened, closed };
    })()`,
  );
  pushCheck(
    checks,
    "图片以 64px 缩略图排在消息上方",
    result.children[0] === "msg__images" &&
      result.children[1] === "msg__body" &&
      result.count === 2 &&
      result.rowAligned &&
      result.thumb &&
      result.above &&
      result.rightAligned,
    JSON.stringify(result),
  );
  pushCheck(
    checks,
    "点击消息图片打开大图预览",
    result.opened && result.closed,
    JSON.stringify(result),
  );
}

async function checkInlineAgents(cdp, checks) {
  const result = await evaluate(cdp, `(async () => {
    const fetchReal = window.fetch;
    const savedActivity = activityData;
    const initialPath = currentPath;
    const agents = ["lead/review", "lead/review-2"].map(name => ({ name, status: "idle" }));
    const tick = () => new Promise(resolve => requestAnimationFrame(resolve));
    const select = name => {
      activityButton.click();
      byId("activity-tab-subagents").click();
      const rows = [...activityPanes.subagents.querySelectorAll(".panel-row")];
      const row = rows.find(el => el.querySelector(".panel-row__title").textContent === name);
      row.querySelector(".child-view").click();
    };
    let resolveLate;
    window.fetch = (path, options) => {
      if (path === "/api/overview") return Promise.resolve(Response.json({subagents: agents}));
      if (!path.startsWith("/api/subagents/history?")) return fetchReal(path, options);
      const name = new URL(path, location.href).searchParams.get("name");
      if (name === "lead/review") return new Promise(resolve => { resolveLate = resolve; });
      return Promise.resolve(Response.json({ name, running: false, messages: [
        {role: "user", text: "子任务"}, {role: "assistant", text: "**分支回复**", thinking: "核验"},
      ]}));
    };
    try {
      resetChat();
      renderHistory([{role:"user", text:"主任务"}, {role:"assistant", text:"阅读位置\\n\\n".repeat(60)}]);
      inputEl.value = "主会话草稿";
      threadScroll.scrollTop = 190;
      syncScrollButton();
      activityData = normalizeActivity({subagents: agents});
      select(agents[0].name);
      select(agents[1].name);
      resolveLate(Response.json({messages:[{role:"user", text:"过期任务"}]}));
      await tick(); await tick();
      const child = !byId("agent-picker") && byId("agent-name").textContent === agents[1].name &&
        document.activeElement === backToLead && !childDialog.open && !agentChat.hidden && chatEl.hidden && composerEl.hidden &&
        agentChat.querySelector("strong")?.textContent === "分支回复" && !agentChat.innerText.includes("过期任务") &&
        byId("message-nav").firstElementChild.textContent === "子任务";
      appendCommandOutput("主代理新结果");
      backToLead.click();
      const lead = !chatEl.hidden && agentChat.hidden && !composerEl.hidden &&
        chatEl.textContent.includes("主代理新结果") && !chatEl.textContent.includes("子任务") &&
        inputEl.value === "主会话草稿" && currentPath === initialPath && threadScroll.scrollTop === 190;
      select(agents[1].name);
      backToLead.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape", bubbles: true}));
      return {child, lead, escaped: !agentView && !chatEl.hidden};
    } finally {
      window.fetch = fetchReal;
      if (agentView) switchAgent("lead");
      inputEl.value = "";
      activityData = savedActivity;
      resetChat();
    }
  })()`);
  pushCheck(checks, "从概览切换只读子会话，顶栏无重复入口，忽略旧分支的迟到响应", result.child);
  pushCheck(checks, "返回主会话保留阅读位置、草稿和期间收到的回复", result.lead);
  pushCheck(checks, "Esc 从子会话返回", result.escaped);
}

async function checkApproval(cdp, checks) {
  const run = expression => evaluate(cdp, expression);
  const geometry = await run(`(() => {
    const input = inputEl.getBoundingClientRect();
    const picker = approvalPicker.getBoundingClientRect();
    inputEl.value = "长文本\\n".repeat(30);
    autoGrow();
    inputEl.scrollTop = 56;
    const scrollable = inputEl.scrollTop > 0 && getComputedStyle(inputEl).scrollbarWidth === "none";
    inputEl.value = "";
    autoGrow();
    const foot = document.querySelector(".composer__foot");
    return {
      scrollable,
      separate: !approvalPicker.closest(".composer__box") && picker.top >= input.bottom &&
        picker.left < input.left + 24 && picker.width > 0,
      borderless: getComputedStyle(foot).borderTopWidth === "0px",
      placeholder: inputEl.placeholder,
      hint: byId("composer-hint").textContent,
    };
  })()`);
  pushCheck(checks, "审批选择位于消息输入区下方左侧且无分割线", geometry.separate && geometry.borderless);
  pushCheck(checks, "输入提示合并为一行", geometry.placeholder === "输入消息" &&
    geometry.hint.includes("Enter 发送") && geometry.hint.includes("Shift+Enter 换行"), JSON.stringify(geometry));
  pushCheck(checks, "长文本可滚动且隐藏滚动条", geometry.scrollable);
  if (await run("approvalLocked")) return;
  const initial = await run("currentApproval");
  const select = async value => {
    await run(`approvalPicker.click(); byId("approval-options").querySelector('[data-value="${value}"]').click()`);
    await waitUntil(cdp, "!approvalSaving", 3000, "切换审批模式");
  };
  await select("read-only");
  const limited = await run('postJson("/api/settings", {}).then(data => data.approval === "read-only" && !data.management_available && modeSwitch.disabled && data.brief_available && !briefSwitch.disabled)');
  pushCheck(checks, "切只读后后端限制管理派单但人话模式仍可用", limited);
  await select(initial);
  pushCheck(checks, "恢复审批模式不改默认值", await run('postJson("/api/settings", {}).then(data => data.approval === data.default_approval && modeAvailable && briefAvailable)'));
}

async function checkModeRail(cdp, checks) {
  const run = (expression) => evaluate(cdp, expression);
  const railState = () => run(`(() => {
    const rail = document.querySelector(".mode-rail");
    const wrap = byId("mode-more-wrap");
    const more = byId("mode-more");
    const menu = byId("mode-more-menu");
    const visible = (el) => Boolean(el) && el.getClientRects().length > 0 &&
      getComputedStyle(el).display !== "none" && getComputedStyle(el).visibility !== "hidden";
    const rowControls = [...rail.children].filter((node) => node !== wrap);
    return {
      display: getComputedStyle(rail).display,
      track: Boolean(document.querySelector(".mode-rail__track, #mode-rail-track")),
      row: rowControls.map((node) => node.id),
      rowVisible: rowControls.every(visible),
      wrapLast: rail.lastElementChild === wrap,
      wrapHidden: wrap.hidden,
      moreVisible: visible(more),
      expanded: more.getAttribute("aria-expanded"),
      tip: more.dataset.tip || "",
      menuHidden: menu.hidden,
      menuVisible: visible(menu),
      menu: [...menu.children].map((node) => node.id),
    };
  })()`);

  const base = await railState();
  pushCheck(checks, "默认两个快捷模式开关不显示更多入口",
    base.display === "flex" && !base.track && base.rowVisible && base.wrapLast &&
      JSON.stringify(base.row) === JSON.stringify(["management-mode", "brief-mode"]) &&
      base.wrapHidden && !base.moreVisible && base.menuHidden && base.menu.length === 0,
    JSON.stringify(base));

  const fakeActions = Array.from({ length: 5 }, (_, index) => ({
    id: `fake-${index + 1}`,
    label: `假动作 ${index + 1}`,
    description: `测试动作 ${index + 1}`,
    icon: "",
    kind: "button",
    active: false,
  }));
  await run(`(() => {
    syncQuickActions(${JSON.stringify(fakeActions)});
    return true;
  })()`);
  const desktop = await railState();
  pushCheck(checks, "桌面端快捷槽固定显示前 5 个",
    desktop.row.length === 5 && desktop.rowVisible && desktop.wrapLast &&
      JSON.stringify(desktop.row) === JSON.stringify([
        "management-mode",
        "brief-mode",
        "quick-action-fake-1",
        "quick-action-fake-2",
        "quick-action-fake-3",
      ]) &&
      !desktop.wrapHidden && desktop.moreVisible && desktop.expanded === "false" &&
      desktop.tip === "更多快捷模式",
    JSON.stringify(desktop));
  pushCheck(checks, "超出的快捷动作收进隐藏菜单",
    desktop.menuHidden && !desktop.menuVisible && desktop.menu.length === 2 &&
      JSON.stringify(desktop.menu) === JSON.stringify([
        "quick-action-fake-4",
        "quick-action-fake-5",
      ]),
    JSON.stringify(desktop));

  const opened = await run(`(() => {
    byId("mode-more").click();
    const more = byId("mode-more");
    const menu = byId("mode-more-menu");
    const style = getComputedStyle(menu);
    const buttons = [...menu.querySelectorAll("button")];
    const rects = buttons.map((button) => button.getBoundingClientRect());
    const menuRect = menu.getBoundingClientRect();
    const innerWidth = menuRect.width - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight) -
      parseFloat(style.borderLeftWidth) - parseFloat(style.borderRightWidth);
    return {
      hidden: menu.hidden,
      visible: menu.getClientRects().length > 0 && style.display !== "none",
      expanded: more.getAttribute("aria-expanded"),
      tip: more.dataset.tip,
      direction: style.flexDirection,
      count: buttons.length,
      ids: buttons.map((button) => button.id),
      sameLeft: rects.length > 0 && rects.every((rect) => Math.abs(rect.left - rects[0].left) < 1),
      increasingTop: rects.every((rect, index) => index === 0 || rect.top > rects[index - 1].top),
      fullWidth: rects.length > 0 && rects.every((rect) => Math.abs(rect.width - innerWidth) < 2),
      leftAligned: buttons.every((button, index) => {
        const label = button.querySelector(".quick-action__label");
        if (!label) return false;
        const padding = parseFloat(getComputedStyle(button).paddingLeft);
        return Math.abs(label.getBoundingClientRect().left - rects[index].left - padding) < 1;
      }),
    };
  })()`);
  pushCheck(checks, "点击省略号在垂直菜单里展开剩余快捷动作",
    !opened.hidden && opened.visible && opened.expanded === "true" &&
      opened.tip === "收起快捷模式" && opened.direction === "column" && opened.count === 2 &&
      opened.sameLeft && opened.increasingTop && opened.fullWidth && opened.leftAligned &&
      JSON.stringify(opened.ids) === JSON.stringify([
        "quick-action-fake-4",
        "quick-action-fake-5",
      ]),
    JSON.stringify(opened));

  await run(`(() => {
    byId("mode-more").dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    return true;
  })()`);
  const escaped = await run(`(() => {
    const menu = byId("mode-more-menu");
    const more = byId("mode-more");
    return {
      hidden: menu.hidden,
      visible: menu.getClientRects().length > 0,
      expanded: more.getAttribute("aria-expanded"),
      tip: more.dataset.tip,
      focused: document.activeElement === more,
    };
  })()`);
  pushCheck(checks, "按 Esc 收起快捷菜单并回焦省略号按钮",
    escaped.hidden && !escaped.visible && escaped.expanded === "false" &&
      escaped.tip === "更多快捷模式" && escaped.focused,
    JSON.stringify(escaped));

  const outside = await run(`(() => {
    byId("mode-more").click();
    const openedMenu = !byId("mode-more-menu").hidden;
    document.body.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true }));
    const menu = byId("mode-more-menu");
    const more = byId("mode-more");
    return {
      openedMenu,
      hidden: menu.hidden,
      visible: menu.getClientRects().length > 0,
      expanded: more.getAttribute("aria-expanded"),
      tip: more.dataset.tip,
    };
  })()`);
  pushCheck(checks, "点击外部收起快捷菜单",
    outside.openedMenu && outside.hidden && !outside.visible &&
      outside.expanded === "false" && outside.tip === "更多快捷模式",
    JSON.stringify(outside));

  await cdp.send("Emulation.setDeviceMetricsOverride", {
    width: 390, height: 900, deviceScaleFactor: 1, mobile: false,
  });
  await waitUntil(
    cdp,
    `mobileRailQuery.matches && document.querySelectorAll("#mode-more-menu > button").length === 4`,
    3000,
    "快捷槽切换到移动端布局",
  );
  const mobile = await railState();
  pushCheck(checks, "移动端快捷槽固定显示前 3 个",
    mobile.row.length === 3 && mobile.rowVisible && mobile.wrapLast &&
      JSON.stringify(mobile.row) === JSON.stringify([
        "management-mode",
        "brief-mode",
        "quick-action-fake-1",
      ]) &&
      !mobile.wrapHidden && mobile.moreVisible && mobile.expanded === "false" &&
      mobile.menuHidden && !mobile.menuVisible && mobile.menu.length === 4 &&
      JSON.stringify(mobile.menu) === JSON.stringify([
        "quick-action-fake-2",
        "quick-action-fake-3",
        "quick-action-fake-4",
        "quick-action-fake-5",
      ]),
    JSON.stringify(mobile));

  await run(`(() => {
    syncQuickActions([]);
    if (!byId("mode-more-menu").hidden) byId("mode-more").click();
    return true;
  })()`);
  await cdp.send("Emulation.setDeviceMetricsOverride", {
    width: 1400, height: 900, deviceScaleFactor: 1, mobile: false,
  });
  await waitUntil(cdp, `!mobileRailQuery.matches`, 3000, "恢复桌面视口");
  await sleep(80);
  const cleaned = await railState();
  pushCheck(checks, "移除多余快捷动作后快捷槽恢复两个开关",
    cleaned.row.length === 2 && cleaned.rowVisible && cleaned.wrapLast &&
      JSON.stringify(cleaned.row) === JSON.stringify(["management-mode", "brief-mode"]) &&
      cleaned.wrapHidden && !cleaned.moreVisible && cleaned.menuHidden &&
      cleaned.menu.length === 0,
    JSON.stringify(cleaned));
}

async function checkSessions(cdp, checks) {
  await evaluate(
    cdp,
    `postJson("/api/sessions/new", {}).then(afterSwitch)`,
  );
  await waitUntil(
    cdp,
    `document.querySelectorAll("#session-list .conv").length > 0`,
    8000,
    "新会话出现在侧栏",
  );
  // 只在新建的临时会话验证切换，不修改用户的旧会话。
  await waitUntil(cdp, 'modeAvailable && !modeSwitch.disabled', 3000, "超管模式可用");
  await evaluate(cdp, 'modeSwitch.click()');
  await waitUntil(cdp, 'modeSwitch.ariaChecked === "true" && !modeSaving', 3000, "启用超管模式");
  pushCheck(checks, "超管模式开启且不再重复显示子代理入口", await evaluate(cdp,
    'document.getElementById("mode-team") === null && !inputEl.disabled',
  ));
  await evaluate(cdp, 'modeSwitch.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft" }))');
  await waitUntil(cdp, 'modeSwitch.ariaChecked === "false" && !modeSaving', 3000, "退出超管模式");
  pushCheck(checks, "退出超管模式后不残留子代理入口", await evaluate(cdp,
    'document.getElementById("mode-team") === null',
  ));
  await waitUntil(cdp, 'briefAvailable && !briefSwitch.disabled', 3000, "人话模式可用");
  await evaluate(cdp, 'briefSwitch.click()');
  await waitUntil(cdp, 'briefSwitch.ariaChecked === "true" && !briefSaving', 3000, "启用人话模式");
  await evaluate(cdp, 'modeSwitch.click()');
  await waitUntil(cdp, 'modeSwitch.ariaChecked === "true" && briefSwitch.ariaChecked === "true" && !modeSaving', 3000, "人话模式与超管模式同时开启");
  pushCheck(checks, "人话模式可与超管模式同时开启", await evaluate(cdp,
    'modeSwitch.ariaChecked === "true" && briefSwitch.ariaChecked === "true" && !inputEl.disabled',
  ));
  await evaluate(cdp, 'modeSwitch.click()');
  await waitUntil(cdp, 'modeSwitch.ariaChecked === "false" && !modeSaving', 3000, "关闭超管模式");
  await evaluate(cdp, 'briefSwitch.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft" }))');
  await waitUntil(cdp, 'briefSwitch.ariaChecked === "false" && !briefSaving', 3000, "退出人话模式");
  pushCheck(checks, "退出人话模式后不再勾选", await evaluate(cdp, 'briefSwitch.ariaChecked === "false"'));
  pushCheck(checks, "顶栏不显示会话标题与文件名", await evaluate(cdp,
    'document.getElementById("session-title") === null && document.getElementById("session-sub") === null',
  ));
  await checkApproval(cdp, checks);
  const row = await evaluate(
    cdp,
    `(() => {
      const row = document.querySelector("#session-list .conv");
      const rect = row.getBoundingClientRect();
      return {
        x: rect.left + rect.width / 2,
        y: rect.top + rect.height / 2,
        acts: row.querySelectorAll(".conv__acts [data-act]").length,
        copy: !!row.querySelector(".conv__acts [data-act='copy']"),
        archive: !!row.querySelector(".conv__acts [data-act='archive']"),
      };
    })()`,
  );
  pushCheck(checks, "空会话行带复制与重命名按钮且不显示归档", row.acts === 2 && row.copy && !row.archive, JSON.stringify(row));

  const aria = await evaluate(
    cdp,
    `document.querySelector("#session-list .conv .conv__open").getAttribute("aria-current")`,
  );
  pushCheck(checks, "当前会话按钮带 aria-current", aria === "true", String(aria));

  await cdp.send("Input.dispatchMouseEvent", { type: "mouseMoved", x: row.x, y: row.y });
  await sleep(200);
  const opacity = await evaluate(
    cdp,
    `getComputedStyle(document.querySelector("#session-list .conv .conv__acts")).opacity`,
  );
  pushCheck(checks, "hover 后操作按钮可见", opacity === "1", String(opacity));

  await evaluate(
    cdp,
    `document.querySelector("#session-list .conv [data-act='edit']").click()`,
  );
  await waitUntil(cdp, `document.querySelector(".conv__rename") !== null`, 2000, "改名输入框出现");
  const label = "临时会话-" + Date.now();
  await evaluate(
    cdp,
    `(() => {
      const input = document.querySelector(".conv__rename");
      input.value = "${label}";
      input.dispatchEvent(
        new KeyboardEvent("keydown", { key: "Enter", isComposing: true, bubbles: true }),
      );
      return true;
    })()`,
  );
  await sleep(250);
  const composingUntouched = await evaluate(
    cdp,
    `document.querySelector(".conv__rename") !== null`,
  );
  pushCheck(checks, "输入法组合中的 Enter 不提交", composingUntouched === true, String(composingUntouched));

  await evaluate(
    cdp,
    `(() => {
      const input = document.querySelector(".conv__rename");
      input.value = "${label}";
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
      return true;
    })()`,
  );
  await waitUntil(
    cdp,
    `fetch("/api/sessions").then((r) => r.json()).then((d) => d.sessions.some((s) => s.name === "${label}.jsonl"))`,
    8000,
    "改名落到服务端",
  );
  await waitUntil(
    cdp,
    `[...document.querySelectorAll("#session-list .conv .conv__title")].some((el) => el.textContent === "${label}")`,
    8000,
    "改名后侧栏标题刷新",
  );
  const renamedTitle = await evaluate(
    cdp,
    `[...document.querySelectorAll("#session-list .conv .conv__title")].some((el) => el.textContent === "${label}")`,
  );
  pushCheck(checks, "改名后侧栏标题更新", renamedTitle === true, String(renamedTitle));

  const rowByTitle = `[...sessionList.querySelectorAll('.conv')].find(row => row.querySelector('.conv__title').textContent === "${label}")`;
  const archiveStatus = await evaluate(
    cdp,
    `fetch("/api/sessions/archive", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: currentPath }),
    }).then((response) => response.status)`,
  );
  pushCheck(checks, "空会话不能归档", archiveStatus === 400, String(archiveStatus));
  const otherPath = await evaluate(
    cdp,
    `(() => {
      const other = sessions.find((item) => item.path !== currentPath && !item.current && item.bytes > 0);
      return other ? other.path : "";
    })()`,
  );
  if (otherPath) {
    await evaluate(cdp, `switchSession(${JSON.stringify(otherPath)})`);
    await waitUntil(
      cdp,
      `currentPath === ${JSON.stringify(otherPath)} && !sessions.some((item) => item.name === "${label}.jsonl")`,
      4000,
      "切换后空会话自动关闭",
    );
    pushCheck(checks, "切换会话自动关闭空会话", await evaluate(cdp,
      `!Boolean(${rowByTitle}) && !sessions.some((item) => item.name === "${label}.jsonl")`,
    ));
  } else {
    pushCheck(checks, "切换会话自动关闭空会话", true, "没有其他非空会话，跳过");
  }
}

async function checkMessageNav(cdp, checks) {
  const run = (expression) => evaluate(cdp, expression);
  const nav = 'byId("message-nav")';
  const list = nav + '.querySelector(".message-nav__list")';
  const current = nav + '.querySelector("[aria-current]")?.textContent';
  await run(`resetChat(); renderHistory([
    {role: "user", text: '<system-reminder kind="project">context</system-reminder>'},
    {role: "user", text: "第一问"},
    {role: "assistant", text: "只显示回答，不列入导航", thinking: "思考"},
    {role: "tool", text: "结果"},
    {role: "user", text: "第二问"},
    {role: "assistant", text: "回答段落\\n\\n".repeat(32)},
  ]); appendUser("第三问"); true`);
  const labels = await run(`[...${list}.children].map(el => el.textContent)`);
  pushCheck(checks, "消息导航只列历史与新发的用户消息", labels.join() === "第一问,第二问,第三问", labels.join());
  const rest = await run(`(() => {
    const rail = ${nav}.getBoundingClientRect();
    const stage = mainEl.getBoundingClientRect();
    const chat = chatEl.getBoundingClientRect();
    const btn = ${list}.children[1];
    const dash = getComputedStyle(btn, "::after");
    return {
      leftHalf: rail.left < stage.left + stage.width / 2,
      beforeChat: rail.right <= chat.left,
      railLeft: rail.left,
      railWidth: rail.width,
      dashWidth: parseFloat(dash.width),
      rail: [rail.left, rail.right],
      chatLeft: chat.left,
    };
  })()`);
  pushCheck(
    checks,
    "消息导航位于会话区左侧，不被右侧概览面板遮挡",
    rest.leftHalf && rest.beforeChat,
    JSON.stringify(rest),
  );
  const pos = await run(`(() => {
    const r = ${list}.children[1].getBoundingClientRect();
    return {x: r.right - 5, y: r.top + r.height / 2};
  })()`);
  await cdp.send("Input.dispatchMouseEvent", { type: "mouseMoved", ...pos });
  const preview = await run(`(() => {
    const card = byId("turn-preview");
    const rail = ${nav}.getBoundingClientRect();
    const rect = card.getBoundingClientRect();
    return !card.hidden && card.firstElementChild.textContent === "第二问" &&
      card.lastElementChild.textContent.startsWith("回答段落") &&
      rect.width === 300 && rect.height <= 100 && rect.left > rail.right &&
      rail.width === 28 && rail.height === 30;
  })()`);
  pushCheck(checks, "悬停单个刻度预览对应问题与回答，刻度不移动", preview);
  for (const type of ["mousePressed", "mouseReleased"]) {
    await cdp.send("Input.dispatchMouseEvent", { type, ...pos, button: "left", clickCount: 1 });
  }
  await cdp.send("Input.dispatchMouseEvent", { type: "mouseMoved", x: 600, y: 350 });
  await run(`Promise.all(chatEl.querySelectorAll('.msg--user')[1].getAnimations()
    .filter(animation => animation.animationName === "msg-in").map(animation => animation.finished)).then(() => true)`);
  const distance = await run(`chatEl.querySelectorAll('.msg--user')[1].getBoundingClientRect().top - threadScroll.getBoundingClientRect().top`);
  pushCheck(checks, "点选摘要定位并高亮对应提问", Math.abs(distance - 20) < 2 && await run(current) === "第二问", String(distance));
  await run("threadScroll.scrollTop = 0");
  await waitUntil(cdp, current + ' === "第一问"', 2000, "上滚更新导航");
  await run("scrollBottom.click()");
  await waitUntil(cdp, current + ' === "第三问"', 2000, "回到底部更新导航");
  pushCheck(checks, "滚动时消息导航跟随阅读位置", true);
  await run('resetChat(); for (let i = 1; i <= 80; i++) appendUser("提问" + i)');
  const long = await run(`(() => {
    const rail = ${list};
    const last = rail.lastElementChild.getBoundingClientRect();
    return rail.scrollHeight > rail.clientHeight && last.bottom <= rail.getBoundingClientRect().bottom + 1;
  })()`);
  pushCheck(checks, "长对话导航限高并跟到最新消息", long);
  const keys = await run(`(() => {
    const rail = ${list};
    const card = byId("turn-preview");
    rail.lastElementChild.focus();
    const key = value => document.activeElement.dispatchEvent(
      new KeyboardEvent("keydown", {key: value, bubbles: true})
    );
    key("Home");
    key("ArrowDown");
    const shown = !card.hidden && card.firstElementChild.textContent === "提问2" &&
      document.activeElement === rail.children[1] && rail.scrollTop === 0;
    key("Escape");
    return shown && card.hidden;
  })()`);
  pushCheck(checks, "键盘沿刻度预览，Esc 关闭", keys);
  await run("resetChat()");
  pushCheck(checks, "切换到空会话清除消息导航", await run(`${nav}.hidden && !${list}.childElementCount`));
}

async function checkLayout(cdp, checks) {
  const run = (expression) => evaluate(cdp, expression);
  const measure = () => run(`(() => {
    const input = inputEl.getBoundingClientRect();
    const inset = parseFloat(getComputedStyle(inputEl).paddingLeft);
    const chat = document.querySelector("#chat");
    const visible = chat && chat.getClientRects().length > 0;
    const rect = visible
      ? chat.getBoundingClientRect()
      : { left: input.left + inset, right: input.right - inset, width: input.width - 2 * inset };
    const scrollStyle = getComputedStyle(threadScroll);
    const available = threadScroll.clientWidth -
      parseFloat(scrollStyle.paddingLeft) - parseFloat(scrollStyle.paddingRight);
    return {
      width: rect.width,
      percent: rect.width / available * 100,
      aligned: Math.abs(rect.left - input.left - inset) < 1 && Math.abs(rect.right - input.right + inset) < 1,
      handles: [...document.querySelectorAll(".width-handle")].filter(el => el.offsetWidth > 0).length,
      reserve: parseFloat(scrollStyle.paddingLeft),
      symmetric: Math.abs((rect.left - threadScroll.getBoundingClientRect().left) -
        (threadScroll.getBoundingClientRect().right - rect.right)) < 1,
      paddingRight: parseFloat(scrollStyle.paddingRight),
    };
  })()`);
  const atPercent = (state, expected) => state.aligned && Math.abs(state.percent - expected) < 0.01;
  async function viewport(width) {
    await cdp.send("Emulation.setDeviceMetricsOverride", {
      width, height: 900, deviceScaleFactor: 1, mobile: false,
    });
    await sleep(300);
  }
  function handleCenter(side) {
    return run(`(() => {
      const rect = document.querySelector('.width-handle[data-side="${side}"]').getBoundingClientRect();
      return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
    })()`);
  }
  async function drag(side, delta, clickCount = 1) {
    const { x, y } = await handleCenter(side);
    const mouse = (type, dx, buttons) => cdp.send("Input.dispatchMouseEvent", {
      type, x: x + dx, y, button: "left", buttons, clickCount,
    });
    await mouse("mousePressed", 0, 1);
    if (delta) await mouse("mouseMoved", delta, 1);
    await mouse("mouseReleased", delta, 0);
  }

  await viewport(1400);
  await run('resetChat()');
  const initial = await measure();
  pushCheck(checks, "空会话也有两侧手柄", initial.handles === 2 && atPercent(initial, 70), JSON.stringify(initial));
  pushCheck(
    checks,
    "桌面端为消息导航预留左侧空间且左右对称",
    initial.reserve === 48 && initial.paddingRight === initial.reserve && initial.symmetric && initial.aligned,
    JSON.stringify(initial),
  );
  const visibleHandles = () => run(`[...document.querySelectorAll(".width-handle")]
    .filter(el => Number(getComputedStyle(el).opacity) > 0).map(el => el.dataset.side).join(",")`);
  const hover = async (point) => {
    await cdp.send("Input.dispatchMouseEvent", { type: "mouseMoved", ...point });
    await sleep(200);
    return visibleHandles();
  };
  const hovered = await hover(await handleCenter("right"));
  const idle = await hover({ x: 700, y: 350 });
  pushCheck(checks, "仅悬停侧显示拖拽条，移开后隐藏", hovered === "right" && !idle, JSON.stringify({ hovered, idle }));
  await drag("right", 50);
  const wide = await measure();
  pushCheck(checks, "拖右侧同时加宽消息区与输入区", Math.abs(wide.width - initial.width - 100) < 1 && wide.aligned, JSON.stringify(wide));
  await run('appendUser("调整宽度")');
  await drag("left", 24);
  const narrow = await measure();
  pushCheck(checks, "拖左侧同步收窄消息和输入区", Math.abs(narrow.width - wide.width + 48) < 1 && narrow.aligned, JSON.stringify(narrow));
  await drag("right", 180);
  const max = await measure();
  pushCheck(checks, "拖动上限为会话区的 95%", atPercent(max, 95), JSON.stringify(max));
  await viewport(1024);
  const constrained = await measure();
  pushCheck(checks, "小桌面仍为 95% 且手柄可用", constrained.handles === 2 && atPercent(constrained, 95), JSON.stringify(constrained));
  await drag("right", -160);
  const min = await measure();
  pushCheck(checks, "拖动下限为会话区的 60%", atPercent(min, 60), JSON.stringify(min));
  await run(`document.querySelector('.width-handle[data-side="right"]').focus()`);
  await cdp.send("Input.dispatchKeyEvent", { type: "keyDown", key: "ArrowRight" });
  const grown = await measure();
  pushCheck(checks, "键盘右方向加宽一个百分点", atPercent(grown, 61), JSON.stringify(grown));
  const saved = await run('localStorage.getItem("tao.chat.width")');
  pushCheck(checks, "宽度按百分比保存", saved === "61%", saved);
  await viewport(390);
  pushCheck(checks, "手机自适应并隐藏拖拽条", (await measure()).handles === 0);
  await viewport(1400);
  pushCheck(checks, "恢复桌面宽度不丢失偏好", atPercent(await measure(), 61));
  const loaded = cdp.once("Page.loadEventFired");
  await cdp.send("Page.reload");
  await loaded;
  await waitUntil(cdp, 'typeof initialised !== "undefined" && initialised', 4000, "会话加载完成");
  const restored = await measure();
  pushCheck(checks, "刷新后宽度保持", atPercent(restored, 61), JSON.stringify(restored));
  await drag("right", 0);
  await drag("right", 0, 2);
  const reset = await measure();
  pushCheck(checks, "双击恢复默认宽度", atPercent(reset, 70), JSON.stringify(reset));
  await cdp.send("Emulation.clearDeviceMetricsOverride");
}

async function checkActivity(cdp, checks) {
  await evaluate(cdp, `document.getElementById("activity-button").click(); true`);
  await waitUntil(cdp, `activityPanel.open`, 4000, "会话概览打开");
  await waitUntil(
    cdp,
    `byId("activity-updated").textContent !== "正在读取…"`,
    4000,
    "会话概览加载",
  );
  await waitUntil(
    cdp,
    `parseFloat(getComputedStyle(threadScroll).paddingRight) >= 448`,
    2000,
    "会话概览预留右侧空间",
  );
  const reserved = await evaluate(
    cdp,
    `(() => {
      const panel = activityPanel.getBoundingClientRect();
      const scrollStyle = getComputedStyle(threadScroll);
      const inset = parseFloat(getComputedStyle(inputEl).paddingLeft);
      const input = inputEl.getBoundingClientRect();
      const contentRight = input.right - inset;
      return {
        panelWidth: activityPanel.offsetWidth,
        sendFits: sendEl.getBoundingClientRect().right <= document.querySelector(".composer__inner").getBoundingClientRect().right,
        labelsFit: [...activityPanel.querySelectorAll(".activity-tab__label")].every(
          label => label.scrollWidth <= label.clientWidth
        ),
        padRight: parseFloat(scrollStyle.paddingRight),
        contentRight,
        panelLeft: panel.left,
        gap: panel.left - contentRight,
      };
    })()`,
  );
  pushCheck(
    checks,
    "会话概览展开时缩小对话区，不遮挡会话内容",
    reserved.panelWidth === 420 && reserved.sendFits && reserved.labelsFit && reserved.padRight === 448 && reserved.gap >= 8,
    JSON.stringify(reserved),
  );
  const opened = await evaluate(
    cdp,
    `(() => ({
      open: activityPanel.open,
      title: byId("activity-title").textContent,
      counts: ["subagents", "schedule", "tasks", "timeline"].map((name) =>
        Number(byId("activity-count-" + name).textContent),
      ),
      labels: [...document.querySelectorAll(".activity-tab__label")].map((node) => node.textContent),
      expanded: byId("activity-button").getAttribute("aria-expanded"),
      focusRole: document.activeElement?.getAttribute("role"),
      selected: [...document.querySelectorAll(".activity-tab")].map((node) =>
        node.getAttribute("aria-selected"),
      ),
    }))()`,
  );
  pushCheck(
    checks,
    "会话概览展示四个标签",
    opened.title === "会话概览" &&
      opened.labels.join("/") === "子代理/定时任务/任务树/时间线" &&
      opened.counts.length === 4 &&
      opened.counts.every((value) => Number.isInteger(value) && value >= 0),
    JSON.stringify(opened),
  );
  pushCheck(
    checks,
    "会话概览打开时焦点进标签",
    opened.expanded === "true" &&
      opened.focusRole === "tab" &&
      opened.selected.join(",") === "true,false,false,false",
    JSON.stringify(opened),
  );

  const switched = await evaluate(
    cdp,
    `(() => {
      byId("activity-tab-schedule").click();
      const first = {
        selected: byId("activity-tab-schedule").getAttribute("aria-selected"),
        hidden: [activityPanes.subagents.hidden, activityPanes.schedule.hidden, activityPanes.tasks.hidden],
      };
      byId("activity-tab-tasks").click();
      const second = {
        selected: byId("activity-tab-tasks").getAttribute("aria-selected"),
        hidden: [activityPanes.subagents.hidden, activityPanes.schedule.hidden, activityPanes.tasks.hidden],
      };
      return { first, second };
    })()`,
  );
  pushCheck(
    checks,
    "标签切换只显示对应内容",
    switched.first.selected === "true" &&
      switched.first.hidden.join(",") === "true,false,true" &&
      switched.second.selected === "true" &&
      switched.second.hidden.join(",") === "true,true,false",
    JSON.stringify(switched),
  );

  await evaluate(
    cdp,
    `document.activeElement.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); true`,
  );
  await sleep(100);
  const escaped = await evaluate(
    cdp,
    `({
      open: activityPanel.open,
      expanded: byId("activity-button").getAttribute("aria-expanded"),
      focus: document.activeElement?.id,
    })`,
  );
  pushCheck(
    checks,
    "Escape 关闭会话概览并回焦按钮",
    escaped.open === false &&
      escaped.expanded === "false" &&
      escaped.focus === "activity-button",
    JSON.stringify(escaped),
  );

  await evaluate(cdp, `document.getElementById("activity-button").click(); true`);
  await waitUntil(cdp, `activityPanel.open`, 4000, "会话概览重新打开");
  await evaluate(
    cdp,
    `document.body.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true })); true`,
  );
  await sleep(100);
  const outside = await evaluate(
    cdp,
    `({
      open: activityPanel.open,
      expanded: byId("activity-button").getAttribute("aria-expanded"),
    })`,
  );
  pushCheck(
    checks,
    "点击面板外关闭会话概览",
    outside.open === false && outside.expanded === "false",
    JSON.stringify(outside),
  );

  await evaluate(cdp, `document.getElementById("activity-button").click(); true`);
  await waitUntil(cdp, `activityPanel.open`, 4000, "会话概览打开以验证钉住");
  const pinned = await evaluate(
    cdp,
    `(() => {
      byId("activity-pin").click();
      return {
        open: activityPanel.open,
        pressed: byId("activity-pin").getAttribute("aria-pressed"),
        pinned: activityPinned,
        stored: localStorage.getItem("tao.activity.pinned"),
        styled: activityPanel.classList.contains("is-pinned"),
      };
    })()`,
  );
  pushCheck(
    checks,
    "钉住按钮保持面板打开并保存偏好",
    pinned.open && pinned.pressed === "true" && pinned.pinned === true &&
      pinned.stored === "true" && pinned.styled,
    JSON.stringify(pinned),
  );
  await evaluate(
    cdp,
    `document.body.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true }));
     document.activeElement.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true })); true`,
  );
  await sleep(100);
  pushCheck(
    checks,
    "钉住后点击面板外与按 Esc 都不关闭",
    await evaluate(cdp, `activityPanel.open && byId("activity-button").getAttribute("aria-expanded") === "true"`),
  );
  await evaluate(cdp, `byId("activity-close").click(); true`);
  await sleep(100);
  const unpinned = await evaluate(
    cdp,
    `({
      open: activityPanel.open,
      pressed: byId("activity-pin").getAttribute("aria-pressed"),
      stored: localStorage.getItem("tao.activity.pinned"),
    })`,
  );
  pushCheck(
    checks,
    "显式关闭取消钉住并关闭会话概览",
    unpinned.open === false && unpinned.pressed === "false" && unpinned.stored === "false",
    JSON.stringify(unpinned),
  );
}

async function checkToasts(cdp, checks) {
  const before = await evaluate(cdp, `chatEl.children.length`);
  await evaluate(cdp, `showToast("这是一条短时效提示", true); true`);
  await waitUntil(
    cdp,
    `document.querySelector("#toasts .toast--error") !== null`,
    2000,
    "临时提示出现",
  );
  const shown = await evaluate(
    cdp,
    `(() => {
      const toast = document.querySelector("#toasts .toast--error");
      return {
        text: toast.querySelector(".toast__text").textContent,
        role: toast.getAttribute("role"),
        chat: chatEl.children.length,
        position: getComputedStyle(toast.parentElement).position,
      };
    })()`,
  );
  pushCheck(
    checks,
    "临时提示在浮层显示且不进入对话区",
    shown.text === "这是一条短时效提示" &&
      shown.role === "alert" &&
      shown.chat === before &&
      shown.position === "fixed",
    JSON.stringify(shown),
  );
  const surfaces = await evaluate(cdp, `(() => {
    const root = document.documentElement;
    const original = root.dataset.theme;
    const toast = document.querySelector("#toasts .toast--error");
    showTip(byId("models-settings-button"));
    try {
      return ["light", "dark"].flatMap(theme => {
        root.dataset.theme = theme;
        return [toast, tipEl].map(el => {
          const style = getComputedStyle(el);
          return { theme, name: el.className, bg: style.backgroundColor, text: style.color };
        });
      });
    } finally {
      root.dataset.theme = original;
      hideTip();
    }
  })()`);
  pushCheck(checks, "深浅主题的错误提示和悬停提示均使用不透明底色",
    surfaces.every(({ bg, text }) => bg.startsWith("rgb(") && bg !== text),
    JSON.stringify(surfaces));
  await waitUntil(
    cdp,
    `document.querySelector("#toasts .toast--error") === null`,
    7000,
    "临时提示自动消失",
  );
  pushCheck(checks, "临时提示自动消失", true, "5 秒内移除");
}

async function checkBashTool(cdp, checks) {
  await evaluate(
    cdp,
    `(() => {
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      chatEl.replaceChildren();
      send("agent_start", {});
      send("message_start", { role: "assistant" });
      send("tool_start", {
        id: "bash-check",
        name: "bash",
        args: { command: "echo one\\necho two" },
      });
      return true;
    })()`,
  );
  await sleep(200);
  const state = await evaluate(
    cdp,
    `(() => {
      const tool = chatEl.querySelector(".tool");
      return {
        name: tool.querySelector(".tool__name").textContent,
        summary: tool.querySelector(".tool__summary").textContent,
        input: tool.querySelector(".tool__in").textContent,
        label: tool.querySelector(".tool__label").textContent,
        closed: getComputedStyle(tool.querySelector(".tool__body")).display === "none",
      };
    })()`,
  );
  pushCheck(
    checks,
    "bash 折叠行显示运行命令与首行命令",
    state.name === "运行命令" && state.summary === "echo one" && state.closed === true,
    JSON.stringify(state),
  );

  const expanded = await evaluate(
    cdp,
    `(() => {
      const tool = chatEl.querySelector(".tool");
      if (!tool.offsetHeight) chatEl.querySelector(".thinking__head").click();
      tool.querySelector(".tool__head").click();
      return {
        open: tool.dataset.open,
        input: tool.querySelector(".tool__in").textContent,
        label: tool.querySelector(".tool__label").textContent,
        visible: tool.querySelector(".tool__body").offsetHeight > 0,
      };
    })()`,
  );
  pushCheck(
    checks,
    "点开 bash 显示完整命令",
    expanded.open === "true" &&
      expanded.input === "echo one\necho two" &&
      expanded.label === "命令" &&
      expanded.visible === true,
    JSON.stringify(expanded),
  );

  const settled = await evaluate(
    cdp,
    `(() => {
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      send("tool_end", { id: "bash-check", name: "bash", status: "ok", text: "one\\ntwo" });
      send("agent_end", {});
      const tool = chatEl.querySelector(".tool");
      return {
        name: tool.querySelector(".tool__name").textContent,
        out: tool.querySelector(".tool__out").textContent,
      };
    })()`,
  );
  pushCheck(
    checks,
    "bash 结束后仍显示运行命令与输出",
    settled.name === "运行命令" && settled.out === "one\ntwo",
    JSON.stringify(settled),
  );
}

async function checkToolNames(cdp, checks) {
  await evaluate(
    cdp,
    `(() => {
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      chatEl.replaceChildren();
      send("agent_start", {});
      send("message_start", { role: "assistant" });
      const calls = [
        ["tool-name-1", "read", { path: "a.txt" }],
        ["tool-name-2", "grep", { pattern: "x" }],
        ["tool-name-3", "schedule_create", {}],
        ["tool-name-4", "team_task_add", {}],
        ["tool-name-5", "mcp_custom", {}],
      ];
      calls.forEach(([id, name, args]) => send("tool_start", { id, name, args }));
      return true;
    })()`,
  );
  await sleep(200);
  const state = await evaluate(
    cdp,
    `(() => ({
      names: [...chatEl.querySelectorAll(".tool__name")].map((node) => node.textContent),
      tips: [...chatEl.querySelectorAll(".tool__name")].map((node) => node.dataset.tip),
      visible: [...chatEl.querySelectorAll(".turn__body .tool")].filter(el => el.checkVisibility()).length,
      labels: [...chatEl.querySelectorAll(".tool__label")].map((node) => node.textContent),
    }))()`,
  );
  pushCheck(
    checks,
    "工具名称全部显示中文",
    state.names.join(",") === "读取,搜索文件内容,创建定时任务,创建团队任务,工具调用",
    JSON.stringify(state.names),
  );
  pushCheck(checks, "并发工具在过程栏外按顺序可见", state.visible === 5, String(state.visible));
  pushCheck(
    checks,
    "未知工具保留中文兜底与原始名悬停提示",
    state.tips[4] === "mcp_custom" && state.labels[0] === "输入" && state.labels[1] === "输出",
    JSON.stringify({ tip: state.tips[4], labels: state.labels.slice(0, 2) }),
  );
  await evaluate(
    cdp,
    `(() => {
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      ["tool-name-1", "tool-name-2", "tool-name-3", "tool-name-4", "tool-name-5"].forEach((id) =>
        send("tool_end", { id, status: "ok", text: "" }),
      );
      send("agent_end", {});
      return true;
    })()`,
  );
}

async function checkTaskTreeAndScheduleScope(cdp, checks) {
  const result = await evaluate(
    cdp,
    `(async () => {
      const originalFetch = window.fetch;
      const closeCalls = [];
      const now = Date.now();
      const fakeOverview = {
        workspace: { name: "tao", path: "F:/space/tao" },
        profile: "default",
        session_id: "sess-current",
        can_plan: true,
        running: false,
        subagents: [],
        schedule: [
          {
            id: "sch-1",
            title: "当前提醒",
            prompt: "五分钟到了",
            timing: { kind: "after", after_seconds: 300 },
            scheduled_at: new Date(now + 300000).toISOString(),
            target: { kind: "session", session_id: "sess-current" },
            status: "active",
            created_at: "",
            updated_at: "",
            targets_current: true,
          },
          {
            id: "sch-2",
            title: "共享巡检",
            prompt: "检查部署",
            timing: { kind: "every", every_seconds: 3600 },
            scheduled_at: new Date(now + 3600000).toISOString(),
            target: { kind: "new" },
            status: "active",
            created_at: "",
            updated_at: "",
            targets_current: false,
          },
        ],
        tasks: [
          {
            id: "task-1",
            parent_id: null,
            subject: "任务一",
            description: "",
            status: "completed",
            owner: "lead",
            deps: [],
            write_scopes: [],
            revision: 2,
          },
          {
            id: "task-2",
            parent_id: null,
            subject: "任务二",
            description: "",
            status: "in_progress",
            owner: "lead",
            deps: ["task-1"],
            write_scopes: [],
            revision: 2,
          },
        ],
        updated_at: new Date(now).toISOString(),
      };
      // 定时刷新的概览和关闭接口共用同一份模拟任务，避免真实空会话覆盖时间线。
      let overview = fakeOverview;
      window.fetch = (path, options) => {
        if (path === "/api/overview") return Promise.resolve(Response.json(overview));
        if (path === "/api/tasks/close") {
          closeCalls.push(JSON.parse(options.body));
          overview = {
            ...fakeOverview, tasks: [],
            task_history: [{op:"delete", id:"task-1", subject:"任务一", at:new Date(now).toISOString(), revision:3}],
          };
          return Promise.resolve(Response.json({...overview, closed: ["task-1", "task-2"]}));
        }
        return originalFetch(path, options);
      };
      try {
        activityData = normalizeActivity(fakeOverview);
        activityError = "";
        activityRendered = "";
        renderActivity();
        selectActivityTab("tasks");
        activityPanel.show();
        const groupLabels = [...activityPanes.schedule.querySelectorAll(".schedule-group")].map(
          (node) => node.textContent,
        );
        const scheduleTitles = [...activityPanes.schedule.querySelectorAll(".panel-row__title")].map(el => el.textContent);
        const before = {
          note: activityPanes.tasks.querySelector(".task-tree-bar__note")?.textContent,
          button: activityPanes.tasks.querySelector(".task-tree-bar__close")?.textContent,
          disabled: activityPanes.tasks.querySelector(".task-tree-bar__close")?.disabled,
          perTaskClose: activityPanes.tasks.querySelectorAll(".panel-row__close").length,
          rows: activityPanes.tasks.querySelectorAll(".task-node").length,
          childRows: activityPanes.tasks.querySelectorAll(".task-node--root .task-children > .task-node").length,
          meterNow: activityPanes.tasks.querySelector(".task-tree-bar__meter")?.getAttribute("aria-valuenow"),
          meterMax: activityPanes.tasks.querySelector(".task-tree-bar__meter")?.getAttribute("aria-valuemax"),
          branches: activityPanes.tasks.querySelectorAll(".task-node--root").length,
        };
        activityPanes.tasks.querySelector('[data-task-id="task-2"]').click();
        before.deps = taskDetail.textContent;
        hideTaskDetail();
        const plan = normalizeActivity({
          ...fakeOverview,
          tasks: [
            {id:"feature", subject:"登录", weight:3, status:"in_progress"},
            {id:"api", subject:"接口", parent_id:"feature", status:"completed", weight:3, result:"联调通过"},
            {id:"ui", subject:"表单", parent_id:"feature", status:"pending", priority:1, acceptance:"支持**键盘**"},
            {id:"ship", subject:"发布", status:"pending", priority:0, deps:["feature"]},
          ],
          task_history: [{op:"complete", id:"api", subject:"接口", result:"联调通过", at:new Date(now).toISOString(), revision:3}],
        });
        activityData = plan;
        renderActivity();
        renderPlanDock(plan.plan);
        const pane = activityPanes.tasks;
        const card = id => pane.querySelector('[data-task-id="' + id + '"]');
        const planned = {
          progress: pane.querySelector(".task-tree-bar__fill")?.style.width,
          goal: pane.querySelector(".task-toggle")?.getAttribute("aria-label"),
          children: pane.querySelectorAll(".task-children > li").length,
          rootCount: pane.querySelectorAll(".task-node--root").length,
          dock: byId("plan-dock").innerText,
          labels: [...pane.querySelectorAll(".task-card__title")].map(el => el.textContent),
          statuses: [...pane.querySelectorAll(".task-card .panel-row__tag")].map(el => el.textContent),
          blocker: card("ship").innerText,
          line: getComputedStyle(card("ui").parentElement, "::after").borderBottomStyle,
        };
        card("ship").click();
        planned.wait = taskDetail.textContent;
        card("ui").click();
        planned.markdown = taskDetail.querySelector("strong")?.textContent;
        card("api").click();
        planned.result = taskDetail.textContent;
        pane.querySelector(".task-toggle").click();
        renderTasks(plan);
        planned.folded = pane.querySelector(".task-children").hidden;
        selectActivityTab("timeline");
        planned.history = activityPanes.timeline.querySelector(".task-history li")?.textContent;
        planned.separate = !pane.querySelector(".task-history") && !activityPanes.timeline.hidden;
        planDock.click();
        planned.jumped = !pane.hidden && !pane.querySelector(".task-children").hidden &&
          document.activeElement === card("ui") && card("ui").classList.contains("is-target");
        const draft = inputEl.value;
        inputEl.value = "";
        pane.querySelector(".plan-actions button").click();
        planned.execution = inputEl.value;
        inputEl.value = "加入无障碍测试";
        pane.querySelector(".plan-actions button:last-child").click();
        planned.feedback = inputEl.value;
        inputEl.value = draft;
        autoGrow();
        if (!activityPanel.open) activityPanel.show();
        renderTasks(activityData);
        activityPanes.tasks.querySelector(".task-tree-bar__close").click();
        const deadline = Date.now() + 2500;
        while (
          Date.now() < deadline &&
          (closeCalls.length !== 1 || (activityData && activityData.tasks.length !== 0))
        ) {
          await new Promise((resolve) => setTimeout(resolve, 30));
        }
        await new Promise((resolve) => setTimeout(resolve, 80));
        const after = {
          note: activityPanes.tasks.querySelector(".task-tree-bar__note")?.textContent || null,
          empty: activityPanes.tasks.querySelector(".activity-empty")?.innerText,
          count: byId("activity-count-tasks").textContent,
          toast: [...document.querySelectorAll("#toasts .toast")].map((node) => node.textContent),
          rows: activityPanes.tasks.querySelectorAll(".task-node").length,
        };
        after.history = activityPanes.timeline.querySelector(".task-history li")?.textContent;
        inputEl.value = "支持离线登录";
        pane.querySelector(".plan-action").click();
        after.create = inputEl.value;
        const savedCommands = commandsPromise;
        try {
          commandsPromise = Promise.resolve([{name: "/plan", kind: "builtin"}]);
          inputEl.value = "/pl";
          await updateMenu();
          menuEl.querySelector(".slash-row").click();
        } finally {
          commandsPromise = savedCommands;
        }
        after.command = inputEl.value;
        inputEl.value += "保留草稿";
        const prevBusy = busy;
        const prevAttachments = attachments;
        try {
          busy = true;
          await sendCurrent();
          after.busy = inputEl.value;
          busy = false;
          inputEl.value = "/plan";
          attachments = [];
          await sendCurrent();
          after.emptyPlan = inputEl.value;
          inputEl.value = "/help";
          await addAttachments([
            new File(["abc"], "example.txt", {type: "text/plain"}),
            new File(["abc"], "example.png", {type: "image/png"}),
          ]);
          await sendCurrent();
          after.kept = inputEl.value === "/help" && attachmentsEl.childElementCount === 2;
          attachmentsEl.querySelector(".attachment--file button").click();
          after.removed = attachments.length === 1 && attachments[0].kind === "image";
          after.spellingOff = [...document.querySelectorAll("input, textarea")].every(el => !el.spellcheck);
        } finally {
          inputEl.value = draft;
          busy = prevBusy;
          attachments = prevAttachments;
          renderAttachments();
          autoGrow();
        }
        return { closeCalls, groupLabels, scheduleTitles, before, planned, after };
      } finally {
        window.fetch = originalFetch;
        if (activityPanel.open) activityPanel.close();
      }
    })()`,
  );
  pushCheck(
    checks,
    "定时任务按当前会话与工作区共享分组",
    result.scheduleTitles.join(",") === "当前提醒,共享巡检" &&
      result.groupLabels.join(",") === "当前会话 · 1,工作区共享 · 1",
    JSON.stringify({ titles: result.scheduleTitles, groups: result.groupLabels }),
  );
  pushCheck(
    checks,
    "任务树按整棵树完成而非逐条关闭",
    result.before.note === "50% · 已完成 1 / 2 步" &&
      result.before.button === "关闭计划" &&
      result.before.disabled === false &&
      result.before.perTaskClose === 0 &&
      result.before.rows === 2,
    JSON.stringify(result.before),
  );
  pushCheck(
    checks,
    "执行依赖独立于父子层级，保留两个根节点",
      result.before.childRows === 0 &&
      result.before.deps.includes("#task-1") &&
      result.before.meterNow === "50" &&
      result.before.meterMax === "100" &&
      result.before.branches === 2,
    JSON.stringify(result.before),
  );
  const plan = result.planned;
  pushCheck(checks, "多层加权进度只分配父任务的份额",
    plan.progress === "56%" && plan.goal.includes("75%") && plan.rootCount === 2 &&
    plan.children === 2 && plan.dock.includes("56%"), JSON.stringify(plan));
  pushCheck(checks, "树节点显示状态与阻塞原因，连线区分父子，详情渲染 Markdown",
    plan.statuses.join(",") === "进行中,已完成,待开始,阻塞" && plan.blocker.includes("等待 #feature") &&
    plan.labels.join(",") === "登录,接口,表单,发布" && plan.line === "solid" &&
    plan.wait.includes("等待 #feature") && plan.markdown === "键盘" && plan.result.includes("联调通过"), JSON.stringify(plan));
  pushCheck(checks, "刷新保留折叠，点击计划从独立时间线展开并定位下一步",
    plan.dock.includes("表单") && plan.folded && plan.jumped && plan.separate && plan.history?.includes("联调通过"), JSON.stringify(plan));
  pushCheck(checks, "调整计划填入规划命令并保留用户草稿",
    plan.feedback.startsWith("/plan ") && plan.feedback.includes("加入无障碍测试"), plan.feedback);
  pushCheck(checks, "按计划执行填入普通消息",
    !plan.execution.startsWith("/") && plan.execution.includes("执行"), plan.execution);
  pushCheck(checks, "关闭后可查看时间线，并用现有草稿制定新计划",
    result.after.history?.includes("关闭 · 任务一") &&
    result.after.create.startsWith("/plan ") && result.after.create.includes("支持离线登录"),
    JSON.stringify(result.after));
  pushCheck(checks, "规划命令自动留空格，忙碌或缺少目标时保留草稿",
    result.after.command === "/plan " && result.after.busy === "/plan 保留草稿" &&
    result.after.emptyPlan === "/plan", JSON.stringify(result.after));
  pushCheck(checks, "纯命令保留混合附件，支持单独移除文件，输入框不检查拼写",
    result.after.kept && result.after.removed && result.after.spellingOff, JSON.stringify(result.after));
  pushCheck(
    checks,
    "完成任务树一次关闭整棵树",
    result.closeCalls.length === 1 &&
      JSON.stringify(result.closeCalls[0]) === "{}" &&
      result.after.empty?.replace(/\s+/g, "") === "暂无任务制定计划" &&
      result.after.count === "0" &&
      result.after.rows === 0 &&
      result.after.toast.some((text) => text.includes("任务树已关闭")),
    JSON.stringify({ calls: result.closeCalls, after: result.after }),
  );
}

async function checkTaskTooltip(cdp, checks) {
  const run = (expression) => evaluate(cdp, expression);
  await run(`(() => {
    const fetchReal = window.fetch;
    window.__tipFetch = fetchReal;
    window.__tipOverview = {
      session_id: "action-session",
      workspace: { name: "tao", path: "E:/tmp/tao" },
      profile: "default",
      running: false,
      subagents: [],
      schedule: [],
      tasks: [
        {
          id: "tip-1",
          attempts: 2, actions: ["cancel"],
          subject: "悬停提示测试任务",
          description: "这是一段用来触发自绘提示的任务说明。",
          status: "in_progress",
          owner: "lead/ui",
          deps: [],
          write_scopes: ["src/ui"],
          revision: 2,
        },
      ],
      updated_at: new Date().toISOString(),
    };
    window.fetch = (path, options) => {
      if (path === "/api/overview") return Promise.resolve(Response.json(window.__tipOverview));
      if (path === "/api/tasks/action") {
        window.__taskAction = JSON.parse(options.body);
        return Promise.resolve(Response.json(window.__tipOverview));
      }
      return fetchReal(path, options);
    };
    const showTipTask = () => {
      activityData = normalizeActivity(window.__tipOverview);
      activityError = "";
      activityRendered = "";
      selectActivityTab("tasks");
      renderActivity();
    };
    showTipTask();
    activityPanel.show();
    return true;
  })()`);
  await sleep(250);
  await run(`(() => {
    activityData = normalizeActivity(window.__tipOverview);
    activityError = "";
    activityRendered = "";
    renderActivity();
    return true;
  })()`);
  const point = await run(`(() => {
    const target = activityPanes.tasks.querySelector(".task-card__title");
    const rect = target.getBoundingClientRect();
    return { x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 };
  })()`);
  await cdp.send("Input.dispatchMouseEvent", { type: "mouseMoved", x: point.x, y: point.y });
  await sleep(80);
  const tip = await run(`(() => {
    const tip = byId("task-detail");
    const rect = tip.getBoundingClientRect();
    const style = getComputedStyle(tip);
    return {
      hidden: tip.hidden,
      text: tip.textContent,
      parent: tip.parentElement?.tagName || "",
      visible: !tip.hidden && style.display !== "none" && style.visibility !== "hidden" &&
        rect.width > 0 && rect.height > 0,
      inside: rect.left >= 0 && rect.top >= 0 &&
        rect.right <= window.innerWidth + 1 && rect.bottom <= window.innerHeight + 1,
      native: activityPanes.tasks.querySelectorAll("[title]").length,
    };
  })()`);
  pushCheck(
    checks,
    "任务树真实悬停立即显示视口内的自绘提示",
    tip.visible && tip.inside && tip.text.includes("悬停提示测试任务") && tip.text.includes("lead/ui") &&
      tip.native === 0 && tip.parent === "BODY",
    JSON.stringify(tip),
  );
  await cdp.send("Input.dispatchMouseEvent", { type: "mouseMoved", x: 20, y: 20 });
  await sleep(240);
  const hidden = await run(`byId("task-detail").hidden`);
  pushCheck(checks, "移开鼠标后任务树提示收起", hidden === true, String(hidden));
  const action = await run(`(() => {
    activityPanes.tasks.querySelector(".task-card").click();
    const tip = byId("task-detail");
    const attempts = tip.textContent.includes("尝试 2 次");
    tip.querySelector('[data-action="cancel"]')?.click();
    return { ...window.__taskAction, attempts };
  })()`);
  pushCheck(checks, "单项取消绑定会话、任务和版本", action.attempts && action.id === "tip-1" &&
    action.action === "cancel" && action.expected_revision === 2 && action.session_id === "action-session",
    JSON.stringify(action));
  await run(`(() => {
    delete window.__taskAction;
    window.fetch = window.__tipFetch;
    delete window.__tipFetch;
    delete window.__tipOverview;
    hideTip();
    if (activityPanel.open) activityPanel.close();
    return true;
  })()`);
}

async function main() {
  const options = parseArgs(process.argv.slice(2));
  const checks = [];
  const page = await launchPage({
    url: options.url,
    edgePath: options.edge,
    readyExpression: `typeof window.LearnMarkdown === "object" && typeof source !== "undefined" && source !== null`,
  });
  const cdp = page.cdp;
  try {
    const title = await evaluate(cdp, `document.title`);
    pushCheck(checks, "页面由 tao 外壳提供", String(title).includes("tao"), String(title));

    await checkRenderer(cdp, checks);
    await cdp.send("Emulation.setDeviceMetricsOverride", {
      width: 390, height: 640, deviceScaleFactor: 1, mobile: false,
    });
    await checkPickers(cdp, checks);
    await cdp.send("Emulation.setDeviceMetricsOverride", {
      width: 1400, height: 900, deviceScaleFactor: 1, mobile: false,
    });
    await checkChrome(cdp, checks);
    await checkStats(cdp, checks);
    await checkSlashMenu(cdp, checks);
    await checkNoNativeTitles(cdp, checks);
    await checkModeRail(cdp, checks);
    await checkModelsConfig(cdp, checks);
    await checkModelMenu(cdp, checks);
    await checkHistory(cdp, checks);
    await checkThinking(cdp, checks);
    await checkActivity(cdp, checks);
    await checkToasts(cdp, checks);
    await checkBashTool(cdp, checks);
    await checkToolNames(cdp, checks);
    await checkTaskTreeAndScheduleScope(cdp, checks);
    await checkTaskTooltip(cdp, checks);
    if (options.mutate) {
      await checkSessions(cdp, checks);
    } else {
      checks.push({ name: "会话改名与归档", ok: true, detail: "未传 --mutate, 跳过" });
    }
    await checkProcess(cdp, checks);
    await checkFolds(cdp, checks);
    await checkImages(cdp, checks);
    await checkInlineAgents(cdp, checks);
    await checkMessageNav(cdp, checks);
    await checkLayout(cdp, checks);
    await checkMessageActions(cdp, checks);
    await checkReports(cdp, checks);
  } finally {
    await page.dispose();
  }

  let failed = 0;
  for (const check of checks) {
    if (!check.ok) failed += 1;
    const mark = check.ok ? "PASS" : "FAIL";
    console.log(`${mark}  ${check.name}${check.ok ? "" : "\n      " + check.detail}`);
  }
  console.log(`\n${checks.length - failed}/${checks.length} 项通过`);
  if (failed > 0) process.exitCode = 1;
}

main().catch((error) => {
  console.error("校验失败:", error.message);
  process.exitCode = 1;
});
