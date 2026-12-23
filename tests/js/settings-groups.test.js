"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const http = require("node:http");
const fs = require("node:fs");
const path = require("node:path");

test("settings panes group related controls under labeled sections", async () => {
  const { launchPage, evaluate } = await import("../../scripts/lib/browser.mjs");
  const server = http.createServer((req, res) => {
    const file = req.url === "/" ? "index.html" : path.basename(req.url);
    const type = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css" }[path.extname(file)];
    if (!type) return res.writeHead(404).end();
    res.setHeader("Content-Type", type + "; charset=utf-8");
    fs.createReadStream(path.join(__dirname, "../../src/app/static", file)).pipe(res);
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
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
        worktree: "workspace",
      };
      postJson = async () => settings;
      getJson = async () => ({ providers: [{ id: "local", models: [{ id: "a" }] }] });
      await openSettings();
      const describe = paneId => [...byId(paneId).querySelectorAll(".settings-group")].map(group => ({
        index: group.querySelector(".settings-group__index")?.textContent.trim(),
        title: group.querySelector(".settings__section-title")?.textContent.trim(),
        controls: [...group.querySelectorAll("input[id], button[id]")].map(node => node.id),
      }));
      const general = describe("settings-pane-general");
      const models = describe("settings-pane-models");
      const groups = [...document.querySelectorAll("#settings-pane-general .settings-group")];
      const sideBySide = groups.every(group => {
        const label = group.querySelector(".settings-group__label").getBoundingClientRect();
        const fields = group.querySelector(".settings-group__fields").getBoundingClientRect();
        return label.width > 0 && fields.width > 0 && label.right <= fields.left;
      });
      const body = settingsPanel.querySelector(".settings__body");
      settingsPanel.close();
      return {
        general, models, sideBySide,
        overflow: body.scrollWidth - body.clientWidth,
        toolsGroup: byId("models-add-provider").closest(".settings-group")
          .querySelector(".settings__section-title").textContent.trim(),
      };
    })()`);
    assert.deepEqual(result.general, [
      { index: "01", title: "显示与格式", controls: ["stats-view", "sse-format"] },
      { index: "02", title: "会话命名", controls: ["auto-title", "auto-title-rounds"] },
      {
        index: "03",
        title: "审批与隔离",
        controls: ["default-approval", "sandbox", "worktree-location"],
      },
    ]);
    assert.deepEqual(result.models.map(group => [group.index, group.title]), [
      ["01", "当前模型"],
      ["02", "模型配置"],
    ]);
    assert.deepEqual(result.models[0].controls, ["provider", "model", "thinking"]);
    assert.equal(result.toolsGroup, "模型配置");
    assert.equal(result.sideBySide, true);
    assert.ok(result.overflow <= 1, `设置页出现横向溢出: ${result.overflow}`);
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
});
