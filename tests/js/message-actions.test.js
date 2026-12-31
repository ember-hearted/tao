"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");

const ROOT = path.join(__dirname, "..", "..", "src", "app", "static");
const TYPES = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".svg": "image/svg+xml",
};

function startServer() {
  const server = http.createServer((req, res) => {
    const url = new URL(req.url || "/", "http://127.0.0.1");
    if (url.pathname.startsWith("/api/")) {
      res.writeHead(404, { "content-type": "application/json" });
      res.end("{}");
      return;
    }
    const relative = decodeURIComponent(url.pathname === "/" ? "/index.html" : url.pathname);
    const file = path.normalize(path.join(ROOT, relative));
    if (!file.startsWith(ROOT)) {
      res.writeHead(403);
      res.end();
      return;
    }
    fs.readFile(file, (error, data) => {
      if (error) {
        res.writeHead(404);
        res.end();
        return;
      }
      res.writeHead(200, { "content-type": TYPES[path.extname(file)] || "application/octet-stream" });
      res.end(data);
    });
  });
  return new Promise((resolve) => {
    server.listen(0, "127.0.0.1", () => resolve(server));
  });
}

function listen(server) {
  const address = server.address();
  return `http://127.0.0.1:${address.port}/`;
}

function actionSnapshot(selector) {
  return `(() => {
    const row = document.querySelector(${JSON.stringify(selector)});
    const status = row.querySelector('[role="status"]');
    return {
      text: row.textContent.replace(/\\s+/g, " ").trim(),
      status: status ? status.textContent : null,
      statusDisplay: status ? getComputedStyle(status).display : null,
      buttons: [...row.querySelectorAll("button")].map((button) => ({
        label: button.getAttribute("aria-label"),
        tip: button.dataset.tip,
        title: button.getAttribute("title"),
        text: button.textContent.trim(),
        icon: button.querySelector("use")?.getAttribute("href") || "",
        copied: button.dataset.copied || "",
      })),
    };
  })()`;
}

test("refresh during automatic compaction allows sending after the turn", async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof source !== 'undefined' && source && !activityBusy",
    });
    const result = await evaluate(page.cdp, `(async () => {
      const original = window.fetch;
      window.fetch = (url, ...args) => String(url).includes("/api/history")
        ? Promise.resolve(new Response(JSON.stringify({
            path: "A", running: true, compacting: true, messages: [],
          })))
        : original(url, ...args);
      const sent = [];
      postJson = async (url, data) => {
        if (url === "/api/chat") sent.push(data.text);
        return { ok: true, output: "ok" };
      };
      const emit = (type, data = {}) => source.dispatchEvent(new MessageEvent(type, { data: JSON.stringify(data) }));
      const states = [];
      for (const event of ["agent_end", "run_error", "cancelled"]) {
        await loadHistory("A", historySeq);
        const before = compacting;
        if (event === "agent_end") emit("agent_start");
        if (event === "cancelled") emit("run_error", { cancelled: true });
        else emit(event);
        states.push([before, busy, !!chatEl.querySelector('.msg--compaction[data-state="running"]')]);
        inputEl.value = event;
        await sendCurrent();
      }
      return { states, sent };
    })()`);
    assert.deepEqual(result.states, Array(3).fill([true, false, false]));
    assert.deepEqual(result.sent, ["agent_end", "run_error", "cancelled"]);
  } finally {
    if (page) await page.dispose();
    await new Promise(resolve => server.close(resolve));
  }
});

test("manual compaction shows progress, prevents duplicate sends and allows cancellation", async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({ url: listen(server), readyExpression: "typeof source !== 'undefined' && source && !activityBusy" });
    const result = await evaluate(page.cdp, `(async () => {
      const calls = [];
      let finish;
      postJson = async url => {
        calls.push(url);
        if (url === '/api/chat') return new Promise(resolve => { finish = resolve; });
        if (url === '/api/abort') finish({ output: '已取消压缩' });
      };
      inputEl.value = '/compact';
      const pending = sendCurrent();
      const hint = composerHint.textContent;
      const cleared = inputEl.value;
      const card = chatEl.querySelector('.msg--compaction[data-state="running"]')?.textContent || '';
      await sendCurrent();
      inputEl.value = '下一条草稿';
      sendEl.click();
      await pending;
      return { calls, hint, cleared, card, busy, draft: inputEl.value, text: chatEl.textContent };
    })()`);
    assert.deepEqual(result.calls, ['/api/chat', '/api/abort']);
    assert.match(result.hint, /正在压缩/);
    assert.equal(result.cleared, '');
    assert.match(result.card, /正在压缩/);
    assert.equal(result.busy, false);
    assert.equal(result.draft, '下一条草稿');
    assert.equal(result.text, '');
  } finally {
    if (page) await page.dispose();
    await new Promise(resolve => server.close(resolve));
  }
});

test("Worktree follows the session, survives commands and failures, and sends only once", async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({ url: listen(server), readyExpression: "typeof source !== 'undefined' && source && !activityBusy" });
    await page.cdp.send("Emulation.setDeviceMetricsOverride", { width: 320, height: 720, deviceScaleFactor: 1, mobile: true });
    const result = await evaluate(page.cdp, `(async () => {
      const toggle = document.querySelector('#worktree-mode');
      const label = document.querySelector('#git-branch');
      const rail = document.querySelector('.mode-rail');
      const repo = { session:'a', branch:'main', cwd:'/repo', can_create:true };
      let git = repo;
      let approval = null;
      getJson = async () => ({ git, workspace:{path:'/repo'}, pending_interaction:approval });
      await refreshActivity();
      const initial = [label.textContent.trim(), toggle.hidden, toggle.ariaChecked,
        rail.lastElementChild === toggle, rail.scrollWidth <= rail.clientWidth];
      toggle.click();
      const requests = [];
      let reply;
      postJson = async (url, body) => { requests.push([url, body]); return reply(); };
      reply = () => ({ok:true, output:'帮助'});
      await submitMessage('/help');
      const command = [toggle.ariaChecked, busy];
      let resolve;
      reply = () => new Promise(done => { resolve = done; });
      const pending = submitMessage('first');
      inputEl.value = 'later';
      await sendCurrent();
      await submitMessage('duplicate');
      const waiting = [sendEl.disabled, toggle.disabled, inputEl.value, requests.length,
        chatEl.querySelector('[data-delivery=sending] [role=status]').textContent];
      resolve({ok:false});
      await pending;
      reply = () => ({ok:false});
      await sendCurrent();
      const failed = [sendEl.disabled, toggle.disabled, toggle.ariaChecked, busy, inputEl.value];
      let release;
      const overview = getJson;
      getJson = () => new Promise(done => { release = done; });
      const stale = refreshActivity();
      reply = () => ({ok:true});
      await sendCurrent();
      release({git:repo});
      await stale;
      const consumed = [toggle.hidden, toggle.ariaChecked];
      getJson = overview;
      git = {...repo, branch:'feature', worktree:true, can_create:false, cwd:'/tree'};
      approval = {kind:'approval', request_id:'1', tool:'edit', arguments:{}};
      await refreshActivity();
      const changed = [label.textContent.trim(), interactionFields.textContent.includes('/tree'), toggle.hidden];
      setBusy(false);
      await submitMessage('second');
      setBusy(false);
      approval = null;
      git = repo;
      await refreshActivity();
      toggle.click();
      git = {...repo, session:'b'};
      await refreshActivity();
      const switched = toggle.ariaChecked;
      git = {branch:null, can_create:false};
      await refreshActivity();
      return {initial, command, waiting, failed, consumed, changed, switched, requests, hidden:[label.hidden, toggle.hidden]};
    })()`);
    assert.deepEqual(result.initial, ["main", false, "false", true, true]);
    assert.deepEqual(result.command, ["true", false]);
    assert.deepEqual(result.waiting, [true, true, "later", 2, "正在创建 Worktree…"]);
    assert.deepEqual(result.failed, [false, false, "true", false, "later"]);
    assert.deepEqual(result.consumed, [true, "false"]);
    assert.deepEqual(result.changed, ["feature", true, true]);
    assert.equal(result.switched, "false");
    assert.deepEqual(result.hidden, [true, true]);
    const first = { interactive: true, worktree: true, worktree_session: "a" };
    assert.deepEqual(result.requests, [
      ["/api/chat", { text: "/help", ...first }],
      ["/api/chat", { text: "first", ...first }],
      ["/api/chat", { text: "later", ...first }],
      ["/api/chat", { text: "later", ...first }],
      ["/api/chat", { text: "second", interactive: true }],
    ]);
  } finally {
    if (page) await page.dispose();
    await new Promise(resolve => server.close(resolve));
  }
});

test("message actions drop 已发送 and use labeled svg icons", { timeout: 60000 }, async () => {
  const app = fs.readFileSync(path.join(ROOT, "app.js"), "utf8");
  const html = fs.readFileSync(path.join(ROOT, "index.html"), "utf8");
  assert.equal(app.includes("已发送"), false);
  assert.match(html, /id="i-copy"/);
  assert.match(html, /id="i-edit"/);
  assert.match(html, /id="i-resend"/);
  assert.match(html, /id="i-fork"/);
  assert.match(html, /id="i-check"/);

  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      extraArgs: ["--window-size=1280,800"],
      readyExpression: "typeof renderHistory === 'function' && typeof source !== 'undefined' && source !== null",
    });

    const sent = await evaluate(page.cdp, `(() => {
      resetChat();
      const box = appendUser("请继续", [], chatEl, true);
      delivery(box, "sent", "已发送");
      return true;
    })()`);
    assert.equal(sent, true);
    const user = await evaluate(page.cdp, actionSnapshot("#chat .msg--user .message-actions"));
    assert.equal(user.text.includes("已发送"), false);
    assert.equal(user.status, "");
    assert.equal(user.statusDisplay, "none");
    assert.deepEqual(user.buttons, [
      { label: "复制", tip: "复制", title: null, text: "", icon: "#i-copy", copied: "" },
      { label: "重新编辑", tip: "重新编辑", title: null, text: "", icon: "#i-edit", copied: "" },
      { label: "重新发送", tip: "重新发送", title: null, text: "", icon: "#i-resend", copied: "" },
    ]);

    const copiedUser = await evaluate(page.cdp, `(async () => {
      const original = copyText;
      let copied;
      copyText = async text => { copied = text; return true; };
      try {
        const button = chatEl.querySelector('.msg--user button[aria-label="复制"]');
        button.click();
        await Promise.resolve();
        return [copied, button.getAttribute("aria-label")];
      } finally {
        copyText = original;
      }
    })()`);
    assert.deepEqual(copiedUser, ["请继续", "已复制"]);

    const failed = await evaluate(page.cdp, `(() => {
      resetChat();
      const box = appendUser("请继续", [], chatEl, true);
      delivery(box, "failed", "发送未确认，请检查服务连接和会话记录后再重发");
      return true;
    })()`);
    assert.equal(failed, true);
    const failedRow = await evaluate(page.cdp, actionSnapshot("#chat .msg--user .message-actions"));
    assert.match(failedRow.status, /未确认/);
    assert.notEqual(failedRow.statusDisplay, "none");
    assert.equal(failedRow.buttons.length, 3);

    await evaluate(page.cdp, `(() => {
      resetChat();
      viewPath = "/sessions/test.jsonl";
      renderHistory([
        { role: "user", text: "问" },
        { role: "assistant", entry_id: "reply-1", text: "答" },
      ]);
      return true;
    })()`);
    const assistant = await evaluate(page.cdp, actionSnapshot("#chat .turn__body .message-actions"));
    assert.deepEqual(assistant.buttons, [
      { label: "复制", tip: "复制", title: null, text: "", icon: "#i-copy", copied: "" },
      { label: "从此处分支", tip: "从此处分支", title: null, text: "", icon: "#i-fork", copied: "" },
    ]);

    const copied = await evaluate(page.cdp, `(async () => {
      const oldCopy = copyText;
      copyText = async () => true;
      try {
        const button = chatEl.querySelector('.turn__body .message-actions button[aria-label="复制"]');
        button.click();
        await new Promise((resolve) => setTimeout(resolve, 30));
        return {
          label: button.getAttribute("aria-label"),
          tip: button.dataset.tip,
          icon: button.querySelector("use")?.getAttribute("href") || "",
          copied: button.dataset.copied || "",
        };
      } finally {
        copyText = oldCopy;
      }
    })()`);
    assert.deepEqual(copied, {
      label: "已复制",
      tip: "已复制",
      icon: "#i-check",
      copied: "true",
    });

    const restored = await evaluate(page.cdp, `(async () => {
      await new Promise((resolve) => setTimeout(resolve, 1700));
      const button = chatEl.querySelector(".turn__body .message-actions button");
      return {
        label: button.getAttribute("aria-label"),
        tip: button.dataset.tip,
        icon: button.querySelector("use")?.getAttribute("href") || "",
        copied: button.dataset.copied || "",
      };
    })()`);
    assert.deepEqual(restored, {
      label: "复制",
      tip: "复制",
      icon: "#i-copy",
      copied: "",
    });

    const preview = await evaluate(page.cdp, `(async () => {
      resetChat();
      const canvas = document.createElement("canvas");
      const blob = await new Promise(resolve => canvas.toBlob(resolve));
      await addAttachments([new File([blob], "sample.png", {type: "image/png"})]);
      const draft = document.querySelector("#attachments img");
      const open = async thumb => {
        thumb.click();
        const dialog = document.querySelector("#image-lightbox");
        if (!dialog.open) return false;
        const img = dialog.querySelector("img");
        await img.decode();
        const enlarged = img.src === thumb.src && img.width > thumb.width;
        const closed = new Promise(resolve => dialog.addEventListener("close", resolve, {once:true}));
        dialog.querySelector("button").click();
        await closed;
        return enlarged;
      };
      const draftOpened = await open(draft);
      const kept = draft.isConnected;
      document.querySelector('#attachments [aria-label="移除图片"]').click();
      const removed = !draft.isConnected && !document.querySelector("#image-lightbox").open;
      renderHistory([{role:"user", images:[{mime_type:"image/png", data:draft.src.split(",")[1]}]}]);
      const sentOpened = await open(chatEl.querySelector(".msg--user img"));
      return {draftOpened, kept, removed, sentOpened};
    })()`);
    assert.deepEqual(preview, {draftOpened:true, kept:true, removed:true, sentOpened:true});

    const { point, ...badge } = await evaluate(page.cdp, `(() => {
      const row = { path: 'test.jsonl', title: '长标题'.repeat(30), bytes: 200, running: true };
      const url = 'https://github.com/example/test-repo/pull/42';
      const item = sessionRow({ ...row, prs: [{ url, followups: 0 }] });
      sessionList.replaceChildren(item);
      const link = item.querySelector('a');
      const rect = link.getBoundingClientRect();
      return {
        point: { x: rect.x + rect.width / 2, y: rect.y + rect.height / 2 },
        text: link.innerText.trim(), icon: link.querySelector('svg')?.checkVisibility(),
        href: link?.href,
        label: link?.getAttribute('aria-label'),
        separate: link?.closest('button') === null,
        titleKept: item.querySelector('.conv__title').textContent === row.title,
        running: item.querySelector('.conv__meta').textContent,
        plain: sessionRow(row).querySelector('a') === null,
        invalid: sessionRow({ ...row, prs: [{ url: 'javascript:alert(1)', followups: 0 }] }).querySelector('a') === null,
      };
    })()`);
    assert.deepEqual(badge, {
      text: '', icon: true, href: 'https://github.com/example/test-repo/pull/42',
      label: '打开已提交的 PR #42', separate: true, titleKept: true, running: '运行中',
      plain: true, invalid: true,
    });
    await page.cdp.send('Input.dispatchMouseEvent', { type: 'mouseMoved', ...point });
    assert.equal(await evaluate(page.cdp, 'tipEl.checkVisibility() && tipEl.textContent'), 'PR #42');

    const {
      point: multiPoint,
      followedColor,
      freshColor,
      ...prHistory
    } = await evaluate(page.cdp, `(() => {
      const row = { path: 'multi.jsonl', title: '多个 PR', bytes: 200 };
      const first = 'https://github.com/example/test-repo/pull/41';
      const second = 'https://github.com/example/test-repo/pull/42';
      const fresh = sessionRow({ ...row, prs: [{ url: first, followups: 0 }] });
      const multi = sessionRow({ ...row, prs: [{ url: first, followups: 3 }, { url: second, followups: 2 }] });
      const follow = sessionRow({ ...row, prs: [{ url: first, followups: 1 }] });
      const mixed = sessionRow({
        ...row,
        prs: [{ url: 'javascript:alert(1)', followups: 0 }, { url: second, followups: 0 }],
      });
      sessionList.replaceChildren(multi, follow, fresh, mixed);
      const link = multi.querySelector('.conv__pr');
      const freshLink = fresh.querySelector('.conv__pr');
      const rect = link.getBoundingClientRect();
      const followLink = follow.querySelector('.conv__pr');
      const mixedLink = mixed.querySelector('.conv__pr');
      return {
        point: { x: rect.x + rect.width / 2, y: rect.y + rect.height / 2 },
        href: link.href,
        tip: link.dataset.tip,
        followup: link.dataset.followup,
        label: link.getAttribute('aria-label'),
        followFollowup: followLink.dataset.followup,
        followTip: followLink.dataset.tip,
        mixedHref: mixedLink.href,
        mixedTip: mixedLink.dataset.tip,
        mixedFollowup: mixedLink.hasAttribute('data-followup'),
        freshFollowup: freshLink.hasAttribute('data-followup'),
        followedColor: getComputedStyle(link).color,
        freshColor: getComputedStyle(freshLink).color,
        followedDot: getComputedStyle(link, '::after').content !== 'none',
        freshDot: getComputedStyle(freshLink, '::after').content !== 'none',
        empty: sessionRow({ ...row, prs: [] }).querySelector('.conv__pr') === null,
      };
    })()`);
    assert.deepEqual(prHistory, {
      href: 'https://github.com/example/test-repo/pull/42',
      tip: 'PR #41\nPR #42 · 后续 2 轮对话',
      followup: 'true',
      label: '打开最近提交的 PR #42，共 2 个 PR，此后有 2 轮对话',
      followFollowup: 'true',
      followTip: 'PR #41 · 后续 1 轮对话',
      mixedHref: 'https://github.com/example/test-repo/pull/42',
      mixedTip: 'PR #42',
      mixedFollowup: false,
      freshFollowup: false,
      followedDot: true,
      freshDot: false,
      empty: true,
    });
    assert.notEqual(followedColor, freshColor);
    await page.cdp.send('Input.dispatchMouseEvent', { type: 'mouseMoved', ...multiPoint });
    assert.equal(
      await evaluate(page.cdp, 'tipEl.checkVisibility() && tipEl.textContent'),
      'PR #41\nPR #42 · 后续 2 轮对话',
    );

    const reviewTag = await evaluate(page.cdp, `(() => {
      const row = { path: 'review.jsonl', title: '评审会话', bytes: 200 };
      const url = 'https://github.com/example/test-repo/pull/42';
      const item = sessionRow({ ...row, prs: [{ url, followups: 0 }], review_verdict: 'revise' });
      sessionList.replaceChildren(item);
      const tag = item.querySelector('.conv__review');
      return {
        text: tag?.textContent,
        verdict: tag?.dataset.verdict,
        tip: tag?.dataset.tip,
        nextToPr: tag?.previousElementSibling?.classList.contains('conv__pr'),
        plain: sessionRow(row).querySelector('.conv__review') === null,
        invalid: sessionRow({ ...row, review_verdict: 'bogus' }).querySelector('.conv__review') === null,
        labels: ['accept', 'revise', 'reject'].map((verdict) =>
          sessionRow({ ...row, review_verdict: verdict }).querySelector('.conv__review')?.textContent),
      };
    })()`);
    assert.deepEqual(reviewTag, {
      text: '评审 要求修改',
      verdict: 'revise',
      tip: '评审 要求修改',
      nextToPr: true,
      plain: true,
      invalid: true,
      labels: ['评审 接受', '评审 要求修改', '评审 拒绝'],
    });

    const menus = await evaluate(page.cdp, `(() => {
      const row = { path: 'test.jsonl', title: '测试', bytes: 200 };
      const snapshots = [];
      for (const item of [sessionRow(row), sessionRow({ ...row, empty: true })]) {
        sessionList.replaceChildren(item);
        const more = item.querySelector('button[aria-label="更多操作"]');
        more.focus();
        const visible = el => el.checkVisibility({ visibilityProperty: true });
        const actions = () => [...item.querySelectorAll('button:not(.conv__open)')]
          .filter(button => button !== more && visible(button) && !button.disabled)
          .map(button => button.ariaLabel).sort();
        const closed = actions();
        const trigger = visible(more.querySelector('svg')) && !more.disabled;
        const archive = item.querySelector('button[aria-label="归档会话"]');
        const placement = archive ? {
          inMenu: Boolean(archive.closest('.conv__menu')),
          besideMore: archive.parentElement === more.parentElement && archive.nextElementSibling === more,
          hasIcon: visible(archive.querySelector('svg')),
          tip: archive.dataset.tip,
        } : null;
        more.click();
        const open = actions();
        more.click();
        snapshots.push({ trigger, closed, open, afterClose: actions(), placement });
      }
      return snapshots;
    })()`);
    const common = ['复制会话 ID', '打开会话文件', '重命名会话', '升格为领队'].sort();
    assert.deepEqual(menus, [
      {
        trigger: true,
        closed: ['归档会话'],
        open: ['归档会话', ...common].sort(),
        afterClose: ['归档会话'],
        placement: { inMenu: false, besideMore: true, hasIcon: true, tip: '归档会话' },
      },
      { trigger: true, closed: [], open: common, afterClose: [], placement: null },
    ]);

    const openDir = await evaluate(page.cdp, `(async () => {
      const row = { path: 'C:/sessions/test.jsonl', title: '测试', bytes: 200 };
      const item = sessionRow(row);
      sessionList.replaceChildren(item);
      const calls = [];
      const original = postJson;
      postJson = async (url, payload) => { calls.push([url, payload]); };
      item.querySelector('button[aria-label="更多操作"]').click();
      item.querySelector('button[aria-label="打开会话文件"]').click();
      await Promise.resolve();
      postJson = original;
      return calls;
    })()`);
    assert.deepEqual(openDir, [['/api/sessions/open-dir', { path: 'C:/sessions/test.jsonl' }]]);

    const files = await evaluate(page.cdp, `(async () => {
      resetChat();
      fileSession = 'local';
      const calls = [];
      let cancelled = false;
      postJson = async (url, payload, signal) => {
        calls.push([url, payload]);
        if (payload.attachment) return new Promise(resolve => {
          signal.addEventListener('abort', () => { cancelled = true; resolve({}); });
        });
        return { path:payload.path, kind:'text', data:'abc', line:payload.line,
          size:12, offset:payload.line === 1 ? 0 : 3, next_offset:null };
      };
      renderHistory([{role:'user', files:[{name:'sample.txt', id:'ref'}]},
        {role:'assistant', text:'[源码](src/app.js:2:3)'}]);
      if (calls.length || document.querySelector('.file-viewer')) throw Error('提前加载文件');
      chatEl.querySelector('[data-attachment]').click();
      chatEl.querySelector('[data-file-path]').click();
      await Promise.resolve();
      await Promise.resolve();
      const marked = document.querySelector('.file-viewer mark b').textContent;
      document.querySelector('.file-viewer [data-prev]').click();
      await Promise.resolve();
      document.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape'}));
      return { calls, marked, cancelled, closed: !document.querySelector('.file-viewer') };
    })()`);
    const api = '/api/files/preview';
    assert.deepEqual(files, { marked:'c', cancelled:true, closed:true, calls:[
      [api, { attachment:'ref', line:1, offset:0, session_id:'local' }],
      [api, { path:'src/app.js', line:2, offset:0, session_id:'local' }],
      [api, { path:'src/app.js', line:1, offset:0, session_id:'local' }],
    ] });

    const archived = await evaluate(page.cdp, `(async () => {
      const row = { path: 'only.jsonl', title: '唯一会话', bytes: 200 };
      const snapshot = () => [chatEl.textContent, composerEl.hidden, sessionList.childElementCount];
      const calls = [];
      postJson = async url => {
        if (url.startsWith('/api/sessions/')) calls.push(url);
        return { current: null, sessions: [] };
      };
      viewPath = row.path;
      applySessions({ current: row.path, sessions: [row] });
      chatEl.textContent = '旧消息';
      await setArchived(row, true);
      const local = snapshot();
      afterSwitch({ current: row.path, sessions: [row] });
      const visibleAgain = !composerEl.hidden;
      chatEl.textContent = '恢复的消息';
      source.dispatchEvent(new MessageEvent('session_changed', { data: '{"path":null}' }));
      return { calls, local, visibleAgain, remote: [chatEl.textContent, composerEl.hidden] };
    })()`);
    assert.deepEqual(archived, {
      calls: ['/api/sessions/archive'], local: ['', true, 0], visibleAgain: true, remote: ['', true],
    });

    const nativeTitles = await evaluate(page.cdp, `document.body.querySelectorAll("[title]").length`);
    assert.equal(nativeTitles, 0);
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});

test("消息网址可在新标签页打开，折叠只隐藏足够长的内容", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof renderHistory === 'function' && typeof source !== 'undefined' && source !== null",
    });
    const resize = height => page.cdp.send("Emulation.setDeviceMetricsOverride", {
      width: 1280, height, deviceScaleFactor: 1, mobile: false,
    });
    await resize(720);
    const result = await evaluate(page.cdp, `(() => {
      resetChat();
      const fence = String.fromCharCode(96).repeat(3);
      const code = n => [fence, ...Array(n).fill("line"), fence].join("\\n");
      renderHistory([
        {role:"user", text:"打开 https://example.org/path?a=1&b=2。"},
        {role:"assistant", text:["见 http://localhost:8000，或 [这里](https://example.com)",
          code(7), code(8), code(11), code(40)].join("\\n\\n")},
      ]);
      const links = [...chatEl.querySelectorAll("a")].map(a => [a.href, a.target]);
      const blocks = [...chatEl.querySelectorAll("pre")];
      const folded = blocks.map(p => p.scrollHeight > p.clientHeight);
      const buttons = chatEl.querySelectorAll(".fold-toggle").length;
      const long = blocks.at(-1);
      long.nextElementSibling.click();
      const open = long.clientHeight === long.scrollHeight;
      long.nextElementSibling.click();
      return {links, folded, buttons, open, closed: long.clientHeight < long.scrollHeight};
    })()`);
    assert.deepEqual(result.links, [
      ["https://example.org/path?a=1&b=2", "_blank"],
      ["http://localhost:8000/", "_blank"],
      ["https://example.com/", "_blank"],
    ]);
    assert.deepEqual(result.folded, [false, false, true, true]);
    assert.equal(result.buttons, 2);
    assert.ok(result.open && result.closed);
    await resize(1440);
    const afterResize = await evaluate(page.cdp, `(async () => {
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      return chatEl.querySelectorAll(".fold-toggle").length;
    })()`);
    assert.equal(afterResize, 1);
  } finally {
    if (page) await page.dispose();
    await new Promise(resolve => server.close(resolve));
  }
});
