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

test("opening settings or the model menu does not focus a field or the search box", { timeout: 60000 }, async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = await startServer();
  let page;
  try {
    page = await launchPage({
      url: `http://127.0.0.1:${server.address().port}/`,
      readyExpression: "typeof source !== 'undefined' && source !== null",
    });
    const result = await evaluate(page.cdp, `(async () => {
      const settings = {
        approval: "ask", default_approval: "allow", approval_locked: false,
        formats: ["ag-ui"], format: "ag-ui", provider: "local", model: "a", thinking: "low",
        sandbox: false, default_sandbox: false, auto_title: true, auto_title_rounds: 3,
        worktree: "workspace", output_language: "auto", changeset_auto: false, default_changeset_auto: false,
      };
      postJson = async () => settings;
      getJson = async () => ({
        providers: [{ id: "local", models: ["a", "b", "c", "d", "e"].map((id) => ({ id })) }],
      });
      await openSettings();
      const settingsActive = document.activeElement?.id || document.activeElement?.tagName;
      const statsFocused = document.activeElement === byId("stats-view");
      const providerFocused = document.activeElement === byId("provider");
      settingsPanel.close();
      await openModelMenu();
      const menuActive = document.activeElement;
      const menu = {
        searchHidden: modelMenuSearch.hidden,
        searchFocused: menuActive === modelMenuSearch,
        activeClass: menuActive?.className || "",
        activeText: menuActive?.textContent?.trim() || "",
      };
      closeModelMenu();
      return { settingsActive, statsFocused, providerFocused, menu };
    })()`);
    assert.equal(result.settingsActive, "settings-tab-general");
    assert.equal(result.statsFocused, false);
    assert.equal(result.providerFocused, false);
    assert.equal(result.menu.searchHidden, false);
    assert.equal(result.menu.searchFocused, false);
    assert.equal(result.menu.activeClass, "model-menu__item");
    assert.equal(result.menu.activeText, "a");
  } finally {
    if (page) await page.dispose();
    await new Promise((resolve) => server.close(resolve));
  }
});
