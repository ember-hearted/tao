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

test("file paths show a floating system open menu on hover, focus and keyboard", { timeout: 60000 }, async () => {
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
      text: "用系统应用打开",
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
          offset: 0, next_offset: null };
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
      ["/api/files/open", { path: "src/app.js", session_id: "local" }],
      ["/api/files/open", { attachment: "ref", session_id: "local" }],
      ["/api/files/open", { attachment: "ref", session_id: "local" }],
    ]);
    assert.equal(actions.previewOpened, true);
    assert.equal(actions.hiddenOnPreview, true);
    assert.equal(actions.previewCalls, 1);
    assert.deepEqual(actions.pending, [true, "正在打开…", ""]);
    assert.deepEqual(actions.success, { text: "已打开", visible: true, status: "", error: false });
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
    assert.equal(actions.retried, "已打开");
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
        inside: rect.left >= 0 && rect.right <= innerWidth && rect.top >= 0 && rect.bottom <= innerHeight,
        near: rect.left <= after.right && rect.right >= after.left,
        unchanged: before.top === after.top && before.left === after.left && before.width === after.width,
      };
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
      return { ...result, closed: menu.hidden, titles: document.body.querySelectorAll('[title]').length };
    })()`);
    assert.deepEqual(narrow, { hidden: false, inside: true, near: true, unchanged: true, closed: true, titles: 0 });
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});
