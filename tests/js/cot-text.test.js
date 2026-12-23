"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const { normalizeCotText } = require("../../src/app/static/cot.js");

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
