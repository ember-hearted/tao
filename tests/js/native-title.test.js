"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

// verify_web_ui 曾经只检查回到底部按钮和任务树的 title.
// just web-test 不跑那个浏览器脚本, 所以工作区按钮上的原生提示会漏掉.
// 这里扫描 static 里的 HTML 和 JS, 只放行不带属性的文档 <title>.
const NATIVE_TITLE =
  /<[a-zA-Z][^>]*\s+title\s*=|\.title\s*=(?!=)|setAttribute\(\s*[`'"]title[`'"]/gi;
const DOCUMENT_TITLE = /<title\s*>[\s\S]*?<\/title\s*>/gi;

function maskDocumentTitle(source) {
  return source.replace(DOCUMENT_TITLE, (match) => match.replace(/[^\n]/g, " "));
}

function nativeTitleHits(source) {
  const masked = maskDocumentTitle(source);
  const hits = [];
  for (const match of masked.matchAll(NATIVE_TITLE)) {
    const line = masked.slice(0, match.index).split("\n").length;
    hits.push(`${line}: ${match[0]}`);
  }
  return hits;
}

test("native title detector allows only the document title", () => {
  assert.ok(nativeTitleHits('<button title="选择文件夹"></button>').length);
  assert.ok(nativeTitleHits("el.title = '提示'").length);
  assert.ok(nativeTitleHits('el.title="提示"').length);
  assert.ok(nativeTitleHits('node.setAttribute("title", "提示")').length);
  assert.ok(nativeTitleHits("node.setAttribute('title', '提示')").length);
  assert.ok(nativeTitleHits("node.setAttribute(`title`, `提示`)").length);
  assert.deepEqual(nativeTitleHits("<title>tao · 本地 agent 会话</title>"), []);
  assert.deepEqual(nativeTitleHits("const title = '会话性能'"), []);
  assert.deepEqual(nativeTitleHits("row.title === 'a'"), []);
  assert.deepEqual(nativeTitleHits('button.dataset.tip = "回到底部"'), []);
  assert.deepEqual(
    nativeTitleHits('document.head.querySelector("title").textContent = "tao"'),
    [],
  );
});

test("static web files do not assign a native title tooltip", () => {
  const root = path.join(__dirname, "..", "..", "src", "app", "static");
  const violations = [];
  for (const name of fs.readdirSync(root)) {
    if (![".html", ".js", ".mjs"].includes(path.extname(name))) continue;
    const source = fs.readFileSync(path.join(root, name), "utf8");
    for (const hit of nativeTitleHits(source)) violations.push(`${name}:${hit}`);
  }
  assert.deepEqual(violations, []);
});
