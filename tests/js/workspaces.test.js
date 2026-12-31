"use strict";

const { test } = require("node:test");
const { once } = require("node:events");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
const path = require("node:path");

test("workspace picker restores tabs, hides and restores entries, and opens new projects separately", async () => {
  const { launchPage, evaluate, waitUntil } = await import("../../scripts/lib/browser.mjs");
  const selected = "a".repeat(24);
  const other = "b".repeat(24);
  const workspaces = [
    { id: "main", name: "main", path: "/main", open: true, running: false },
    { id: selected, name: "app", path: "/frontend/app", open: false, running: false },
    { id: other, name: "app", path: "/backend/app", open: false, running: false },
  ];
  const added = "c".repeat(24);
  let note = { status: "", text: "", revision: 0 };
  const requests = [];
  const server = http.createServer(async (req, res) => {
    const url = new URL(req.url, "http://127.0.0.1");
    const json = data => res.writeHead(200, { "content-type": "application/json" }).end(JSON.stringify(data));
    if (url.pathname === "/api/overview") return json({ workspace: { name: "app", note } });
    if (url.pathname === "/api/workspaces/note") {
      assert.equal(url.searchParams.get("workspace"), selected);
      let body = "";
      for await (const chunk of req) body += chunk;
      const payload = JSON.parse(body);
      if (payload.revision !== note.revision) return res.writeHead(409).end("{}");
      note = { ...payload, revision: payload.revision + 1 };
      workspaces[1].note = note;
      return json(note);
    }
    if (url.pathname === "/api/workspaces/visibility") {
      let body = "";
      for await (const chunk of req) body += chunk;
      const { id, hidden } = JSON.parse(body);
      workspaces.find(item => item.id === id).hidden = hidden;
      return json({ hidden });
    }
    if (url.pathname === "/api/workspaces") {
      if (req.method === "GET") return json({ can_add: true, workspaces: workspaces.filter(item => !item.hidden) });
      let body = "";
      for await (const chunk of req) body += chunk;
      const payload = JSON.parse(body);
      requests.push(payload);
      if (payload.path === "/new project") {
        workspaces.push({ id: added, name: "new project", path: payload.path, open: true, running: false });
        return json({ id: added });
      }
      if (payload.id === selected) workspaces[1].open = true;
      return json({ id: payload.id });
    }
    if (url.pathname === "/api/history") {
      const id = url.searchParams.get("workspace");
      requests.push(id);
      if (id === added) server.emit("added-history");
      return json({ path: "/s.jsonl", messages: [{ role: "user", text: "restored chat" }] });
    }
    if (url.pathname === "/api/events") {
      res.writeHead(200, { "content-type": "text/event-stream" });
      return res.write(": connected\n\n");
    }
    const file = url.pathname === "/" ? "index.html" : url.pathname.slice(1);
    const types = { ".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml" };
    const type = types[path.extname(file)];
    if (!type || path.basename(file) !== file) return res.writeHead(404).end("{}");
    fs.readFile(path.join(__dirname, "../../src/app/static", file), (error, data) => {
      if (error) return res.writeHead(404).end();
      res.writeHead(200, { "content-type": type + "; charset=utf-8" });
      res.end(data);
    });
  });
  await new Promise(resolve => server.listen(0, "127.0.0.1", resolve));
  const origin = "http://127.0.0.1:" + server.address().port;
  const ready = 'document.querySelector(".msg--user")?.textContent.includes("restored chat")' +
    ' || !document.querySelector("#workspace-error").hidden';
  let page;
  try {
    page = await launchPage({
      url: origin + "/?workspace=" + selected,
      extraArgs: ["--disable-extensions", "--disable-background-networking"],
    });
    await waitUntil(page.cdp, ready, 5000, "first load");
    assert.deepEqual(requests, [{ id: selected }, selected]);
    workspaces[1].open = false;
    const loaded = page.cdp.once("Page.loadEventFired");
    await page.cdp.send("Page.reload");
    await loaded;
    await waitUntil(page.cdp, ready, 5000, "reload workspace");
    assert.deepEqual(requests, [{ id: selected }, selected, { id: selected }, selected]);
    assert.equal(await evaluate(page.cdp, 'document.querySelector("#workspace-dialog").open'), false);
    const home = page.cdp.once("Page.loadEventFired");
    await page.cdp.send("Page.navigate", { url: origin + "/" });
    await home;
    await waitUntil(page.cdp, ready, 5000, "resume from root");
    assert.equal(await evaluate(page.cdp, "location.href"), origin + "/?workspace=" + selected);
    assert.deepEqual(requests, [{ id: selected }, selected, { id: selected }, selected, selected]);
    // 模拟保留页签重启服务后, 原连接因工作区尚未打开而终止。
    await waitUntil(page.cdp, "connected", 5000, "initial event stream");
    workspaces[1].open = false;
    await evaluate(page.cdp, `(() => {
      document.querySelector("#input").value = "draft";
      source.close();
      source.dispatchEvent(new Event("error"));
    })()`);
    await waitUntil(page.cdp, "connected", 6000, "reconnect restored workspace");
    assert.deepEqual(requests.slice(-2), [{ id: selected }, selected]);
    assert.equal(await evaluate(page.cdp, 'document.querySelector("#input").value'), "draft");

    await waitUntil(page.cdp, '!byId("workspace-note").hidden', 5000, "workspace note");
    await evaluate(page.cdp, 'byId("workspace-note").click()');
    await evaluate(page.cdp, 'byId("note-states").children[2].click()');
    assert.equal(await evaluate(page.cdp, 'byId("note-status").value'), "待评审");
    await evaluate(page.cdp, `(() => {
      byId("note-status").value = "待联调";
      byId("note-text").value = "检查登录";
    })()`);
    assert.equal(await evaluate(page.cdp, 'byId("note-text").clientHeight > 100'), true);
    note = { status: "进行中", text: "保留原接口", revision: 1 };
    await evaluate(page.cdp, 'byId("note-save").click()');
    await waitUntil(page.cdp, 'byId("note-error").textContent.includes("保留原接口")', 5000, "show concurrent update");
    assert.equal(await evaluate(page.cdp, 'byId("note-text").value'), "检查登录");
    await evaluate(page.cdp, 'byId("note-text").value += "\\n保留原接口"; byId("note-save").click()');
    await waitUntil(page.cdp, '!byId("note-dialog").open', 5000, "save merged note");
    assert.deepEqual(note, { status: "待联调", text: "检查登录\n保留原接口", revision: 2 });
    assert.equal(await evaluate(page.cdp, 'byId("note-preview").textContent'), "检查登录");
    await evaluate(page.cdp, 'document.querySelector("#workspace-switch").click()');
    const links = `[...document.querySelectorAll('#workspace-list a[target="_blank"]')].filter(a => a.getClientRects().length)`;
    await waitUntil(page.cdp, links + ".length === 3", 5000, "new-tab links for all workspaces");
    assert.equal(await evaluate(page.cdp, 'document.querySelector(".workspace-note-preview").textContent'), "待联调 · 检查登录");
    await evaluate(page.cdp, `(() => {
      const search = document.querySelector("#workspace-search");
      search.value = "backend";
      search.dispatchEvent(new Event("input", { bubbles: true }));
    })()`);
    await waitUntil(page.cdp, links + ".length === 1", 5000, "filter by parent directory");
    const result = await evaluate(page.cdp, links + '.map(a => [a.href, a.relList.contains("noopener")])');
    assert.deepEqual(result, [[origin + "/?workspace=" + other, true]]);
    assert.equal(workspaces[2].open, false);

    await evaluate(page.cdp, 'document.querySelector(".workspace-remove").click()');
    await waitUntil(page.cdp, 'document.querySelector(".workspace-empty")', 5000, "removed from results");
    assert.equal(workspaces[2].hidden, true);
    assert.equal(workspaces[2].open, false);
    await evaluate(page.cdp, 'document.querySelector("#workspace-removed button").click()');
    await waitUntil(page.cdp, links + ".length === 1", 5000, "undo restores filtered result");
    assert.equal(workspaces[2].hidden, false);
    assert.equal(await evaluate(page.cdp, 'document.querySelector("#workspace-search").value'), "backend");
    await evaluate(page.cdp, `(() => {
      const search = document.querySelector("#workspace-search");
      search.value = "";
      search.dispatchEvent(new Event("input"));
    })()`);
    assert.equal(await evaluate(page.cdp, 'document.querySelectorAll(".workspace-remove").length'), 2);
    await evaluate(page.cdp, 'document.querySelector("[aria-current=page] ~ .workspace-remove").click()');
    await waitUntil(page.cdp, links + ".length === 2", 5000, "hide current workspace");
    assert.equal(workspaces[1].hidden, true);
    assert.equal(await evaluate(page.cdp, 'document.querySelector("#input").value'), "draft");

    const opened = once(server, "added-history", { signal: AbortSignal.timeout(8000) });
    await page.cdp.send("Runtime.evaluate", {
      userGesture: true,
      expression: `document.querySelector("#workspace-path").value = "/new project";
        document.querySelector('#workspace-add [value="tab"]').click();`,
    });
    await opened;
    assert.deepEqual(requests.slice(-2), [{ path: "/new project" }, added]);
    assert.equal(await evaluate(page.cdp, "location.href"), origin + "/?workspace=" + selected);
    assert.equal(await evaluate(page.cdp, 'document.querySelector("#input").value'), "draft");

    // 当前页签仍可访问, 但从首页进入时不能按旧记录自动打开被移出的项目。
    const previous = JSON.stringify([selected, "main"]);
    await evaluate(page.cdp, `localStorage.setItem("tao.workspaces:/main", '${previous}')`);
    const returned = page.cdp.once("Page.loadEventFired");
    await page.cdp.send("Page.navigate", { url: origin + "/" });
    await returned;
    await waitUntil(page.cdp, ready, 5000, "skip hidden workspace on home");
    assert.equal(await evaluate(page.cdp, "location.href"), origin + "/?workspace=main");
  } finally {
    if (page) await page.dispose();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
});
