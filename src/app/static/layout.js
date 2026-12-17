"use strict";
/* --chat-w 是正文宽度；侧栏与窗口大小只限制当前显示，不改用户偏好。 */
(() => {
  const stage = document.querySelector(".stage");
  const scroll = document.querySelector(".stage__body");
  if (!stage || !scroll) return;

  const KEY = "tao.chat.width";
  const MIN = 60;
  const MAX = 95;
  const DEFAULT = 70;
  const STEP = 1;
  const desktop = window.matchMedia("(min-width: 901px)");
  const clamp = (value, lo, hi) => Math.min(hi, Math.max(lo, value));

  function availableWidth() {
    const style = getComputedStyle(scroll);
    const padding = (Number.parseFloat(style.paddingLeft) || 0) + (Number.parseFloat(style.paddingRight) || 0);
    return Math.max(scroll.clientWidth - padding, 0);
  }

  function readPref() {
    try {
      const value = localStorage.getItem(KEY);
      if (!value) return DEFAULT;
      if (value.endsWith("%")) {
        const percent = Number(value.slice(0, -1));
        return Number.isFinite(percent) ? clamp(percent, MIN, MAX) : DEFAULT;
      }
      // 旧版保存像素值，仅在桌面布局就绪后换算一次。
      const pixels = Number(value);
      if (!Number.isFinite(pixels) || pixels <= 0) return DEFAULT;
      const percent = clamp((pixels / (availableWidth() || scroll.clientWidth)) * 100, MIN, MAX);
      save(percent);
      return percent;
    } catch {
      return DEFAULT;
    }
  }

  function save(percent) {
    try {
      localStorage.setItem(KEY, percent + "%");
    } catch {
      /* 隐私模式没有 localStorage; 只影响下次打开. */
    }
  }

  let pref;
  let percent = DEFAULT;
  let drag = null;

  function makeHandle(side) {
    const handle = document.createElement("div");
    handle.className = "width-handle";
    handle.dataset.side = side;
    handle.dataset.dragging = "false";
    handle.hidden = true;
    handle.tabIndex = 0;
    handle.setAttribute("role", "separator");
    handle.setAttribute("aria-orientation", "vertical");
    handle.setAttribute("aria-controls", "thread-scroll");
    handle.setAttribute("aria-valuemin", String(MIN));
    handle.setAttribute("aria-valuemax", String(MAX));
    handle.dataset.tip = `拖动调整会话宽度，双击恢复默认（${DEFAULT}%）`;
    handle.setAttribute("aria-label", "调整聊天区宽度（" + (side === "left" ? "左" : "右") + "侧）");
    return handle;
  }

  const left = makeHandle("left");
  const right = makeHandle("right");

  function apply(requested) {
    percent = clamp(requested, MIN, MAX);
    const available = availableWidth();
    const width = available * percent / 100;
    stage.style.setProperty("--chat-w", width + "px");
    stage.style.setProperty("--chat-margin", (available - width) / 2 + "px");
    for (const handle of [left, right]) {
      handle.setAttribute("aria-valuenow", String(Math.round(percent)));
      handle.setAttribute("aria-valuetext", Math.round(percent) + "%");
    }
  }

  function refresh() {
    stage.style.setProperty("--chat-height", scroll.offsetHeight + "px");
    const gap = scroll.offsetWidth - scroll.clientWidth - scroll.clientLeft;
    stage.style.setProperty("--scroll-gap", gap + "px");
    const enabled = desktop.matches && scroll.clientWidth > 0;
    left.hidden = right.hidden = !enabled;
    if (!enabled) {
      if (drag) finishDrag(drag.handle);
      return;
    }
    pref ??= readPref();
    apply(drag ? percent : pref);
  }

  function reset() {
    pref = DEFAULT;
    save(pref);
    apply(pref);
  }

  function glow(handle, event) {
    const rect = handle.getBoundingClientRect();
    handle.style.setProperty("--handle-y", clamp(event.clientY - rect.top, 0, rect.height) + "px");
  }

  function finishDrag(handle) {
    if (!drag) return;
    const pointerId = drag.pointerId;
    drag = null;
    handle.dataset.dragging = "false";
    document.body.classList.remove("is-resizing");
    if (handle.hasPointerCapture(pointerId)) {
      try {
        handle.releasePointerCapture(pointerId);
      } catch {
        /* 指针已经结束, 没有可释放的捕获. */
      }
    }
  }

  function moveDrag(event) {
    if (!drag) return;
    const dx = event.clientX - drag.x;
    if (Math.abs(dx) >= 1) drag.moved = true;
    const outward = drag.side === "left" ? -dx : dx;
    apply(drag.percent + (outward * 200) / Math.max(availableWidth(), 1));
  }

  function pointerDown(event, handle) {
    if (event.button !== 0 || drag || !event.isPrimary) return;
    drag = {
      handle,
      pointerId: event.pointerId,
      side: handle.dataset.side,
      x: event.clientX,
      percent,
      moved: false,
    };
    glow(handle, event);
    try {
      handle.setPointerCapture(event.pointerId);
    } catch {
      /* 捕获失败时仍可拖, 只是指针移出后可能断. */
    }
    handle.dataset.dragging = "true";
    document.body.classList.add("is-resizing");
    event.preventDefault();
  }

  function pointerMove(event, handle) {
    glow(handle, event);
    if (!drag || drag.handle !== handle || drag.pointerId !== event.pointerId) return;
    moveDrag(event);
  }

  function pointerUp(event, handle) {
    if (!drag || drag.handle !== handle || drag.pointerId !== event.pointerId) return;
    glow(handle, event);
    moveDrag(event);
    const moved = drag.moved;
    finishDrag(handle);
    if (moved) {
      pref = percent;
      save(pref);
    }
  }

  function pointerCancel(handle) {
    if (!drag || drag.handle !== handle) return;
    finishDrag(handle);
    apply(pref);
  }

  function keyDrag(event, handle) {
    if (!desktop.matches) return;
    if (event.key === "Enter") {
      event.preventDefault();
      reset();
      return;
    }
    let next;
    if (event.key === "Home") next = MIN;
    else if (event.key === "End") next = MAX;
    else if (event.key === "ArrowLeft" || event.key === "ArrowRight") {
      const grow =
        (handle.dataset.side === "left" && event.key === "ArrowLeft") ||
        (handle.dataset.side === "right" && event.key === "ArrowRight");
      next = percent + (grow ? STEP : -STEP);
    } else {
      return;
    }
    event.preventDefault();
    apply(next);
    pref = percent;
    save(pref);
  }

  function wheel(event) {
    if (event.ctrlKey || event.deltaY === 0) return;
    const line = Number.parseFloat(getComputedStyle(scroll).lineHeight) || 16;
    const delta =
      event.deltaMode === 1 ? event.deltaY * line : event.deltaMode === 2 ? event.deltaY * scroll.clientHeight : event.deltaY;
    scroll.scrollBy({ top: delta });
    event.preventDefault();
  }

  for (const handle of [left, right]) {
    handle.addEventListener("dblclick", reset);
    handle.addEventListener("pointerdown", (event) => pointerDown(event, handle));
    handle.addEventListener("pointermove", (event) => pointerMove(event, handle));
    handle.addEventListener("pointerup", (event) => pointerUp(event, handle));
    handle.addEventListener("pointercancel", () => pointerCancel(handle));
    handle.addEventListener("lostpointercapture", () => pointerCancel(handle));
    handle.addEventListener("keydown", (event) => keyDrag(event, handle));
    handle.addEventListener("wheel", wheel, { passive: false });
  }

  stage.append(left, right);

  const observer = new ResizeObserver(refresh);
  observer.observe(scroll);
  desktop.addEventListener("change", refresh);
  refresh();
})();
