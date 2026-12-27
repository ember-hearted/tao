"use strict";

const PAGED_KINDS = new Set(["text", "csv", "tsv", "json"]);
const MARKDOWN_PATH = /\.(md|markdown)$/i;
const TABLE_ROWS = 200;
const TABLE_COLUMNS = 50;
const JSON_DEPTH = 6;
const JSON_NODES = 400;

function parseDelimited(text, delimiter) {
  const rows = [];
  let row = [];
  let cell = "";
  let quoted = false;
  for (let index = 0; index < text.length; index += 1) {
    const char = text[index];
    if (quoted) {
      if (char !== '"') {
        cell += char;
      } else if (text[index + 1] === '"') {
        cell += '"';
        index += 1;
      } else {
        quoted = false;
      }
      continue;
    }
    if (char === '"' && cell === "") {
      quoted = true;
    } else if (char === delimiter) {
      row.push(cell);
      cell = "";
    } else if (char === "\n" || char === "\r") {
      if (char === "\r" && text[index + 1] === "\n") index += 1;
      row.push(cell);
      cell = "";
      rows.push(row);
      row = [];
    } else {
      cell += char;
    }
  }
  if (quoted) throw new Error("未闭合的引号");
  if (cell !== "" || row.length) {
    row.push(cell);
    rows.push(row);
  }
  return rows;
}

function jsonTree(value) {
  let nodes = 0;
  let truncated = false;
  const label = key => (key === null ? "" : `${key}: `);

  function build(item, key, depth) {
    if (nodes >= JSON_NODES) {
      truncated = true;
      return null;
    }
    nodes += 1;
    const container = Array.isArray(item) ? "数组" : "对象";
    if (item === null || typeof item !== "object") {
      const row = document.createElement("div");
      row.className = "fv-json__leaf";
      const name = document.createElement("span");
      name.className = "fv-json__key";
      name.textContent = label(key);
      const cell = document.createElement("span");
      cell.className = "fv-json__value";
      cell.textContent = JSON.stringify(item);
      row.append(name, cell);
      return row;
    }
    const entries = Array.isArray(item)
      ? item.map((child, index) => [String(index), child])
      : Object.entries(item);
    if (depth >= JSON_DEPTH) {
      const row = document.createElement("div");
      row.className = "fv-json__leaf";
      row.textContent = `${label(key)}${container}（${entries.length} 项，超过显示深度）`;
      return row;
    }
    const details = document.createElement("details");
    details.className = "fv-json__node";
    details.open = depth === 0;
    const summary = document.createElement("summary");
    summary.textContent = `${label(key)}${container} · ${entries.length} 项`;
    details.append(summary);
    const children = document.createElement("div");
    children.className = "fv-json__children";
    for (const [entryKey, entryValue] of entries) {
      const node = build(entryValue, entryKey, depth + 1);
      if (!node) break;
      children.append(node);
    }
    details.append(children);
    return details;
  }

  const root = build(value, null, 0);
  return { root, truncated };
}

function textSelection() {
  const selection = window.getSelection();
  return !!selection && !selection.isCollapsed && selection.toString().length > 0;
}

function viewerRef({ attachment, path, filePath }) {
  return attachment ? { attachment } : { path: path ?? filePath };
}

function createFileViewer({ container, request, rawUrl, markdown, copyText, openImageLightbox, open: openLocation, notify, settings }) {
  let active = null;
  let menuTrigger = null;
  let menuScroll = { top: 0, left: 0 };
  let hideTimer = 0;
  let successTimer = 0;
  let openSeq = 0;
  let ignoreFocus = null;

  const menu = document.createElement("span");
  menu.className = "file-open-menu";
  menu.hidden = true;
  menu.setAttribute("role", "toolbar");
  menu.setAttribute("aria-label", "文件操作");
  const openPath = document.createElement("span");
  openPath.className = "file-open-path";
  openPath.dir = "auto";
  const openRow = document.createElement("span");
  openRow.className = "file-open-actions";
  const openApp = document.createElement("button");
  openApp.type = "button";
  openApp.textContent = "打开所在位置";
  const openStatus = document.createElement("span");
  openStatus.className = "file-open-status";
  openStatus.setAttribute("role", "status");
  const more = document.createElement("button");
  more.type = "button";
  more.textContent = "打开方式";
  const options = document.createElement("span");
  options.className = "fv-options";
  options.innerHTML = `
    <button type="button" data-builtin>内置预览</button>
    <button type="button" data-external>外部打开</button>
    <button type="button" data-system>系统默认打开</button>
    <button type="button" data-choose>选择其他应用…</button>
    <button type="button" data-settings>打开方式设置</button>`;
  options.querySelector("[data-settings]").hidden = !settings;
  openRow.append(openApp, more, openStatus);
  menu.append(openPath, openRow, options);
  expand(false);
  document.body.append(menu);

  function cancelHide() {
    window.clearTimeout(hideTimer);
    hideTimer = 0;
  }

  function resetMenuButton() {
    expand(false);
    for (const item of menu.querySelectorAll("button")) {
      item.disabled = false;
      if (item.dataset.label) item.textContent = item.dataset.label;
    }
    openApp.textContent = "打开所在位置";
    openStatus.textContent = "";
    openStatus.classList.remove("error");
  }

  function triggerLabel(trigger) {
    const path = trigger.dataset.filePath;
    if (path) {
      const line = Number(trigger.dataset.line || 1);
      const column = Number(trigger.dataset.column || 1);
      if (!Number.isFinite(line) || line < 1) return path;
      if (line > 1 || column > 1) return `${path}:${line}${column > 1 ? `:${column}` : ""}`;
      return path;
    }
    const name = trigger.textContent.trim();
    return name || trigger.dataset.attachment || "附件";
  }

  function hideMenu() {
    cancelHide();
    window.clearTimeout(successTimer);
    successTimer = 0;
    openSeq += 1;
    menuTrigger = null;
    menu.hidden = true;
    openPath.textContent = "";
    resetMenuButton();
    if (menu.parentNode !== document.body) document.body.append(menu);
  }

  function expand(show) {
    options.hidden = !show;
    more.setAttribute("aria-expanded", String(show));
    if (show) cancelHide();
    if (!menu.hidden) placeMenu();
  }

  function scheduleHide() {
    if (!options.hidden) return;
    cancelHide();
    hideTimer = window.setTimeout(() => {
      hideTimer = 0;
      hideMenu();
    }, 180);
  }

  function triggerFor(node) {
    if (!(node instanceof Element)) return null;
    const trigger = node.closest("button[data-file-path],button[data-attachment]");
    return trigger && container.contains(trigger) && !trigger.disabled ? trigger : null;
  }

  function placeMenu() {
    const trigger = menuTrigger;
    if (!trigger || !trigger.isConnected) {
      hideMenu();
      return;
    }
    const rect = trigger.getBoundingClientRect();
    const width = menu.offsetWidth;
    const height = menu.offsetHeight;
    const gap = 6;
    const margin = 4;
    const left = Math.min(Math.max(margin, rect.left), Math.max(margin, window.innerWidth - width - margin));
    let top = rect.bottom + gap;
    if (top + height > window.innerHeight - margin) {
      top = Math.max(margin, rect.top - height - gap);
    }
    menu.style.left = `${left}px`;
    menu.style.top = `${top}px`;
    const placed = menu.getBoundingClientRect();
    const dx = left - placed.left;
    const dy = top - placed.top;
    if (dx || dy) {
      menu.style.left = `${left + dx}px`;
      menu.style.top = `${top + dy}px`;
    }
  }

  function showMenu(trigger) {
    if (textSelection() || !options.hidden) return;
    if (trigger === menuTrigger && !menu.hidden) {
      cancelHide();
      return;
    }
    hideMenu();
    menuTrigger = trigger;
    openPath.textContent = triggerLabel(trigger);
    menu.hidden = false;
    placeMenu();
    menuScroll = { top: container.scrollTop, left: container.scrollLeft };
  }

  function insideMenu(node) {
    return !!node && menu.contains(node);
  }

  function keptOpen(next) {
    return !!next && (insideMenu(next) || next === menuTrigger || menuTrigger.contains(next));
  }

  more.onclick = () => expand(options.hidden);
  options.querySelector("[data-builtin]").onclick = () => {
    if (menuTrigger?.isConnected) open(menuTrigger, true);
  };
  options.querySelector("[data-settings]").onclick = () => {
    hideMenu();
    active?.cancelAuto();
    settings?.();
  };
  openApp.onclick = () => menuOpen(openApp, { folder: true });
  for (const mode of ["external", "system", "choose"]) {
    const button = options.querySelector(`[data-${mode}]`);
    button.dataset.label = button.textContent;
    button.onclick = () => menuOpen(button, { mode, line: Number(menuTrigger?.dataset.line || 1) });
  }

  async function menuOpen(button, action) {
    const trigger = menuTrigger;
    if (!trigger?.isConnected || button.disabled) return;
    active?.cancelAuto();
    const ref = viewerRef(trigger.dataset);
    const seq = (openSeq += 1);
    openStatus.textContent = "";
    openStatus.classList.remove("error");
    for (const item of menu.querySelectorAll("button")) item.disabled = true;
    button.textContent = "正在打开…";
    placeMenu();
    try {
      const result = await openLocation({ ...ref, ...action });
      if (seq !== openSeq) return;
      if (result?.cancelled) return hideMenu();
      if (result?.kind === "choices") return open(trigger, false, trigger.dataset, result, action);
      button.textContent = action.folder ? "已打开所在位置" : "已打开";
      placeMenu();
      successTimer = window.setTimeout(() => {
        successTimer = 0;
        hideMenu();
      }, 600);
    } catch (error) {
      if (seq !== openSeq) return;
      for (const item of menu.querySelectorAll("button")) item.disabled = false;
      button.textContent = button.dataset.label || "重试";
      openStatus.classList.add("error");
      openStatus.textContent = (error && error.message) || "打开失败";
      placeMenu();
      notify?.((error && error.message) || "打开失败", true);
    }
  }

  function close(restore = false) {
    hideMenu();
    if (!active) return;
    const { controller, panel, trigger } = active;
    active = null;
    controller.abort();
    panel.remove();
    if (restore) trigger?.focus({ preventScroll: true });
  }

  function open(trigger, builtin = false, choice = trigger.dataset, initialChoices, initialAction) {
    close();
    const { line, column } = choice.line ? choice : trigger?.dataset ?? choice;
    let ref = viewerRef(choice);
    let automatic = !builtin;
    const target = Number(line || 1);
    const panel = document.createElement("aside");
    panel.className = "file-viewer";
    panel.setAttribute("aria-label", "文件预览");
    panel.innerHTML = `
      <header><strong dir="auto"></strong>
        <button type="button" data-external>外部打开</button>
        <button type="button" aria-label="关闭预览" data-close>×</button></header>
      <div class="fv-actions">
        <button type="button" data-copy>复制路径</button>
        <button type="button" data-mode hidden></button>
        <button type="button" data-content hidden>复制本页</button>
        <button type="button" data-open>打开所在位置</button>
      </div>
      <div class="fv-page" tabindex="0"></div>
      <footer><span role="status"></span><button type="button" data-choose hidden>选择其他应用…</button>
        <button type="button" data-prev hidden>上一页</button>
        <button type="button" data-next hidden>下一页</button></footer>`;
    const find = selector => panel.querySelector(selector);
    const title = find("strong");
    const status = find('[role="status"]');
    const body = find(".fv-page");
    const mode = find("[data-mode]");
    const prev = find("[data-prev]");
    const next = find("[data-next]");
    const copy = find("[data-copy]");
    const content = find("[data-content]");
    const locateButton = find("[data-open]");
    const controller = new AbortController();
    const external = find("[data-external]");
    const choose = find("[data-choose]");
    choose.onclick = () => launch({ mode: "choose", line: target });
    const current = () => !controller.signal.aborted;
    active = { trigger, panel, controller, cancelAuto: () => { automatic = false; } };
    title.textContent = ref.path || choice.name || trigger?.textContent || "附件";
    if (ref.attachment) copy.textContent = "复制文件名";
    find("[data-close]").onclick = () => close(true);
    document.body.append(panel);
    find("[data-close]").focus({ preventScroll: true });

    const history = [];
    let page;
    let position = { line: target, offset: 0 };
    let rendered = false;
    let busy = false;
    let nextLine;

    const description = () => {
      if (!PAGED_KINDS.has(page.kind)) return `${page.mime || "application/octet-stream"} · ${page.size ?? 0} 字节`;
      if (!page.size) return "空文件";
      return `第 ${page.line} 行起 · ${page.next_offset ?? page.size} / ${page.size} 字节`;
    };

    function drawSource() {
      const source = document.createElement("pre");
      const gutter = document.createElement("pre");
      gutter.setAttribute("aria-hidden", "true");
      const rows = String(page.data ?? "").split("\n");
      const numbers = rows.map((_, index) => page.line + index);
      const group = 256;
      if (numbers.length <= group) {
        gutter.textContent = numbers.join("\n");
      } else {
        gutter.style.setProperty("--digits", String(numbers.at(-1)).length);
        for (let i = 0; i < numbers.length; i += group) {
          const block = document.createElement("span");
          const lines = numbers.slice(i, i + group);
          block.style.height = `${lines.length}lh`;
          block.textContent = lines.join("\n") + (i + group < numbers.length ? "\n" : "");
          gutter.append(block);
        }
      }
      if (page.line === target && (target > 1 || column > 1) && !position.offset) {
        const mark = document.createElement("mark");
        const first = rows[0].replace(/\r$/, "");
        const at = Number(column || 1) - 1;
        if (at > 0 && at < first.length) {
          const chars = Array.from(first);
          const focus = document.createElement("b");
          focus.textContent = chars[at] || "";
          mark.append(chars.slice(0, at).join(""), focus, chars.slice(at + 1).join(""));
        } else mark.textContent = first || " ";
        source.append(mark, String(page.data ?? "").slice(rows[0].length));
      } else source.textContent = page.data;
      const code = document.createElement("div");
      code.className = "fv-source";
      code.append(gutter, source);
      body.append(code);
      const focus = source.querySelector("b");
      if (focus) focus.scrollIntoView({ block: "nearest", inline: "center" });
    }

    function drawMarkdown() {
      const article = document.createElement("article");
      article.className = "msg--agent";
      const text = document.createElement("div");
      text.className = "text";
      text.innerHTML = markdown.render(page.data);
      article.append(text);
      body.append(article);
    }

    function drawTable() {
      const rows = parseDelimited(String(page.data ?? ""), page.kind === "tsv" ? "\t" : ",");
      if (!rows.length) throw new Error("空表格");
      const shown = rows.slice(0, TABLE_ROWS).map(row => row.slice(0, TABLE_COLUMNS));
      const table = document.createElement("table");
      table.className = "fv-table";
      const rowFor = (cells, tag) => {
        const tr = document.createElement("tr");
        for (const value of cells) {
          const cell = document.createElement(tag);
          cell.textContent = value;
          tr.append(cell);
        }
        return tr;
      };
      if (shown.length >= 2) {
        const head = document.createElement("thead");
        head.append(rowFor(shown[0], "th"));
        table.append(head);
      }
      const rowsBody = document.createElement("tbody");
      for (const row of shown.length >= 2 ? shown.slice(1) : shown) rowsBody.append(rowFor(row, "td"));
      table.append(rowsBody);
      const wrap = document.createElement("div");
      wrap.className = "fv-table-wrap";
      wrap.append(table);
      if (rows.length > TABLE_ROWS || rows.slice(0, TABLE_ROWS).some(row => row.length > TABLE_COLUMNS)) {
        const note = document.createElement("p");
        note.className = "fv-note";
        note.textContent = "仅显示前 200 行、前 50 列";
        wrap.append(note);
      }
      body.append(wrap);
    }

    function drawJson(parsed) {
      const { root, truncated } = jsonTree(parsed);
      const wrap = document.createElement("div");
      wrap.className = "fv-json";
      if (root) wrap.append(root);
      if (truncated) {
        const note = document.createElement("p");
        note.className = "fv-note";
        note.textContent = "仅显示前 400 个节点";
        wrap.append(note);
      }
      body.append(wrap);
    }

    function drawImage() {
      const url = rawUrl(ref);
      const button = document.createElement("button");
      button.type = "button";
      button.className = "fv-image-button";
      button.setAttribute("aria-label", `放大图片：${page.path}`);
      const image = document.createElement("img");
      image.className = "fv-image";
      watchMedia(image);
      image.src = url;
      image.alt = page.path;
      image.decoding = "async";
      button.append(image);
      button.onclick = () => openImageLightbox(url);
      body.append(button);
    }

    function drawFrame() {
      const frame = document.createElement("iframe");
      frame.className = "fv-frame";
      frame.setAttribute("aria-label", page.path);
      watchMedia(frame);
      frame.src = rawUrl(ref);
      body.append(frame);
    }

    function drawMedia() {
      const media = document.createElement(page.kind);
      media.className = "fv-media";
      media.controls = true;
      media.preload = "metadata";
      watchMedia(media);
      media.src = rawUrl(ref);
      body.append(media);
    }

    function drawBinary() {
      const info = document.createElement("div");
      info.className = "fv-info";
      const message = document.createElement("p");
      message.textContent = "这个文件没有可读的文本预览。";
      const meta = document.createElement("p");
      meta.textContent = `${page.mime || "application/octet-stream"} · ${page.size ?? 0} 字节`;
      info.append(message, meta);
      const hex = String(page.data || "").replace(/\s/g, "");
      if (/^(?:[\da-f]{2})+$/i.test(hex)) {
        const dump = document.createElement("pre");
        dump.className = "fv-hex";
        const bytes = hex.match(/../g);
        const lines = [];
        for (let i = 0; i < bytes.length; i += 16) {
          const row = bytes.slice(i, i + 16);
          const ascii = row.map(byte => String.fromCharCode(parseInt(byte, 16))).join("").replace(/[^ -~]/g, ".");
          lines.push(`${i.toString(16).padStart(8, "0")}  ${row.join(" ").padEnd(47)}  ${ascii}`);
        }
        message.textContent = `十六进制预览 · 前 ${bytes.length} 字节`;
        dump.textContent = lines.join("\n");
        info.append(dump);
      }
      body.append(info);
      fallback();
    }

    function watchMedia(element) {
      element.addEventListener("error", () => {
        if (!current() || !body.contains(element)) return;
        const note = document.createElement("p");
        note.className = "fv-info";
        note.textContent = "无法预览此媒体，可尝试外部打开。";
        body.append(note);
        fallback();
      }, { once: true });
    }

    function fallback() {
      choose.hidden = false;
      if (current() && automatic && page.auto_fallback === true) launch({ mode: "fallback", line: target });
    }

    function drawChoices(result, action) {
      const list = document.createElement("div");
      list.className = "fv-choices";
      const choices = result.choices || [];
      list.textContent = choices.length > 1 ? "找到多个匹配项，请选择文件" : "未能搜索全部目录，请确认文件";
      for (const item of choices) {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = item.path || item.name || item.attachment;
        button.onclick = () => {
          if (!current() || busy || !body.contains(button)) return;
          if (action) launch(action, item);
          else open(trigger, builtin, { ...item, line, column });
        };
        list.append(button);
      }
      body.replaceChildren(list);
      for (const button of [external, locateButton, choose, copy, mode, content, prev, next]) button.hidden = true;
      status.textContent = "选择文件";
    }

    const renderers = new Map([
      ["csv", drawTable], ["tsv", drawTable], ["json", () => drawJson(JSON.parse(page.data))],
      ["image", drawImage], ["pdf", drawFrame], ["audio", drawMedia],
      ["video", drawMedia], ["binary", drawBinary],
      ["text", drawSource], ["document", drawSource], ["markdown", drawMarkdown],
    ]);

    function draw() {
      body.replaceChildren();
      body.scrollTo(0, 0);
      mode.textContent = rendered ? "查看源码" : "阅读视图";
      nextLine = (page.line || 1) + String(page.data ?? "").split("\n").length - 1;
      const render = renderers.get(rendered ? "markdown" : page.kind) || drawSource;
      try {
        render();
      } catch (error) {
        if (["image", "audio", "video", "pdf"].includes(page.kind)) {
          body.textContent = "无法预览此媒体，可尝试外部打开。";
          fallback();
          return;
        }
        if (!["csv", "tsv", "json"].includes(page.kind) && !rendered) throw error;
        rendered = false;
        mode.hidden = true;
        drawSource();
      }
    }

    async function load(cursor, direction = 0) {
      status.textContent = "正在读取文件…";
      status.classList.remove("error");
      lock(true);
      const preview = () => request({ ...ref, ...cursor, ...(builtin ? { builtin: true } : {}) }, controller.signal);
      let warning = "";
      try {
        let result = await preview();
        if (!current()) return;
        if (result.ref) ref = viewerRef(result.ref);
        if (result.kind === "external" && result.path) title.textContent = result.path;
        if (result.kind === "external" && !builtin) {
          builtin = true;
          if (automatic) {
            automatic = false;
            status.textContent = "正在外部打开…";
            const action = { mode: "preferred", line: target };
            try {
              const opened = await openLocation({ ...ref, ...action });
              if (!current()) return;
              if (opened?.kind === "choices") return drawChoices(opened, action);
              return close();
            } catch (error) {
              if (!current()) return;
              warning = `外部打开失败，已切换到内置预览：${error?.message || "未知错误"}`;
            }
          }
          result = await preview();
          if (!current()) return;
          if (result.ref) ref = viewerRef(result.ref);
        }
        if (result.kind === "external") throw new Error("内置预览不可用");
        if (result.kind === "choices") return drawChoices(result);
        if (direction > 0) history.push(position);
        if (direction < 0) history.pop();
        if (!direction) history.length = 0;
        page = result;
        position = cursor;
        title.textContent = page.path || title.textContent;
        copy.textContent = ref.attachment ? "复制文件名" : "复制路径";
        const markdownMode = page.kind === "document" ||
          (page.kind === "text" && page.offset === 0 && page.next_offset === null && MARKDOWN_PATH.test(page.path));
        mode.hidden = !markdownMode;
        rendered = markdownMode;
        const paged = PAGED_KINDS.has(page.kind);
        prev.hidden = !paged || (!history.length && !page.offset);
        prev.textContent = history.length ? "上一页" : "从头查看";
        next.hidden = !paged || page.next_offset == null;
        content.hidden = !paged;
        if (page.kind === "text" && cursor.line > 1 && page.line === 1) {
          warning += ` 未找到第 ${cursor.line} 行，已从第 1 行显示。`;
        }
        status.textContent = warning || description();
        draw();
      } catch (error) {
        if (controller.signal.aborted) return;
        status.classList.add("error");
        status.textContent = (error && error.message) || "文件读取失败";
        notify?.(status.textContent, true);
        if (!page) {
          mode.hidden = true;
          content.hidden = true;
          prev.hidden = true;
          next.hidden = true;
          const retry = document.createElement("button");
          retry.type = "button";
          retry.textContent = target > 1 && cursor.line !== 1 ? "从头查看" : "重试";
          retry.onclick = () => {
            retry.remove();
            load({ line: 1, offset: 0 });
          };
          body.replaceChildren(retry);
        }
      } finally {
        if (!busy) lock(false);
      }
    }

    mode.onclick = () => {
      rendered = !rendered;
      draw();
    };

    function lock(value) {
      for (const button of [prev, next, external, choose, locateButton, copy, ...body.querySelectorAll(".fv-choices button")]) {
        button.disabled = value;
      }
    }

    async function launch(action, item) {
      if (!current() || busy) return;
      automatic = false;
      busy = true;
      lock(true);
      status.classList.remove("error");
      status.textContent = action.folder ? "正在打开所在位置…" : "正在外部打开…";
      try {
        const result = await openLocation({ ...(item ? viewerRef(item) : ref), ...action });
        if (!current()) return;
        if (result?.cancelled) {
          status.textContent = "已取消选择应用";
          return;
        }
        if (result?.kind === "choices") return drawChoices(result, action);
        if (item) return close();
        status.textContent = action.folder ? "已打开所在位置" : "已外部打开";
      } catch (error) {
        if (!current()) return;
        if (item && action.mode === "preferred") {
          notify?.(error?.message || "外部打开失败，正在切换到内置预览", true);
          return open(trigger, true, item);
        }
        status.classList.add("error");
        status.textContent = (error && error.message) || "打开失败";
        if (!item && !action.folder) choose.hidden = false;
        notify?.(status.textContent, true);
      } finally {
        busy = false;
        lock(false);
      }
    }

    locateButton.onclick = () => launch({ folder: true });
    external.onclick = () => launch({ mode: "external", line: target });
    prev.onclick = () => history.length ? load(history.at(-1), -1) : load({ line: 1, offset: 0 });
    next.onclick = () => load({ offset: page.next_offset, line: nextLine }, 1);
    copy.onclick = async () => {
      status.textContent = await copyText(ref.path || title.textContent) ? "已复制" : "复制失败，请手动选择路径";
    };
    content.onclick = async () => {
      status.textContent = await copyText(page.data) ? "已复制本页" : "复制失败，请手动选择内容";
    };
    if (initialChoices) drawChoices(initialChoices, initialAction);
    else load(position);
  }

  container.addEventListener("contextmenu", event => {
    const trigger = triggerFor(event.target);
    if (!trigger || textSelection()) return;
    event.preventDefault();
    hideMenu();
    showMenu(trigger);
    expand(true);
    options.querySelector("button").focus({ preventScroll: true });
    active?.cancelAuto();
  });
  document.addEventListener("pointerdown", event => {
    if (!menu.hidden && !insideMenu(event.target)) hideMenu();
  }, true);
  document.addEventListener("focusin", event => {
    if (!options.hidden && !keptOpen(event.target)) hideMenu();
  });
  container.addEventListener("click", event => {
    const trigger = triggerFor(event.target);
    if (!trigger || textSelection()) return;
    open(trigger);
  });
  container.addEventListener("pointerover", event => {
    const trigger = triggerFor(event.target);
    if (trigger) showMenu(trigger);
  });
  container.addEventListener("pointerout", event => {
    if (!menuTrigger || keptOpen(event.relatedTarget)) return;
    scheduleHide();
  });
  menu.addEventListener("pointerover", cancelHide);
  menu.addEventListener("pointerout", event => {
    if (!menuTrigger || keptOpen(event.relatedTarget)) return;
    scheduleHide();
  });
  container.addEventListener("focusin", event => {
    const trigger = triggerFor(event.target);
    if (trigger === ignoreFocus) {
      ignoreFocus = null;
      return;
    }
    if (trigger) showMenu(trigger);
  });
  container.addEventListener("focusout", event => {
    if (!menuTrigger || keptOpen(event.relatedTarget)) return;
    scheduleHide();
  });
  menu.addEventListener("focusin", cancelHide);
  menu.addEventListener("focusout", event => {
    if (!menuTrigger || keptOpen(event.relatedTarget)) return;
    scheduleHide();
  });
  container.addEventListener("keydown", event => {
    if (event.key !== "Tab" || event.shiftKey || menu.hidden || document.activeElement !== menuTrigger) return;
    event.preventDefault();
    openApp.focus({ preventScroll: true });
  });
  menu.addEventListener("keydown", event => {
    if (event.key !== "Tab" || !event.shiftKey || document.activeElement !== openApp) return;
    event.preventDefault();
    menuTrigger?.focus({ preventScroll: true });
  });
  container.addEventListener("scroll", event => {
    if (!menuTrigger || menu.hidden) return;
    if (event.target === container && container.scrollTop === menuScroll.top && container.scrollLeft === menuScroll.left) return;
    hideMenu();
  }, { capture: true, passive: true });
  window.addEventListener("scroll", hideMenu, { passive: true });
  document.addEventListener("selectionchange", () => {
    if (textSelection() && !menu.hidden) hideMenu();
  });
  document.addEventListener("keydown", event => {
    if (event.key !== "Escape") return;
    if (!menu.hidden) {
      event.preventDefault();
      event.stopImmediatePropagation();
      const trigger = menuTrigger;
      const restore = insideMenu(document.activeElement);
      hideMenu();
      if (restore && trigger) {
        ignoreFocus = trigger;
        trigger.focus({ preventScroll: true });
      }
      return;
    }
    if (!active || document.querySelector("dialog[open]")) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    close(true);
  }, true);
  return {
    close,
    open: (ref, { builtin = false } = {}) => open(null, builtin, ref),
  };
}
