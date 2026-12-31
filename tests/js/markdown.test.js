/*
 * markdown.js 的行为测试. 跑法: node --test tests/js/*.js
 *
 * 断言用户看见的结果: 生成的 HTML 里没有残留的强调标记, 换行按
 * CommonMark 口径合并, 代码围栏内的内容原样保留.
 */
"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const {
  render,
  splitBlocks,
  createBlockSplitter,
  createTailThrottle,
} = require("../../src/app/static/markdown.js");

// 改动前 splitBlocks 的算法, 原样搬来做对照. 新实现 (整段或增量) 的分块口径
// 必须和它逐字一致; 它是可执行的口径说明, 不是实现细节的复制.
function referenceSplitBlocks(source) {
  const lines = String(source).replace(/\r\n?/g, "\n").split("\n");
  const blocks = [];
  let current = [];
  let fence = false;
  for (const line of lines) {
    if (/^```\S*\s*$/.test(line)) fence = !fence;
    if (!fence && !line.trim()) {
      if (current.length > 0) {
        blocks.push(current.join("\n"));
        current = [];
      }
      continue;
    }
    current.push(line);
  }
  return { blocks, tail: current.join("\n") };
}

// 把文档按 size 切帧喂给增量 API, 留下每一帧的前缀和返回值.
function streamFrames(doc, size) {
  const splitter = createBlockSplitter();
  const frames = [];
  let prefix = "";
  for (let index = 0; index < doc.length; index += size) {
    const chunk = doc.slice(index, index + size);
    prefix += chunk;
    frames.push({ prefix, frame: splitter.push(chunk) });
  }
  return { frames, end: splitter.finish() };
}

// 末尾那行还没换行又是空白时, 增量切块故意晚交一块: 整段口径会在这里切,
// 但这一行下一帧还可能长出正文 ("一  \n二" 的硬换行), 已交出去的块收不回来.
// 这个判定复刻那个窗口; 末尾悬着 \r 的帧也落在窗口里 (\r\n 归一化晚一帧).
function inDeferralWindow(prefix) {
  if (prefix.endsWith("\r")) return true;
  const normalized = prefix.replace(/\r\n?/g, "\n");
  return normalized.slice(normalized.lastIndexOf("\n") + 1).trim() === "";
}

// 悬着 \r 的那一帧, 增量看到的文本比 prefix 少一个 \r.
function effectivePrefix(prefix) {
  return prefix.endsWith("\r") ? prefix.slice(0, -1) : prefix;
}

const SHAPES = {
  单段: "一\n\n二",
  无尾换行: "一\n\n二\n\n三",
  尾换行: "一\n\n二\n",
  CRLF: "一\r\n\r\n二\r\n",
  围栏内空行: "```py\n一\n\n二\n```\n\n尾",
  多围栏: "```py\na\n```\n\n```js\nb\n\nc\n```\n\ntail",
  未闭合围栏: "前言\n\n```py\nx = 1\ny = 2",
  连续空行: "a\n\n\n\nb\n\n\n",
  空白行: "a\n  \n\nb",
  硬换行: "一  \n二",
  只有换行: "\n\n\n",
  只有围栏行: "```py",
  闭合围栏收尾: "```py\nx\n```\n",
  列表引用表格: "> 引用\n> 两行\n\n- a\n  - b\n\n| x | y |\n| --- | --- |\n| 1 | 2 |\n",
  极长单行: "x".repeat(2000),
};

test("splitBlocks keeps the pre-refactor output on every shape", () => {
  for (const [name, doc] of Object.entries(SHAPES)) {
    assert.deepEqual(splitBlocks(doc), referenceSplitBlocks(doc), name);
  }
  assert.deepEqual(splitBlocks(""), { blocks: [], tail: "" });
  assert.deepEqual(splitBlocks(" "), { blocks: [], tail: "" });
});

test("incremental splitting matches whole-text splitting frame by frame", () => {
  for (const [name, doc] of Object.entries(SHAPES)) {
    for (const size of [1, 2, 3, 7, 24, 1000]) {
      const where = `${name} chunk=${size}`;
      const { frames, end } = streamFrames(doc, size);
      const delivered = [];
      for (const { prefix, frame } of frames) {
        delivered.push(...frame.blocks);
        const effective = effectivePrefix(prefix);
        const want = referenceSplitBlocks(effective);
        if (inDeferralWindow(prefix)) {
          // 只允许暂时落后: 已交的块必须是整段口径的前缀, 且最多差一块;
          // 这时尾巴就是那块还没交出去的内容.
          assert.deepEqual(delivered, want.blocks.slice(0, delivered.length), where);
          assert.ok(want.blocks.length - delivered.length <= 1, where);
          assert.ok(
            frame.tail === want.tail || frame.tail === want.blocks[delivered.length],
            `${where} 尾巴应是整段口径的尾巴或待交块, 得到 ${JSON.stringify(frame.tail)}`,
          );
          continue;
        }
        assert.deepEqual(delivered, want.blocks, where);
        assert.equal(frame.tail, want.tail, where);
      }
      const wantEnd = referenceSplitBlocks(doc);
      assert.deepEqual(delivered.concat(end.blocks), wantEnd.blocks, where);
      assert.equal(end.tail, wantEnd.tail, where);
    }
  }
});

test("finish renders a byte-identical document", () => {
  const docs = {
    ...SHAPES,
    超长单行: "y".repeat(20000),
    长围栏: `前言\n\n\`\`\`python\n${"x = 1\n".repeat(500)}\`\`\`\n`,
    长围栏未闭合: `前言\n\n\`\`\`python\n${"x = 1\n".repeat(500)}`,
    转义字符: "`<b>` & <script>\"引号\"\n\n```\n<&>\n```\n",
  };
  for (const [name, doc] of Object.entries(docs)) {
    for (const size of [1, 24, 4096]) {
      const { end } = streamFrames(doc, size);
      assert.equal(end.html, render(doc), `${name} chunk=${size}`);
      assert.equal(end.text, doc.replace(/\r\n?/g, "\n"), `${name} chunk=${size}`);
    }
  }
});

test("tail holds the not-yet-delivered text", () => {
  const splitter = createBlockSplitter();
  assert.equal(splitter.push("一").tail, "一");
  // 末尾那行还没换行, 整段口径会晚一块, 但显示内容一样.
  assert.equal(splitter.push("\n").tail, "一");
  assert.equal(splitter.push("\n").tail, "");
  assert.equal(splitter.push("").tail, "");
  assert.equal(splitter.push("二").tail, "二");
  const end = splitter.finish();
  assert.equal(end.tail, "二");
  assert.equal(end.html, "<p>一</p><p>二</p>");
});

test("fence tail appends escaped deltas that rebuild render(tail)", () => {
  const splitter = createBlockSplitter();
  const doc = "```py\nprint('<b>')\n*x* & y\n";
  const parts = [];
  const seen = [];
  for (let index = 0; index < doc.length; index += 3) {
    const frame = splitter.push(doc.slice(index, index + 3));
    if (!frame.fence) continue;
    if (frame.fence.reset) parts.length = 0;
    parts.push(frame.fence.appended);
    seen.push(frame);
  }
  const last = seen[seen.length - 1];
  assert.equal(last.tailIsFence, true);
  assert.equal(last.fence.info, "py");
  assert.equal(last.fence.offset, 0);
  assert.equal(
    '<pre><code class="language-py">' + parts.join("") + "</code></pre>",
    render(last.tail),
  );
  // 内容里出现过 <b> 和 &, 增量必须和整段渲染同样转义.
  assert.ok(parts.join("").includes("&lt;b&gt;"));
});

test("composite fence tail reports the opener offset", () => {
  const splitter = createBlockSplitter();
  const frame = splitter.push("前言\n```js\nlet a = 1\n");
  assert.equal(frame.tailIsFence, true);
  assert.equal(frame.fence.info, "js");
  assert.equal(frame.fence.offset, "前言\n".length);
  assert.equal(render(frame.tail.slice(0, frame.fence.offset)), render("前言"));
  const prefix = '<pre><code class="language-js">';
  assert.equal(
    prefix + frame.fence.appended + "</code></pre>",
    render(frame.tail.slice(frame.fence.offset)),
  );
});

test("closing a fence delivers the block and drops the fence flag", () => {
  const splitter = createBlockSplitter();
  splitter.push("```py\nx\n");
  const closed = splitter.push("```\n\n");
  assert.equal(closed.tailIsFence, false);
  assert.equal(closed.fence, null);
  assert.deepEqual(closed.blocks, ["```py\nx\n```"]);
  assert.equal(closed.tail, "");
});

test("a CRLF split across chunks stays one line break", () => {
  const splitter = createBlockSplitter();
  const first = splitter.push("一\r");
  assert.equal(first.tail, "一");
  const second = splitter.push("\n");
  assert.equal(second.tail, "一");
  assert.deepEqual(second.blocks, []);
  const third = splitter.push("二");
  assert.equal(third.tail, "一\n二");
  const end = splitter.finish();
  assert.equal(end.html, render("一\n二"));
  assert.equal(end.html, "<p>一 二</p>");
});

test("tailChanged only reports real tail changes", () => {
  const splitter = createBlockSplitter();
  assert.equal(splitter.push("").tailChanged, false);
  assert.equal(splitter.push("一").tailChanged, true);
  assert.equal(splitter.push("").tailChanged, false);
  // 行尾两个空格属于这行, 进尾巴; 但还没换行, 整段口径的块要晚一帧才交.
  const spaced = splitter.push("  \n");
  assert.equal(spaced.tailChanged, true);
  assert.equal(spaced.tail, "一  ");
  assert.deepEqual(spaced.blocks, []);
  const cut = splitter.push("\n");
  assert.equal(cut.tailChanged, true, "空行切块, 尾巴清空");
  assert.equal(cut.tail, "");
  assert.deepEqual(cut.blocks, ["一  "]);
  assert.equal(splitter.push("").tailChanged, false);
});

test("tail throttle spaces out expensive renders", () => {
  const throttle = createTailThrottle(16, 2);
  assert.equal(throttle.due(1000), true);
  throttle.record(1000, 0.2);
  assert.equal(throttle.due(1001), false, "便宜尾巴也要等到下一帧");
  assert.equal(throttle.due(1016), true);
  throttle.record(2000, 10);
  assert.equal(throttle.due(2010), false);
  assert.equal(throttle.due(2020), true, "贵的尾巴至少要等两倍耗时");
  const byDefault = createTailThrottle();
  byDefault.record(0, 10);
  assert.equal(byDefault.due(39), false);
  assert.equal(byDefault.due(40), true, "缺省四倍耗时, 占帧时间不超过四分之一");
});

test("plain streaming prefixes stay escaped until inline markup closes", () => {
  const source = '正文 <tag> & "abc" ';
  const escaped = '正文 &lt;tag&gt; &amp; &quot;abc&quot; ';
  assert.equal(render(source), `<p>${escaped}</p>`);
  assert.equal(render(source + "**text"), `<p>${escaped}**text</p>`);
  assert.equal(render(source + "**text**"), `<p>${escaped}<strong>text</strong></p>`);
});

test("bold wrapping inline code keeps both", () => {
  const html = render("**`read`** — 只读");
  assert.equal(html, "<p><strong><code>read</code></strong> — 只读</p>");
  assert.ok(!html.includes("*"), "强调标记不应残留");
});

test("soft line breaks join into one flowing paragraph", () => {
  const html = render("文件用\n`offset` 续读");
  assert.equal(html, "<p>文件用 <code>offset</code> 续读</p>");
});

test("blank line starts a new paragraph", () => {
  assert.equal(render("一\n\n二"), "<p>一</p><p>二</p>");
});

test("consecutive blank lines make one paragraph boundary", () => {
  assert.equal(render("一\n\n\n\n\n二"), "<p>一</p><p>二</p>");
  assert.equal(render("一\n\n二\n\n\n三"), "<p>一</p><p>二</p><p>三</p>");
});

test("leading and trailing blank lines are ignored", () => {
  assert.equal(render("\n\n\n正文\n\n\n"), "<p>正文</p>");
  assert.equal(render("\n\n"), "");
});

test("fenced code keeps its blank lines verbatim", () => {
  assert.equal(render("```\n一\n\n\n二\n```"), "<pre><code>一\n\n\n二</code></pre>");
});

test("CRLF source renders like LF", () => {
  assert.equal(render("一\r\n二\r\n\r\n三"), "<p>一 二</p><p>三</p>");
});

test("two trailing spaces are a hard break", () => {
  assert.equal(render("一  \n二"), "<p>一<br>二</p>");
});

test("headings render as their own level", () => {
  assert.equal(render("## 步骤"), '<h2 class="md-h">步骤</h2>');
});

test("italic, strikethrough and links", () => {
  assert.equal(render("*斜* 和 ~~删~~"), "<p><em>斜</em> 和 <del>删</del></p>");
  assert.equal(
    render("见 [文档](https://example.com/a)"),
    '<p>见 <a href="https://example.com/a" target="_blank" rel="noopener noreferrer">文档</a></p>',
  );
});

test("unsafe link targets stay text", () => {
  const html = render("[点我](javascript:alert(1))");
  assert.ok(!html.includes("<a "), "javascript: 不应变成链接");
  assert.ok(html.includes("点我"));
});

test("fenced code keeps markup and escapes html", () => {
  const html = render("```py\nprint('<b>')\n*x*\n```");
  assert.equal(html, '<pre><code class="language-py">print(\'&lt;b&gt;\')\n*x*</code></pre>');
});

test("loose list with blank lines stays one list", () => {
  const html = render("- 一\n\n- 二");
  assert.equal(html, "<ul><li>一</li><li>二</li></ul>");
});

test("nested list goes inside the parent item", () => {
  const html = render("- 一\n  - 一甲\n- 二");
  assert.equal(html, "<ul><li>一<ul><li>一甲</li></ul></li><li>二</li></ul>");
});

test("table renders header and rows", () => {
  const html = render("| 列 | 值 |\n| --- | ---: |\n| a | 1 |");
  assert.equal(
    html,
    '<table class="md-table"><thead><tr><th>列</th><th class="md-right">值</th></tr></thead>' +
      '<tbody><tr><td>a</td><td class="md-right">1</td></tr></tbody></table>',
  );
});

test("table cells keep escaped pipes", () => {
  const html = render("| a\\|b | c |\n| --- | --- |\n| a\\| | b |");
  assert.match(html, /<th>a\|b<\/th><th>c<\/th>/);
  assert.match(html, /<td>a\|<\/td><td>b<\/td>/);
});

test("raw html and scripts are escaped", () => {
  assert.equal(
    render("<script>alert(1)</script>"),
    "<p>&lt;script&gt;alert(1)&lt;/script&gt;</p>",
  );
});

test("placeholder markers in user text are neutralised", () => {
  assert.equal(render("a\uE0000\uE001b"), "<p>ab</p>");
});

test("backslashes inside code spans stay literal", () => {
  assert.equal(render("`C:\\temp\\.gitignore`"), "<p><code>C:\\temp\\.gitignore</code></p>");
  assert.equal(render("`\\*`"), "<p><code>\\*</code></p>");
});

test("escaped backticks stay literal", () => {
  assert.equal(render("\\`not code\\`"), "<p>`not code`</p>");
});

test("inline code inside a link label renders", () => {
  assert.equal(
    render("[`app.js`](https://x.example)"),
    '<p><a href="https://x.example" target="_blank" rel="noopener noreferrer"><code>app.js</code></a></p>',
  );
});

test("blockquote and horizontal rule", () => {
  assert.equal(render("> 引用"), "<blockquote>引用</blockquote>");
  assert.equal(render("一\n\n---"), "<p>一</p><hr>");
});

test("splitBlocks keeps completed paragraphs and the streaming tail", () => {
  assert.deepEqual(splitBlocks("一\n\n二"), { blocks: ["一"], tail: "二" });
  assert.deepEqual(splitBlocks("一\n\n二\n"), { blocks: ["一", "二"], tail: "" });
});

test("splitBlocks does not split inside a fence", () => {
  assert.deepEqual(splitBlocks("```py\n一\n\n二\n```\n\n尾"), {
    blocks: ["```py\n一\n\n二\n```"],
    tail: "尾",
  });
});
