"use strict";

const { test } = require("node:test");
const assert = require("node:assert/strict");
const http = require("node:http");
const fs = require("node:fs");
const path = require("node:path");

test("settings panes group controls under left aligned titles without scrollbars", async () => {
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
    await page.cdp.send("Emulation.setDeviceMetricsOverride", {
      width: 1200, height: 900, deviceScaleFactor: 1, mobile: false,
    });
    const result = await evaluate(page.cdp, `(async () => {
      const settings = {
        approval: "ask", default_approval: "allow", approval_locked: false,
        formats: ["ag-ui"], format: "ag-ui", provider: "local", model: "a", thinking: "low",
        sandbox: false, default_sandbox: false, auto_title: true, auto_title_rounds: 3,
        worktree: "workspace", output_language: "auto",
      };
      postJson = async () => settings;
      getJson = async () => ({ providers: [{ id: "local", models: [{ id: "a" }] }] });
      await openSettings();
      const measure = () => {
        const groups = [...document.querySelectorAll("#settings-pane-general .settings-group")];
        const rows = [];
        let aligned = true;
        for (const group of groups) {
          const title = group.querySelector(".settings__section-title").getBoundingClientRect();
          const fields = group.querySelector(".settings-group__fields").getBoundingClientRect();
          if (Math.abs(title.left - fields.left) > 1) aligned = false;
          for (const row of group.querySelectorAll(".field")) {
            const label = row.querySelector("label:first-child").getBoundingClientRect();
            const control = row.querySelector(".picker, .switch, input[type=number]").getBoundingClientRect();
            const labelMid = (label.top + label.bottom) / 2;
            const controlMid = (control.top + control.bottom) / 2;
            rows.push({
              sameRow: Math.abs(labelMid - controlMid) <= 3 && control.left >= label.right,
              rightAligned: Math.abs(control.right - fields.right) <= 1,
            });
          }
        }
        const body = settingsPanel.querySelector(".settings__body");
        return {
          aligned, rows,
          overflowX: body.scrollWidth - body.clientWidth,
          overflowY: body.scrollHeight - body.clientHeight,
          hiddenScrollbar: getComputedStyle(body).scrollbarWidth === "none",
        };
      };
      const describe = paneId => [...byId(paneId).querySelectorAll(".settings-group")].map(group => ({
        index: group.querySelector(".settings-group__index")?.textContent.trim(),
        title: group.querySelector(".settings__section-title")?.textContent.trim(),
        controls: [...group.querySelectorAll("input[id], button[id]")].map(node => node.id),
      }));
      const desktop = measure();
      const general = describe("settings-pane-general");
      const models = describe("settings-pane-models");
      const toolsGroup = byId("models-add-provider").closest(".settings-group")
        .querySelector(".settings__section-title").textContent.trim();
      return { desktop, general, models, toolsGroup };
    })()`);
    await page.cdp.send("Emulation.setDeviceMetricsOverride", {
      width: 390, height: 844, deviceScaleFactor: 1, mobile: false,
    });
    const mobile = await evaluate(page.cdp, `(async () => {
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      const body = settingsPanel.querySelector(".settings__body");
      const group = document.querySelector("#settings-pane-general .settings-group");
      const title = group.querySelector(".settings__section-title").getBoundingClientRect();
      const fields = group.querySelector(".settings-group__fields").getBoundingClientRect();
      const rows = [...group.querySelectorAll(".field")].map(row => {
        const label = row.querySelector("label:first-child").getBoundingClientRect();
        const control = row.querySelector(".picker, .switch, input[type=number]").getBoundingClientRect();
        return Math.abs((label.top + label.bottom) / 2 - (control.top + control.bottom) / 2) <= 3 &&
          control.left >= label.right;
      });
      settingsPanel.close();
      return {
        aligned: Math.abs(title.left - fields.left) <= 1,
        rows,
        overflowX: body.scrollWidth - body.clientWidth,
        hiddenScrollbar: getComputedStyle(body).scrollbarWidth === "none",
      };
    })()`);
    assert.deepEqual(result.general, [
      { index: "01", title: "显示与格式", controls: ["stats-view", "sse-format", "output-language"] },
      { index: "02", title: "会话命名", controls: ["auto-title", "auto-title-rounds"] },
      {
        index: "03",
        title: "审批与隔离",
        controls: ["default-approval", "workspace-approval", "auto-review", "sandbox", "worktree-location"],
      },
    ]);
    assert.deepEqual(result.models.map(group => [group.index, group.title]), [
      ["01", "当前模型"],
      ["02", "模型配置"],
    ]);
    assert.deepEqual(result.models[0].controls, ["provider", "model", "thinking"]);
    assert.equal(result.toolsGroup, "模型配置");
    assert.equal(result.desktop.aligned, true);
    assert.deepEqual(result.desktop.rows, Array(10).fill({ sameRow: true, rightAligned: true }));
    assert.ok(result.desktop.overflowX <= 1);
    assert.ok(result.desktop.overflowY <= 1, `桌面设置页出现纵向滚动: ${result.desktop.overflowY}`);
    assert.equal(result.desktop.hiddenScrollbar, true);
    assert.equal(mobile.aligned, true);
    assert.deepEqual(mobile.rows, [true, true, true]);
    assert.ok(mobile.overflowX <= 1, `窄屏设置页出现横向滚动: ${mobile.overflowX}`);
    assert.equal(mobile.hiddenScrollbar, true);
    const protocol = await evaluate(page.cdp, `(() => {
      modelsLoaded = true;
      modelsDraft = [];
      byId("models-add-provider").click();
      const input = (selector, value) => {
        const field = document.querySelector(selector);
        field.value = value;
        field.dispatchEvent(new Event("input"));
      };
      input(".provider-card__id", "my-claude");
      input(".provider-card__base-url", "https://proxy.example/claude");
      document.querySelector(".provider-card__api").click();
      document.querySelector('.provider-card__field [data-value="anthropic-messages"]').click();
      document.querySelector(".provider-card__foot .models-add").click();
      input(".model-card__id", "claude");
      const { payload } = collectModelsPayload();
      modelsDraft = cloneModelsProviders(normalizeProviders(payload), modelsCurrent);
      modelsExpandedKey = "my-claude";
      renderModelsPanel();
      return {
        api: document.querySelector(".provider-card__api").value,
        url: document.querySelector(".provider-card__base-url").value,
        replay: !!document.querySelector(".model-card__reasoning-field"),
      };
    })()`);
    assert.deepEqual(protocol, {
      api: "anthropic-messages", url: "https://proxy.example/claude", replay: false,
    });
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
});
