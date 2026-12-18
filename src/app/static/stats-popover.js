"use strict";

// 性能与用量浮层的开关. 只记当前打开的触发器, 不创建遮罩, 也不打开模态对话框.
function createStatsPopover() {
  let openId = null;
  return {
    get openId() {
      return openId;
    },
    isOpen(id) {
      return openId === id;
    },
    toggle(id) {
      openId = openId === id ? null : id;
      return openId;
    },
    close() {
      const previous = openId;
      openId = null;
      return previous;
    },
    // 点在浮层或触发器上保持打开; 点在外面关闭. 触发器的 click 再负责切换.
    pointerDown({ inPopover, onTrigger }) {
      if (!openId || inPopover || onTrigger) return openId;
      openId = null;
      return null;
    },
    // 只有 Esc 会关掉浮层, 并返回刚关闭的触发器 id, 方便把焦点还回去.
    escape(key) {
      if (key !== "Escape" || openId === null) return null;
      const closed = openId;
      openId = null;
      return closed;
    },
  };
}

function contextLabel({ context_tokens: used, context_window: limit }, detailed) {
  if (!(used > 0)) return "";
  const count = (n) => n < 1000 ? String(n) : Number((n / 1000).toFixed(1)) + "K";
  if (!(limit > 0)) return "上下文 " + count(used);
  const percent = (100 * used / limit).toFixed(1) + "%";
  const size = detailed ? count(used) + "/" + count(limit) + " · " : "";
  return "上下文 " + size + percent;
}

if (typeof module !== "undefined") module.exports = { createStatsPopover, contextLabel };
