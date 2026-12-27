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
const RAW_TYPES = {
  ".png": "image/png",
  ".pdf": "application/pdf",
  ".mp3": "audio/mpeg",
  ".mp4": "video/mp4",
};
const PNG = Buffer.from(
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAAAAAA6fptVAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg==",
  "base64",
);

function startServer() {
  const server = http.createServer((req, res) => {
    const url = new URL(req.url || "/", "http://127.0.0.1");
    if (url.pathname === "/api/files/raw") {
      const extension = path.extname(url.searchParams.get("path") || "");
      const data = extension === ".png" ? PNG : Buffer.from("raw");
      res.writeHead(200, {
        "content-type": RAW_TYPES[extension] || "application/octet-stream",
        "content-length": data.length,
      });
      res.end(data);
      return;
    }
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

const READY = "typeof renderHistory === 'function' && typeof source !== 'undefined' && source !== null";

function renderMessages() {
  return `(() => {
    resetChat();
    fileSession = 'local';
    renderHistory([
      { role: 'user', files: [{ name: 'sample.txt', id: 'ref' }] },
      { role: 'assistant', text: '看 [源码](src/app.js:2:3) 这里' },
    ]);
    const menu = document.querySelector('.file-open-menu');
    return {
      tag: menu.tagName,
      className: menu.className,
      role: menu.getAttribute('role'),
      hidden: menu.hidden,
      titles: document.body.querySelectorAll('[title]').length,
      triggers: [...chatEl.querySelectorAll('button[data-file-path],button[data-attachment]')]
        .map((button) => button.tagName),
    };
  })()`;
}

test("file paths show a floating open-location menu on hover, focus and keyboard", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({ url: listen(server), readyExpression: READY });
    await page.cdp.send("Emulation.setFocusEmulationEnabled", { enabled: true });
    const setup = await evaluate(page.cdp, renderMessages());
    assert.deepEqual(setup, {
      tag: "SPAN",
      className: "file-open-menu",
      role: "toolbar",
      hidden: true,
      titles: 0,
      triggers: ["BUTTON", "BUTTON"],
    });

    const hover = await evaluate(page.cdp, `(async () => {
      const menu = document.querySelector('.file-open-menu');
      const link = chatEl.querySelector('button[data-file-path]');
      const before = link.getBoundingClientRect();
      const code = link.parentElement;
      const codeBefore = code.getBoundingClientRect();
      link.dispatchEvent(new PointerEvent('pointerover', { bubbles: true }));
      const after = link.getBoundingClientRect();
      const menuRect = menu.getBoundingClientRect();
      const shown = {
        hidden: menu.hidden,
        inBody: menu.parentElement === document.body,
        fixed: getComputedStyle(menu).position,
        text: menu.querySelector('button').textContent,
        path: menu.querySelector('.file-open-path').textContent,
        near: Math.abs(menuRect.left - after.left) <= 2 && Math.abs(menuRect.top - (after.bottom + 6)) <= 2,
        insideViewport: menuRect.left >= 0 && menuRect.right <= innerWidth
          && menuRect.top >= 0 && menuRect.bottom <= innerHeight,
        layout: [before.top, before.left, before.width, before.height, codeBefore.height],
        afterLayout: [after.top, after.left, after.width, after.height, code.getBoundingClientRect().height],
      };
      link.dispatchEvent(new PointerEvent('pointerout', { bubbles: true, relatedTarget: menu.querySelector('button') }));
      await new Promise((resolve) => setTimeout(resolve, 240));
      const keptInMenu = !menu.hidden;
      const button = menu.querySelector('button');
      button.dispatchEvent(new PointerEvent('pointerout', { bubbles: true, relatedTarget: document.body }));
      await new Promise((resolve) => setTimeout(resolve, 60));
      const stillShownDuringDelay = !menu.hidden;
      await new Promise((resolve) => setTimeout(resolve, 220));
      return { shown, keptInMenu, stillShownDuringDelay, hiddenAfterLeave: menu.hidden };
    })()`);
    assert.deepEqual(hover.shown, {
      hidden: false,
      inBody: true,
      fixed: "fixed",
      text: "打开所在位置",
      path: "src/app.js:2:3",
      near: true,
      insideViewport: true,
      layout: hover.shown.layout,
      afterLayout: hover.shown.layout,
    });
    assert.equal(hover.keptInMenu, true);
    assert.equal(hover.stillShownDuringDelay, true);
    assert.equal(hover.hiddenAfterLeave, true);

    const keyboard = await evaluate(page.cdp, `(async () => {
      const menu = document.querySelector('.file-open-menu');
      const link = chatEl.querySelector('button[data-file-path]');
      link.focus();
      const focused = { hidden: menu.hidden, active: document.activeElement === link };
      const button = menu.querySelector('button');
      link.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true }));
      const reachable = document.activeElement === button && !menu.hidden;
      await new Promise((resolve) => setTimeout(resolve, 240));
      const keptOnFocus = !menu.hidden && document.activeElement === button;
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
      const escaped = { hidden: menu.hidden, focusBack: document.activeElement === link };
      document.activeElement.blur();
      link.focus();
      const reshown = !menu.hidden;
      const filler = document.createElement('div');
      filler.style.height = '1200px';
      chatEl.append(filler);
      threadScroll.scrollTop = 40;
      threadScroll.dispatchEvent(new Event('scroll'));
      const scrolled = menu.hidden;
      filler.remove();
      threadScroll.scrollTop = 0;
      link.dispatchEvent(new PointerEvent('pointerover', { bubbles: true }));
      const shownAgain = !menu.hidden;
      fileViewer.close();
      return { focused, reachable, keptOnFocus, escaped, reshown, scrolled, shownAgain, closed: menu.hidden };
    })()`);
    assert.deepEqual(keyboard, {
      focused: { hidden: false, active: true },
      reachable: true,
      keptOnFocus: true,
      escaped: { hidden: true, focusBack: true },
      reshown: true,
      scrolled: true,
      shownAgain: true,
      closed: true,
    });

    const actions = await evaluate(page.cdp, `(async () => {
      const menu = document.querySelector('.file-open-menu');
      const button = menu.querySelector('button');
      const status = menu.querySelector('[role="status"]');
      const pathLink = chatEl.querySelector('button[data-file-path]');
      const fileChip = chatEl.querySelector('button[data-attachment]');
      const calls = [];
      let openReply = () => ({ ok: true });
      let previewCalls = 0;
      postJson = async (url, payload) => {
        calls.push([url, payload]);
        if (url === '/api/files/open') return openReply(payload);
        previewCalls += 1;
        return { path: payload.path || 'sample.txt', kind: 'text', data: 'abc', size: 12,
          mime: 'text/plain', line: 1, offset: 0, next_offset: null };
      };
      pathLink.click();
      const previewOpened = !!document.querySelector('.file-viewer');
      const hiddenOnPreview = menu.hidden;
      fileViewer.close();

      pathLink.dispatchEvent(new PointerEvent('pointerover', { bubbles: true }));
      let releaseOpen;
      openReply = () => new Promise((resolve) => { releaseOpen = resolve; });
      button.click();
      const pending = [button.disabled, button.textContent, status.textContent];
      releaseOpen({ ok: true });
      await new Promise((resolve) => setTimeout(resolve, 30));
      const success = {
        text: button.textContent,
        visible: !menu.hidden,
        status: status.textContent,
        error: status.classList.contains('error'),
      };
      await new Promise((resolve) => setTimeout(resolve, 700));
      const autoHidden = menu.hidden;

      fileChip.dispatchEvent(new PointerEvent('pointerover', { bubbles: true }));
      openReply = async () => { throw new Error('没有可用的桌面打开方式'); };
      button.click();
      await new Promise((resolve) => setTimeout(resolve, 30));
      const failed = {
        disabled: button.disabled,
        text: button.textContent,
        status: status.textContent,
        error: status.classList.contains('error'),
        color: getComputedStyle(status).color,
        visible: !menu.hidden,
      };

      openReply = async () => ({ ok: true });
      button.click();
      await new Promise((resolve) => setTimeout(resolve, 30));
      const retried = button.textContent;
      await new Promise((resolve) => setTimeout(resolve, 700));
      return { calls, previewOpened, hiddenOnPreview, previewCalls, pending, success,
        autoHidden, failed, retried, retryHidden: menu.hidden };
    })()`);
    assert.deepEqual(actions.calls, [
      ["/api/files/preview", { path: "src/app.js", line: 2, offset: 0, session_id: "local" }],
      ["/api/files/open", { path: "src/app.js", folder: true, session_id: "local" }],
      ["/api/files/open", { attachment: "ref", folder: true, session_id: "local" }],
      ["/api/files/open", { attachment: "ref", folder: true, session_id: "local" }],
    ]);
    assert.equal(actions.previewOpened, true);
    assert.equal(actions.hiddenOnPreview, true);
    assert.equal(actions.previewCalls, 1);
    assert.deepEqual(actions.pending, [true, "正在打开…", ""]);
    assert.deepEqual(actions.success, { text: "已打开所在位置", visible: true, status: "", error: false });
    assert.equal(actions.autoHidden, true);
    assert.deepEqual(actions.failed, {
      disabled: false,
      text: "重试",
      status: "没有可用的桌面打开方式",
      error: true,
      color: actions.failed.color,
      visible: true,
    });
    assert.notEqual(actions.failed.color, "");
    assert.equal(actions.retried, "已打开所在位置");
    assert.equal(actions.retryHidden, true);

    await page.cdp.send("Emulation.setDeviceMetricsOverride", {
      width: 320, height: 720, deviceScaleFactor: 1, mobile: true,
    });
    const narrow = await evaluate(page.cdp, `(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50));
      const menu = document.querySelector('.file-open-menu');
      const chip = chatEl.querySelector('button[data-attachment]');
      chip.scrollIntoView();
      const before = chip.getBoundingClientRect();
      chip.dispatchEvent(new PointerEvent('pointerover', { bubbles: true }));
      const rect = menu.getBoundingClientRect();
      const after = chip.getBoundingClientRect();
      const result = {
        hidden: menu.hidden,
        path: menu.querySelector('.file-open-path').textContent,
        inside: rect.left >= 0 && rect.right <= innerWidth && rect.top >= 0 && rect.bottom <= innerHeight,
        near: rect.left <= after.right && rect.right >= after.left,
        unchanged: before.top === after.top && before.left === after.left && before.width === after.width,
      };
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
      return { ...result, closed: menu.hidden, titles: document.body.querySelectorAll('[title]').length };
    })()`);
    assert.deepEqual(narrow, {
      hidden: false,
      path: "sample.txt",
      inside: true,
      near: true,
      unchanged: true,
      closed: true,
      titles: 0,
    });
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});

test("viewer resolves choices, routes canonical refs and suppresses stale or repeated launches", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({ url: listen(server), readyExpression: READY });
    const result = await evaluate(page.cdp, `(async () => {
      const container = document.createElement('div');
      const link = document.createElement('button');
      link.dataset.filePath = 'alias';
      link.dataset.line = '12';
      container.append(link);
      document.body.append(container);
      let reply, opener, settings = 0;
      const calls = [];
      const viewer = createFileViewer({
        container,
        request: async (ref, signal) => { calls.push(ref); return reply(ref, signal); },
        open: async ref => { calls.push(ref); return opener?.(ref); },
        rawUrl: ref => { calls.push(ref); return '/api/files/raw?path=test.png'; },
        settings: () => settings++,
      });
      const tick = () => new Promise(resolve => setTimeout(resolve, 0));
      const menu = [...document.querySelectorAll('.file-open-menu')].at(-1);
      const panel = selector => document.querySelector('.file-viewer ' + selector);
      const context = async selector => {
        const event = new MouseEvent('contextmenu', { bubbles: true, cancelable: true });
        link.dispatchEvent(event);
        if (!event.defaultPrevented || menu.hidden || menu.querySelector('.fv-options').hidden) throw Error('context');
        menu.querySelector(selector).click();
        await tick();
      };
      const click = async element => { element.click(); await tick(); };
      const choices = { kind: 'choices', choices: [{ path: 'src/file' }, { attachment: 'key', name: 'report' }] };
      const binary = { kind: 'binary', data: '4142ff', size: 3, path: 'bytes', auto_fallback: true };
      const preferred = { kind: 'external', ref: { path: 'real' }, path: 'real' };
      const output = {};
      output.paths = ['probe.txt', 'temp/probe.txt', './temp/probe.txt'].map(path => {
        const entry = buildTool({ name: 'write', args: { path, temporary: true } });
        return entry.box.querySelector('[data-file-path]').dataset.filePath;
      });
      reply = () => ({ kind: 'text', data: 'standalone', line: 2, path: 'demo.py', size: 10, next_offset: null });
      viewer.open({ path: 'demo.py', line: 2 });
      await tick();
      output.standalone = [panel('.fv-source mark').textContent, calls.shift()];
      viewer.close();
      await context('[data-settings]');
      output.settings = settings;
      opener = ref => ref.path === 'alias' ? choices : undefined;
      await context('button');
      output.labels = [...panel('.fv-choices').querySelectorAll('button')].map(b => b.textContent);
      await click(panel('.fv-choices button:last-child'));
      await context('[data-system]');
      await click(panel('.fv-choices button'));
      output.manual = calls.splice(0);
      opener = undefined;
      reply = ref => ref.path === 'alias' ? choices : { ...binary, ref: { attachment: 'resolved' } };
      await context('[data-builtin]');
      await click(panel('.fv-choices button'));
      output.hex = panel('.fv-hex').textContent;
      await click(panel('[data-external]'));
      output.forced = calls.splice(0);
      reply = ref => ref.builtin ? binary : preferred;
      opener = () => { throw Error('no editor'); };
      await click(link);
      output.failed = calls.splice(0);
      output.warning = panel('[role=status]').textContent;
      opener = undefined;
      await click(link);
      output.preferred = calls.splice(0);
      output.closed = !document.querySelector('.file-viewer');
      reply = () => binary;
      await click(link);
      output.binary = calls.splice(0);
      reply = () => ({ kind: 'text', path: 'display', ref: { path: 'canonical' }, data: 'a\\n', line: 1,
        size: 10, offset: 0, next_offset: 2 });
      await click(link);
      output.notice = panel('[role=status]').textContent;
      await click(panel('[data-next]'));
      await click(panel('[data-open]'));
      output.paging = calls.splice(0);
      let resolve, signal;
      reply = (_, s) => new Promise(done => { resolve = done; signal = s; });
      link.click();
      reply = () => ({ kind: 'image', path: 'display', ref: { attachment: 'image' }, auto_fallback: true });
      await click(link);
      resolve(preferred);
      await tick();
      const image = panel('img');
      image.dispatchEvent(new Event('error'));
      image.dispatchEvent(new Event('error'));
      await tick();
      await click(link);
      const stale = panel('img');
      viewer.close();
      stale.dispatchEvent(new Event('error'));
      output.aborted = signal.aborted;
      output.media = calls.splice(0);
      return output;
    })()`);
    const first = { path: "alias", line: 12, offset: 0 };
    const preferred = { path: "real", mode: "preferred", line: 12 };
    assert.deepEqual(result.paths, ['temp/probe.txt', 'temp/probe.txt', './temp/probe.txt']);
    assert.deepEqual(result.standalone, ['standalone', { path: 'demo.py', line: 2, offset: 0 }]);
    assert.equal(result.settings, 1);
    assert.deepEqual(result.labels, ["src/file", "report"]);
    assert.deepEqual(result.manual, [
      { path: "alias", folder: true }, { attachment: "key", folder: true },
      { path: "alias", mode: "system", line: 12 }, { path: "src/file", mode: "system", line: 12 },
    ]);
    assert.match(result.hex, /41 42 ff +AB\./);
    assert.deepEqual(result.forced, [
      { ...first, builtin: true }, { ...first, path: "src/file", builtin: true },
      { attachment: "resolved", mode: "external", line: 12 },
    ]);
    assert.deepEqual(result.failed, [first, preferred, { ...first, path: "real", builtin: true }]);
    assert.match(result.warning, /no editor/);
    assert.deepEqual(result.preferred, [first, preferred]);
    assert.equal(result.closed, true);
    assert.deepEqual(result.binary, [first, { path: "alias", mode: "fallback", line: 12 }]);
    assert.match(result.notice, /第 12 行.*第 1 行/);
    assert.deepEqual(result.paging, [first, { path: "canonical", line: 2, offset: 2 }, { path: "canonical", folder: true }]);
    assert.equal(result.aborted, true);
    const image = { attachment: "image" };
    assert.deepEqual(result.media, [first, first, image, { ...image, mode: "fallback", line: 12 }, first, image]);
  } finally {
    if (page) await page.dispose();
    await new Promise(resolve => server.close(resolve));
  }
});

test("large diff preview keeps line alignment, search, selection, copy and paging", async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({ url: listen(server), readyExpression: READY });
    const result = await evaluate(page.cdp, `(async () => {
      const data = '@@ -1 +1 @@\\n-old\\n+new\\n' + '+x\\n'.repeat(18000) + '+needle';
      const size = data.length + 10;
      let copied, cursor;
      const viewer = createFileViewer({
        container: document.createElement('div'),
        request: async ref => {
          cursor = ref;
          return { kind: 'text', path: ref.path, data, size, line: ref.line, next_offset: data.length };
        },
        copyText: async text => { copied = text; return true; },
      });
      viewer.open({ path: 'sample.diff', line: 9, column: 4 });
      const frame = () => new Promise(resolve => requestAnimationFrame(resolve));
      await frame();
      const view = document.querySelector('.fv-page');
      const [gutter, source] = view.querySelectorAll('pre');
      const out = {
        focus: source.querySelector('mark b').textContent,
        full: source.textContent === data,
        numbers: gutter.textContent === data.split('\\n').map((_, i) => 9 + i).join('\\n'),
      };
      getSelection().removeAllRanges();
      out.found = window.find('+needle');
      view.scrollTop = view.scrollHeight;
      await frame();
      await frame();
      const range = document.createRange();
      range.selectNodeContents(gutter.lastChild);
      const last = [...range.getClientRects()].at(-1);
      out.aligned = Math.abs(last.top - getSelection().getRangeAt(0).getBoundingClientRect().top) < 2;
      out.scrolled = view.scrollTop > 0 && last.bottom <= view.getBoundingClientRect().bottom;
      range.selectNodeContents(source);
      getSelection().removeAllRanges();
      getSelection().addRange(range);
      out.selected = getSelection().toString() === data;
      document.querySelector('.file-viewer [data-content]').click();
      out.copied = copied === data;
      document.querySelector('.file-viewer [data-next]').click();
      await frame();
      out.next = cursor.line === 18012 && cursor.offset === data.length && view.scrollTop === 0;
      return out;
    })()`);
    assert.deepEqual(result, {
      focus: "-", full: true, numbers: true, found: true,
      aligned: true, scrolled: true, selected: true, copied: true, next: true,
    });
  } finally {
    await page?.dispose();
    server.close();
  }
});

test("file viewer renders every preview kind and guards text selection", { timeout: 90000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({ url: listen(server), readyExpression: READY });
    await page.cdp.send("Emulation.setFocusEmulationEnabled", { enabled: true });
    const setup = await evaluate(page.cdp, `(() => {
      resetChat();
      fileSession = 'local';
      renderHistory([
        { role: 'user', text: '用户消息', files: [{ name: 'sample.txt', id: 'ref' }] },
        { role: 'assistant', text: '看 src/app.js:2:3 这里' },
      ]);
      const menu = document.querySelector('.file-open-menu');
      return {
        triggers: chatEl.querySelectorAll('button[data-file-path]').length,
        attachments: chatEl.querySelectorAll('button[data-attachment]').length,
        menuHidden: menu.hidden,
      };
    })()`);
    assert.deepEqual(setup, { triggers: 1, attachments: 1, menuHidden: true });

    const result = await evaluate(page.cdp, `(async () => {
      const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
      const waitFor = async (check, label) => {
        for (let index = 0; index < 150; index += 1) {
          if (check()) return true;
          await sleep(20);
        }
        throw new Error('等待超时: ' + label);
      };
      const link = chatEl.querySelector('button[data-file-path]');
      const previews = new Map();
      const requests = [];
      postJson = async (url, payload) => {
        requests.push([url, payload]);
        if (url === '/api/files/preview') {
          const reply = previews.get(payload.path || payload.attachment);
          if (reply instanceof Error) throw reply;
          return reply;
        }
        if (url === '/api/files/open') return { ok: true, folder: true };
        throw new Error('unexpected ' + url);
      };
      const pageData = (kind, path, data, mime, extra = {}) => ({
        kind,
        path,
        mime,
        data,
        line: extra.line ?? 1,
        offset: extra.offset ?? 0,
        next_offset: extra.next_offset ?? null,
        size: extra.size ?? new TextEncoder().encode(data).length,
      });
      const panel = () => document.querySelector('.file-viewer');
      const visibleHeader = () => [...panel().querySelectorAll('.fv-actions button')]
        .filter((button) => !button.hidden)
        .map((button) => button.textContent);
      const state = () => ({
        header: visibleHeader(),
        status: panel().querySelector('[role="status"]').textContent,
        statusError: panel().querySelector('[role="status"]').classList.contains('error'),
        mode: panel().querySelector('[data-mode]').hidden ? null : panel().querySelector('[data-mode]').textContent,
        copyPageHidden: panel().querySelector('[data-content]').hidden,
        prevHidden: panel().querySelector('[data-prev]').hidden,
        nextHidden: panel().querySelector('[data-next]').hidden,
        oldLabel: panel().textContent.includes('用系统应用打开'),
      });
      const prepare = (path, reply, line = '1') => {
        link.dataset.filePath = path;
        link.dataset.line = line;
        link.dataset.column = '1';
        previews.set(path, reply);
      };
      const open = async (path, reply, line = '1') => {
        prepare(path, reply, line);
        link.click();
        await waitFor(() => {
          const view = panel();
          return view && view.querySelector('[role="status"]').textContent !== '正在读取文件…'
            && !view.querySelector('[role="status"]').classList.contains('error')
            && view.querySelector('.fv-page').childElementCount > 0;
        }, path);
        return panel();
      };
      const previewCount = () => requests.filter(([url]) => url === '/api/files/preview').length;
      const lastPreview = (path) => requests
        .filter(([url, payload]) => url === '/api/files/preview' && payload.path === path)
        .at(-1)?.[1] ?? {};

      const csvText = 'name,note\\n"Alice","a,b"\\nBob,"quote ""x""\\nline"';
      await open('sample.csv', pageData('csv', 'sample.csv', csvText, 'text/csv'));
      const csvView = panel();
      const csv = {
        ...state(),
        table: Boolean(csvView.querySelector('.fv-table')),
        source: Boolean(csvView.querySelector('.fv-source')),
        headers: [...csvView.querySelectorAll('thead th')].map((cell) => cell.textContent),
        bodyRows: csvView.querySelectorAll('tbody tr').length,
        cells: [...csvView.querySelectorAll('tbody tr')]
          .map((row) => [...row.children].map((cell) => cell.textContent)),
      };

      const tsvText = 'a\\tb\\n1\\t2\\n3\\t4';
      await open('sample.tsv', pageData('tsv', 'sample.tsv', tsvText, 'text/tab-separated-values'));
      const tsvView = panel();
      const tsv = {
        ...state(),
        headers: [...tsvView.querySelectorAll('thead th')].map((cell) => cell.textContent),
        bodyRows: tsvView.querySelectorAll('tbody tr').length,
      };

      const bigCsv = Array.from({ length: 201 }, (_, row) =>
        Array.from({ length: 51 }, (_, column) => row + ':' + column).join(',')).join('\\n');
      await open('big.csv', pageData('csv', 'big.csv', bigCsv, 'text/csv'));
      const bigView = panel();
      const csvCap = {
        rows: bigView.querySelectorAll('.fv-table tr').length,
        headerCells: bigView.querySelectorAll('.fv-table thead th').length,
        note: bigView.querySelector('.fv-note')?.textContent ?? '',
      };

      await open('broken.csv', pageData('csv', 'broken.csv', 'a,b\\n"unclosed', 'text/csv'));
      const csvFallback = {
        ...state(),
        table: Boolean(panel().querySelector('.fv-table')),
        source: Boolean(panel().querySelector('.fv-source')),
      };

      const jsonText = '{"a":1,"b":[true,null,"x"],"c":{"d":{"e":1}}}';
      await open('sample.json', pageData('json', 'sample.json', jsonText, 'application/json'));
      const jsonView = panel();
      const json = {
        ...state(),
        details: jsonView.querySelectorAll('.fv-json details').length,
        rootOpen: jsonView.querySelector('.fv-json details')?.open ?? false,
        text: jsonView.querySelector('.fv-json')?.textContent ?? '',
        source: Boolean(jsonView.querySelector('.fv-source')),
      };

      let deep = { value: 1 };
      for (let index = 0; index < 8; index += 1) deep = { next: deep };
      await open('deep.json', pageData('json', 'deep.json', JSON.stringify(deep), 'application/json'));
      const jsonDepth = panel().querySelector('.fv-json').textContent;

      const many = JSON.stringify(Array.from({ length: 500 }, (_, index) => index));
      await open('many.json', pageData('json', 'many.json', many, 'application/json'));
      const manyView = panel();
      const jsonCap = {
        note: manyView.querySelector('.fv-note')?.textContent ?? '',
        leaves: manyView.querySelectorAll('.fv-json__leaf').length,
      };

      await open('bad.json', pageData('json', 'bad.json', '{bad}', 'application/json'));
      const jsonFallback = {
        source: Boolean(panel().querySelector('.fv-source')),
        tree: Boolean(panel().querySelector('.fv-json')),
      };

      await open('README.docx', pageData('document', 'README.docx', '# Title\\n\\nHello **world**', 'text/markdown'));
      const docView = panel();
      const documentView = {
        ...state(),
        article: Boolean(docView.querySelector('article.msg--agent .text')),
        text: docView.querySelector('.fv-page').textContent,
        modeBefore: docView.querySelector('[data-mode]').textContent,
      };
      docView.querySelector('[data-mode]').click();
      const documentSource = {
        source: Boolean(panel().querySelector('.fv-source')),
        modeAfter: panel().querySelector('[data-mode]').textContent,
      };

      link.dataset.filePath = 'sample.png';
      link.dataset.line = '1';
      link.dataset.column = '1';
      link.dispatchEvent(new PointerEvent('pointerover', { bubbles: true }));
      await sleep(120);
      const hover = {
        menuHidden: document.querySelector('.file-open-menu').hidden,
        rawBefore: performance.getEntriesByType('resource')
          .filter((entry) => entry.name.includes('/api/files/raw')).length,
      };
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));

      await open('sample.png', pageData('image', 'sample.png', '', 'image/png', { size: 68 }));
      const imageView = panel();
      const imageElement = imageView.querySelector('.fv-image');
      let imageLoaded = false;
      try {
        await imageElement.decode();
        imageLoaded = imageElement.naturalWidth > 0;
      } catch {
        imageLoaded = false;
      }
      const image = {
        ...state(),
        src: imageElement.getAttribute('src'),
        buttonClass: imageView.querySelector('.fv-image-button')?.className ?? '',
        loaded: imageLoaded,
        rawAfter: performance.getEntriesByType('resource')
          .filter((entry) => entry.name.includes('/api/files/raw')).length,
      };
      imageView.querySelector('.fv-image-button').click();
      const lightbox = {
        open: lightboxEl.open,
        src: lightboxImg.getAttribute('src'),
      };
      lightboxEl.close();

      await open('sample.pdf', pageData('pdf', 'sample.pdf', '', 'application/pdf', { size: 1234 }));
      const pdf = {
        ...state(),
        tag: panel().querySelector('.fv-frame')?.tagName ?? '',
        src: panel().querySelector('.fv-frame')?.getAttribute('src') ?? '',
      };

      await open('sample.mp3', pageData('audio', 'sample.mp3', '', 'audio/mpeg', { size: 4321 }));
      const audioView = panel().querySelector('.fv-media');
      const audio = {
        ...state(),
        tag: audioView?.tagName ?? '',
        controls: audioView?.controls ?? false,
        src: audioView?.getAttribute('src') ?? '',
      };

      await open('sample.mp4', pageData('video', 'sample.mp4', '', 'video/mp4', { size: 7654 }));
      const videoView = panel().querySelector('.fv-media');
      const video = {
        ...state(),
        tag: videoView?.tagName ?? '',
        controls: videoView?.controls ?? false,
        src: videoView?.getAttribute('src') ?? '',
      };

      await open('blob.bin', pageData('binary', 'blob.bin', '', 'application/octet-stream', { size: 2048 }));
      const binaryView = panel();
      const binary = {
        ...state(),
        info: binaryView.querySelector('.fv-info')?.textContent ?? '',
        bodyButtons: binaryView.querySelectorAll('.fv-page button').length,
      };

      previews.set('broken.txt', new Error('文件读取失败'));
      link.dataset.filePath = 'broken.txt';
      link.dataset.line = '1';
      link.dataset.column = '1';
      link.click();
      await waitFor(() => {
        const view = panel();
        return view && view.querySelector('[role="status"]').classList.contains('error')
          && view.querySelector('.fv-page').childElementCount > 0;
      }, 'failure');
      const failedView = panel();
      const failure = {
        ...state(),
        bodyButtons: [...failedView.querySelectorAll('.fv-page button')].map((button) => button.textContent),
      };
      previews.set('broken.txt', pageData('text', 'broken.txt', 'hello', 'text/plain'));
      failedView.querySelector('.fv-page button').click();
      await waitFor(() => Boolean(panel().querySelector('.fv-source')), 'retry');
      const failureRetry = {
        ...state(),
        body: panel().querySelector('.fv-page').textContent,
        source: Boolean(panel().querySelector('.fv-source')),
      };

      previews.set('missing.txt', new Error('读取失败'));
      link.dataset.filePath = 'missing.txt';
      link.dataset.line = '5';
      link.dataset.column = '1';
      link.click();
      await waitFor(() => {
        const view = panel();
        return view && view.querySelector('[role="status"]').classList.contains('error')
          && view.querySelector('.fv-page').childElementCount > 0;
      }, 'failure from line');
      const fromLineButtons = [...panel().querySelectorAll('.fv-page button')].map((button) => button.textContent);
      const requestFromLine = lastPreview('missing.txt');
      previews.set('missing.txt', pageData('text', 'missing.txt', 'hello', 'text/plain'));
      panel().querySelector('.fv-page button').click();
      await waitFor(() => Boolean(panel().querySelector('.fv-source')), 'from line retry');
      const failureFromLine = {
        buttons: fromLineButtons,
        request: requestFromLine,
        retryRequest: lastPreview('missing.txt'),
      };

      fileViewer.close();
      link.dataset.filePath = 'selection.txt';
      link.dataset.line = '1';
      link.dataset.column = '1';
      previews.set('selection.txt', pageData('text', 'selection.txt', 'selectable', 'text/plain'));
      const selection = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(chatEl.querySelector('.msg--agent .text'));
      selection.removeAllRanges();
      selection.addRange(range);
      const menu = document.querySelector('.file-open-menu');
      const beforeSelection = previewCount();
      link.dispatchEvent(new PointerEvent('pointerover', { bubbles: true }));
      const hiddenWithSelection = menu.hidden;
      link.click();
      await sleep(40);
      const blockedSelected = previewCount() === beforeSelection && !panel();
      link.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
      selection.removeAllRanges();
      link.click();
      await waitFor(() => {
        const view = panel();
        return view && view.querySelector('.fv-page').childElementCount > 0;
      }, 'selection open');
      const selectionGuard = {
        hiddenWithSelection,
        blockedSelected,
        openedAfterCollapse: Boolean(panel()),
        linkSelectable: getComputedStyle(link).userSelect,
      };

      return {
        csv,
        tsv,
        csvCap,
        csvFallback,
        json,
        jsonDepth,
        jsonCap,
        jsonFallback,
        document: documentView,
        documentSource,
        hover,
        image,
        lightbox,
        pdf,
        audio,
        video,
        binary,
        failure,
        failureRetry,
        failureFromLine,
        selectionGuard,
      };
    })()`);

    assert.equal(result.csv.table, true);
    assert.deepEqual(result.csv.headers, ["name", "note"]);
    assert.equal(result.csv.bodyRows, 2);
    assert.deepEqual(result.csv.cells, [["Alice", "a,b"], ["Bob", 'quote "x"\nline']]);
    assert.equal(result.csv.source, false);
    assert.match(result.csv.status, /^第 1 行起/);
    assert.deepEqual(result.csv.header, ["复制路径", "复制本页", "打开所在位置"]);
    assert.equal(result.csv.mode, null);
    assert.equal(result.csv.copyPageHidden, false);
    assert.equal(result.csv.prevHidden, true);
    assert.equal(result.csv.nextHidden, true);
    assert.equal(result.csv.oldLabel, false);
    assert.deepEqual(result.tsv.headers, ["a", "b"]);
    assert.equal(result.tsv.bodyRows, 2);
    assert.equal(result.csvCap.rows, 200);
    assert.equal(result.csvCap.headerCells, 50);
    assert.equal(result.csvCap.note, "仅显示前 200 行、前 50 列");
    assert.equal(result.csvFallback.table, false);
    assert.equal(result.csvFallback.source, true);
    assert.match(result.csvFallback.status, /^第 1 行起/);
    assert.equal(result.json.details > 0, true);
    assert.equal(result.json.rootOpen, true);
    assert.match(result.json.text, /a: /);
    assert.match(result.json.text, /c: /);
    assert.equal(result.json.source, false);
    assert.match(result.json.status, /^第 1 行起/);
    assert.match(result.jsonDepth, /超过显示深度/);
    assert.match(result.jsonCap.note, /400/);
    assert.equal(result.jsonCap.leaves > 0 && result.jsonCap.leaves <= 400, true);
    assert.deepEqual(result.jsonFallback, { source: true, tree: false });
    assert.equal(result.document.article, true);
    assert.match(result.document.text, /Title/);
    assert.match(result.document.text, /world/);
    assert.equal(result.document.modeBefore, "查看源码");
    assert.match(result.document.status, /^text\/markdown · \d+ 字节$/);
    assert.deepEqual(result.document.header, ["复制路径", "查看源码", "打开所在位置"]);
    assert.equal(result.document.copyPageHidden, true);
    assert.equal(result.document.prevHidden, true);
    assert.equal(result.document.nextHidden, true);
    assert.equal(result.document.oldLabel, false);
    assert.deepEqual(result.documentSource, { source: true, modeAfter: "阅读视图" });
    assert.deepEqual(result.hover, { menuHidden: false, rawBefore: 0 });
    assert.equal(result.image.header.includes("打开所在位置"), true);
    assert.equal(result.image.mode, null);
    assert.equal(result.image.copyPageHidden, true);
    assert.equal(result.image.src, "/api/files/raw?session_id=local&path=sample.png");
    assert.equal(result.image.buttonClass, "fv-image-button");
    assert.equal(result.image.loaded, true);
    assert.equal(result.image.rawAfter > 0, true);
    assert.equal(result.image.status, "image/png · 68 字节");
    assert.equal(result.image.oldLabel, false);
    assert.deepEqual(result.lightbox, { open: true, src: result.image.src });
    assert.equal(result.pdf.tag, "IFRAME");
    assert.equal(result.pdf.src, "/api/files/raw?session_id=local&path=sample.pdf");
    assert.equal(result.pdf.status, "application/pdf · 1234 字节");
    assert.deepEqual(result.pdf.header, ["复制路径", "打开所在位置"]);
    assert.equal(result.audio.tag, "AUDIO");
    assert.equal(result.audio.controls, true);
    assert.equal(result.audio.src, "/api/files/raw?session_id=local&path=sample.mp3");
    assert.equal(result.audio.status, "audio/mpeg · 4321 字节");
    assert.equal(result.video.tag, "VIDEO");
    assert.equal(result.video.controls, true);
    assert.equal(result.video.src, "/api/files/raw?session_id=local&path=sample.mp4");
    assert.equal(result.video.status, "video/mp4 · 7654 字节");
    assert.equal(result.binary.info.includes("application/octet-stream"), true);
    assert.equal(result.binary.info.includes("2048 字节"), true);
    assert.equal(result.binary.bodyButtons, 0);
    assert.equal(result.binary.status, "application/octet-stream · 2048 字节");
    assert.deepEqual(result.binary.header, ["复制路径", "打开所在位置"]);
    assert.equal(result.binary.mode, null);
    assert.equal(result.binary.copyPageHidden, true);
    assert.equal(result.binary.prevHidden, true);
    assert.equal(result.binary.nextHidden, true);
    assert.equal(result.binary.oldLabel, false);
    assert.deepEqual(result.failure.bodyButtons, ["重试"]);
    assert.equal(result.failure.statusError, true);
    assert.deepEqual(result.failure.header, ["复制路径", "打开所在位置"]);
    assert.equal(result.failure.oldLabel, false);
    assert.equal(result.failureRetry.source, true);
    assert.match(result.failureRetry.body, /hello/);
    assert.equal(result.failureRetry.statusError, false);
    assert.deepEqual(result.failureRetry.header, ["复制路径", "复制本页", "打开所在位置"]);
    assert.deepEqual(result.failureFromLine.buttons, ["从头查看"]);
    assert.deepEqual(result.failureFromLine.request, {
      path: "missing.txt", line: 5, offset: 0, session_id: "local",
    });
    assert.deepEqual(result.failureFromLine.retryRequest, {
      path: "missing.txt", line: 1, offset: 0, session_id: "local",
    });
    assert.deepEqual(result.selectionGuard, {
      hiddenWithSelection: true,
      blockedSelected: true,
      openedAfterCollapse: true,
      linkSelectable: "text",
    });
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});
