/*
 * CoT 展示层空白整理. 只改渲染用的文本, 不改会话里存的原文.
 * 浏览器挂到 window.TaoCot, node 测试直接 require.
 */
(function (root) {
  "use strict";

  function visibleLine(line, continuing = false) {
    const stripped = line.replace(/[ \t]+$/g, "");
    return continuing || stripped.trim() ? stripped : "";
  }

  function normalizeCotText(text) {
    const lines = String(text ?? "")
      .replace(/\r\n?/g, "\n")
      .split("\n")
      .map((line) => visibleLine(line));
    return lines.join("\n").replace(/\n{3,}/g, "\n\n").replace(/^\n+/, "").replace(/\n+$/, "");
  }

  // 只保留尚不能确定是否显示的空白。跨片的 CRLF 只算一次换行。
  function createCotStream() {
    let cr = false;
    let breaks = 0;
    let pending = "";
    let started = false;
    return function push(chunk) {
      if (!chunk) return "";
      const lines = (cr && chunk.startsWith("\n") ? chunk.slice(1) : chunk).split(/\r\n?|\n/);
      cr = chunk.endsWith("\r");
      let added = "";
      for (let i = 0; i < lines.length; i++) {
        if (i) {
          if (started) breaks = Math.min(2, breaks + 1);
          pending = "";
        }
        const line = pending + lines[i];
        const visible = visibleLine(line, started && !breaks);
        pending = line.slice(visible.length);
        if (!visible) continue;
        added += "\n".repeat(breaks) + visible;
        started = true;
        breaks = 0;
      }
      return added;
    };
  }

  const api = { normalizeCotText, createCotStream };

  if (typeof module !== "undefined" && module.exports) module.exports = api;
  root.TaoCot = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
