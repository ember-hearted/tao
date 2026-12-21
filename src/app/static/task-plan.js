"use strict";

// A parent divides its own share between children. Dependencies only gate execution.
function buildTaskPlan(tasks) {
  const items = tasks.map((task, index) => ({
    ...task,
    index: index + 1,
    weight: task.weight ?? 1,
    priority: task.priority ?? 2,
    children: [],
    dependencies: [],
  }));
  const byId = new Map(items.map(item => [item.id, item]));
  const roots = [];
  for (const item of items) {
    const parent = item.parent_id && byId.get(item.parent_id);
    if (parent) parent.children.push(item);
    else roots.push(item);
    for (const id of item.deps || []) {
      const dep = byId.get(id);
      item.dependencies.push({ id, subject: dep?.subject, done: dep?.status === "completed" });
    }
    if (item.status === "pending") {
      if (item.blocked_reason || item.dependencies.some(dep => !dep.done)) item.status = "blocked";
      else if (item.queued_for) item.status = "queued";
      else if (item.failure?.kind === "cancelled") item.status = "cancelled";
      else if (item.cooldown_until) item.status = "rate_limit";
      else if (item.failure) item.status = "failed";
    }
  }

  const steps = [];
  function measure(siblings) {
    let completed = 0;
    let total = 0;
    for (const item of siblings) {
      if (item.children.length) item.progress = measure(item.children);
      else {
        steps.push(item);
        item.progress = item.status === "completed" ? 1 : 0;
      }
      completed += item.progress * item.weight;
      total += item.weight;
    }
    return total ? completed / total : 0;
  }
  const progress = measure(roots);
  const ready = steps.filter(step => step.status === "pending")
    .sort((a, b) => a.priority - b.priority || a.index - b.index);
  return { roots, steps, progress, next: ready[0] };
}

if (typeof module !== "undefined") module.exports = { buildTaskPlan };
