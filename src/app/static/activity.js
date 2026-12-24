"use strict";

// 概览红点只表示正在运行的工作: 会话在跑、子代理在跑或有任务在进行. 排好的定时任务只在等待投递.
function activityLive(data) {
  if (!data) return false;
  const any = (rows, status) =>
    Array.isArray(rows) && rows.some(row => row && row.status === status);
  return data.running === true || any(data.subagents, "running") || any(data.tasks, "in_progress");
}

if (typeof module !== "undefined") module.exports = { activityLive };
