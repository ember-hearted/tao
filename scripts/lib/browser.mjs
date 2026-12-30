#!/usr/bin/env node
/*
 * 无依赖的浏览器驱动底座. 用 Edge/Chrome 的 headless 模式 + 原生 WebSocket 连 CDP,
 * 在页面上下文里执行表达式. verify_web_ui.mjs 与 bench_web_stream.mjs 共用,
 * 免得两套启动/连接代码各写一份漂开.
 */
"use strict";

import { spawn } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";

export const DEFAULT_EDGE = [
  "/usr/bin/google-chrome",
  "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
  "C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe",
  "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",
  "C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe",
];

export const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export function findBrowser(explicit) {
  if (explicit) return explicit;
  if (process.env.EDGE_PATH) return process.env.EDGE_PATH;
  return DEFAULT_EDGE.find((candidate) => existsSync(candidate)) || "";
}

async function exists(file) {
  try {
    await readFile(file);
    return true;
  } catch {
    return false;
  }
}

async function waitForPort(dir) {
  const marker = path.join(dir, "DevToolsActivePort");
  const deadline = Date.now() + 15000;
  while (Date.now() < deadline) {
    if (await exists(marker)) {
      const text = await readFile(marker, "utf8");
      const port = Number(text.split("\n")[0]);
      if (port > 0) return port;
    }
    await sleep(100);
  }
  throw new Error("Edge 没有在 15 秒内打开调试端口");
}

export function connect(wsUrl) {
  return new Promise((resolve, reject) => {
    const socket = new WebSocket(wsUrl);
    const pending = new Map();
    const listeners = new Map();
    let nextId = 0;
    const emit = (method, params) => {
      for (const handler of listeners.get(method) || []) handler(params);
    };
    socket.onmessage = (event) => {
      const message = JSON.parse(event.data);
      if (message.id && pending.has(message.id)) {
        const { resolve: done, reject: fail } = pending.get(message.id);
        pending.delete(message.id);
        if (message.error) fail(new Error(message.error.message));
        else done(message.result);
        return;
      }
      if (message.method) emit(message.method, message.params);
    };
    socket.onerror = () => reject(new Error("连不上 CDP WebSocket"));
    socket.onopen = () =>
      resolve({
        send(method, params = {}) {
          return new Promise((done, fail) => {
            const id = (nextId += 1);
            pending.set(id, { resolve: done, reject: fail });
            socket.send(JSON.stringify({ id, method, params }));
          });
        },
        once(method) {
          return new Promise((done) => {
            const handler = (params) => {
              listeners.set(
                method,
                (listeners.get(method) || []).filter((item) => item !== handler),
              );
              done(params);
            };
            listeners.set(method, [...(listeners.get(method) || []), handler]);
          });
        },
        close() {
          socket.close();
        },
      });
  });
}

async function openTarget(port) {
  const response = await fetch(`http://127.0.0.1:${port}/json/new?about:blank`, { method: "PUT" });
  if (!response.ok) throw new Error(`建页面失败: HTTP ${response.status}`);
  const target = await response.json();
  return target.webSocketDebuggerUrl;
}

export async function evaluate(cdp, expression, awaitPromise = true) {
  const result = await cdp.send("Runtime.evaluate", {
    expression,
    awaitPromise,
    returnByValue: true,
  });
  if (result.exceptionDetails) {
    const detail = result.exceptionDetails.exception?.description || result.exceptionDetails.text;
    throw new Error(`页面脚本抛错: ${detail}\n表达式: ${expression}`);
  }
  return result.result.value;
}

export async function waitUntil(cdp, expression, timeoutMs, label) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const value = await evaluate(cdp, expression);
    if (value) return value;
    await sleep(60);
  }
  throw new Error(`等待超时: ${label}`);
}

function within(promise, timeoutMs, label) {
  let timer;
  const deadline = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`等待超时: ${label}`)), timeoutMs);
  });
  return Promise.race([promise, deadline]).finally(() => clearTimeout(timer));
}

/** 起一个 headless 浏览器, 打开 url, 等到 readyExpression 为真. 用完调 dispose(). */
export async function launchPage({ url, edgePath, readyExpression, readyTimeoutMs = 10000, extraArgs = [] }) {
  const browser = findBrowser(edgePath);
  if (!browser) throw new Error("找不到 Edge/Chrome; 用 --edge 指定");
  const dir = await mkdtemp(path.join(tmpdir(), "tao-browser-"));
  const edge = spawn(
    browser,
    [
      "--headless=new",
      "--disable-gpu",
      "--no-sandbox",
      "--disable-dev-shm-usage",
      "--no-first-run",
      "--no-default-browser-check",
      "--remote-debugging-port=0",
      `--user-data-dir=${dir}`,
      ...extraArgs,
      "about:blank",
    ],
    { stdio: "ignore", windowsHide: true },
  );
  let cdp = null;
  const dispose = async () => {
    cdp?.close();
    edge.kill();
    await sleep(300);
    await rm(dir, { recursive: true, force: true, maxRetries: 3 }).catch(() => {});
  };
  try {
    cdp = await connect(await openTarget(await waitForPort(dir)));
    const loaded = cdp.once("Page.loadEventFired");
    await cdp.send("Page.enable");
    await cdp.send("Runtime.enable");
    await cdp.send("Page.navigate", { url });
    await within(loaded, 15000, "页面加载");
    if (readyExpression) {
      await waitUntil(cdp, readyExpression, readyTimeoutMs, "页面脚本就绪");
    }
  } catch (error) {
    // 启动或就绪失败时也要收掉浏览器和连接, 否则子进程与 WebSocket 会挂住事件循环。
    await dispose();
    throw error;
  }
  return { cdp, dispose };
}
