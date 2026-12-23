"use strict";

function createFileViewer({ container, request, markdown, copyText, openImageLightbox }) {
  let active = null;

  function close(restore = false) {
    if (!active) return;
    const { controller, panel, trigger } = active;
    active = null;
    controller.abort();
    panel.remove();
    if (restore) trigger.focus({ preventScroll: true });
  }

  function open(trigger) {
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
        status.textContent = error.message || "文件读取失败";
        if (!page) {
          const retry = document.createElement("button");
          retry.type = "button";
          retry.textContent = target > 1 && cursor.line !== 1 ? "从头查看" : "重试";
          retry.onclick = () => { retry.remove(); load({ line: 1, offset: 0 }); };
          body.append(retry);
        }
      } finally {
        prev.disabled = next.disabled = false;
      }
    }

    mode.onclick = () => { rendered = !rendered; draw(); };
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
  document.addEventListener("keydown", event => {
    if (!active || event.key !== "Escape" || document.querySelector("dialog[open]")) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    close(true);
  }, true);
  return { close };
}
