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

test("session shimmer follows each running row independently and respects reduced motion", async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({ url: listen(server), readyExpression: "typeof source !== 'undefined' && source !== null" });
    const motion = value => page.cdp.send("Emulation.setEmulatedMedia", {
      features: [{ name: "prefers-reduced-motion", value }],
    });
    const rows = (current, running) => evaluate(page.cdp, `(() => {
      const sessions = ["a", "b", "c"].map(path => ({path, title: path, running: ${JSON.stringify(running)}.includes(path)}));
      applySessions({current: ${JSON.stringify(current)}, sessions});
      return [...sessionList.querySelectorAll('.conv')].map(row => {
        const flow = getComputedStyle(row, '::after');
        return [row.ariaCurrent, flow.animationName !== 'none', row.querySelector('.conv__meta').textContent === '运行中'];
      });
    })()`);
    await motion("no-preference");
    assert.deepEqual(await rows("a", "ab"), [["true", true, true], [null, true, true], [null, false, false]]);
    assert.deepEqual(await rows("c", "a"), [[null, true, true], [null, false, false], ["true", false, false]]);
    await motion("reduce");
    assert.deepEqual((await rows("c", "a"))[0], [null, false, true]);
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
});

test("message head drops the spotlight and keeps a running flow shimmer", () => {
  const css = fs.readFileSync(path.join(ROOT, "style.css"), "utf8");
  const app = fs.readFileSync(path.join(ROOT, "app.js"), "utf8");
  assert.equal(css.includes("--spot-"), false);
  assert.equal(css.includes("spot-core"), false);
  assert.equal(app.includes("bindHeadSpotlight"), false);
  assert.equal(app.includes("--spot-x"), false);
  assert.match(css, /@keyframes\s+head-flow/);
  assert.match(css, /\.msg--agent\[data-streaming="true"\]\s+\.msg__head::after/);
  assert.match(css, /\.msg__head::before/);
  assert.match(css, /prefers-reduced-motion:\s*reduce/);
  assert.match(css, /head-flow/);
  assert.match(css, /\.thinking\[data-open="true"\]\s+\.thinking__wrap::before/);
  assert.match(css, /\.process-group__step::before/);
});

test("thinking head sits in the message head and shimmers only while running", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof renderHistory === 'function' && typeof source !== 'undefined' && source !== null",
    });

    const live = await evaluate(page.cdp, `(() => {
      resetChat();
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      send("agent_start", {});
      send("message_start", { role: "assistant" });
      send("message_update", { thinking: "先查文件" });
      send("message_end", { role: "assistant", message: { stop_reason: "toolUse" } });
      send("tool_start", { id: "read-1", name: "read", args: { path: "a.txt" } });
      send("tool_end", { id: "read-1", name: "read", status: "ok", text: "FILE", duration_ms: 12 });
      send("message_start", { role: "assistant" });
      send("message_update", { thinking: "再搜一次" });
      const turn = chatEl.querySelector(".turn");
      const head = turn.querySelector(".msg__head");
      const toggle = head.querySelector(".thinking__head");
      const stats = [...toggle.querySelectorAll(".thinking__stat")].map((node) => node.hidden ? "" : node.textContent.trim()).filter(Boolean);
      const after = getComputedStyle(head, "::after");
      const rail = getComputedStyle(head, "::before");
      const preview = turn.querySelector(".turn__body > .thinking__reasoning, .turn__body > .tool");
      const liveSlot = head.querySelector(".msg__live");
      const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
      return {
        streaming: turn.dataset.streaming,
        inside: head.contains(toggle),
        stats,
        animation: after.animationName,
        duration: after.animationDuration,
        iteration: after.animationIterationCount,
        railHeight: after.height,
        hairline: rail.height,
        border: getComputedStyle(head).borderTopWidth,
        radius: getComputedStyle(head).borderRadius,
        previewHidden: preview ? !preview.checkVisibility() : true,
        liveActive: liveSlot?.dataset.active,
        liveText: liveSlot?.textContent.trim() || "",
        liveBetween: liveSlot
          ? liveSlot.getBoundingClientRect().left >= head.querySelector(".msg__brand").getBoundingClientRect().right - 1
            && liveSlot.getBoundingClientRect().right <= toggle.getBoundingClientRect().left + 1
          : false,
        reduced,
        thinkingHidden: turn.querySelector(".thinking").hidden,
      };
    })()`);

    assert.equal(live.streaming, "true");
    assert.equal(live.inside, true);
    assert.equal(live.thinkingHidden, false);
    assert.equal(live.stats[0].endsWith("步"), true);
    if (live.stats[1]) assert.equal(live.stats[1].endsWith("工具"), true);
    assert.equal(live.border, "0px");
    assert.equal(live.radius, "0px");
    assert.equal(live.hairline, "1px");
    assert.equal(live.previewHidden, true);
    assert.equal(live.liveActive, "true");
    assert.equal(live.liveText, "再搜一次");
    assert.equal(live.liveBetween, true);
    if (live.reduced) {
      assert.equal(live.animation === "none" || live.duration === "0s" || live.duration === "0.001ms", true);
    } else {
      assert.equal(live.animation, "head-flow");
      assert.equal(live.iteration, "infinite");
      assert.equal(live.railHeight, "2px");
    }

    const done = await evaluate(page.cdp, `(() => {
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      send("message_end", { role: "assistant", message: { stop_reason: "endTurn" } });
      send("agent_end", {});
      const turn = chatEl.querySelector(".turn");
      const head = turn.querySelector(".msg__head");
      const toggle = head.querySelector(".thinking__head");
      const stats = [...toggle.querySelectorAll(".thinking__stat")].map((node) => node.hidden ? "" : node.textContent.trim()).filter(Boolean);
      const after = getComputedStyle(head, "::after");
      toggle.click();
      const opened = turn.querySelector(".thinking").dataset.open;
      toggle.click();
      return {
        streaming: turn.dataset.streaming,
        stats,
        animation: after.animationName,
        opened,
        closed: turn.querySelector(".thinking").dataset.open,
        wrapHidden: turn.querySelector(".thinking__wrap").hidden,
      };
    })()`);

    assert.equal(done.streaming, "false");
    assert.equal(done.stats.length, 3);
    assert.match(done.stats[0], /步$/);
    assert.match(done.stats[1], /工具$/);
    assert.match(done.stats[2], /秒|毫秒$/);
    assert.equal(done.animation === "none" || done.animation === "", true);
    assert.equal(done.opened, "true");
    assert.equal(done.closed, "false");
    assert.equal(done.wrapHidden, true);

    const history = await evaluate(page.cdp, `(() => {
      resetChat();
      renderHistory([
        { role: "user", text: "问题", timestamp: 10 },
        {
          role: "assistant",
          thinking: "先检查",
          tool_calls: [{ id: "t", name: "read", arguments: { path: "a.txt" } }],
          timestamp: 20,
        },
        { role: "tool", tool_call_id: "t", name: "read", text: "文件", duration_ms: 320, timestamp: 40 },
        { role: "assistant", text: "实际回答", timestamp: 80 },
      ]);
      const turn = chatEl.querySelector(".turn");
      const head = turn.querySelector(".msg__head");
      const toggle = head.querySelector(".thinking__head");
      const stats = [...toggle.querySelectorAll(".thinking__stat")].map((node) => node.hidden ? "" : node.textContent.trim()).filter(Boolean);
      const brand = head.querySelector(".msg__avatar").getBoundingClientRect();
      const toggleBox = toggle.getBoundingClientRect();
      return {
        inside: !!toggle && head.contains(toggle),
        right: toggleBox.left >= brand.right - 1,
        stats,
        animation: getComputedStyle(head, "::after").animationName,
        hidden: toggle.hidden,
        border: getComputedStyle(head).borderTopWidth,
        hairline: getComputedStyle(head, "::before").height,
      };
    })()`);

    assert.equal(history.inside, true);
    assert.equal(history.right, true);
    assert.equal(history.hidden, false);
    assert.equal(history.stats.length, 3);
    assert.match(history.stats[0], /步$/);
    assert.match(history.stats[1], /工具$/);
    assert.match(history.stats[2], /秒|毫秒$/);
    assert.equal(history.animation === "none" || history.animation === "", true);
    assert.equal(history.border, "0px");
    assert.equal(history.hairline, "1px");

    const seam = await evaluate(page.cdp, `(() => {
      const turn = chatEl.querySelector(".turn");
      const thinking = turn.querySelector(".thinking");
      const collapsed = {
        open: thinking.dataset.open,
        border: getComputedStyle(thinking).borderBottomWidth,
        height: thinking.getBoundingClientRect().height,
      };
      turn.querySelector(".thinking__head").click();
      const expanded = {
        open: thinking.dataset.open,
        border: getComputedStyle(thinking).borderBottomWidth,
        height: thinking.getBoundingClientRect().height,
        guide: getComputedStyle(thinking.querySelector(".thinking__wrap"), "::before").width,
        cotBorder: getComputedStyle(thinking.querySelector(".thinking__body")).borderLeftWidth,
        dots: thinking.querySelectorAll(".process-group__step").length,
      };
      turn.querySelector(".thinking__head").click();
      return { collapsed, expanded };
    })()`);
    assert.equal(seam.collapsed.open, "false");
    assert.equal(seam.collapsed.border, "0px");
    assert.equal(seam.collapsed.height, 0);
    assert.equal(seam.expanded.open, "true");
    assert.equal(seam.expanded.border, "0px");
    assert.equal(seam.expanded.height > 0, true);
    assert.equal(seam.expanded.guide, "1px");
    assert.equal(seam.expanded.cotBorder, "0px");
    assert.equal(seam.expanded.dots > 0, true);

    const narrow = await evaluate(page.cdp, `(() => {
      const turn = chatEl.querySelector(".turn");
      const head = turn.querySelector(".msg__head");
      head.style.width = "240px";
      const brand = head.querySelector(".msg__avatar").getBoundingClientRect();
      const toggle = head.querySelector(".thinking__head").getBoundingClientRect();
      const overlap = !(toggle.left >= brand.right - 1 || toggle.top >= brand.bottom - 1);
      return {
        overflow: head.scrollWidth > head.clientWidth + 1,
        overlap,
        height: head.getBoundingClientRect().height,
      };
    })()`);
    assert.equal(narrow.overflow, false);
    assert.equal(narrow.overlap, false);
    assert.equal(narrow.height < 48, true);
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});

test("clicking the message head toggles thinking once", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof renderHistory === 'function' && typeof source !== 'undefined' && source !== null",
    });

    const result = await evaluate(page.cdp, `(() => {
      localStorage.removeItem("tao.thinking");
      resetChat();
      renderHistory([
        { role: "user", text: "问" },
        { role: "assistant", thinking: "先检查目录", text: "结论" },
      ]);
      const turn = chatEl.querySelector(".turn");
      const head = turn.querySelector(".msg__head");
      const thinking = turn.querySelector(".thinking");
      const read = () => ({
        open: thinking.dataset.open,
        wrapHidden: thinking.querySelector(".thinking__wrap").hidden,
        cursor: getComputedStyle(head).cursor,
        expandable: head.classList.contains("is-expandable"),
      });
      const initial = read();
      head.querySelector(".msg__brand").click();
      const afterBrand = read();
      head.querySelector(".msg__live").click();
      const afterLive = read();
      head.querySelector(".thinking__head").click();
      const afterToggle = read();
      head.querySelector(".thinking__head").click();
      const afterToggleAgain = read();

      resetChat();
      renderHistory([{ role: "assistant", text: "只有回答" }]);
      const plain = chatEl.querySelector(".turn");
      const plainHead = plain.querySelector(".msg__head");
      plainHead.click();
      return {
        initial,
        afterBrand,
        afterLive,
        afterToggle,
        afterToggleAgain,
        plain: {
          hidden: plain.querySelector(".thinking").hidden,
          open: plain.querySelector(".thinking").dataset.open,
          cursor: getComputedStyle(plainHead).cursor,
          expandable: plainHead.classList.contains("is-expandable"),
        },
      };
    })()`);

    assert.deepEqual(result.initial, { open: "false", wrapHidden: true, cursor: "pointer", expandable: true });
    assert.deepEqual(result.afterBrand, { open: "true", wrapHidden: false, cursor: "pointer", expandable: true });
    assert.deepEqual(result.afterLive, { open: "false", wrapHidden: true, cursor: "pointer", expandable: true });
    assert.deepEqual(result.afterToggle, { open: "true", wrapHidden: false, cursor: "pointer", expandable: true });
    assert.deepEqual(result.afterToggleAgain, { open: "false", wrapHidden: true, cursor: "pointer", expandable: true });
    assert.equal(result.plain.hidden, true);
    assert.equal(result.plain.open, "false");
    assert.equal(result.plain.cursor, "default");
    assert.equal(result.plain.expandable, false);
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});
