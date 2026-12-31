"use strict";

// URL 决定本页的目标。最近访问记录只在从服务根地址进入时参与选择。
function createWorkspacePicker({ list, open, pick, setHidden, icon }) {
  const dialog = document.getElementById("workspace-dialog");
  const search = document.getElementById("workspace-search");
  const count = document.getElementById("workspace-count");
  const results = document.getElementById("workspace-list");
  const form = document.getElementById("workspace-add");
  const path = document.getElementById("workspace-path");
  const browse = document.getElementById("workspace-pick");
  const removed = document.getElementById("workspace-removed");
  const undo = removed.querySelector("button");
  const error = document.getElementById("workspace-error");
  let id = new URLSearchParams(location.search).get("workspace");
  let rows = [];
  let ready = false;

  function link(target) {
    const url = new URL(location.href);
    url.searchParams.set("workspace", target);
    return url.href;
  }

  function recent(key) {
    try {
      const ids = JSON.parse(localStorage.getItem(key) || "[]");
      if (Array.isArray(ids)) return ids.filter(item => typeof item === "string");
    } catch {
      // 禁用存储时仍可依靠页签网址恢复。
    }
    return [];
  }

  function storageKey(data) {
    return "tao.workspaces:" + data.workspaces.find(item => item.id === "main").path;
  }

  function showError(message = "") {
    error.textContent = message;
    error.hidden = !message;
  }

  async function prepare({ reconnect = false } = {}) {
    let data;
    try {
      data = await list();
      const key = storageKey(data);
      const visible = new Set(data.workspaces.map(item => item.id));
      const previous = recent(key).filter(item => visible.has(item));
      id ??= previous[0] || "main";
      const target = data.workspaces.find(item => item.id === id);
      if (!target?.open) {
        const restored = await open({ id });
        if (restored.id !== id && restored.id !== "main") throw new Error("工作区标识不匹配");
        id = restored.id;
      }
      history.replaceState(history.state, "", link(id));
      if (!reconnect && target) {
        try {
          const next = [id, ...previous.filter(item => item !== id)];
          localStorage.setItem(key, JSON.stringify(next.slice(0, 60)));
        } catch {
          // 记录最近访问失败不影响当前会话。
        }
      }
      ready = true;
      return true;
    } catch (cause) {
      if (!data && (id === null || id === "main")) return true;
      ready = false;
      await show(data);
      showError("无法恢复工作区。" + cause.message);
      return false;
    }
  }

  function newTab(target, name) {
    const tab = document.createElement("a");
    tab.href = link(target);
    tab.target = "_blank";
    tab.rel = "noopener";
    tab.setAttribute("aria-label", "在新页签打开 " + name);
    const label = document.createElement("span");
    label.textContent = "新页签";
    tab.append(label, icon("new-tab"));
    return tab;
  }

  function row(item) {
    const line = document.createElement("div");
    line.className = "workspace-row";
    const anchor = document.createElement("a");
    anchor.href = link(item.id);
    const detail = document.createElement("span");
    detail.className = "workspace-row__detail";
    const heading = document.createElement("span");
    heading.className = "workspace-row__heading";
    const name = document.createElement("strong");
    name.textContent = item.name;
    heading.append(name);
    const current = ready && item.id === id && item.open;
    if (current) {
      anchor.setAttribute("aria-current", "page");
      anchor.onclick = event => {
        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        event.preventDefault();
        dialog.close();
      };
    }
    if (current || item.running) {
      const badge = document.createElement("span");
      badge.className = item.running ? "workspace-badge workspace-badge--running" : "workspace-badge";
      badge.textContent = [current && "当前", item.running && "运行中"].filter(Boolean).join(" · ");
      heading.append(badge);
    }
    const directory = document.createElement("small");
    const fullPath = document.createElement("bdi");
    fullPath.dir = "ltr";
    fullPath.textContent = item.path;
    directory.append(fullPath);
    directory.dataset.tip = item.path;
    detail.append(heading, directory);
    if (item.note?.status || item.note?.text) {
      const preview = document.createElement("small");
      preview.className = "workspace-note-preview";
      preview.textContent = [item.note.status, item.note.text.split("\n")[0]].filter(Boolean).join(" · ");
      detail.append(preview);
    }
    anchor.append(icon("folder"), detail);
    line.append(anchor, newTab(item.id, item.name));
    if (item.id !== "main") {
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "icon-btn workspace-remove";
      remove.setAttribute("aria-label", "从列表移出 " + item.name);
      remove.dataset.tip = "从列表移出，保留历史会话和运行中的任务";
      remove.append(icon("close"));
      remove.onclick = () => changeVisibility(item, true);
      line.append(remove);
    }
    return line;
  }

  function render() {
    const query = search.value.trim().toLowerCase();
    const matches = rows.filter(item =>
      item.name.toLowerCase().includes(query) || item.path.toLowerCase().includes(query));
    count.textContent = query ? matches.length + " / " + rows.length : String(rows.length);
    results.replaceChildren(...matches.map(row));
    results.scrollTop = 0;
    if (!matches.length) {
      const empty = document.createElement("p");
      empty.className = "workspace-empty";
      empty.textContent = "没有匹配的工作区";
      results.append(empty);
    }
  }

  async function changeVisibility(item, hidden) {
    showError();
    const scroll = results.scrollTop;
    if (undo.disabled) return;
    const controls = [undo, ...results.querySelectorAll(".workspace-remove")];
    for (const button of controls) button.disabled = true;
    try {
      await setHidden(item.id, hidden);
      const data = await list();
      updateRows(data);
      results.scrollTop = scroll;
      removed.hidden = !hidden;
      if (hidden) {
        removed.querySelector("span").textContent = "已移出「" + item.name + "」，历史会话已保留";
        undo.onclick = () => changeVisibility(item, false);
      }
      search.focus({ preventScroll: true });
    } catch (cause) {
      showError(cause.message);
    } finally {
      for (const button of controls) button.disabled = false;
    }
  }

  function updateRows(data) {
    form.hidden = !data.can_add;
    const order = recent(storageKey(data));
    const names = new Intl.Collator("zh-CN", { numeric: true });
    function rank(item) {
      if (item.id === id && item.open) return -3;
      if (item.running) return -2;
      const index = order.indexOf(item.id);
      return index === -1 ? order.length : index;
    }
    rows = data.workspaces.slice().sort((a, b) =>
      rank(a) - rank(b) || names.compare(a.name, b.name));
    render();
  }

  async function show(data) {
    showError();
    removed.hidden = true;
    search.value = "";
    rows = [];
    count.textContent = "";
    results.style.height = "";
    results.replaceChildren();
    if (!dialog.open) dialog.showModal();
    search.focus();
    try {
      data ??= await list();
      updateRows(data);
      // 过滤时固定搜索框位置, 避免弹窗随结果数量上下跳动。
      results.style.height = results.scrollHeight + "px";
    } catch (cause) {
      showError(cause.message);
    }
  }

  search.addEventListener("input", render);
  dialog.addEventListener("keydown", event => {
    if (event.isComposing || (event.target !== search && !results.contains(event.target))) return;
    const links = [...results.querySelectorAll("a:first-child")];
    if (!links.length) return;
    const index = links.indexOf(event.target.closest(".workspace-row")?.firstElementChild);
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const next = index + (event.key === "ArrowDown" ? 1 : -1);
      (links[next] || search).focus();
    } else if (event.key === "Enter" && (event.target === search || event.metaKey || event.ctrlKey)) {
      event.preventDefault();
      const selected = links[index] || links[0];
      (event.metaKey || event.ctrlKey ? selected.nextElementSibling : selected).click();
    }
  });

  function setPending(pending) {
    for (const control of form.elements) control.disabled = pending;
    form.setAttribute("aria-busy", String(pending));
  }

  browse.onclick = async () => {
    showError();
    setPending(true);
    try {
      const chosen = await pick();
      if (!chosen.cancelled && chosen.path) path.value = chosen.path;
    } catch (cause) {
      showError(cause.message);
    } finally {
      setPending(false);
      path.focus();
    }
  };

  form.onsubmit = async event => {
    event.preventDefault();
    showError();
    const separate = event.submitter?.value === "tab";
    // 必须在点击时同步创建页签。等待服务器确认路径后再导航, 路径不进入 URL。
    const tab = separate ? window.open("about:blank", "_blank") : null;
    if (tab) {
      tab.opener = null;
      tab.document.documentElement.style.colorScheme = "light dark";
      tab.document.body.textContent = "正在打开工作区…";
    }
    setPending(true);
    try {
      const result = await open({ path: path.value });
      if (separate && (!tab || tab.closed)) {
        showError("新页签未打开，请点击链接重试。");
        error.append(newTab(result.id, path.value));
        return;
      }
      if (tab) tab.location.replace(link(result.id));
      else if (result.id !== id || !ready) location.assign(link(result.id));
      path.value = "";
      dialog.close();
    } catch (cause) {
      tab?.close();
      showError(cause.message);
    } finally {
      setPending(false);
    }
  };

  document.getElementById("workspace-switch").onclick = () => show();
  return { get id() { return id ?? "main"; }, prepare };
}

function createWorkspaceNote({ byId, getJson, postJson }) {
  const button = byId("workspace-note");
  const dialog = byId("note-dialog");
  const status = byId("note-status");
  const text = byId("note-text");
  const error = byId("note-error");
  const save = byId("note-save");
  let latest;
  let revision;

  function update(note) {
    if (!note || note.revision < latest?.revision) return;
    latest = note;
    button.hidden = false;
    byId("note-badge").textContent = note.status;
    byId("note-preview").textContent = note.text.split("\n")[0] || "工作区便签";
    button.setAttribute("aria-label", "编辑工作区便签 " + button.textContent.trim());
  }

  button.onclick = () => {
    if (save.disabled) return;
    revision = latest.revision;
    status.value = latest.status;
    text.value = latest.text;
    error.hidden = true;
    save.textContent = "保存";
    dialog.showModal();
  };
  for (const preset of byId("note-states").children) {
    preset.onclick = () => {
      if (!status.disabled) status.value = preset.textContent;
    };
  }
  byId("note-cancel").onclick = () => dialog.close();
  dialog.oncancel = event => { if (save.disabled) event.preventDefault(); };
  byId("note-form").onsubmit = async event => {
    event.preventDefault();
    if (save.disabled) return;
    save.disabled = status.disabled = text.disabled = byId("note-cancel").disabled = true;
    try {
      update(await postJson("/api/workspaces/note", {
        status: status.value, text: text.value, revision,
      }, AbortSignal.timeout(15000)));
      dialog.close();
    } catch (cause) {
      error.hidden = false;
      error.textContent = cause.message;
      if (cause.status === 409) {
        const data = await getJson("/api/overview?tasks=0", { signal: AbortSignal.timeout(15000) }).catch(() => null);
        update(data?.workspace?.note);
        if (latest.revision > revision) {
          revision = latest.revision;
          error.textContent = "便签有更新，请在上方合并修改。\n最新状态：" + latest.status + "\n最新便签：" + latest.text;
          save.textContent = "合并后保存";
        }
      }
    } finally {
      save.disabled = status.disabled = text.disabled = byId("note-cancel").disabled = false;
    }
  };
  return update;
}
