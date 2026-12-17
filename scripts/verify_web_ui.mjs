#!/usr/bin/env node
/*
 * tao Web 外壳的端到端行为校验. 用 Edge/Chrome 的 headless 模式跑真实页面,
 * 不引依赖: 原生 WebSocket 连 CDP, 在页面上下文里调用前端函数与点击 DOM.
 *
 * 主要检查:
 *   1. markdown 渲染: 粗体包代码不再漏 **, 软换行并成一段.
 *   2. 思考块: 正文开始输出时自动收起, 消息结束时也收起; 用户手动开过则不收.
 *   3. 会话行: hover 出重命名/删除按钮, 改名与删除真的落到 /api/sessions.
 *   4. 设置和模型配置: 鼠标与键盘只能展开页面内的选项列表.
 *
 * 跑法:
 *   node scripts/verify_web_ui.mjs --url http://127.0.0.1:8000 [--mutate]
 * --mutate 会新建一个临时会话再改名、删除它. 对临时 serve 实例跑最安全,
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
  for (const id of ["provider", "model", "thinking", "sse-format", "models-provider"]) {
    if (id === "models-provider") await run("settingsPanel.close(); openModelsPanel()");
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
  await run("modelsPanel.close()");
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
        groups: [...document.querySelectorAll("#chat .tool-group")].map((group) => group.open),
        summaries: [...document.querySelectorAll("#chat .tool__summary")].map((node) => node.textContent),
      };
    })()`,
  );
  if (state.turns === 0) {
    checks.push({ name: "历史按轮分组", ok: true, detail: "当前会话没有历史, 跳过" });
    return;
  }
  pushCheck(checks, "历史每个用户轮一个头像", state.heads.every((count) => count === 1), JSON.stringify(state.heads));
  pushCheck(checks, "历史每轮最多一块思考", state.thinking.every((count) => count <= 1), JSON.stringify(state.thinking));
  pushCheck(
    checks,
    "历史思考是单行预览",
    state.lines.length > 0 && state.lines.every((text) => text.length > 0),
    JSON.stringify(state.lines.slice(0, 3)),
  );
  pushCheck(
    checks,
    "历史思考结束显示耗时与步骤",
    state.metas.length > 0 && state.metas.some((text) => text.includes("秒") && text.includes("步")),
    JSON.stringify(state.metas.slice(0, 3)),
  );
  pushCheck(checks, "历史过程组默认折叠", state.groups.every((open) => open === false), JSON.stringify(state.groups));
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
  pushCheck(checks, "思考展开状态在重载后恢复", restored === "true", String(restored));
}

async function checkThinking(cdp, checks) {
  await evaluate(
    cdp,
    `(() => {
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      chatEl.replaceChildren();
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
        heads: turn.querySelectorAll(".msg__head").length,
        hidden: thinking.hidden,
        open: thinking.dataset.open,
        state: thinking.dataset.state,
        line: thinking.querySelector(".thinking__line").textContent,
        meta: thinking.querySelector(".thinking__meta").textContent,
        html: turn.querySelector(".text").innerHTML,
        blocks: turn.querySelectorAll(".text .block").length,
        current: current !== null,
      };
    })()`,
  );
  pushCheck(checks, "一轮只有一个头像", setup.heads === 1, String(setup.heads));
  pushCheck(checks, "思考默认收成一行", setup.hidden === false && setup.open === "false", JSON.stringify(setup));
  pushCheck(checks, "预览行显示最新思考", setup.line === "先想一下", setup.line);
  pushCheck(checks, "思考元信息显示步骤", setup.meta.includes("1 步"), setup.meta);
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
      const thinking = chatEl.lastElementChild.querySelector(".thinking");
      thinking.querySelector(".thinking__head").click();
      return {
        open: thinking.dataset.open,
        aria: thinking.querySelector(".thinking__head").getAttribute("aria-expanded"),
      };
    })()`,
  );
  pushCheck(checks, "思考可手动展开", opened.open === "true" && opened.aria === "true", JSON.stringify(opened));

  await evaluate(
    cdp,
    `(() => {
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      send("message_end", { role: "assistant" });
      send("tool_start", { id: "call-1", name: "read", args: { path: "a.txt" } });
      send("tool_end", { id: "call-1", name: "read", status: "ok", text: "FILE" });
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
        open: thinking.dataset.open,
        thinkingText: thinking.querySelector(".thinking__body").textContent,
        meta: thinking.querySelector(".thinking__meta").textContent,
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
  pushCheck(checks, "展开后消息结束也不收起", formatted.open === "true", formatted.open);
  pushCheck(
    checks,
    "同一轮多段思考分段合并",
    formatted.thinkingText.includes("先想一下") &&
      formatted.thinkingText.includes("第二轮") &&
      formatted.thinkingText.includes("\n\n"),
    formatted.thinkingText,
  );
  pushCheck(checks, "轮未结束时流指针保留", formatted.current === true, String(formatted.current));

  const grouped = await evaluate(
    cdp,
    `(() => {
      source.dispatchEvent(new MessageEvent("agent_end", { data: JSON.stringify({}) }));
      const turns = document.querySelectorAll("#chat .turn");
      const groups = document.querySelectorAll("#chat .tool-group");
      const group = groups[0];
      const tool = group.querySelector(".tool");
      const thinking = turns[0].querySelector(".thinking");
      return {
        turns: turns.length,
        groups: groups.length,
        tools: group.querySelectorAll(".tool").length,
        groupOpen: group.open,
        count: group.querySelector(".tool-group__count").textContent,
        summary: tool.querySelector(".tool__summary").textContent,
        state: tool.querySelector(".tool__state").textContent,
        heads: turns[0].querySelectorAll(".msg__head").length,
        thinkingBlocks: turns[0].querySelectorAll(".thinking").length,
        meta: thinking.querySelector(".thinking__meta").textContent,
        open: thinking.dataset.open,
        stored: localStorage.getItem("tao.thinking"),
        current,
      };
    })()`,
  );
  pushCheck(checks, "一轮结束后仍只有一个头像", grouped.heads === 1 && grouped.turns === 1, JSON.stringify(grouped));
  pushCheck(checks, "一轮只有一块思考", grouped.thinkingBlocks === 1, String(grouped.thinkingBlocks));
  pushCheck(
    checks,
    "结束后显示耗时与工具数",
    grouped.meta.includes("秒") && grouped.meta.includes("2 步") && grouped.meta.includes("1 工具"),
    grouped.meta,
  );
  pushCheck(checks, "展开状态写进存储", (grouped.stored || "").includes('#0":true'), String(grouped.stored));
  pushCheck(checks, "工具收进过程组并在轮末折叠", grouped.groups === 1 && grouped.tools === 1 && grouped.groupOpen === false, JSON.stringify(grouped));
  pushCheck(checks, "过程组显示工具计数", grouped.count.includes("1 次"), grouped.count);
  pushCheck(checks, "工具摘要取调用参数", grouped.summary === "a.txt", grouped.summary);
  pushCheck(checks, "成功的工具不再显示完成文字", grouped.state === "", grouped.state);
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
      scrollBottom.click();
      const hidden = scrollBottom.classList.contains("hidden");
      chatEl.style.minHeight = "";
      return { shown, hidden, near: isNearBottom() };
    })()`,
  );
  pushCheck(checks, "上滑出现回到底部按钮", scrolled.shown === true, JSON.stringify(scrolled));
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
  await waitUntil(cdp, 'modeAvailable && !modeSwitch.disabled', 3000, "管理模式可用");
  await evaluate(cdp, 'modeSwitch.click()');
  await waitUntil(cdp, 'modeSwitch.ariaChecked === "true" && !modeSaving', 3000, "启用管理模式");
  pushCheck(checks, "管理模式显示子代理入口", await evaluate(cdp,
    '!modeTeam.hidden && modeTeam.offsetWidth > 0 && !inputEl.disabled',
  ));
  await evaluate(cdp, 'modeSwitch.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft" }))');
  await waitUntil(cdp, 'modeSwitch.ariaChecked === "false" && !modeSaving', 3000, "退出管理模式");
  pushCheck(checks, "退出后隐藏管理入口", await evaluate(cdp, 'modeTeam.hidden'));
  const row = await evaluate(
    cdp,
    `(() => {
      const row = document.querySelector("#session-list .conv");
      const rect = row.getBoundingClientRect();
      return {
        x: rect.left + rect.width / 2,
        y: rect.top + rect.height / 2,
        acts: row.querySelectorAll(".conv__acts [data-act]").length,
      };
    })()`,
  );
  pushCheck(checks, "会话行带重命名与删除按钮", row.acts === 2, String(row.acts));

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
  await evaluate(
    cdp,
    `(() => {
      const input = document.querySelector(".conv__rename");
      input.value = "临时会话";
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
      input.value = "临时会话";
      input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
      return true;
    })()`,
  );
  await waitUntil(
    cdp,
    `fetch("/api/sessions").then((r) => r.json()).then((d) => d.sessions.some((s) => s.name === "临时会话.jsonl"))`,
    8000,
    "改名落到服务端",
  );
  await waitUntil(
    cdp,
    `[...document.querySelectorAll("#session-list .conv .conv__title")].some((el) => el.textContent === "临时会话")`,
    8000,
    "改名后侧栏标题刷新",
  );
  const renamedTitle = await evaluate(
    cdp,
    `[...document.querySelectorAll("#session-list .conv .conv__title")].some((el) => el.textContent === "临时会话")`,
  );
  pushCheck(checks, "改名后侧栏标题更新", renamedTitle === true, String(renamedTitle));

  await evaluate(cdp, `window.confirm = () => true`);
  await evaluate(
    cdp,
    `(() => {
      const titles = [...document.querySelectorAll("#session-list .conv .conv__title")].map(
        (el) => el.textContent,
      );
      const row = [...document.querySelectorAll("#session-list .conv")].find(
        (item) => item.querySelector(".conv__title")?.textContent === "临时会话",
      );
      if (!row) throw new Error("侧栏没有「临时会话」, 当前标题: " + JSON.stringify(titles));
      const button = row.querySelector("[data-act='trash']");
      if (!button) throw new Error("行里没有删除按钮: " + row.outerHTML.slice(0, 600));
      button.click();
      return true;
    })()`,
  );
  await waitUntil(
    cdp,
    `fetch("/api/sessions").then((r) => r.json()).then((d) => !d.sessions.some((s) => s.name === "临时会话.jsonl"))`,
    8000,
    "删除落到服务端",
  );
  const gone = await evaluate(
    cdp,
    `![...document.querySelectorAll("#session-list .conv .conv__title")].some((el) => el.textContent === "临时会话")`,
  );
  pushCheck(checks, "删除后侧栏不再显示", gone === true, String(gone));
}

async function checkLayout(cdp, checks) {
  // 窄视口下拖拽条按设计隐藏, 先切到宽屏再验.
  await cdp.send("Emulation.setDeviceMetricsOverride", {
    width: 1400,
    height: 900,
    deviceScaleFactor: 1,
    mobile: false,
  });
  // 删掉临时会话后聊天列可能为空；.thread:empty 不参与布局。
  await evaluate(cdp, `if (!chatEl.childElementCount) chatEl.append(document.createElement("p"));
    window.dispatchEvent(new Event("resize"))`);
  await sleep(300);
  const state = await evaluate(
    cdp,
    `(() => {
      const handles = [...document.querySelectorAll(".width-handle")];
      const stage = document.querySelector(".stage");
      return {
        count: handles.length,
        visible: handles.filter((handle) => !handle.hidden).length,
        width: Math.round(parseFloat(getComputedStyle(stage).getPropertyValue("--chat-w")) || 0),
      };
    })()`,
  );
  pushCheck(checks, "宽屏出现两侧拖拽条", state.count === 2 && state.visible === 2, JSON.stringify(state));
  const grown = await evaluate(
    cdp,
    `(() => {
      const handle = document.querySelector('.width-handle[data-side="right"]');
      handle.focus();
      handle.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true }));
      const stage = document.querySelector(".stage");
      return Math.round(parseFloat(getComputedStyle(stage).getPropertyValue("--chat-w")) || 0);
    })()`,
  );
  pushCheck(checks, "键盘右方向加宽", grown > state.width, `${state.width} -> ${grown}`);
  const saved = await evaluate(cdp, `Number(localStorage.getItem("tao.chat.width"))`);
  pushCheck(checks, "宽度写进本地存储", saved === grown, `${saved} vs ${grown}`);
  const loaded = cdp.once("Page.loadEventFired");
  await cdp.send("Page.reload");
  await loaded;
  await sleep(400);
  const restored = await evaluate(
    cdp,
    `Math.round(parseFloat(getComputedStyle(document.querySelector(".stage")).getPropertyValue("--chat-w")) || 0)`,
  );
  pushCheck(checks, "刷新后宽度保持", Math.abs(restored - grown) <= 1, `${restored} vs ${grown}`);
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
  const opened = await evaluate(
    cdp,
    `(() => ({
      open: activityPanel.open,
      title: byId("activity-title").textContent,
      counts: ["subagents", "schedule", "tasks"].map((name) =>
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
    "会话概览展示三个标签",
    opened.title === "运行现场" &&
      opened.labels.join("/") === "子代理/定时任务/任务树" &&
      opened.counts.length === 3 &&
      opened.counts.every((value) => Number.isInteger(value) && value >= 0),
    JSON.stringify(opened),
  );
  pushCheck(
    checks,
    "会话概览打开时焦点进标签",
    opened.expanded === "true" &&
      opened.focusRole === "tab" &&
      opened.selected.join(",") === "true,false,false",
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
      tool.querySelector(".tool__head").click();
      return {
        open: tool.dataset.open,
        input: tool.querySelector(".tool__in").textContent,
        label: tool.querySelector(".tool__label").textContent,
        visible: getComputedStyle(tool.querySelector(".tool__body")).display !== "none",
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
      titles: [...chatEl.querySelectorAll(".tool__name")].map((node) => node.title),
      group: chatEl.querySelector(".tool-group__count").textContent,
      labels: [...chatEl.querySelectorAll(".tool__label")].map((node) => node.textContent),
    }))()`,
  );
  pushCheck(
    checks,
    "工具名称全部显示中文",
    state.names.join(",") === "读取,搜索文件内容,创建定时任务,创建团队任务,工具调用",
    JSON.stringify(state.names),
  );
  pushCheck(
    checks,
    "工具分组计数也用中文",
    state.group.includes("工具 5 次") &&
      state.group.includes("读取 1") &&
      state.group.includes("搜索文件内容 1") &&
      state.group.includes("创建定时任务 1") &&
      state.group.includes("创建团队任务 1"),
    state.group,
  );
  pushCheck(
    checks,
    "未知工具保留中文兜底与原始名悬停提示",
    state.titles[4] === "mcp_custom" && state.labels[0] === "输入" && state.labels[1] === "输出",
    JSON.stringify({ title: state.titles[4], labels: state.labels.slice(0, 2) }),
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
      window.fetch = (path, options) => {
        if (path === "/api/tasks/close") {
          closeCalls.push(JSON.parse(options.body));
          return Promise.resolve(
            new Response(
              JSON.stringify({ ...fakeOverview, tasks: [], closed: ["task-1", "task-2"] }),
              { status: 200, headers: { "Content-Type": "application/json" } },
            ),
          );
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
        const scheduleNote = activityPanes.schedule.querySelector(".schedule-note")?.textContent || "";
        const before = {
          note: activityPanes.tasks.querySelector(".task-tree-bar__note")?.textContent,
          button: activityPanes.tasks.querySelector(".task-tree-bar__close")?.textContent,
          disabled: activityPanes.tasks.querySelector(".task-tree-bar__close")?.disabled,
          perTaskClose: activityPanes.tasks.querySelectorAll(".panel-row__close").length,
          rows: activityPanes.tasks.querySelectorAll(".task-node").length,
        };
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
          empty: activityPanes.tasks.querySelector(".activity-empty__title")?.textContent || "",
          count: byId("activity-count-tasks").textContent,
          toast: [...document.querySelectorAll("#toasts .toast")].map((node) => node.textContent),
          rows: activityPanes.tasks.querySelectorAll(".task-node").length,
        };
        return { closeCalls, groupLabels, scheduleNote, before, after };
      } finally {
        window.fetch = originalFetch;
        if (activityPanel.open) activityPanel.close();
      }
    })()`,
  );
  pushCheck(
    checks,
    "定时任务按当前会话与工作区共享分组",
    result.scheduleNote.includes("整个工作区") &&
      result.groupLabels.join(",") === "当前会话 · 1,工作区共享 · 1",
    JSON.stringify({ note: result.scheduleNote, groups: result.groupLabels }),
  );
  pushCheck(
    checks,
    "任务树按整棵树完成而非逐条关闭",
    result.before.note === "已完成 1 / 2" &&
      result.before.button === "完成任务树" &&
      result.before.disabled === false &&
      result.before.perTaskClose === 0 &&
      result.before.rows === 2,
    JSON.stringify(result.before),
  );
  pushCheck(
    checks,
    "完成任务树一次关闭整棵树",
    result.closeCalls.length === 1 &&
      JSON.stringify(result.closeCalls[0]) === "{}" &&
      result.after.empty === "还没有任务" &&
      result.after.count === "0" &&
      result.after.rows === 0 &&
      result.after.toast.some((text) => text.includes("任务树已关闭")),
    JSON.stringify({ calls: result.closeCalls, after: result.after }),
  );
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
    await checkHistory(cdp, checks);
    await checkThinking(cdp, checks);
    await checkActivity(cdp, checks);
    await checkToasts(cdp, checks);
    await checkBashTool(cdp, checks);
    await checkToolNames(cdp, checks);
    await checkTaskTreeAndScheduleScope(cdp, checks);
    if (options.mutate) {
      await checkSessions(cdp, checks);
    } else {
      checks.push({ name: "会话改名与删除", ok: true, detail: "未传 --mutate, 跳过" });
    }
    await checkLayout(cdp, checks);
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
