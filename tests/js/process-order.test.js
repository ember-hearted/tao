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

// 页面里读一轮的过程组。顺序是 DOM 顺序：思考、工具、阶段说明。
const READ_TURN = `(() => {
  const turn = document.querySelector("#chat .turn");
  const thinking = turn.querySelector(".thinking");
  const wrap = thinking.querySelector(".thinking__wrap");
  const groups = [...thinking.querySelectorAll(".process-group")].map((group) => {
    const items = [];
    for (const node of group.querySelectorAll(".thinking__reasoning, .tool, .text")) {
      if (node.classList.contains("thinking__reasoning")) {
        items.push("cot:" + node.querySelector(".thinking__body").textContent);
      } else if (node.classList.contains("tool")) {
        items.push("tool:" + node.dataset.tool);
      } else if (!node.closest(".tool")) {
        items.push("text:" + node.textContent.replace(/\\s+/g, " ").trim());
      }
    }
    return items;
  }).filter((items) => items.length);
  const answer = [...turn.querySelectorAll(".turn__body > .text")]
    .map((node) => node.textContent.replace(/\\s+/g, " ").trim())
    .filter(Boolean);
  return {
    open: thinking.dataset.open,
    aria: turn.querySelector(".thinking__head").getAttribute("aria-expanded"),
    wrapHidden: wrap.hidden,
    reasoningOpen: [...thinking.querySelectorAll(".thinking__reasoning")].map((node) => node.open),
    groups,
    answer,
    answerInsideFold: [...thinking.querySelectorAll(".text")].some((node) => node.textContent.includes("最终回答")),
    groupsInsideFold: groups.length > 0 && thinking.querySelectorAll(".process-group").length >= groups.length,
    singleFold: turn.querySelectorAll(".thinking").length,
  };
})()`;

function sendStream() {
  return `(() => {
    resetChat();
    const send = (name, data) =>
      source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
    send("agent_start", {});
    send("message_start", { role: "assistant" });
    send("message_update", { thinking: "思考一" });
    send("message_end", { role: "assistant", message: { stop_reason: "toolUse" } });
    send("tool_start", { id: "read-1", name: "read", args: { path: "a.txt" } });
    send("tool_end", { id: "read-1", name: "read", status: "ok", text: "FILE", duration_ms: 12 });
    send("message_start", { role: "assistant" });
    send("message_update", { delta: "阶段说明" });
    send("message_end", { role: "assistant", message: { stop_reason: "endTurn" } });
    send("message_start", { role: "assistant" });
    send("message_update", { thinking: "思考二" });
    send("message_end", { role: "assistant", message: { stop_reason: "toolUse" } });
    send("tool_start", { id: "grep-1", name: "grep", args: { pattern: "p" } });
    send("tool_end", { id: "grep-1", name: "grep", status: "ok", text: "hit", duration_ms: 20 });
    send("message_start", { role: "assistant" });
    send("message_update", { delta: "最终回答" });
    send("message_end", { role: "assistant", message: { stop_reason: "endTurn" } });
    send("agent_end", {});
    return true;
  })()`;
}

function sendHistory() {
  return `(() => {
    resetChat();
    renderHistory([
      { role: "user", text: "问题" },
      {
        role: "assistant",
        thinking: "思考一",
        tool_calls: [{ id: "read-1", name: "read", arguments: { path: "a.txt" } }],
      },
      { role: "tool", tool_call_id: "read-1", name: "read", text: "FILE", duration_ms: 12 },
      { role: "assistant", text: "阶段说明" },
      {
        role: "assistant",
        thinking: "思考二",
        tool_calls: [{ id: "grep-1", name: "grep", arguments: { pattern: "p" } }],
      },
      { role: "tool", tool_call_id: "grep-1", name: "grep", text: "hit", duration_ms: 20 },
      { role: "assistant", text: "最终回答" },
    ]);
    return true;
  })()`;
}

function assertOrder(snapshot, label) {
  assert.deepEqual(
    snapshot.groups,
    [
      ["cot:思考一", "tool:read"],
      ["text:阶段说明"],
      ["cot:思考二", "tool:grep"],
    ],
    label,
  );
  assert.deepEqual(snapshot.answer, ["最终回答"], label);
  assert.equal(snapshot.answerInsideFold, false, label);
  assert.equal(snapshot.open, "false", label);
  assert.equal(snapshot.aria, "false", label);
  assert.equal(snapshot.wrapHidden, true, label);
  assert.deepEqual(snapshot.reasoningOpen, [false, false], label);
  assert.equal(snapshot.singleFold, 1, label);
  assert.equal(snapshot.groupsInsideFold, true, label);
}

test("keeps the latest step visible and folds older steps in output order", { timeout: 60000 }, async () => {
  const browser = process.env.EDGE_PATH || "/usr/bin/google-chrome";
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      edgePath: browser,
      readyExpression: "typeof renderHistory === 'function' && typeof source !== 'undefined' && source !== null",
      extraArgs: ["--no-sandbox", "--disable-dev-shm-usage"],
    });
    await evaluate(page.cdp, sendStream());
    assertOrder(await evaluate(page.cdp, READ_TURN), "streaming");

    await evaluate(page.cdp, sendHistory());
    const history = await evaluate(page.cdp, READ_TURN);
    assertOrder(history, "history");

    const latest = await evaluate(
      page.cdp,
      `(() => {
        resetChat();
        const send = (name, data) =>
          source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
        send("agent_start", {});
        send("message_start", { role: "assistant" });
        send("message_update", { thinking: "先查文件。接着读取。" });
        send("message_end", { role: "assistant", message: { stop_reason: "toolUse" } });
        send("tool_start", { id: "first", name: "read", args: { path: "a.txt" } });
        const box = chatEl.querySelector(".turn");
        const fold = box.querySelector(".thinking");
        const read = box.querySelector(".tool");
        const preview = box.querySelector(".thinking__reasoning summary");
        const live = box.querySelector(".msg__live");
        const visible = fold.hidden && live.dataset.active === "true" && live.textContent.includes("读取")
          && !preview.checkVisibility() && !read.checkVisibility();
        send("tool_end", { id: "first", status: "ok", text: "file" });
        send("message_start", { role: "assistant" });
        const waiting = live.dataset.active === "true" && !preview.checkVisibility() && !read.checkVisibility();
        send("message_update", { thinking: "思考二" });
        send("message_end", { role: "assistant", message: { stop_reason: "toolUse" } });
        send("tool_start", { id: "second", name: "grep", args: { pattern: "x" } });
        send("tool_end", { id: "second", status: "ok", text: "result" });
        send("agent_end", {});
        const body = box.querySelector(".turn__body");
        const folded = !preview.checkVisibility() && !read.checkVisibility()
          && !body.querySelector(".thinking__reasoning, .tool");
        box.querySelector(".thinking__head").click();
        const lastCot = [...box.querySelectorAll(".thinking .thinking__reasoning summary")].at(-1);
        const lastTool = [...box.querySelectorAll(".thinking .tool")].at(-1);
        const expanded = preview.checkVisibility() && read.checkVisibility()
          && lastCot.checkVisibility() && lastTool.checkVisibility();
        box.querySelector(".thinking__head").click();
        return {
          visible, waiting, folded, expanded,
          first: preview.textContent.trim(),
          second: lastCot.textContent.trim(),
          latest: lastCot.checkVisibility() === false && lastTool.dataset.tool === "grep"
            && !body.querySelector(".thinking__reasoning, .tool"),
          picker: !!document.getElementById("process-view"),
        };
      })()`,
    );
    assert.deepEqual(latest, {
      visible: true, waiting: true, folded: true, expanded: true,
      first: "接着读取。", second: "思考二", latest: true, picker: false,
    });

    const reconnect = await evaluate(page.cdp, `(() => {
      const initial = source;
      lastFrameAt = Date.now() - 31000;
      source.dispatchEvent(new MessageEvent("heartbeat", { data: "{}", lastEventId: "41" }));
      checkStream();
      const alive = source === initial;
      lastFrameAt = Date.now() - 31000;
      checkStream();
      const resumed = source !== initial && new URL(source.url).searchParams.get("since") === "41";
      source.dispatchEvent(new MessageEvent("agent_start", { data: "{}", lastEventId: "42" }));
      source.dispatchEvent(new MessageEvent("message_update", {
        data: JSON.stringify({delta:"重连后的回答"}), lastEventId: "43"
      }));
      source.dispatchEvent(new MessageEvent("agent_end", { data: "{}", lastEventId: "44" }));
      return { alive, resumed, rendered: chatEl.textContent.includes("重连后的回答") };
    })()`);
    assert.deepEqual(reconnect, { alive: true, resumed: true, rendered: true });

    const sticky = await evaluate(page.cdp, `(() => {
      resetChat();
      renderHistory(Array.from({ length: 80 }, (_, i) => ({role:"assistant", text:"步骤 " + i})));
      const group = chatEl.querySelector(".thinking__head");
      group.click();
      const earlier = chatEl.querySelector(".thinking__earlier");
      if (earlier && !earlier.hidden) earlier.click();
      threadScroll.scrollTop = 950;
      const top = threadScroll.getBoundingClientRect().top;
      const head = chatEl.querySelector(".msg__head").getBoundingClientRect();
      const toggle = group.getBoundingClientRect();
      const hit = document.elementFromPoint(toggle.left + 10, toggle.top + 10);
      const pinned = Math.abs(head.top - top) < 1 && toggle.top >= head.top - 1 && toggle.bottom <= head.bottom + 1;
      group.click();
      return { pinned, clickable: group.contains(hit), collapsed: chatEl.querySelector(".thinking__wrap").hidden };
    })()`);
    assert.deepEqual(sticky, { pinned: true, clickable: true, collapsed: true });

    const header = await evaluate(page.cdp, `(() => {
      resetChat();
      renderHistory([
        { role: "user", text: "问题", timestamp: 10 },
        {
          role: "assistant",
          thinking: "思考一",
          tool_calls: [{ id: "read-1", name: "read", arguments: { path: "a.txt" } }],
          timestamp: 20,
        },
        { role: "tool", tool_call_id: "read-1", name: "read", text: "FILE", duration_ms: 12, timestamp: 40 },
        { role: "assistant", text: "阶段说明", timestamp: 50 },
        {
          role: "assistant",
          thinking: "思考二",
          tool_calls: [{ id: "grep-1", name: "grep", arguments: { pattern: "p" } }],
          timestamp: 60,
        },
        { role: "tool", tool_call_id: "grep-1", name: "grep", text: "hit", duration_ms: 20, timestamp: 80 },
        { role: "assistant", text: "最终回答", timestamp: 120 },
      ]);
      const turn = chatEl.querySelector(".turn");
      const head = turn.querySelector(".msg__head");
      const toggle = head.querySelector(".thinking__head");
      const brand = head.querySelector(".msg__avatar");
      const stats = [...toggle.querySelectorAll(".thinking__stat")].map((node) => node.textContent.trim());
      const headBox = head.getBoundingClientRect();
      const brandBox = brand.getBoundingClientRect();
      const toggleBox = toggle.getBoundingClientRect();
      return {
        inside: head.contains(toggle),
        thinkingHasHead: !!turn.querySelector(".thinking > .thinking__head"),
        right: toggleBox.left >= brandBox.right - 1,
        aligned: Math.abs((toggleBox.top + toggleBox.bottom) / 2 - (headBox.top + headBox.bottom) / 2) < 4,
        stats,
        order: stats.join(" "),
        streaming: turn.dataset.streaming,
        animation: getComputedStyle(head, "::after").animationName,
      };
    })()`);
    assert.equal(header.inside, true);
    assert.equal(header.thinkingHasHead, false);
    assert.equal(header.right, true);
    assert.equal(header.aligned, true);
    assert.equal(header.stats.length, 3);
    assert.match(header.stats[0], /步$/);
    assert.match(header.stats[1], /工具$/);
    assert.match(header.stats[2], /秒|毫秒$/);
    assert.equal(header.streaming, "false");
    assert.equal(header.animation === "none" || header.animation === "", true);

    const actions = await evaluate(page.cdp, `(async () => {
      resetChat();
      viewPath = "/sessions/test.jsonl";
      const sent = [];
      const oldPost = postJson;
      const oldCopy = copyText;
      postJson = async (url, payload) => {
        if (url !== "/api/sessions/fork") return oldPost(url, payload);
        sent.push([url, payload]);
        throw new Error("模拟失败");
      };
      copyText = async text => { sent.push(text); return true; };
      const text = "**正文**";
      const clickBoth = async () => {
        const buttons = chatEl.querySelectorAll(".turn .message-actions button");
        buttons.forEach(button => button.click());
        await Promise.resolve();
      };
      try {
        renderHistory([
          { role:"assistant", entry_id:"step-1", text:"阶段说明" },
          { role:"assistant", entry_id:"step-2", text:"读取文件", tool_calls:[{id:"t", name:"read"}] },
          { role:"tool", tool_call_id:"t", name:"read", text:"ok" },
          { role:"assistant", entry_id:"reply-1", text, thinking:"不复制思考" },
        ]);
        await clickBoth();
        resetChat();
        const send = (name, data) => source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
        send("agent_start", {});
        send("message_start", {role:"assistant"});
        send("message_update", {delta:"读取文件"});
        send("message_end", {role:"assistant", entry_id:"step-3", message:{
          stop_reason:"toolUse", content:[{type:"text", text:"读取文件"}, {type:"toolCall", id:"r", name:"read"}],
        }});
        send("tool_start", {id:"r", name:"read", args:{path:"a.txt"}});
        await clickBoth();
        send("tool_end", {id:"r", name:"read", status:"ok", text:"ok"});
        send("message_start", {role:"assistant"});
        send("message_update", {delta:text});
        send("message_end", {role:"assistant", entry_id:"reply-2", message:{content:[{type:"text", text}]}});
        send("agent_end", {});
        await clickBoth();
        return sent;
      } finally { postJson = oldPost; copyText = oldCopy; }
    })()`);
    assert.deepEqual(actions, [
      "**正文**", ["/api/sessions/fork", {path:"/sessions/test.jsonl", entry_id:"reply-1"}],
      "**正文**", ["/api/sessions/fork", {path:"/sessions/test.jsonl", entry_id:"reply-2"}],
    ]);

    const jobs = await evaluate(page.cdp, `(() => {
      resetChat();
      appendTool({id:"bg", name:"job_output", args:{wait:true, job_id:"abc123"}});
      const entry = chatEl.querySelector(".tool");
      const name = () => entry.querySelector(".tool__name").textContent;
      const running = name();
      finishTool({id:"bg", name:"job_output", status:"ok", text:"完成"});
      return [running, name(), entry.querySelector(".tool__summary").textContent];
    })()`);
    assert.deepEqual(jobs, ["后台任务", "后台任务", "abc123 · 等待输出"]);

    const resumed = await evaluate(page.cdp, `(() => {
      resetChat();
      renderHistory([
        { role: "assistant", thinking: "开头", tool_calls: [{id:"t",name:"read"}] },
        { role: "tool", tool_call_id: "t", name: "read", text: "file" },
        { role: "assistant", thinking: "最后", tool_calls: [{id:"g",name:"grep"}, {id:"r",name:"read"}] },
      ], chatEl, true);
      const live = chatEl.querySelector(".msg__live");
      const visible = live.dataset.active === "true" && live.textContent.includes("搜索")
        && !chatEl.querySelector(".turn__body .tool").checkVisibility();
      finishTool({id: "g", status: "ok", text: "result"});
      const ended = chatEl.querySelector(".turn__body .tool").dataset.status;
      finishTool({id: "r", status: "ok", text: "file"});
      const measure = group => [...group.querySelectorAll(".thinking__reasoning summary, .tool__head")].map(row => {
        const {top, height} = row.getBoundingClientRect();
        return {center: top + height / 2, height};
      });
      chatEl.querySelector(".thinking__head").click();
      const streaming = measure(chatEl.querySelector(".turn__body"));
      appendDelta({thinking:"新思考"});
      finishTurn();
      const archived = measure(chatEl.querySelector('[data-tool="grep"]').closest(".process-group"));
      const last = [...chatEl.querySelectorAll(".thinking .thinking__reasoning summary")].at(-1).textContent;
      chatEl.querySelector(".thinking__head").click();
      return { streaming, archived, visible, ended,
        steps: [...chatEl.querySelectorAll(".thinking .tool")].map(el => el.dataset.tool),
        last,
        bodyCot: Boolean(chatEl.querySelector(".turn__body .thinking__reasoning, .turn__body .tool")),
      };
    })()`);
    const { streaming, archived, ...state } = resumed;
    assert.deepEqual(state, {visible: true, ended: "ok", steps: ["read", "grep", "read"], last: "新思考", bodyCot: false});
    const distances = [streaming, archived].flatMap(rows => {
      assert.equal(rows.length, 3);
      assert.ok(rows.every(row => row.height >= 24), JSON.stringify(rows));
      return [rows[1].center - rows[0].center, rows[2].center - rows[1].center];
    });
    assert.ok(distances.every(d => d > 0 && d < 34), `center distances: ${distances}`);
    assert.ok(Math.max(...distances) - Math.min(...distances) < 1, `center distances: ${distances}`);

    const narrow = await evaluate(page.cdp, `(() => {
      localStorage.removeItem("tao.thinking");
      resetChat();
      const raw = "第一段。\\n" + "长文本".repeat(100);
      renderHistory([{ role: "assistant", thinking: raw, text: "结论" }]);
      const turn = chatEl.querySelector(".turn");
      const body = turn.querySelector(".turn__body");
      const answerOnly = !body.querySelector(".thinking__reasoning") && body.textContent.includes("结论");
      turn.querySelector(".thinking__head").click();
      const fold = turn.querySelector(".thinking");
      fold.style.width = "240px";
      const line = fold.querySelector(".thinking__line");
      const clipped = answerOnly && line.checkVisibility() && line.scrollWidth > line.clientWidth
        && line.offsetHeight <= Math.ceil(parseFloat(getComputedStyle(line).lineHeight))
        && fold.scrollWidth <= fold.clientWidth + 1;
      fold.querySelector("summary").click();
      const full = fold.querySelector(".thinking__body");
      const expanded = full.checkVisibility() && full.textContent === raw;
      turn.querySelector(".thinking__head").click();
      localStorage.removeItem("tao.thinking");
      return { clipped, expanded };
    })()`);
    assert.deepEqual(narrow, { clipped: true, expanded: true });

    const sameMessage = await evaluate(
      page.cdp,
      `(() => {
        localStorage.removeItem("tao.thinking");
        resetChat();
        renderHistory([
          { role: "user", text: "问" },
          {
            role: "assistant",
            thinking: "先检查",
            text: "检查第一份",
            tool_calls: [{ id: "t", name: "read", arguments: { path: "a.txt" } }],
          },
          { role: "tool", tool_call_id: "t", name: "read", text: "文件", duration_ms: 320 },
          { role: "assistant", text: "实际回答" },
        ]);
        return ${READ_TURN};
      })()`,
    );
    assert.deepEqual(sameMessage.groups, [["cot:先检查", "text:检查第一份", "tool:read"]]);
    assert.deepEqual(sameMessage.answer, ["实际回答"]);
    assert.equal(sameMessage.open, "false");
    assert.equal(sameMessage.answerInsideFold, false);

    const stages = await evaluate(
      page.cdp,
      `(() => {
        resetChat();
        renderHistory([
          { role: "assistant", text: "第一阶段" },
          { role: "assistant", text: "第二阶段" },
          { role: "assistant", text: "最终回答" },
        ]);
        const turn = document.querySelector("#chat .turn");
        const thinking = turn.querySelector(".thinking");
        return {
          open: thinking.dataset.open,
          wrapHidden: thinking.querySelector(".thinking__wrap").hidden,
          folded: [...thinking.querySelectorAll(".text")].map((node) => node.textContent.trim()),
          answer: [...turn.querySelectorAll(".turn__body > .text")].map((node) => node.textContent.trim()),
        };
      })()`,
    );
    assert.deepEqual(stages.folded, ["第一阶段", "第二阶段"]);
    assert.deepEqual(stages.answer, ["最终回答"]);
    assert.equal(stages.open, "false");
    assert.equal(stages.wrapHidden, true);

    const foldedFinal = await evaluate(
      page.cdp,
      `(() => {
        localStorage.removeItem("tao.thinking");
        resetChat();
        renderHistory([
          { role: "user", text: "问" },
          { role: "assistant", thinking: "先想一步", text: "单步结论" },
        ]);
        const single = chatEl.querySelector(".turn");
        const singleCollapsed = {
          bodyCot: Boolean(single.querySelector(".turn__body > .thinking__reasoning")),
          answer: [...single.querySelectorAll(".turn__body > .text")].map((node) => node.textContent.trim()),
          steps: single.querySelector(".thinking__label").textContent.trim(),
        };
        single.querySelector(".thinking__head").click();
        const singleExpanded = {
          cot: single.querySelector(".thinking .thinking__body").textContent,
          inFold: Boolean(single.querySelector(".thinking .thinking__reasoning")),
        };

        resetChat();
        const rows = [{ role: "user", text: "开始" }];
        for (let i = 1; i <= 5; i += 1) {
          rows.push({
            role: "assistant",
            thinking: "思考 " + i,
            tool_calls: [{ id: "t" + i, name: "read", arguments: { path: i + ".txt" } }],
          });
          rows.push({ role: "tool", tool_call_id: "t" + i, name: "read", text: "ok" });
        }
        rows.push({ role: "assistant", thinking: "最后思考", text: "最终回答" });
        renderHistory(rows);
        const turn = chatEl.querySelector(".turn");
        const collapsed = {
          bodyCot: Boolean(turn.querySelector(".turn__body > .thinking__reasoning, .turn__body > .tool")),
          answer: [...turn.querySelectorAll(".turn__body > .text")].map((node) => node.textContent.trim()),
          steps: turn.querySelector(".thinking__label").textContent.trim(),
        };
        turn.querySelector(".thinking__head").click();
        const groups = [...turn.querySelectorAll(".thinking__steps .process-group")];
        const visible = groups.filter((group) => !group.hidden).map((group) => group.querySelector(".process-group__step").textContent);
        const last = groups.at(-1);
        return {
          singleCollapsed,
          singleExpanded,
          collapsed,
          visible,
          toggle: turn.querySelector(".thinking__earlier")?.textContent || "",
          lastCot: last.querySelector(".thinking__body").textContent,
          lastInFold: Boolean(last.querySelector(".thinking__reasoning")),
        };
      })()`,
    );
    assert.deepEqual(foldedFinal.singleCollapsed, {
      bodyCot: false,
      answer: ["单步结论"],
      steps: "1 步",
    });
    assert.equal(foldedFinal.singleExpanded.cot, "先想一步");
    assert.equal(foldedFinal.singleExpanded.inFold, true);
    assert.deepEqual(foldedFinal.collapsed, {
      bodyCot: false,
      answer: ["最终回答"],
      steps: "6 步",
    });
    assert.deepEqual(foldedFinal.visible, ["Step 4", "Step 5", "Step 6"]);
    assert.equal(foldedFinal.toggle, "展开更早的 3 步");
    assert.equal(foldedFinal.lastCot, "最后思考");
    assert.equal(foldedFinal.lastInFold, true);
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});
