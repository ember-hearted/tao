// 流式渲染每帧成本基准. 无依赖, 一条命令复跑:
//
//   node scripts/bench_stream.mjs [--runs 3] [--chunk 24]
//
// 被测形状与真实流式一样: 每帧喂 24 个新字符, 每帧做"切块 + 渲染尾巴".
// 旧实现每帧对整段文本重新 splitBlocks 并整段重渲染尾巴; 新实现用
// createBlockSplitter 只扫新字符, 未闭合围栏的尾巴按增量追加, 非围栏尾巴
// 走 createTailThrottle 的时间预算, 最后 finish() 整段渲染一次.
//
// 计时口径: 只计 markdown.js 的工作 (切块 + 渲染), 不含浏览器 DOM 操作;
// 增量追加在真实页面里是往 <pre><code> 尾部贴一小段, 解析成本与增量成正比,
// 这里用字符串拼接代表它. 帧时钟按 60fps 模拟, 好让时间预算的判断和真机同形.
// DOM 那一侧 (innerHTML 写回与布局) 用 scripts/bench_web_stream.mjs 在真页面量.
// 每档每边跑 runs 次, 交替跑 (旧,新,旧,新,...) 让噪声均摊, 报中位数和波动范围.

import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import path from "node:path";

const here = path.dirname(fileURLToPath(import.meta.url));
const markdown = createRequire(import.meta.url)(
  path.resolve(here, "..", "src", "app", "static", "markdown.js"),
);

const args = process.argv.slice(2);
function option(name, fallback) {
  const at = args.indexOf(name);
  if (at === -1 || at + 1 >= args.length) return fallback;
  const value = Number(args[at + 1]);
  return Number.isFinite(value) && value > 0 ? value : fallback;
}
const RUNS = Math.max(1, Math.round(option("--runs", 3)));
const CHUNK = Math.max(1, Math.round(option("--chunk", 24)));
const FRAME_MS = 1000 / 60;

// 改动前 splitBlocks 的算法, 原样搬来做基线. 新的 splitBlocks 口径相同,
// 但不能拿它计时, 否则旧侧测到的是新代码.
function legacySplitBlocks(source) {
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

// 真实形状的模型输出: 段落 + 列表 + 行内代码, 末尾挂一个代码围栏.
function makeDoc(paragraphs, fenceLines) {
  const parts = [];
  for (let index = 0; index < paragraphs; index += 1) {
    parts.push(
      `第 ${index} 段说明文字，包含 **粗体**、\`inline code\` 和 a [link](https://example.com) 之类的内容。`,
    );
    parts.push("");
    parts.push(`- 列表项 ${index}a`);
    parts.push(`- 列表项 ${index}b 带 \`code\``);
    parts.push("");
  }
  parts.push("```python");
  for (let index = 0; index < fenceLines; index += 1) {
    parts.push(`def f_${index}(x):  # 第 ${index} 行代码`);
    parts.push(`    return x + ${index}`);
  }
  parts.push("```");
  return parts.join("\n");
}

function oldShape(doc, chunk) {
  let frames = 0;
  let totalMs = 0;
  let lastMs = 0;
  let cursor = 0;
  while (cursor < doc.length) {
    cursor = Math.min(doc.length, cursor + chunk);
    const text = doc.slice(0, cursor);
    const start = process.hrtime.bigint();
    const parts = legacySplitBlocks(text);
    markdown.render(parts.tail);
    lastMs = Number(process.hrtime.bigint() - start) / 1e6;
    totalMs += lastMs;
    frames += 1;
  }
  return { frames, totalMs, lastMs, finishMs: 0, skipped: 0, parity: "" };
}

// app.js 将要照这个形状接线: 围栏尾巴只贴增量, 其他尾巴按预算整段重渲染.
function newShape(doc, chunk) {
  const splitter = markdown.createBlockSplitter();
  const throttle = markdown.createTailThrottle();
  let frames = 0;
  let totalMs = 0;
  let lastMs = 0;
  let skipped = 0;
  let clock = 0;
  let codeInfo = null;

  for (let at = 0; at < doc.length; at += chunk) {
    const piece = doc.slice(at, at + chunk);
    clock += FRAME_MS;
    frames += 1;
    const start = process.hrtime.bigint();
    const frame = splitter.push(piece);
    const fence = frame.fence;
    if (fence !== null && fence.offset === 0) {
      // 整条尾巴就是一条未闭合围栏: 只把本帧增量贴到 <pre><code> 上.
      // 这里不读 frame.tail, 接线的应用也不读, 否则又变成整段拷贝.
      codeInfo = fence.reset ? fence.info : codeInfo;
    } else if (frame.tailChanged && throttle.due(clock)) {
      codeInfo = null;
      const renderStart = process.hrtime.bigint();
      markdown.render(frame.tail);
      const cost = Number(process.hrtime.bigint() - renderStart) / 1e6;
      throttle.record(clock, cost);
    } else {
      skipped += 1;
    }
    lastMs = Number(process.hrtime.bigint() - start) / 1e6;
    totalMs += lastMs;
  }

  const finishStart = process.hrtime.bigint();
  const end = splitter.finish();
  // 收尾那一次整段渲染是这个形状必须付的成本, 算进 finish 里.
  const html = end.html;
  const finishMs = Number(process.hrtime.bigint() - finishStart) / 1e6;
  return { frames, totalMs, lastMs, finishMs, skipped, end, html };
}

// 围栏增量拼出来的 <pre><code> 必须和那一帧整段渲染尾巴的结果逐字相同.
// 抽样查 (每 97 帧一次) 就够抓住漏字符和转义错, 整段查会把基准本身撑成二次.
function verifyFenceAppend(doc, chunk) {
  const splitter = markdown.createBlockSplitter();
  const problems = [];
  let codeHtml = "";
  let codeInfo = null;
  let at = 0;
  for (let frameIndex = 0; at < doc.length; frameIndex += 1) {
    const piece = doc.slice(at, at + chunk);
    at += chunk;
    const frame = splitter.push(piece);
    const fence = frame.fence;
    if (fence === null) {
      codeHtml = "";
      codeInfo = null;
      continue;
    }
    if (fence.offset !== 0) continue;
    if (fence.reset || codeInfo !== fence.info) {
      codeHtml = "";
      codeInfo = fence.info;
    }
    codeHtml += fence.appended;
    if (frameIndex % 97 !== 0 && at < doc.length) continue;
    const prefix = codeInfo ? ` class="language-${markdown.escapeHtml(codeInfo)}"` : "";
    const rebuilt = "<pre><code" + prefix + ">" + codeHtml + "</code></pre>";
    if (rebuilt !== markdown.render(frame.tail)) problems.push(`frame ${frameIndex}`);
  }
  return problems;
}

function parityOf(doc, chunk, run) {
  const problems = [];
  if (run.html !== markdown.render(doc)) problems.push("finish html");
  if (JSON.stringify(markdown.splitBlocks(doc)) !== JSON.stringify(legacySplitBlocks(doc))) {
    problems.push("splitBlocks");
  }
  problems.push(...verifyFenceAppend(doc, chunk));
  return problems.length ? problems.slice(0, 3).join(",") : "ok";
}

function median(values) {
  const sorted = [...values].sort((left, right) => left - right);
  const middle = sorted.length >> 1;
  return sorted.length % 2 ? sorted[middle] : (sorted[middle - 1] + sorted[middle]) / 2;
}

function range(values) {
  return `${Math.min(...values).toFixed(1)}-${Math.max(...values).toFixed(1)}`;
}

function ms(value) {
  return value >= 10 ? value.toFixed(1) : value.toFixed(2);
}

// 前 5 档是真实模型输出的形状 (段落/列表/长代码围栏), 也是改动前的基线形状.
// 最后一档是病态形状: 没有换行的超长单行. inline 的强调口径跨字符, 不能增量,
// 这档只验证时间预算兜底, 不指望它线性.
const tiers = [
  { label: "paragraphs=10 fence=0", doc: () => makeDoc(10, 0), chunk: CHUNK },
  { label: "paragraphs=30 fence=0", doc: () => makeDoc(30, 0), chunk: CHUNK },
  { label: "paragraphs=60 fence=0", doc: () => makeDoc(60, 0), chunk: CHUNK },
  { label: "paragraphs=60 fence=400", doc: () => makeDoc(60, 400), chunk: CHUNK },
  { label: "paragraphs=60 fence=1600", doc: () => makeDoc(60, 1600), chunk: CHUNK },
  { label: "pathological: one 200k line", doc: () => "字".repeat(200000), chunk: 240 },
];

console.log(
  `bench_stream: ${RUNS} 次/边 (交替), 每帧 ${CHUNK} 字符, 帧时钟 ${FRAME_MS.toFixed(2)}ms, ` +
    `只计 markdown.js 的切块与渲染`,
);
console.log(
  "shape                        chars  frames        old(ms)          new(ms)  speedup   oldLast   newLast   finish  skip  parity",
);

let failed = 0;
for (const tier of tiers) {
  const doc = tier.doc();
  const oldRuns = [];
  const newRuns = [];
  // 交替跑, 让两边看到同一份噪声.
  for (let run = 0; run < RUNS; run += 1) {
    oldRuns.push(oldShape(doc, tier.chunk));
    newRuns.push(newShape(doc, tier.chunk));
  }
  const oldTotals = oldRuns.map((run) => run.totalMs);
  const newTotals = newRuns.map((run) => run.totalMs);
  const oldMedian = median(oldTotals);
  const newMedian = median(newTotals);
  const speedup = newMedian > 0 ? oldMedian / newMedian : Infinity;
  const frames = oldRuns[0].frames;
  const parity = parityOf(doc, tier.chunk, newRuns[0]);
  if (parity !== "ok") failed += 1;
  console.log(
    `${tier.label.padEnd(28)} ${String(doc.length).padStart(6)} ${String(frames).padStart(7)} ` +
      `${(ms(oldMedian) + " [" + range(oldTotals) + "]").padStart(17)} ` +
      `${(ms(newMedian) + " [" + range(newTotals) + "]").padStart(16)} ` +
      `${(speedup.toFixed(1) + "x").padStart(8)} ` +
      `${ms(median(oldRuns.map((run) => run.lastMs))).padStart(8)} ` +
      `${ms(median(newRuns.map((run) => run.lastMs))).padStart(8)} ` +
      `${ms(median(newRuns.map((run) => run.finishMs))).padStart(8)} ` +
      `${String(newRuns[0].skipped).padStart(5)}  ${parity}`,
  );
}
if (failed > 0) {
  console.log(`\n${failed} 档对账失败: 输出的 HTML 与整段渲染不一致, 数字不算数.`);
  process.exit(1);
}
console.log("\n对账全过: 收尾 HTML 与一次性渲染逐字相同, 围栏增量拼装与整段渲染相同.");
