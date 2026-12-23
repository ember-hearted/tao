"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { createStatsPopover, contextLabel, compactTokens, cachePercent } = require("../../src/app/static/stats-popover.js");

const root = path.join(__dirname, "..", "..", "src", "app", "static");
const html = fs.readFileSync(path.join(root, "index.html"), "utf8");
const app = fs.readFileSync(path.join(root, "app.js"), "utf8");
const css = fs.readFileSync(path.join(root, "style.css"), "utf8");

test("clicking the trigger toggles and switches the open panel", () => {
  const pop = createStatsPopover();
  assert.equal(pop.toggle("performance"), "performance");
  assert.equal(pop.isOpen("performance"), true);
  assert.equal(pop.toggle("performance"), null);
  assert.equal(pop.openId, null);
  pop.toggle("usage");
  assert.equal(pop.toggle("performance"), "performance");
  assert.equal(pop.isOpen("usage"), false);
});

test("pointerdown outside closes, inside the panel or on a trigger does not", () => {
  const pop = createStatsPopover();
  pop.toggle("usage");
  assert.equal(pop.pointerDown({ inPopover: true, onTrigger: false }), "usage");
  assert.equal(pop.pointerDown({ inPopover: false, onTrigger: true }), "usage");
  assert.equal(pop.pointerDown({ inPopover: false, onTrigger: false }), null);
  assert.equal(pop.openId, null);
  assert.equal(pop.pointerDown({ inPopover: false, onTrigger: false }), null);
});

test("escape closes and other keys do not", () => {
  const pop = createStatsPopover();
  pop.toggle("usage");
  assert.equal(pop.escape("Enter"), null);
  assert.equal(pop.openId, "usage");
  assert.equal(pop.escape("Escape"), "usage");
  assert.equal(pop.openId, null);
  assert.equal(pop.escape("Escape"), null);
});

test("the popover state has no modal backdrop", () => {
  const pop = createStatsPopover();
  pop.toggle("usage");
  assert.equal("modal" in pop, false);
  assert.equal("backdrop" in pop, false);
});

test("the page anchors the usage panel above the trigger and does not open a dialog", () => {
  assert.match(html, /<div id="stats-popover"/);
  assert.match(html, /aria-haspopup="dialog"/);
  assert.match(html, /aria-expanded="false"/);
  assert.doesNotMatch(html, /id="stats-dialog"/);
  assert.doesNotMatch(html, /stats-backdrop/);
  assert.match(app, /statsState\.toggle\(/);
  assert.match(app, /statsState\.pointerDown\(/);
  assert.match(app, /statsState\.escape\(/);
  assert.doesNotMatch(app, /stats-dialog/);
  assert.match(css, /bottom:\s*calc\(100% \+ 8px\)/);
  assert.match(css, /z-index:\s*100/);
  assert.match(css, /border-radius:\s*12px/);
  assert.doesNotMatch(css, /stats-popover::backdrop/);
  assert.doesNotMatch(css, /stats-backdrop/);
});

test("context shows the latest prompt against the window, even in compact mode", () => {
  const stats = { context_tokens: 32000, context_window: 128000, total: 500000 };
  assert.equal(contextLabel(stats, true), "上下文 32K/128K · 25.0%");
  assert.equal(contextLabel(stats, false), "上下文 25.0%");
  assert.equal(contextLabel({ context_tokens: 321 }, true), "上下文 321");
  assert.equal(contextLabel({ context_window: 128000 }, false), "");
});

test("turn-end context reading stays on the conversation prompt, not 0%", () => {
  const afterTurn = { context_tokens: 8000, context_window: 1_000_000 };
  assert.equal(contextLabel(afterTurn, false), "上下文 0.8%");
  assert.notEqual(contextLabel(afterTurn, false), "上下文 0.0%");
  assert.match(app, /onEvent\("agent_end"/);
  assert.match(app, /renderStats\(raw\.stats\)/);
});

test("usage abbreviates counts but only full cache hits read 100%", () => {
  assert.equal(compactTokens(517), "517");
  assert.equal(compactTokens(12200), "12.2K");
  assert.equal(compactTokens(517123), "517K");
  assert.equal(compactTokens(1200000), "1.2M");
  assert.equal(cachePercent(0, 0), "");
  assert.equal(cachePercent(70, 100), "70%");
  assert.equal(cachePercent(9999, 10000), "99.99%");
  assert.equal(cachePercent(10, 10), "100%");
});
