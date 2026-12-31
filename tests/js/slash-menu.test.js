"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const { slashTypedName, slashTarget, slashMatches, slashInsert, fileTarget } = require("../../src/app/static/slash-menu.js");

test("@file targets only the exact fragment at a collapsed caret", () => {
  assert.deepEqual(fileTarget("请看@file后文", 7, 7), { start: 2, end: 7, token: "@file" });
  assert.equal(fileTarget("@file", 5, 5).start, 0);
  assert.equal(fileTarget("@file", 0, 5), null);
  for (const value of ["a@file", "@@file", "@filename", "@file.txt", "@file/path", "@file-name"]) {
    const caret = value.lastIndexOf("@file") + 5;
    assert.equal(fileTarget(value, caret, caret), null, value);
  }
});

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

test("both /name and the explicit /skill:name find the same skill", () => {
  const skill = entries.find((entry) => entry.name === "/demo");
  assert.equal(slashTypedName(skill), "/demo");
  assert.deepEqual(slashMatches(entries, "/skill:de"), [skill]);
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

test("the active fragment ends at the caret and may follow Chinese text or a newline", () => {
  const before = "第一行\n请用/de";
  assert.deepEqual(slashTarget(before + "后文", before.length, before.length),
    { start: before.length - 3, end: before.length, token: "/de", inline: true });
  assert.equal(slashTarget("继续：/skill:de", 12, 12).token, "/skill:de");
  assert.equal(slashTarget(" /cmd pi", 8, 8).token, "/cmd pi");
  assert.equal(slashTarget("/demo 要求", 8, 8), null);
  assert.equal(slashTarget("开头正文", 2, 4), null);
  assert.deepEqual(slashTarget("开头正文", 2, 4, true), { start: 2, end: 4, token: "/", inline: true });
});

test("paths, URLs, fractions and embedded words never offer a completion", () => {
  for (const value of ["https://", "https://example.org/demo", "/usr/bin", "5/8", "foo/demo", "./demo", "C:/demo"]) {
    assert.equal(slashTarget(value, value.length, value.length), null, value);
  }
});

test("inline menus contain only skills and prioritize exact matches over fuzzy names", () => {
  const extra = [{kind: "skill", name: "/deploy-model"}, {kind: "skill", name: "/demo-two"}];
  assert.deepEqual(slashMatches(entries, "/", true), entries.slice(3));
  assert.deepEqual(slashMatches([...extra, ...entries], "/demo", true).map(x => x.name),
    ["/demo", "/demo-two", "/deploy-model"]);
  assert.deepEqual(slashMatches(entries, "/dm", true), [entries[3]]);
});
