"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const { slashTypedName, slashMatches, slashInsert } = require("../../src/app/static/slash-menu.js");

const entries = [
  { name: "/help", kind: "builtin", description: "显示帮助" },
  { name: "/plan", kind: "builtin", description: "只规划" },
  { name: "ping", kind: "extension", description: "回一声" },
  { name: "/demo", kind: "skill", description: "演示技能" },
  { name: "/skill:help", kind: "skill", description: "与命令重名" },
];

test("typing /de matches the skill by its own name", () => {
  const names = slashMatches(entries, "/de").map((entry) => slashTypedName(entry));
  assert.deepEqual(names, ["/demo"]);
});

test("a skill row shows /name and is not keyed as /skill:name", () => {
  const skill = entries.find((entry) => entry.name === "/demo");
  assert.equal(slashTypedName(skill), "/demo");
  assert.equal(slashMatches(entries, "/skill:de").length, 0);
  assert.equal(slashMatches(entries, "/demo").length, 1);
});

test("selecting a skill inserts /name with a trailing space", () => {
  const skill = entries.find((entry) => entry.name === "/demo");
  assert.equal(slashInsert(skill), "/demo ");
});

test("commands keep their own insert text when a skill shares a prefix", () => {
  assert.equal(slashInsert(entries[0]), "/help");
  assert.equal(slashInsert(entries[1]), "/plan ");
  assert.equal(slashInsert(entries[2]), "/cmd ping ");
  const names = slashMatches(entries, "/h").map((entry) => slashTypedName(entry));
  assert.deepEqual(names, ["/help"]);
});

test("a skill renamed to /skill:name still inserts that text", () => {
  const skill = entries.find((entry) => entry.name === "/skill:help");
  assert.equal(slashTypedName(skill), "/skill:help");
  assert.deepEqual(
    slashMatches(entries, "/skill:h").map((entry) => entry.name),
    ["/skill:help"],
  );
  assert.equal(slashInsert(skill), "/skill:help ");
});
