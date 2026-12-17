#!/usr/bin/env node
/*
 * 流式渲染的浏览器基准. 用真实页面 + 真实 DOM 走 app.js 的 appendDelta ->
 * pumpStream -> renderStream 这条路, 每帧强制一次布局, 量出总耗时与每帧峰值.
 *
 * 为什么要在浏览器里量: node 里只能量 splitBlocks/render 的解析成本, 量不到
 * innerHTML 写回与布局; 而流式卡顿的观感来自后者. 前后两次跑同一份脚本才有可比性.
 *
 * 跑法:
 *   node scripts/bench_web_stream.mjs --url http://127.0.0.1:8099 [--chars 24000]
 * 页面里不要在跑真实对话, 基准会自己建一个 turn 并清掉.
 */
"use strict";

import { evaluate, launchPage, findBrowser } from "./lib/browser.mjs";

function parseArgs(argv) {
  const options = { url: "http://127.0.0.1:8000", chars: 24000, edge: process.env.EDGE_PATH || "", runs: 3 };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--url") options.url = argv[++i];
    else if (arg === "--edge") options.edge = argv[++i];
    else if (arg === "--chars") options.chars = Number(argv[++i]);
    else if (arg === "--runs") options.runs = Number(argv[++i]);
    else if (arg.startsWith("--")) throw new Error(`未知参数: ${arg}`);
  }
  return options;
}

// 页面里跑的整段测量逻辑. 形状与真实输出一致: 段落 + 列表 + 长代码围栏.
function pageBench(chars, runs) {
  function makeDoc(target) {
    const parts = [];
    let size = 0;
    let round = 0;
    while (size < target) {
      const block = [
        `第 ${round} 段说明文字，包含 **粗体**、\`inline code\` 和 a [link](https://example.com) 之类的内容。`,
        "",
        `- 列表项 ${round}a`,
        `- 列表项 ${round}b 带 \`code\``,
        "",
      ];
      for (const line of block) size += line.length + 1;
      parts.push(...block);
      round += 1;
    }
    parts.push("```python");
    for (let i = 0; size < target + 6000; i += 1) {
      parts.push(`def f_${i}(x):  # 第 ${i} 行代码`);
      parts.push(`    return x + ${i}`);
      size += 60;
    }
    parts.push("```");
    return parts.join("\n");
  }

  const doc = makeDoc(chars);
  const chunk = 48;
  const results = [];
  // 首次跑要付 JIT 与布局引擎的冷启动成本, 单列一次热身丢掉, 免得污染中位数.
  for (let run = -1; run < runs; run += 1) {
    const turn = ensureTurn();
    let frames = 0;
    let peak = 0;
    const started = performance.now();
    for (let i = 0; i < doc.length; i += chunk) {
      appendDelta({ delta: doc.slice(i, i + chunk) });
      while (turn.stream && turn.stream.queue.length > 0) {
        const frameStart = performance.now();
        pumpStream(turn);
        turn.text.offsetHeight;
        peak = Math.max(peak, performance.now() - frameStart);
        frames += 1;
      }
    }
    const elapsed = performance.now() - started;
    if (turn.stream && turn.stream.frame) cancelAnimationFrame(turn.stream.frame);
    finishStream(turn);
    const html = turn.text.innerHTML;
    if (run >= 0) results.push({ chars: doc.length, frames, elapsed, peak, htmlBytes: html.length });
    const box = turn.text.closest(".turn");
    if (box) box.remove();
  }
  return results;
}

async function main() {
  const options = parseArgs(process.argv.slice(2));
  if (!findBrowser(options.edge)) throw new Error("找不到 Edge/Chrome; 用 --edge 指定");
  const page = await launchPage({
    url: options.url,
    edgePath: options.edge,
    readyExpression: `typeof appendDelta === "function" && typeof pumpStream === "function"`,
  });
  try {
    const results = await evaluate(
      page.cdp,
      `(${pageBench.toString()})(${JSON.stringify(options.chars)}, ${JSON.stringify(options.runs)})`,
    );
    const sorted = [...results].sort((a, b) => a.elapsed - b.elapsed);
    const mid = sorted[Math.floor(sorted.length / 2)];
    for (const item of results) {
      console.log(
        `chars=${item.chars} frames=${item.frames} total=${item.elapsed.toFixed(1)}ms ` +
          `peak=${item.peak.toFixed(2)}ms html=${item.htmlBytes}B`,
      );
    }
    console.log(
      `\n中位数 total=${mid.elapsed.toFixed(1)}ms (${sorted[0].elapsed.toFixed(1)}~${sorted.at(-1).elapsed.toFixed(1)}ms), ` +
        `每千字符 ${(mid.elapsed / (mid.chars / 1000)).toFixed(1)}ms, 帧数 ${mid.frames}`,
    );
    const identical = new Set(results.map((item) => item.htmlBytes));
    if (identical.size > 1) console.log("注意: 各次运行的最终 HTML 长度不一致, 输出可能不稳定");
  } finally {
    await page.dispose();
  }
}

main().catch((error) => {
  console.error("基准失败:", error.message);
  process.exitCode = 1;
});
