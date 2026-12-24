"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { activityLive } = require("../../src/app/static/activity.js");

const root = path.join(__dirname, "..", "..", "src", "app", "static");
const html = fs.readFileSync(path.join(root, "index.html"), "utf8");
const app = fs.readFileSync(path.join(root, "app.js"), "utf8");

const overview = (overrides) => ({
  running: false,
  subagents: [],
  schedule: [],
  tasks: [],
  ...overrides,
});

test("an armed schedule alone does not light the dot", () => {
  const data = overview({
    schedule: [{ id: "sch-1", status: "active", scheduled_at: "2099-01-01T00:00:00+00:00" }],
    subagents: [{ name: "lead/scout", status: "completed" }],
    tasks: [{ id: "t1", status: "pending" }],
  });
  assert.equal(activityLive(data), false);
  assert.equal(activityLive(overview({ schedule: [{ status: "paused" }] })), false);
});

test("running work lights the dot", () => {
  assert.equal(activityLive(overview({ running: true })), true);
  assert.equal(activityLive(overview({ subagents: [{ status: "running" }] })), true);
  assert.equal(activityLive(overview({ tasks: [{ status: "in_progress" }] })), true);
});

test("missing data keeps the dot off", () => {
  assert.equal(activityLive(null), false);
  assert.equal(activityLive(undefined), false);
});

test("the page loads the rule before app.js and uses it", () => {
  const rule = html.indexOf('/activity.js"');
  assert.notEqual(rule, -1);
  assert.ok(rule < html.indexOf('/app.js"'), "activity.js must load before app.js");
  assert.match(app, /activityDot\.hidden = !activityLive\(data\)/);
});
