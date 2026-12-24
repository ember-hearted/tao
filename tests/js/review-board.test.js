"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const http = require("node:http");
const fs = require("node:fs");
const path = require("node:path");

const PAGE = `<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"></head>
<body>
  <button id="chat-tab" type="button" aria-pressed="true">会话</button>
  <button id="review-tab" type="button" aria-pressed="false">评审</button>
  <main id="main">
    <section id="review-board" hidden>
      <div id="review-source" role="group">
        <button type="button" value="workbench" aria-pressed="true">评审工作台</button>
        <button type="button" value="pr" aria-pressed="false">PR 描述</button>
      </div>
      <button id="review-refresh" type="button">刷新</button>
      <button id="review-run" type="button">变更评审</button>
      <div id="review-status" role="status"></div>
      <div id="review-content"></div>
      <dialog id="review-dialog">
        <h2 id="review-question"></h2>
        <div id="review-choices"></div>
        <button id="review-confirm" type="button">确认</button>
      </dialog>
    </section>
  </main>
  <script src="/markdown.js"></script>
  <script src="/review.js"></script>
  <script>
    window.runs = [];
    window.board = createReviewBoard({
      getJson: async url => window.payloads?.[url] || ({
        path: "s.jsonl",
        version: { key: "demo", branch: "feature", base: "main" },
        requirement: { text: "给列表加分页", source: "e1" },
        changeset: null,
        review: null,
      }),
      session: () => ({ path: "s.jsonl", seq: 1, busy: false }),
      prepare: () => true,
      draft: () => {},
      run: (base, action) => { window.runs.push(action ? base + ":" + action : base); },
    });
  </script>
</body>
</html>`;

async function withBoard(check) {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = http.createServer((req, res) => {
    if (req.url === "/review.js" || req.url === "/markdown.js") {
      res.setHeader("Content-Type", "text/javascript; charset=utf-8");
      fs.createReadStream(path.join(__dirname, "../../src/app/static", req.url)).pipe(res);
      return;
    }
    res.setHeader("Content-Type", "text/html; charset=utf-8");
    res.end(PAGE);
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  let page;
  try {
    page = await launchPage({
      url: `http://127.0.0.1:${server.address().port}/`,
      readyExpression: "typeof window.board !== 'undefined'",
    });
    await check(expression => evaluate(page.cdp, expression));
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
}

test("two tabs keep changeset review on the workbench and hide run on PR description", () =>
  withBoard(async evaluate => {
    const result = await evaluate(`(async () => {
      const wait = () => new Promise(resolve => setTimeout(resolve, 20));
      const run = document.getElementById("review-run");
      document.getElementById("review-tab").click();
      await wait();
      const emptyCopy = document.getElementById("review-content").textContent;
      run.click();
      window.board.reset();
      document.getElementById("review-tab").click();
      await wait();
      document.querySelector('#review-source [value="pr"]').click();
      await wait();
      const prHidden = run.hidden;
      run.click();
      const prRunCount = window.runs.length;
      window.board.reset();
      return {
        runs: window.runs.slice(),
        emptyCopy,
        prHidden,
        prRunCount,
        resetVisible: !run.hidden,
        workbenchPressed: document.querySelector('#review-source [value="workbench"]').getAttribute("aria-pressed"),
        prPressed: document.querySelector('#review-source [value="pr"]').getAttribute("aria-pressed"),
        label: run.textContent.trim(),
      };
    })()`);
    assert.deepEqual(result.runs, ["worktree"]);
    assert.match(result.emptyCopy, /变更评审/);
    assert.equal(result.prHidden, true);
    assert.equal(result.prRunCount, 1);
    assert.equal(result.resetVisible, true);
    assert.equal(result.workbenchPressed, "true");
    assert.equal(result.prPressed, "false");
    assert.equal(result.label, "变更评审");
  }));

test("approve starts the PR task and refuses a stale changeset", () =>
  withBoard(async evaluate => {
    const payloads = {
      '/api/changeset?base=worktree': {
        path: 's.jsonl',
        changeset: { title: '分页', outcomes: [], impact: [], evidence: [] },
      },
      '/api/review?base=worktree': { path: 's.jsonl', files: [] },
      '/api/review?base=pr': { path: 's.jsonl', error: '当前会话还没有成功提交的 PR。' },
    };
    await evaluate(`window.payloads = ${JSON.stringify(payloads)}; document.getElementById('review-tab').click()`);
    const text = () => evaluate(`document.getElementById('review-content').innerText`);
    const click = label => evaluate(`Array.from(document.querySelectorAll('#review-content button'))
      .find(el => el.innerText.includes(${JSON.stringify(label)}) && el.getClientRects().length).click()`);
    assert.match(await text(), /通过后会开始提交、推送并创建 PR/);
    await click('通过评审并提 PR');
    assert.deepEqual(await evaluate('window.runs'), ['worktree:pr']);
    assert.equal(await evaluate(`document.getElementById('review-tab').getAttribute('aria-pressed')`), 'false');
    await evaluate('window.board.reset()');
    await evaluate(`(async () => {
      window.payloads['/api/changeset?base=worktree'].changeset.stale = true;
      document.getElementById('review-tab').click();
      await new Promise(resolve => setTimeout(resolve, 30));
    })()`);
    assert.match(await text(), /变更说明已过期/);
    const disabled = await evaluate(`document.querySelector('#review-content button[disabled]')?.innerText || ''`);
    assert.match(disabled, /通过评审并提 PR/);
    assert.deepEqual(await evaluate('window.runs'), ['worktree:pr']);
  }));

test("workbench keeps changeset evidence and project tree when there is no PR", () =>
  withBoard(async evaluate => {
    const files = [{ path: 'src/list.js', added: 4, deleted: 1 }];
    const payloads = {
      '/api/changeset?base=worktree': {
        path: 's.jsonl', changeset: {
          outcomes: [
            { name: '首页', status: 'pass', expected: '展示列表', actual: '返回第一批', evidence: ['a'] },
            { name: '末页', status: 'fail', expected: '最后三条', actual: '超时', evidence: ['b'] },
          ],
          evidence: [{ id: 'a', outcome: 'passed', label: '检查首页', detail: '20 条记录' }],
          comparisons: [{ title: '加载', before: ['取全表', '截取'], after: ['按页查询'] },
            { title: '导航', before: ['滚动'], after: ['按页跳转'] }],
          impact: [{ name: '订单', scope: 'extra', paths: ['order.js'] }],
          costs: [{ label: '数据量', baseline: '100 条', current: '20 条' }],
        },
        review: { verdict: 'revise', reason: '需要限流', findings: [{ title: '缺少索引', severity: 'high', detail: '查询过慢' }] },
      },
      '/api/review?base=worktree': { path: 's.jsonl', files },
    };
    const text = () => evaluate(`document.getElementById('review-content').innerText`);
    const click = label => evaluate(`Array.from(document.querySelectorAll('#review-content button, #review-content summary'))
      .find(el => el.innerText.includes(${JSON.stringify(label)}) && el.getClientRects().length).click()`);
    await evaluate(`window.payloads = ${JSON.stringify(payloads)}; document.getElementById('review-tab').click()`);
    assert.match(await text(), /最后三条[\s\S]*超时[\s\S]*未核实/);
    assert.doesNotMatch(await text(), /返回第一批|查询过慢/);
    await click('缺少索引');
    assert.match(await text(), /查询过慢/);
    await click('首页');
    assert.match(await text(), /展示列表[\s\S]*返回第一批/);
    assert.doesNotMatch(await text(), /超时|20 条记录/);
    await click('检查首页');
    assert.match(await text(), /20 条记录/);
    await click('订单');
    assert.match(await text(), /order.js/);
    assert.match(await text(), /取全表[\s\S]*截取[\s\S]*按页查询/);
    await click('导航');
    assert.match(await text(), /滚动[\s\S]*按页跳转/);
    assert.doesNotMatch(await text(), /取全表/);
    assert.match(await text(), /项目结构/);
    await evaluate(`(async () => {
      window.payloads['/api/review?base=worktree'].path = 'other.jsonl';
      document.getElementById('review-refresh').click();
      await new Promise(resolve => setTimeout(resolve, 30));
    })()`);
    assert.match(await text(), /无法核对当前目录变更/);
  }));

test("question workbench keeps trial, flow, impact and tree; PR description tab stays raw", () =>
  withBoard(async evaluate => {
    const pr = {
      number: 117, title: 'feat(agent): mark recommended ask_user options', state: 'OPEN', head: 'feat', base: 'main',
      additions: 37, deletions: 12,
      body: '## Why\n只能从选项里选择。\n## What changed\nask_user 新增 recommended，支持自定义输入。\n## Verification\n测试未完成',
      files: [
        { path: 'src/agent/ask_user.py', added: 28, deleted: 10 },
        { path: 'ui/form.js', added: 9, deleted: 2 },
      ],
    };
    await evaluate(`window.payloads = {'/api/review?base=pr': { path:'s.jsonl', pr:${JSON.stringify(pr)} }};
      document.querySelector('#review-tab').click()`);
    const text = () => evaluate(`document.getElementById('review-content').innerText`);
    const click = label => evaluate(`Array.from(document.querySelectorAll('#review-content button, summary'))
      .find(el => el.innerText.includes(${JSON.stringify(label)}) && el.getClientRects().length).click()`);
    const wait = () => new Promise(resolve => setTimeout(resolve, 30));
    assert.match(await text(), /有了备选项，也能自己回答/);
    assert.match(await text(), /推荐不是限制/);
    assert.match(await text(), /试答问题/);
    assert.match(await text(), /回答怎么走/);
    assert.match(await text(), /实际影响/);
    assert.match(await text(), /保持不变/);
    assert.match(await text(), /项目结构/);
    assert.equal(await evaluate(`document.getElementById('review-run').hidden`), true);
    await click('其他（自定义输入）');
    await evaluate(`const field = document.querySelector('[aria-label="模拟自定义回答"]');
      field.value = 'TXT'; field.dispatchEvent(new Event('input'))`);
    await click('模拟提交');
    assert.match(await text(), /模拟回答（未发送）｜TXT/);
    await click('ui/');
    assert.match(await text(), /form.js/);
    await click('改前');
    assert.match(await text(), /只能从列表中选/);
    assert.doesNotMatch(await text(), /模拟回答（未发送）｜TXT/);
    assert.equal(await evaluate(`document.querySelectorAll('.rv-question-options .rv-tag').length`), 0);
    assert.equal(await evaluate(`Array.from(document.querySelectorAll('.rv-question-options button')).some(el => el.innerText.includes('自定义输入'))`), false);
    await click('PR #117');
    assert.match(await text(), /模拟回答（未发送）｜TXT/);
    await click('重新试答');
    assert.doesNotMatch(await text(), /模拟回答（未发送）｜/);
    await evaluate(`document.querySelector('#review-source [value="pr"]').click()`);
    await wait();
    assert.match(await text(), /只能从选项里选择/);
    assert.match(await text(), /支持自定义输入/);
    assert.match(await text(), /测试未完成/);
    assert.doesNotMatch(await text(), /试答问题|本地模拟|实际影响/);
    assert.equal(await evaluate(`document.getElementById('review-run').hidden`), true);
    assert.deepEqual(await evaluate('window.runs'), []);
  }));

test("generic PR workbench still offers highlights and tree, with full PR description on the second tab", () =>
  withBoard(async evaluate => {
    const pr = {
      number: 118, title: '增加分页', state: 'OPEN',
      body: '## Why\n翻页困难\n## What changed\n支持末页\n## Verification\n测试未完成',
      files: [
        { path: 'src/a.js', added: 2, deleted: 3 },
        { path: 'src/b.js', added: 8, deleted: 0 },
        { path: 'img/<svg>.png', added: null, deleted: null },
      ],
    };
    await evaluate(`window.payloads = {'/api/review?base=pr': { path:'s.jsonl', pr:${JSON.stringify(pr)} }};
      document.getElementById('review-tab').click()`);
    const text = () => evaluate(`document.getElementById('review-content').innerText`);
    const click = label => evaluate(`Array.from(document.querySelectorAll('#review-content button, summary'))
      .find(el => el.innerText.includes(${JSON.stringify(label)}) && el.getClientRects().length).click()`);
    const wait = () => new Promise(resolve => setTimeout(resolve, 30));
    assert.match(await text(), /原有问题/);
    assert.match(await text(), /本次改动/);
    await click('原有问题');
    assert.match(await text(), /翻页困难/);
    assert.doesNotMatch(await text(), /支持末页/);
    await click('本次改动');
    assert.match(await text(), /支持末页/);
    await click('查看说明');
    await click('验证');
    assert.match(await text(), /测试未完成/);
    await click('增删排行');
    await click('src');
    assert.match(await text(), /src\/b.js/);
    await click('目录树');
    await click('img');
    assert.match(await text(), /<svg>\.png/);
    assert.equal(await evaluate(`document.querySelector('#review-content svg') === null`), true);
    await evaluate(`document.querySelector('#review-source [value="pr"]').click()`);
    await wait();
    assert.match(await text(), /翻页困难[\s\S]*支持末页[\s\S]*测试未完成/);
    assert.doesNotMatch(await text(), /改动对照|项目结构|本地模拟/);
  }));

test("project tree shows Git paths and rolls nested files up once", () =>
  withBoard(async evaluate => {
    const files = [
      { path: 'README.md', added: 0, deleted: 1 },
      { path: 'src/main.js', added: 5, deleted: 1 },
      { path: 'src/ui/view.js', added: 6, deleted: 2 },
      { path: 'tests/new.js', untracked: true, added: null, deleted: null },
    ];
    const payloads = {
      '/api/changeset?base=worktree': {
        path: 's.jsonl',
        changeset: { title: '目录树', outcomes: [], impact: [], evidence: [] },
      },
      '/api/review?base=worktree': { path: 's.jsonl', files, truncated: true },
      '/api/review?base=pr': { path: 's.jsonl', error: '当前会话还没有成功提交的 PR。' },
    };
    const text = () => evaluate(`document.getElementById('review-content').innerText`);
    const click = label => evaluate(`Array.from(document.querySelectorAll('#review-content button, summary'))
      .find(el => el.innerText.includes(${JSON.stringify(label)}) && el.getClientRects().length).click()`);
    const wait = () => new Promise(resolve => setTimeout(resolve, 30));
    await evaluate(`window.payloads = ${JSON.stringify(payloads)}; document.getElementById('review-tab').click()`);
    assert.match(await text(), /项目结构/);
    assert.match(await text(), /仅显示前 4 个文件/);
    assert.match(await text(), /src\/\s*2 个文件\s*\+11\s*−3/);
    await click('展开全部');
    assert.match(await text(), /view.js/);
    assert.match(await text(), /new.js\s*未跟踪/);
    await click('收起全部');
    assert.doesNotMatch(await text(), /view.js|ui\//);
    await evaluate(`document.querySelector('#review-source [value="pr"]').click()`);
    await wait();
    assert.match(await text(), /当前会话还没有成功提交的 PR/);
  }));
