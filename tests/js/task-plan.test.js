"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { buildTaskPlan } = require("../../src/app/static/task-plan.js");

test("a nested plan only divides the share of its parent", () => {
  const { steps, roots, progress } = buildTaskPlan([
    {id: "endpoint", parent_id: "api", status: "completed", weight: 3},
    {id: "login", weight: 3},
    {id: "api", parent_id: "login", weight: 2},
    {id: "schema", parent_id: "api", status: "pending", weight: 1},
    {id: "ui", parent_id: "login", status: "pending", weight: 1},
    {id: "ship", status: "pending", weight: 1},
  ]);
  assert.equal(steps.length, 4);
  assert.equal(roots[0].progress, 0.5);
  assert.equal(progress, 0.375);
});

test("choose the highest priority pending step free of blockers or queued work", () => {
  const tasks = [
    {id: "wait", priority: 0, deps: ["a"]},
    {id: "blocked", priority: 0, blocked_reason: "缺少数据"},
    {id: "queued", priority: 0, queued_for: "lead/design"},
    {id: "a", priority: 2},
    {id: "b", priority: 1, deps: ["c"]},
    {id: "c", status: "completed"},
  ].map(row => ({status: "pending", ...row}));
  const plan = buildTaskPlan(tasks);
  assert.equal(plan.roots.length, tasks.length);
  assert.equal(plan.next.id, "b");
  assert.equal(plan.steps[1].status, "blocked");
  assert.equal(plan.steps[2].status, "queued");
  assert.equal(tasks[0].status, "pending");
  tasks[3].status = "completed";
  assert.equal(buildTaskPlan(tasks).next.id, "wait");
});

test("old task snapshots default to equal weights and registration order", () => {
  const plan = buildTaskPlan([{id: "A", status: "completed"}, {id: "B", status: "pending"}]);
  assert.equal(plan.progress, 0.5);
  assert.equal(plan.next.id, "B");
  assert.equal(buildTaskPlan([]).next, undefined);
});

test("attempts stay on one leaf and paused tasks are never suggested as ready", () => {
  const plan = buildTaskPlan([
    { id: "a", status: "pending", failure: { kind: "rate_limit" }, cooldown_until: 1000, attempts: 3 },
    { id: "b", status: "pending", failure: { kind: "cancelled" } },
    { id: "c", status: "pending", failure: { kind: "failed" } },
    { id: "d", status: "completed" },
  ]);
  assert.equal(plan.progress, 0.25);
  assert.equal(plan.next, undefined);
  assert.deepEqual(plan.steps.map(s => s.status), ["rate_limit", "cancelled", "failed", "completed"]);
});
