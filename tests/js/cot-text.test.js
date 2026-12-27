"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const { normalizeCotText, createCotStream } = require("../../src/app/static/cot.js");

test("streamed CoT matches full display at every prefix, including split CRLF and indentation", () => {
  const raw = "\r\n  先看  \t文件 \r\n\t\n\n\u3000\r\n  下一步😀\t\u00a0 \r末尾\n\n";
  for (let size = 1; size <= raw.length; size++) {
    const push = createCotStream();
    let shown = "";
    for (let at = 0; at < raw.length; at += size) {
      shown += push(raw.slice(at, at + size));
      assert.equal(shown, normalizeCotText(raw.slice(0, at + size)));
    }
  }
});

test("normalizeCotText unifies newlines and collapses extra blank lines", () => {
  assert.equal(normalizeCotText("a\r\nb\rc"), "a\nb\nc");
  assert.equal(normalizeCotText("第一段\n\n\n\n第二段"), "第一段\n\n第二段");
  assert.equal(normalizeCotText("第一段\n\n第二段"), "第一段\n\n第二段");
  assert.equal(normalizeCotText("单行预览"), "单行预览");
});

test("normalizeCotText strips trailing spaces and blank-only lines", () => {
  assert.equal(normalizeCotText("hello  \n  \nworld\t"), "hello\n\nworld");
  assert.equal(normalizeCotText("\n\n开头\n\n"), "开头");
  assert.equal(normalizeCotText("  keep indent\nnext"), "  keep indent\nnext");
  assert.equal(normalizeCotText("\n \n"), "");
});

test("normalizeCotText keeps streaming paragraph breaks stable", () => {
  const first = normalizeCotText("先看目录\n\n");
  assert.equal(first, "先看目录");
  const next = normalizeCotText("先看目录\n\n再读文件");
  assert.equal(next, "先看目录\n\n再读文件");
  const noisy = normalizeCotText("先看目录\n\n\n\n再读文件\n\n\n");
  assert.equal(noisy, "先看目录\n\n再读文件");
});
