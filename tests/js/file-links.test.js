"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const { parse, decorate } = require("../../src/app/static/file-links.js");

test("file locations preserve path spelling and default to line and column one", () => {
  for (const [path, suffix = "", line = 1, column = 1] of [
    ["C:\\Program Files\\工具\\main.js", ":12:4", 12, 4],
    ["D:/work/a.py", ":3", 3], ["..\\lib\\a.ts", "#L7", 7],
    ["/tmp/test.txt", "#L3C2", 3, 2], ["./src/foo.bar"], ["src/app.js"],
    ["README.md"], ["Makefile"], ["Dockerfile"], [".gitignore"], [".env"],
  ]) assert.deepEqual(parse(path + suffix), { path, line, column });
});

test("rejects URLs, commands, non-files and malformed locations", () => {
  for (const text of [
    null, "", "https://host/src/a.ts", "file:///tmp/a.js", "//host/file.js",
    "example.com/src/a.js", "www.site.org", "user@host.js", "javascript:foo.js",
    "git diff src/app.js", "node ./app.js", "npm run build", "--out=src/a.js",
    "src/", "../", "1.2.3", "foo.bar", "obj.method()", "file.js?x", "a.js:0",
    "a.js#L-3", "a.js:2:0", "a.js:99999999999999999999", "a.js:1:2:3",
  ]) assert.equal(parse(text), null, String(text));
});

// Minimal DOM surface for node --test without browser dependencies.
function element(localName, ...children) {
  const el = {
    nodeType: 1, localName, dataset: {},
    matches: selectors => selectors.split(",").includes(localName),
  };
  el.childNodes = children.map(data => typeof data !== "string" ? data : {
    nodeType: 3, data, ownerDocument: { createElement: element },
    replaceWith(...parts) {
      el.childNodes.splice(el.childNodes.indexOf(this), 1, ...element(localName, ...parts).childNodes);
    },
  });
  return el;
}

test("chat prose keeps Chinese instructions outside links and preserves Windows paths", () => {
  const message = element("p", "请查看src/app/web/handlers.py#L12-L16，见README.md。",
    "打开 E:\\My Project\\src\\app.js:4 和 报告.xlsx。", "另见设计.docx",
    " https://example.org/file.txt", element("code", "查看记录.md"));
  decorate(message);
  const buttons = message.childNodes.filter(n => n.localName === "button");
  assert.deepEqual(buttons.map(b => b.dataset.filePath), [
    "src/app/web/handlers.py", "README.md", "E:\\My Project\\src\\app.js", "报告.xlsx", "设计.docx",
  ]);
  assert.equal(buttons[0].dataset.line, "12");
  assert.equal(buttons[2].dataset.line, "4");
  assert.equal(message.childNodes[0].data, "请查看");
  assert.equal(message.childNodes.at(-1).childNodes[1].dataset.filePath, "查看记录.md");
});

test("preserves punctuation and existing controls around files and URLs", () => {
  const code = element("code", "src/a.js:8:2");
  const skip = [element("pre", element("code", "a.js")), element("a", "a.js"),
    element("button", "a.js"), element("code", "node src/a.js")];
  const message = element("p", code, "见：README.md，[<b>入口</b>](src/main.py#L4)。",
    "https://host/a.js ```\na.js\n```", ...skip);
  const before = JSON.stringify(skip);
  decorate(message);
  const once = JSON.stringify(message);
  decorate(message);
  assert.equal(JSON.stringify(message), once);
  assert.equal(JSON.stringify(skip), before);
  const button = code.childNodes.find(n => n.localName === "button");
  assert.equal(button.type, "button");
  assert.equal(button.className, "file-link");
  assert.equal(button.textContent, "src/a.js:8:2");
  assert.deepEqual(button.dataset, { filePath: "src/a.js", line: "8", column: "2" });
  const parts = message.childNodes.slice(1, -skip.length);
  assert.deepEqual(parts.map(n => n.data ?? n.textContent),
    ["见：", "README.md", "，", "<b>入口</b>", "。", "", "https://host/a.js", " ```\na.js\n```"]);
  assert.deepEqual(parts[3].dataset, { filePath: "src/main.py", line: "4", column: "1" });
});

test("web links preserve queries, balanced parentheses and surrounding Chinese punctuation", () => {
  const message = element("p", "打开https://example.org/a(b)?q=1&lang=zh#top，见 (http://localhost:8080/a.ts)。",
    " [网站](https://example.org) www.example.org! localhost:3000",
    " file:///tmp/a.js javascript:alert(1) https://bad:port <https://example.org/b>。");
  const code = element("code", "https://example.org/a.js");
  const block = element("pre", element("code", "https://example.org/sample"));
  message.childNodes.push(code, block);
  decorate(message);
  const once = JSON.stringify(message);
  decorate(message);
  assert.equal(JSON.stringify(message), once);
  const links = message.childNodes.filter(n => n.localName === "a");
  assert.deepEqual(links.map(a => a.href), [
    "https://example.org/a(b)?q=1&lang=zh#top", "http://localhost:8080/a.ts",
    "https://example.org/", "https://www.example.org/", "http://localhost:3000/",
    "https://example.org/b",
  ]);
  assert.equal(links[2].textContent, "网站");
  assert.ok(links.every(a => a.target === "_blank" && a.rel === "noopener noreferrer"));
  assert.equal(message.childNodes[0].data, "打开");
  assert.equal(message.childNodes[2].data, "，见 (");
  assert.equal(message.childNodes[4].data, ")。");
  assert.ok(!message.childNodes.some(n => n.localName === "button"));
  assert.equal(code.childNodes[1].href, "https://example.org/a.js");
  assert.equal(block.childNodes[0].childNodes[0].data, "https://example.org/sample");
});
