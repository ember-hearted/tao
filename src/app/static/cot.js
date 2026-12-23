/*
 * CoT 展示层空白整理. 只改渲染用的文本, 不改会话里存的原文.
 * 浏览器挂到 window.TaoCot, node 测试直接 require.
 */
(function (root) {
  "use strict";

  function normalizeCotText(text) {
    const lines = String(text ?? "")
      .replace(/\r\n?/g, "\n")
      .split("\n")
      .map((line) => {
        const stripped = line.replace(/[ \t]+$/g, "");
        return stripped.trim() === "" ? "" : stripped;
      });
    return lines.join("\n").replace(/\n{3,}/g, "\n\n").replace(/^\n+/, "").replace(/\n+$/, "");
  }

  const api = { normalizeCotText };

  if (typeof module !== "undefined" && module.exports) module.exports = api;
  root.TaoCot = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
