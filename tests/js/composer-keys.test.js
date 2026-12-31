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

test("@file preserves the draft on cancel and sends selected bytes only on explicit send", async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof source !== 'undefined' && source !== null",
    });
    const result = await evaluate(page.cdp, `(async () => {
      const calls = [];
      submitMessage = async (...args) => { calls.push(args); return true; };
      let opens = 0;
      attachmentInput.click = () => opens++;
      inputEl.focus();
      inputEl.value = '前文@file后文';
      inputEl.setSelectionRange(7, 7);
      inputEl.dispatchEvent(new Event('input'));
      const key = (key, options = {}) => inputEl.dispatchEvent(new KeyboardEvent('keydown', {
        key, bubbles: true, cancelable: true, ...options,
      }));
      key('Enter', { ctrlKey: true });
      attachmentInput.dispatchEvent(new Event('cancel'));
      const cancelled = [inputEl.value, inputEl.selectionStart, opens, attachments.length];
      key('Tab');
      const choose = async content => {
        const transfer = new DataTransfer();
        transfer.items.add(new File([content], 'note.txt', { type: 'text/plain' }));
        attachmentInput.files = transfer.files;
        attachmentInput.dispatchEvent(new Event('change'));
        while (readingAttachments) await new Promise(resolve => setTimeout(resolve, 5));
      };
      await choose('');
      const invalid = [inputEl.value, attachments.length];
      key('Enter');
      await choose('abc');
      key('Enter', { repeat: true });
      const selected = [inputEl.value, inputEl.selectionStart, opens, calls.length];
      key('Enter');
      return { cancelled, invalid, selected, calls: calls.map(args => args.slice(0, 3)) };
    })()`);
    assert.deepEqual(result.cancelled, ['前文@file后文', 7, 1, 0]);
    assert.deepEqual(result.invalid, ['前文@file后文', 0]);
    assert.deepEqual(result.selected, ['前文后文', 2, 3, 0]);
    assert.deepEqual(result.calls, [['前文后文', [], [
      { name: 'note.txt', mime_type: 'text/plain', data: 'YWJj' },
    ]]]);
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
});

test("Ctrl+Enter sends and promotes while Enter keeps queueing", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof sendCurrent === 'function' && typeof source !== 'undefined' && source !== null",
    });
    const result = await evaluate(page.cdp, `(async () => {
      setBusy(true);
      const calls = [];
      let queued = 0;
      const oldPost = postJson;
      const oldSchedule = scheduleActivityRefresh;
      postJson = async (url, payload) => {
        calls.push([url, payload]);
        if (url === "/api/steer") {
          const id = "q" + (queued += 1);
          return {
            ok: true,
            id,
            queued_messages: [{ id, text: payload.text, mode: "follow_up" }],
          };
        }
        if (url === "/api/queue") {
          return {
            ok: true,
            queued_messages: [{ id: payload.id, text: "消息", mode: "steer" }],
          };
        }
        return { ok: true };
      };
      scheduleActivityRefresh = () => {};
      const press = async (options) => {
        inputEl.value = "消息";
        inputEl.dispatchEvent(new KeyboardEvent("keydown", {
          key: "Enter",
          bubbles: true,
          cancelable: true,
          ...options,
        }));
        await new Promise(resolve => setTimeout(resolve, 40));
      };
      const queueRows = () => [...document.querySelectorAll("#queue .queue-row")]
        .map(row => [row.dataset.mode, row.firstElementChild.textContent.trim()]);
      try {
        await press({});
        const plainCalls = calls.map(([url]) => url);
        const plainQueue = queueRows();
        calls.length = 0;
        await press({ ctrlKey: true });
        const ctrlCalls = calls.map(([url, payload]) =>
          url === "/api/queue"
            ? { url, id: payload.id, action: payload.action }
            : { url, text: payload.text });
        const ctrlQueue = queueRows();
        calls.length = 0;
        await press({ metaKey: true });
        const metaCalls = calls.map(([url]) => url);
        return {
          plainCalls,
          plainQueue,
          ctrlCalls,
          ctrlQueue,
          metaCalls,
          platform: navigator.platform,
          hint: composerHint.textContent,
        };
      } finally {
        postJson = oldPost;
        scheduleActivityRefresh = oldSchedule;
        setBusy(false);
      }
    })()`);
    assert.deepEqual(result.plainCalls, ["/api/steer"]);
    assert.deepEqual(result.plainQueue, [["follow_up", "排队 1 · 消息"]]);
    assert.deepEqual(result.ctrlCalls, [
      { url: "/api/steer", text: "消息" },
      { url: "/api/queue", id: "q2", action: "promote" },
    ]);
    assert.deepEqual(result.ctrlQueue, [["steer", "插队中 1 · 消息"]]);
    assert.deepEqual(result.metaCalls, ["/api/steer", "/api/queue"]);
    const shortcut = result.platform.startsWith("Mac") ? "⌘" : "Ctrl";
    assert.ok(result.hint.includes(`${shortcut}+Enter 插队`), result.hint);
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  }
});

test("busy composer queues and promotes images but keeps drafts with ordinary files", async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof source !== 'undefined' && source !== null",
    });
    const image = { mime_type: "image/gif", data: "R0lGODlhAQABAAD/ACwAAAAAAQABAAACADs=" };
    const result = await evaluate(page.cdp, `(async () => {
      setBusy(true);
      const calls = [];
      postJson = async (url, payload) => {
        calls.push([url, payload]);
        return { ok: true, id: "q" + calls.length };
      };
      scheduleActivityRefresh = () => {};
      const blob = await (await fetch("data:${image.mime_type};base64,${image.data}")).blob();
      const photo = new File([blob], "photo.gif", { type: blob.type });
      const note = new File(["hello"], "note.txt", { type: "text/plain" });
      const press = async (text, files, ctrlKey = false) => {
        await addAttachments(files);
        inputEl.value = text;
        inputEl.dispatchEvent(new KeyboardEvent("keydown", {
          key: "Enter", ctrlKey, bubbles: true, cancelable: true,
        }));
        await new Promise(resolve => setTimeout(resolve, 0));
      };
      await press("看图", [photo]);
      await press("插队", [photo], true);
      await press("", [photo]);
      postJson = async () => { throw Object.assign(new Error("不支持图片"), { status: 400 }); };
      await press("保留图文", [photo]);
      const restored = [inputEl.value, attachments[0]?.data, chatEl.querySelectorAll(".msg--user").length];
      clearAttachments();
      await press("草稿", [photo, note], true);
      return { calls, restored, draft: inputEl.value, count: attachmentsEl.childElementCount };
    })()`);
    assert.deepEqual(result.calls, [
      ["/api/steer", { text: "看图", images: [image] }],
      ["/api/steer", { text: "插队", images: [image] }],
      ["/api/queue", { id: "q2", action: "promote" }],
      ["/api/steer", { text: "", images: [image] }],
    ]);
    assert.deepEqual(result.restored, ["保留图文", image.data, 0]);
    assert.equal(result.draft, "草稿");
    assert.equal(result.count, 2);
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
});

test("TUI queue previews do not enter edits and image events keep their attachments", async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: listen(server),
      readyExpression: "typeof source !== 'undefined' && source !== null",
    });
    const result = await evaluate(page.cdp, `(() => {
      resetChat();
      const send = (name, data) =>
        source.dispatchEvent(new MessageEvent(name, { data: JSON.stringify(data) }));
      const image = { type: "image", mime_type: "image/gif", data: "R0lGODlhAQABAAD/ACwAAAAAAQABAAACADs=" };
      renderQueue([{ id: "q", text: "原文", image_count: 2 }]);
      const row = queueBox.firstElementChild;
      const preview = row.firstElementChild.textContent;
      row.querySelector("button").click();
      const edit = row.querySelector("textarea").value;
      send("message_end", { role: "user", entry_id: "a", message: {
        queue_id: "q", content: [{type: "text", text: "原文"}, image, image],
      } });
      send("message_end", { role: "user", entry_id: "b", message: {
        queue_id: "r", source_text: "/demo", content: [{type: "text", text: "隐藏的技能正文"}, image],
      } });
      send("message_end", { role: "user", entry_id: "c", message: {
        queue_id: "s", content: [image],
      } });
      send("queue_returned", { id: "t", text: "未送达", images: [image] });
      const messages = [...chatEl.querySelectorAll(".msg--user")].map(box => [
        box.dataset.delivery,
        box.querySelector(".msg__body")?.textContent || "",
        box.querySelectorAll(".msg__images img").length,
      ]);
      return { preview, edit, messages, empty: queueBox.hidden };
    })()`);
    assert.match(result.preview, /2 张图片/);
    assert.equal(result.edit, "原文");
    assert.equal(result.empty, true);
    assert.deepEqual(result.messages, [
      ["sent", "原文", 2], ["sent", "/demo", 1], ["sent", "", 1], ["failed", "未送达", 1],
    ]);
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
});
