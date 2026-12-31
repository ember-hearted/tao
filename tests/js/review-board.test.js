"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const http = require("node:http");
const fs = require("node:fs");
const path = require("node:path");

const PAGE = `<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><link rel="stylesheet" href="/style.css"><link rel="stylesheet" href="/review.css">
<style>main {display:flex;height:90vh;flex-direction:column} #review-board {width:100%}</style></head>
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
    window.posts = [];
    window.board = createReviewBoard({
      getJson: async url => window.payloads?.[url.replace('&progress=1', '')] || ({
        path: "s.jsonl",
        version: { key: "demo", branch: "feature", base: "main" },
        requirement: { text: "给列表加分页", source: "e1" },
        changeset: null,
        review: null,
      }),
      postJson: async (url, body) => { window.posts.push([url, body]); return { ok: true }; },
      session: () => ({ path: "s.jsonl", seq: 1, busy: false }),
      prepare: () => true,
      draft: () => {},
      run: (base, action) => { window.runs.push(action ? base + ":" + action : base); },
    });
  </script>
</body>
</html>`;

async function withBoard(check, fullPage = false) {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = http.createServer((req, res) => {
    if (fullPage) {
      const url = new URL(req.url, 'http://localhost');
      if (url.pathname === '/api/workspaces') {
        res.setHeader('Content-Type', 'application/json');
        res.end(JSON.stringify({
          can_add: true,
          workspaces: [{ id: 'main', name: 'main', path: '/repo', open: true, running: false }],
        }));
        return;
      }
      const file = url.pathname === '/' ? 'index.html' : path.basename(url.pathname);
      const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.svg': 'image/svg+xml' }[path.extname(file)];
      if (mime) {
        res.setHeader('Content-Type', mime + '; charset=utf-8');
        fs.createReadStream(path.join(__dirname, '../../src/app/static', file)).on('error', () => res.end()).pipe(res);
      } else {
        res.setHeader('Content-Type', 'application/json');
        res.end('{}');
      }
      return;
    }
    if (["/review.js", "/markdown.js", "/style.css", "/review.css"].includes(req.url)) {
      res.setHeader("Content-Type", req.url.endsWith(".css") ? "text/css" : "text/javascript; charset=utf-8");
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
      readyExpression: fullPage ? "typeof source !== 'undefined' && source && !activityBusy" : "typeof window.board !== 'undefined'",
    });
    await check(expression => evaluate(page.cdp, expression));
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
}

test('full Web page keeps the displayed snapshot while the worktree changes during review', () =>
  withBoard(async evaluate => {
    const result = await evaluate(`(async () => {
      const root = document.querySelector('#review-board');
      let started = false, reads = 0, finish = false, snapshots = 0;
      const original = window.fetch;
      window.fetch = async (url, options) => {
        const path = new URL(url, location.href).pathname;
        if (path === '/api/changeset/run') {
          started = true;
          return Response.json({ ok: true });
        }
        if (path === '/api/review') return Response.json({ path: viewPath, files: [{path:'src/main.js', added:3, deleted:1}] });
        if (path !== '/api/changeset') return original(url, options);
        if (started) reads++;
        const run = started ? {status: finish ? 'done' : 'running', stage: finish ? 'done' : 'evidence'} : null;
        if (new URL(url, location.href).searchParams.has('progress')) return Response.json({path: viewPath, run});
        if (started && !finish) snapshots++;
        const key = reads <= 2 ? 'initial' : 'revision' + reads;
        return Response.json({ path: viewPath, version: { key }, requirement: {text:'分页'}, run,
          changeset: finish ? {title:'核对完成'} : null });
      };
      const until = async fn => {
        const end = Date.now() + 6500;
        while (!fn()) {
          if (Date.now() > end) throw Error('未等到评审变化: ' + reads + ' ' + root.innerText);
          await new Promise(resolve => setTimeout(resolve, 25));
        }
      };
      document.querySelector('#review-tab').click();
      await until(() => root.querySelector('.rv-generate'));
      root.querySelector('.rv-generate').click();
      await until(() => root.querySelector('.rv-run'));
      const changes = [];
      const observer = new MutationObserver(events => changes.push(...events.map(e => e.target.className || e.target.id)));
      observer.observe(root, { attributes: true, childList: true, subtree: true });
      await until(() => reads >= 4);
      observer.disconnect();
      const kept = root.innerText.includes('src/');
      finish = true;
      await until(() => root.innerText.includes('核对完成'));
      return {changes, kept, snapshots, finalFiles: root.innerText.includes('src/')};
    })()`);
    assert.deepEqual(result, {changes: [], kept: true, snapshots: 1, finalFiles: true});
  }, true));

test('review uses the selected language without translating user data or triggering generation', () =>
  withBoard(async evaluate => {
    const result = await evaluate(`(async () => {
      const payload = {path:'s.jsonl', review_language:'en', requirement:{text:'保留我的原文'}};
      window.payloads = {'/api/changeset?base=worktree':payload};
      const root = document.getElementById('review-board');
      const refresh = async () => {
        document.getElementById('review-refresh').click();
        await new Promise(resolve => setTimeout(resolve, 30));
        return root.innerText;
      };
      document.getElementById('review-tab').click();
      const empty = await refresh();
      payload.run = {status:'running', stage:'review'};
      const running = await refresh();
      payload.run = {status:'done'};
      payload.changeset = {title:'订单', outcomes:[{name:'首页', status:'pass', expected:'通过', actual:'成功', evidence:['a']}],
        evidence:[{id:'a',kind:'command',outcome:'passed',label:'测试',detail:'原始输出'}]};
      payload.review = {verdict:'accept', reason:'旧结论'};
      const ready = await refresh();
      root.querySelector('.rv-evidence summary').click();
      const evidence = root.innerText;
      payload.review_language = 'zh';
      const chinese = await refresh();
      return {empty, running, ready, evidence, chinese, posts:window.posts};
    })()`);
    assert.match(result.empty, /Refresh[\s\S]*保留我的原文[\s\S]*Generate/);
    assert.match(result.running, /Generating review[\s\S]*Independent review/);
    assert.match(result.ready, /Expected[\s\S]*通过[\s\S]*成功[\s\S]*旧结论/);
    assert.match(result.evidence, /原始输出/);
    assert.match(result.chinese, /刷新[\s\S]*逐项验收[\s\S]*预期/);
    assert.deepEqual(result.posts, []);
  }));

test('changing the output language updates the open PR view without rewriting the PR', () =>
  withBoard(async evaluate => {
    const result = await evaluate(`(async () => {
      const pr = {title:'原始标题', body:'## Why\\n保留原文\\n## What changed\\n- 允许跳转\\n## Verification\\n- [pass] 第一页'};
      window.payloads = {'/api/review?base=pr': {path:'s.jsonl', review_language:'zh', pr}};
      const root = document.querySelector('#review-board');
      const wait = () => new Promise(resolve => setTimeout(resolve, 30));
      document.querySelector('#review-tab').click();
      await wait();
      window.board.setLanguage('en');
      await wait();
      const english = root.innerText;
      document.querySelector('#review-source [value="pr"]').click();
      await wait();
      const description = root.innerText;
      window.board.setLanguage('auto');
      await wait();
      return {english, description, chinese:root.innerText, posts:window.posts};
    })()`);
    assert.match(result.english, /Review workbench[\s\S]*原始标题[\s\S]*Change comparison[\s\S]*Test results/);
    assert.match(result.description, /PR description[\s\S]*保留原文/);
    assert.match(result.chinese, /评审工作台[\s\S]*PR 描述/);
    assert.deepEqual(result.posts, []);
  }));

test("empty workbench shows one centered generate button that starts the builtin reviewer", () =>
  withBoard(async evaluate => {
    const result = await evaluate(`(async () => {
      const wait = () => new Promise(resolve => setTimeout(resolve, 20));
      const run = document.getElementById("review-run");
      document.getElementById("review-tab").click();
      await wait();
      const emptyCopy = document.getElementById("review-content").textContent;
      const topHidden = run.hidden;
      window.board.updated();
      window.board.updated();
      document.getElementById('review-refresh').click();
      await wait();
      const beforeClick = window.posts.length;
      const cta = Array.from(document.querySelectorAll('#review-content button'))
        .find(el => el.innerText.includes("生成变更说明与评审"));
      cta.click();
      cta.click();
      await wait();
      window.board.reset();
      document.getElementById("review-tab").click();
      await wait();
      document.querySelector('#review-source [value="pr"]').click();
      await wait();
      const prHidden = run.hidden;
      window.board.reset();
      return {
        beforeClick, posts: window.posts.slice(),
        runs: window.runs.slice(),
        emptyCopy,
        topHidden,
        prHidden,
        resetVisible: !run.hidden,
        workbenchPressed: document.querySelector('#review-source [value="workbench"]').getAttribute("aria-pressed"),
        prPressed: document.querySelector('#review-source [value="pr"]').getAttribute("aria-pressed"),
      };
    })()`);
    assert.equal(result.beforeClick, 0);
    assert.deepEqual(result.posts, [["/api/changeset/run", { base: "worktree", action: "review" }]]);
    assert.deepEqual(result.runs, []);
    assert.match(result.emptyCopy, /生成变更说明与评审/);
    assert.equal(result.topHidden, true);
    assert.equal(result.prHidden, true);
    assert.equal(result.resetVisible, true);
    assert.equal(result.workbenchPressed, "true");
    assert.equal(result.prPressed, "false");
  }));

test("running review shows stage progress and reloads when it finishes", () =>
  withBoard(async evaluate => {
    const payloads = {
      '/api/changeset?base=worktree': {
        path: 's.jsonl',
        version: { key: 'demo' },
        requirement: { text: '给列表加分页', source: 'e1' },
        changeset: null,
        review: null,
        run: { status: 'running', stage: 'changeset', base: 'worktree', review_only: false },
      },
      '/api/review?base=worktree': { path: 's.jsonl', files: [] },
      '/api/review?base=pr': { path: 's.jsonl', error: '当前会话还没有成功提交的 PR。' },
    };
    const text = () => evaluate(`document.getElementById('review-content').innerText`);
    await evaluate(`window.payloads = ${JSON.stringify(payloads)}; document.getElementById('review-tab').click()`);
    const running = await text();
    assert.match(running, /正在生成评审/);
    assert.match(running, /收集改动证据[\s\S]*记录变更说明[\s\S]*独立评审/);
    assert.equal(await evaluate(`document.querySelectorAll('#review-content .rv-run-step.is-done').length`), 1);
    assert.equal(await evaluate(`document.querySelectorAll('#review-content .rv-run-step.is-current').length`), 1);
    assert.equal(await evaluate(`document.querySelector('#review-content .rv-run-track').getAttribute('aria-valuenow')`), '1');
    const stability = await evaluate(`(async () => {
      const section = document.querySelector('.rv-run');
      let removals = 0;
      const observer = new MutationObserver(events => {
        for (const e of events) removals += e.removedNodes.length;
      });
      observer.observe(document.querySelector('#review-content'), {childList: true, subtree: true});
      await new Promise(resolve => setTimeout(resolve, 950));
      observer.disconnect();
      return {removals, same: section.isConnected, posts: window.posts.length};
    })()`);
    assert.deepEqual(stability, {removals: 0, same: true, posts: 0});
    await evaluate(`(async () => {
      const payload = window.payloads['/api/changeset?base=worktree'];
      window.progress = document.querySelector('.rv-run');
      payload.run.stage = 'review';
      payload.changeset = { title: '分页', outcomes: [], impact: [], evidence: [] };
      await new Promise(resolve => setTimeout(resolve, 950));
    })()`);
    assert.match(await text(), /分页/);
    assert.equal(await evaluate(`window.progress.isConnected && document.querySelector('.is-current').innerText.includes('独立评审')`), true);
    assert.doesNotMatch(await text(), /通过评审并提 PR/);
    await evaluate(`(async () => {
      const payload = window.payloads['/api/changeset?base=worktree'];
      payload.run = { status: 'done', stage: 'done', base: 'worktree', review_only: false };
      payload.changeset = { title: '分页', outcomes: [], impact: [], evidence: [] };
      payload.review = { verdict: 'accept', reason: '一致', findings: [] };
      await new Promise(resolve => setTimeout(resolve, 900));
    })()`);
    assert.match(await text(), /分页/);
    assert.doesNotMatch(await text(), /正在生成评审/);
  }));

test("review-only polling preserves the selected scenario, scroll and trial through completion", () =>
  withBoard(async evaluate => {
    const data = {
      path: 's.jsonl', changeset: { title: '试用', outcomes: [
        { name: '首页', status: 'pass' }, { name: '末页', status: 'unknown', try_steps: ['跳到最后一页'] },
      ] },
      run: { status: 'running', stage: 'evidence', review_only: true },
    };
    const result = await evaluate(`(async () => {
      const board = document.querySelector('#review-board');
      board.style.flex = '0 0 260px';
      const data = ${JSON.stringify(data)};
      window.payloads = { '/api/changeset?base=worktree': data };
      document.getElementById('review-tab').click();
      const until = async fn => {
        for (let n = 0; n < 100 && !fn(); n++) await new Promise(resolve => setTimeout(resolve, 25));
        if (!fn()) throw Error('未等到阶段变化');
      };
      await until(() => board.querySelector('.rv-trial input'));
      const trial = board.querySelector('.rv-trial input');
      trial.click();
      board.scrollTop = 80;
      const stages = board.querySelector('.rv-run').innerText;
      data.run.stage = 'review';
      await until(() => board.querySelector('.is-current')?.innerText.includes('独立评审'));
      const scroll = board.scrollTop;
      data.run.status = 'done';
      data.review = {verdict: 'accept', reason: '评审结束'};
      await until(() => board.innerText.includes('评审结束'));
      return { stages, scroll, kept: trial.isConnected && trial.checked, posts: window.posts.length };
    })()`);
    assert.doesNotMatch(result.stages, /记录变更说明/);
    assert.equal(result.scroll, 80);
    assert.equal(result.kept, true);
    assert.equal(result.posts, 0);
  }));

test('review ignores progress from a different session and never starts a new review', () =>
  withBoard(async evaluate => {
    const result = await evaluate(`(async () => {
      const data = { path: 's.jsonl', session_id: 'first', run: {status:'running', stage:'evidence'} };
      window.payloads = { '/api/changeset?base=worktree': data };
      document.querySelector('#review-tab').click();
      await new Promise(resolve => setTimeout(resolve, 40));
      window.payloads['/api/changeset?base=worktree'] = {path:'s.jsonl', session_id:'second',
        run: {status:'done'}, changeset: {title:'其他会话'}};
      await new Promise(resolve => setTimeout(resolve, 950));
      return { status:document.querySelector('#review-status').innerText,
        body:document.querySelector('#review-content').innerText, posts:window.posts };
    })()`);
    assert.match(result.status, /会话已变化/);
    assert.doesNotMatch(result.body, /其他会话/);
    assert.deepEqual(result.posts, []);
  }));

test("failed review shows the reason and a retry button", () =>
  withBoard(async evaluate => {
    const payloads = {
      '/api/changeset?base=worktree': {
        path: 's.jsonl',
        version: { key: 'demo' },
        requirement: { text: '给列表加分页', source: 'e1' },
        changeset: null,
        review: null,
        run: { status: 'failed', stage: 'evidence', base: 'worktree', review_only: false, error: '评审员没有留下最新的变更说明' },
      },
      '/api/review?base=worktree': { path: 's.jsonl', files: [] },
      '/api/review?base=pr': { path: 's.jsonl', error: '当前会话还没有成功提交的 PR。' },
    };
    await evaluate(`window.payloads = ${JSON.stringify(payloads)}; document.getElementById('review-tab').click()`);
    const text = () => evaluate(`document.getElementById('review-content').innerText`);
    assert.match(await text(), /上次生成失败 · 评审员没有留下最新的变更说明/);
    const retry = await evaluate(`document.querySelector('#review-content .rv-generate').innerText`);
    assert.match(retry, /重新生成/);
    await evaluate(`document.querySelector('#review-content .rv-generate').click()`);
    assert.deepEqual(await evaluate('window.posts'), [["/api/changeset/run", { base: "worktree", action: "review" }]]);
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

test("workbench links requirements to observed results, trials, evidence and impact", () =>
  withBoard(async evaluate => {
    const files = [{ path: 'src/list.js', added: 4, deleted: 1 }];
    const payloads = {
      '/api/changeset?base=worktree': {
        path: 's.jsonl', requirement: { text: '给列表加分页', source: 'e1' }, changeset: {
          title: '分页',
          goal: '让订单列表可以按页慢慢加载',
          implementation: { summary: '改写列表查询', steps: ['读取分页参数', '按页查询数据', '渲染导航'] },
          outcomes: [
            { name: '首页', status: 'pass', expected: '展示列表', actual: '返回第一批', evidence: ['a'],
              comparison: '导航', try_steps: ['打开订单列表', '选择第一页'] },
            { name: '末页', status: 'fail', expected: '最后三条', actual: '超时', evidence: ['b'] },
          ],
          evidence: [{ id: 'a', kind: 'command', outcome: 'passed', label: '检查首页', detail: '20 条记录' }],
          comparisons: [{ title: '加载', before: ['取全表', '截取'], after: ['按页查询'] },
            { title: '导航', before: ['滚动'], after: ['按页跳转'] }],
          impact: [{ name: '订单', scope: 'extra', paths: ['src/list.js'], note: '改了默认排序' }],
          costs: [{ label: '数据量', baseline: '100 条', current: '20 条' }],
          reuse: [{ name: '分页组件', reused: true }],
        },
        review: { verdict: 'revise', reason: '需要限流', findings: [{ title: '缺少索引', severity: 'high', detail: '查询过慢' }] },
      },
      '/api/review?base=worktree': { path: 's.jsonl', files },
    };
    const text = () => evaluate(`document.getElementById('review-content').innerText`);
    const click = label => evaluate(`Array.from(document.querySelectorAll('#review-content button, #review-content summary'))
      .find(el => el.innerText.includes(${JSON.stringify(label)}) && el.getClientRects().length).click()`);
    await evaluate(`window.payloads = ${JSON.stringify(payloads)}; document.getElementById('review-tab').click()`);
    const first = await text();
    const order = ['让订单列表可以按页慢慢加载', '实现路径', '前后对照', '逐项验收', '成本变化', '项目结构变化', '独立评审']
      .map(label => first.indexOf(label));
    assert.ok(order.every(index => index >= 0), `missing section in ${first}`);
    assert.deepEqual(order, [...order].sort((a, b) => a - b));
    assert.doesNotMatch(first, /给列表加分页|智能体评分/);
    await click('核对需求原文');
    assert.match(await text(), /给列表加分页/);
    assert.match(first, /AI 判定达成\s*1 \/ 2[\s\S]*有命令结果\s*1 \/ 2/);
    assert.match(first, /读取分页参数[\s\S]*按页查询数据[\s\S]*渲染导航/);
    assert.match(first, /最后三条[\s\S]*超时[\s\S]*未找到证据 · b/);
    assert.match(first, /数据量[\s\S]*100 条[\s\S]*20 条/);
    assert.match(first, /含需求外改动[\s\S]*改了默认排序/);
    assert.match(first, /需要限流[\s\S]*缺少索引/);
    await click('缺少索引');
    assert.match(await text(), /查询过慢/);
    assert.equal(await evaluate(`document.querySelector('.rv-footer .rv-primary').innerText`), '要求修改');
    const compareText = () => evaluate(`document.querySelector('#review-content .rv-compare').innerText`);
    assert.match(await compareText(), /取全表[\s\S]*截取[\s\S]*按页查询/);
    await click('改前');
    assert.match(await compareText(), /取全表/);
    assert.doesNotMatch(await compareText(), /按页查询/);
    await click('并排');
    assert.equal(await evaluate(`document.querySelector('#review-content .rv-after').hidden`), false);
    assert.match(await compareText(), /按页查询/);
    await click('首页');
    assert.match(await text(), /展示列表[\s\S]*返回第一批[\s\S]*滚动[\s\S]*按页跳转/);
    await click('检查首页');
    assert.match(await text(), /20 条记录/);
    await evaluate(`document.querySelector('.rv-trial input').click()`);
    await click('末页');
    assert.doesNotMatch(await text(), /20 条记录|选择第一页/);
    await click('首页');
    assert.equal(await evaluate(`document.querySelector('.rv-trial input').checked`), true);
    assert.deepEqual(await evaluate('window.posts'), []);
    for (const width of [1080, 360]) {
      const fits = await evaluate(`(() => {
        const board = document.querySelector('#review-board');
        board.style.width = '${width}px';
        return board.scrollWidth <= board.clientWidth;
      })()`);
      assert.ok(fits, `workbench overflow at ${width}px`);
    }
    await click('目录树');
    assert.match(first, /src\//);
    assert.match(first, /\+4/);
    assert.match(first, /−1/);
    await click('展开全部');
    assert.match(await text(), /list\.js/);
    await evaluate(`(async () => {
      window.payloads['/api/review?base=worktree'].path = 'other.jsonl';
      document.getElementById('review-refresh').click();
      await new Promise(resolve => setTimeout(resolve, 30));
    })()`);
    assert.match(await text(), /无法核对当前目录变更/);
  }));

test("question workbench keeps trial, flow and compact summary; PR description tab stays raw", () =>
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
    assert.match(await text(), /src\//);
    assert.match(await text(), /ui\//);
    assert.equal(await evaluate(`document.getElementById('review-run').hidden`), true);
    await click('其他（自定义输入）');
    await evaluate(`const field = document.querySelector('[aria-label="模拟自定义回答"]');
      field.value = 'TXT'; field.dispatchEvent(new Event('input'))`);
    await click('模拟提交');
    assert.match(await text(), /模拟回答（未发送）｜TXT/);
    await click('ui/');
    assert.match(await text(), /form\.js/);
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

test("generic PR workbench shows requirement, toggleable change diagram, compact verify and dirs", () =>
  withBoard(async evaluate => {
    const pr = {
      number: 118, title: '增加分页', state: 'OPEN',
      body: '## Why\n翻页困难\n## What changed\n- 支持末页\n- 新增分页按钮\n## Verification\n测试未完成',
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
    const initial = await text();
    assert.match(initial, /翻页困难/);
    assert.match(initial, /改动对照/);
    assert.match(initial, /测试未完成/);
    assert.match(initial, /未验证/);
    assert.equal(await evaluate(`
      Array.from(document.querySelectorAll('#review-content svg.rv-steps text')).map(el => el.textContent).join('|')
    `).then(value => /支持末页[\s\S]*新增分页按钮/.test(value)), true);
    assert.match(initial, /项目结构变化/);
    assert.match(initial, /目录树/);
    assert.match(initial, /增删排行/);
    assert.equal(await evaluate(`document.querySelectorAll('#review-content svg.rv-pie').length`), 1);
    await click('原有问题');
    assert.match(await text(), /翻页困难/);
    assert.equal(await evaluate(`document.querySelectorAll('#review-content svg.rv-steps').length`), 0);
    assert.doesNotMatch(await text(), /支持末页/);
    await click('本次改动');
    assert.equal(await evaluate(`document.querySelectorAll('#review-content svg.rv-steps').length`), 1);
    await click('增删排行');
    await click('src');
    assert.match(await text(), /src\/b\.js/);
    await click('目录树');
    await click('img');
    assert.match(await text(), /<svg>\.png/);
    assert.equal(await evaluate(`document.querySelector('.rv-tree svg') === null`), true);
    await evaluate(`document.querySelector('#review-source [value="pr"]').click()`);
    await wait();
    assert.match(await text(), /翻页困难[\s\S]*支持末页[\s\S]*测试未完成/);
    assert.doesNotMatch(await text(), /改动对照|项目结构|本地模拟/);
  }));

test("multi-requirement PR shows breadcrumbs and focuses one requirement per page", () =>
  withBoard(async evaluate => {
    const pr = {
      number: 119, title: '分页与导出', state: 'OPEN',
      body: [
        '## Why',
        '### 分页',
        '翻页困难',
        '### 导出',
        '需要导出报表',
        '## What changed',
        '### 分页',
        '- 支持末页',
        '### 导出',
        '- 新增导出按钮',
        '## Verification',
        '- [pass] 分页',
        '- [fail] 导出',
      ].join('\n'),
      files: [{ path: 'src/list.js', added: 5, deleted: 1 }],
    };
    await evaluate(`window.payloads = {'/api/review?base=pr': { path:'s.jsonl', pr:${JSON.stringify(pr)} }};
      document.getElementById('review-tab').click()`);
    const text = () => evaluate(`document.getElementById('review-content').innerText`);
    const click = label => evaluate(`Array.from(document.querySelectorAll('#review-content button, summary'))
      .find(el => el.innerText.includes(${JSON.stringify(label)}) && el.getClientRects().length).click()`);
    const crumbs = await evaluate(`Array.from(document.querySelectorAll('#review-content .rv-breadcrumb button')).map(el => el.innerText)`);
    assert.deepEqual(crumbs, ['全部', '分页', '导出']);
    const first = await text();
    assert.match(first, /翻页困难/);
    assert.match(first, /支持末页/);
    assert.doesNotMatch(first, /需要导出报表|新增导出按钮/);
    await click('导出');
    const second = await text();
    assert.match(second, /需要导出报表/);
    assert.match(second, /新增导出按钮/);
    assert.doesNotMatch(second, /翻页困难|支持末页/);
    await click('全部');
    const overview = await text();
    assert.match(overview, /需求列表/);
    assert.match(overview, /翻页困难[\s\S]*需要导出报表/);
    assert.match(overview, /项目结构/);
    assert.match(overview, /src\//);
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
        changeset: { title: '目录汇总', outcomes: [], impact: [], evidence: [] },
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
    assert.match(await text(), /view\.js/);
    assert.match(await text(), /new\.js\s*未跟踪/);
    await click('收起全部');
    assert.doesNotMatch(await text(), /view\.js|ui\//);
    await evaluate(`document.querySelector('#review-source [value="pr"]').click()`);
    await wait();
    assert.match(await text(), /当前会话还没有成功提交的 PR/);
  }));
