"use strict";

function createFileViewer({ container, request, markdown, copyText, openImageLightbox, open: openWithSystem, notify }) {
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
  const openApp = document.createElement("button");
  openApp.type = "button";
  openApp.textContent = "用系统应用打开";
  const openStatus = document.createElement("span");
  openStatus.className = "file-open-status";
  openStatus.setAttribute("role", "status");
  menu.append(openApp, openStatus);
  document.body.append(menu);

  function cancelHide() {
    window.clearTimeout(hideTimer);
    hideTimer = 0;
  }

  function resetMenuButton() {
    openApp.disabled = false;
    openApp.textContent = "用系统应用打开";
    openStatus.textContent = "";
    openStatus.classList.remove("error");
  }

  function hideMenu() {
    cancelHide();
    window.clearTimeout(successTimer);
    successTimer = 0;
    openSeq += 1;
    menuTrigger = null;
    menu.hidden = true;
    resetMenuButton();
    if (menu.parentNode !== document.body) document.body.append(menu);
  }

  function scheduleHide() {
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
    if (trigger === menuTrigger && !menu.hidden) {
      cancelHide();
      return;
    }
    hideMenu();
    menuTrigger = trigger;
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

  openApp.onclick = async () => {
    const trigger = menuTrigger;
    if (!trigger || openApp.disabled) return;
    const ref = trigger.dataset.attachment
      ? { attachment: trigger.dataset.attachment }
      : { path: trigger.dataset.filePath };
    const seq = (openSeq += 1);
    openStatus.textContent = "";
    openStatus.classList.remove("error");
    openApp.disabled = true;
    openApp.textContent = "正在打开…";
    placeMenu();
    try {
      const result = await openWithSystem(ref);
      if (seq !== openSeq) return;
      openApp.textContent = result && result.folder ? "已打开所在目录" : "已打开";
      placeMenu();
      if (result && result.folder) notify?.("系统应用无法打开文件，已打开文件所在目录");
      successTimer = window.setTimeout(() => {
        successTimer = 0;
        hideMenu();
      }, 600);
    } catch (error) {
      if (seq !== openSeq) return;
      openApp.disabled = false;
      openApp.textContent = "重试";
      openStatus.classList.add("error");
      openStatus.textContent = (error && error.message) || "打开失败";
      placeMenu();
      notify?.((error && error.message) || "打开失败", true);
    }
  };

  function close(restore = false) {
    hideMenu();
    if (!active) return;
    const { controller, panel, trigger } = active;
    active = null;
    controller.abort();
    panel.remove();
    if (restore) trigger.focus({ preventScroll: true });
  }

  function open(trigger) {
    hideMenu();
    close();
    const { filePath, attachment, line, column } = trigger.dataset;
    const ref = attachment ? { attachment } : { path: filePath };
    const target = Number(line || 1);
    const panel = document.createElement("aside");
    panel.className = "file-viewer";
    panel.setAttribute("aria-label", "文件预览");
    panel.innerHTML = `
      <header><strong dir="auto"></strong><button type="button" aria-label="关闭预览" data-close>×</button></header>
      <div class="fv-actions">
        <button type="button" data-mode hidden></button>
        <button type="button" data-copy>复制路径</button>
        <button type="button" data-content hidden>复制本页</button>
        <button type="button" data-open>用系统应用打开</button>
      </div>
      <div class="fv-page" tabindex="0"></div>
      <footer><span role="status"></span><button type="button" data-prev hidden>上一页</button>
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
    const system = find("[data-open]");
    const controller = new AbortController();
    active = { trigger, panel, controller };
    title.textContent = filePath || trigger.textContent;
    if (attachment) copy.textContent = "复制文件名";
    find("[data-close]").onclick = () => close(true);
    document.body.append(panel);
    find("[data-close]").focus({ preventScroll: true });

    const history = [];
    let page;
    let position = { line: target, offset: 0 };
    let rendered = false;
    let nextLine;
    const description = () => page.size
      ? `第 ${page.line} 行起 · ${page.next_offset ?? page.size} / ${page.size} 字节`
      : "空文件";

    function draw() {
      body.replaceChildren();
      body.scrollTo(0, 0);
      mode.textContent = rendered ? "查看源码" : "阅读视图";
      if (rendered) {
        const article = document.createElement("article");
        article.className = "msg--agent";
        const text = document.createElement("div");
        text.className = "text";
        text.innerHTML = markdown.render(page.data);
        article.append(text);
        body.append(article);
        return;
      }
      const source = document.createElement("pre");
      const gutter = document.createElement("pre");
      gutter.setAttribute("aria-hidden", "true");
      const rows = page.data.split("\n");
      nextLine = page.line + rows.length - 1;
      gutter.textContent = rows.map((_, i) => page.line + i).join("\n");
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
        source.append(mark, page.data.slice(rows[0].length));
      } else source.textContent = page.data;
      const code = document.createElement("div");
      code.className = "fv-source";
      code.append(gutter, source);
      body.append(code);
      const focus = source.querySelector("b");
      if (focus) focus.scrollIntoView({ block: "nearest", inline: "center" });
    }

    async function load(cursor, direction = 0) {
      status.textContent = "正在读取文件…";
      status.classList.remove("error");
      prev.disabled = next.disabled = true;
      try {
        const result = await request({ ...ref, ...cursor }, controller.signal);
        if (controller.signal.aborted) return;
        if (result.kind === "image") {
          close(true);
          openImageLightbox(`data:${result.mime};base64,${result.data}`);
          return;
        }
        if (direction > 0) history.push(position);
        if (direction < 0) history.pop();
        if (!direction) history.length = 0;
        page = result;
        position = cursor;
        title.textContent = page.path;
        mode.hidden = page.offset !== 0 || page.next_offset !== null || !/\.(md|markdown)$/i.test(page.path);
        rendered = !mode.hidden;
        prev.hidden = !history.length && !page.offset;
        prev.textContent = history.length ? "上一页" : "从头查看";
        next.hidden = page.next_offset === null;
        content.hidden = false;
        status.textContent = description();
        draw();
      } catch (error) {
        if (controller.signal.aborted) return;
        status.classList.add("error");
        status.textContent = error.message || "文件读取失败";
        notify?.(status.textContent, true);
        if (!page) {
          const retry = document.createElement("button");
          retry.type = "button";
          retry.textContent = target > 1 && cursor.line !== 1 ? "从头查看" : "重试";
          retry.onclick = () => { retry.remove(); load({ line: 1, offset: 0 }); };
          const fallback = document.createElement("button");
          fallback.type = "button";
          fallback.textContent = "用系统应用打开";
          fallback.onclick = () => openSystem(ref);
          body.append(retry, fallback);
        }
      } finally {
        prev.disabled = next.disabled = false;
      }
    }

    mode.onclick = () => { rendered = !rendered; draw(); };
    async function openSystem(targetRef = ref) {
      if (system.disabled) return;
      system.disabled = true;
      status.classList.remove("error");
      status.textContent = "正在用系统应用打开…";
      try {
        const result = await openWithSystem(targetRef);
        if (controller.signal.aborted) return;
        if (result && result.folder) {
          status.textContent = "系统应用无法打开文件，已打开所在目录";
          notify?.("已打开文件所在目录");
        } else {
          status.textContent = "已用系统应用打开";
          notify?.("已用系统应用打开");
        }
      } catch (error) {
        if (controller.signal.aborted) return;
        status.classList.add("error");
        status.textContent = (error && error.message) || "打开失败";
        notify?.(status.textContent, true);
      } finally {
        system.disabled = false;
      }
    }
    system.onclick = () => openSystem();
    prev.onclick = () => history.length ? load(history.at(-1), -1) : load({ line: 1, offset: 0 });
    next.onclick = () => load({ offset: page.next_offset, line: nextLine }, 1);
    copy.onclick = async () => {
      status.textContent = await copyText(filePath || title.textContent) ? "已复制" : "复制失败，请手动选择路径";
    };
    content.onclick = async () => {
      status.textContent = await copyText(page.data) ? "已复制本页" : "复制失败，请手动选择内容";
    };
    load(position);
  }

  container.addEventListener("click", event => {
    const trigger = event.target.closest("button[data-file-path],button[data-attachment]");
    if (trigger && !trigger.disabled) open(trigger);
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
  return { close };
}
