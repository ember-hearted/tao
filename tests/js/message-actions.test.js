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
      { label: "重新编辑", tip: "重新编辑", title: null, text: "", icon: "#i-edit", copied: "" },
      { label: "重新发送", tip: "重新发送", title: null, text: "", icon: "#i-resend", copied: "" },
    ]);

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
    assert.equal(failedRow.buttons.length, 2);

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

    const nativeTitles = await evaluate(page.cdp, `document.body.querySelectorAll("[title]").length`);
    assert.equal(nativeTitles, 0);
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});
