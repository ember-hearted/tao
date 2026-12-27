"use strict";

function slashTypedName(entry) {
  return entry.kind === "extension" ? "/cmd " + entry.name : entry.name;
}

// 只补全光标左侧的片段。允许紧接中文，跳过网址、路径、分数和单词内部的斜杠。
function slashTarget(value, start, end, manual = false) {
  const before = value.slice(0, start);
  const match = start === end && /\/(?:cmd [^\s/]*|[^\s/]*)$/.exec(before);
  if (match) {
    const i = match.index;
    if (!i || /[\s\u3400-\u9fff，。！？；：（、([{]/u.test(before[i - 1])) {
      return { start: i, end, token: match[0], inline: Boolean(before.slice(0, i).trim()) };
    }
  }
  if (!manual) return null;
  return { start, end, token: "/", inline: Boolean(before.trim()) };
}

function fileTarget(value, start, end) {
  const i = start - 5;
  if (start !== end || i < 0 || value.slice(i, start) !== "@file") return null;
  if (i && !/[\s\u3400-\u9fff，。！？；：（、([{]/u.test(value[i - 1])) return null;
  if (/[\w./@\\-]/.test(value[end] || "")) return null;
  return { start: i, end, token: "@file" };
}

function slashMatches(entries, token, inline = false) {
  const explicit = token.startsWith("/skill:");
  const query = token.slice(explicit ? 7 : 1).toLowerCase();
  const exact = [], prefix = [], fuzzy = [];
  for (const entry of entries) {
    const skill = entry.kind === "skill";
    if (!skill && (inline || explicit)) continue;
    const name = skill && explicit ? entry.name.replace(/^\/(?:skill:)?/, "") : slashTypedName(entry).slice(1);
    if (name === query) exact.push(entry);
    else if (name.startsWith(query)) prefix.push(entry);
    else if (skill && !entry.name.startsWith("/skill:")) {
      // 只按名称模糊匹配，完整名称和前缀优先。
      let i = 0;
      for (const ch of name) if (ch === query[i]) i++;
      if (i === query.length) fuzzy.push(entry);
    }
  }
  return [...exact, ...prefix, ...fuzzy];
}

function slashInsert(entry) {
  const command = slashTypedName(entry);
  if (entry.kind === "skill" || entry.kind === "extension" || command === "/plan") {
    return command + " ";
  }
  return command;
}

if (typeof module !== "undefined") {
  module.exports = { slashTypedName, slashTarget, slashMatches, slashInsert, fileTarget };
}
