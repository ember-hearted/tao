"use strict";

// 斜杠菜单的匹配与落字. 技能行的 name 已是 `/<技能名>`
// （与命令重名时是 `/skill:<技能名>`）. 过滤用完整名字的前缀:
// 输入 `/de` 命中 `/demo`. 选中技能落下 `/name `, 末尾空格留给请求.

function slashTypedName(entry) {
  if (entry.kind === "extension") return "/cmd " + entry.name;
  return entry.name;
}

function slashMatches(entries, token) {
  return entries.filter((entry) => slashTypedName(entry).startsWith(token));
}

function slashInsert(entry) {
  const command = slashTypedName(entry);
  if (entry.kind === "skill" || entry.kind === "extension" || command === "/plan") {
    return command + " ";
  }
  return command;
}

if (typeof module !== "undefined") {
  module.exports = { slashTypedName, slashMatches, slashInsert };
}
